#!/usr/bin/env python3
"""Daily public-stream index: fixed prefix + verified dynamic fallback channels."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, Future
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
import hashlib
from html import unescape
from html.parser import HTMLParser
import ipaddress
import json
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import threading
from contextvars import ContextVar
probe_query = ContextVar('probe_query',default=False)
# Exact user-pinned public Rutube livestream content ID; never a general opaque-path exemption.
pinned_rutube_id = ContextVar('pinned_rutube_id', default=None)
import time
from urllib.parse import urlsplit, urljoin, unquote
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from urllib.error import HTTPError

RUSSIAN = {'ru', 'rus', 'russian', 'русский', 'рус'}

# Keep stream verification deliberately lightweight.  A full HLS segment can
# be several megabytes; probing thousands of candidates with full segments can
# exhaust the per-run download budget long before the scan finishes.
MANIFEST_SAMPLE_BYTES = 256 * 1024
DIRECT_SAMPLE_BYTES = 256 * 1024
INIT_SAMPLE_BYTES = 128 * 1024
SEGMENT_SAMPLE_BYTES = 256 * 1024

ATTR = re.compile(
    r'([\w-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')'
)

SECRET = re.compile(
    r'(?:^|[/;=_.-])'
    r'(?:token|auth|authorization|signature|sig|secret|password|passwd|'
    r'session|jwt|hmac|hdnea|hdnts|key|apikey|access_token)'
    r'(?:$|[/;=_.-])',
    re.I
)

OPAQUE = re.compile(
    r'[a-f0-9]{24,}|'
    r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|'
    r'eyJ[A-Za-z0-9_.-]+',
    re.I
)

FIXED_GROUPS = {
    '📺 Общие каналы WINK 🇷🇺',
    '▶️ Rutube (VPN)',
    '🏆 Спорткомплекс',
    '📷 КАМЕРЫ (ONLINE)',
}


class Reject(Exception):
    """Short reason code only: never put third-party credentials into logs."""


class Budget:
    def __init__(self, byte_limit, seconds):
        self.limit = byte_limit
        self.deadline = time.monotonic() + seconds
        self.bytes = 0
        self.exhausted = False
        self.lock = threading.Lock()

    def account(self, count=0):
        with self.lock:
            self.bytes += count
            if self.bytes > self.limit or time.monotonic() > self.deadline:
                self.exhausted = True
            if self.exhausted:
                raise Reject('run_budget_exhausted')


def url_policy(url: str, strict: bool = True) -> None:
    decoded = url
    for _ in range(3):
        decoded = unquote(decoded)

    if re.search(r'[\s\\|\x00-\x1f]', decoded):
        raise Reject('url_syntax')

    try:
        p = urlsplit(decoded)
        _ = p.port
    except ValueError:
        raise Reject('url_syntax')

    if p.scheme not in ('http', 'https') or not p.hostname:
        raise Reject('unsupported_scheme')

    if p.username or p.password or p.fragment:
        raise Reject('credentials_or_fragment')

    if strict and not probe_query.get() and (p.query or '?' in decoded):
        raise Reject('query_parameters')

    pinned_id = pinned_rutube_id.get()
    # A playlist may point to a different Rutube edge. Only the exact
    # already-approved public content ID is metadata, never another token.
    parts = p.path.split('/')
    pinned_public_path = bool(pinned_id and p.scheme == 'https' and p.port in (None, 443)
        and p.hostname.endswith('.rutube.ru') and parts.count(pinned_id) == 1
        and not SECRET.search(p.path) and '..' not in parts)
    opaque_path = '/'.join('content' if part == pinned_id else part for part in parts) if pinned_public_path else p.path
    if strict and (SECRET.search(p.path) or OPAQUE.search(opaque_path)):
        raise Reject('credential_like_path')

    if strict and re.search(
        r'/live/[^/]+/[^/]+/\d+(?:\.|/|$)',
        p.path,
        re.I
    ):
        raise Reject('subscription_path')

    if strict:
        for part in p.path.split('/'):
            if pinned_public_path and part == pinned_id:
                continue
            if (
                len(part) >= 32
                and re.fullmatch(r'[A-Za-z0-9_-]+', part)
                and re.search(r'[A-Za-z]', part)
                and re.search(r'\d', part)
            ):
                raise Reject('opaque_path')

    host = p.hostname.casefold()

    if host == 'localhost' or host.endswith(
        ('.local', '.localhost', '.internal')
    ):
        raise Reject('nonpublic_address')

    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return

    if not addr.is_global:
        raise Reject('nonpublic_address')


def safe_header_value(value: str) -> str:
    value = str(value or '').strip()
    if '\r' in value or '\n' in value or '\x00' in value:
        raise Reject('header_syntax')
    return value[:1024]


def safe_referrer(value: str) -> str:
    value = safe_header_value(value)
    if not value:
        return ''
    try:
        p = urlsplit(value)
    except ValueError:
        raise Reject('referrer_syntax')
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise Reject('referrer_syntax')
    return value


def request_headers(user_agent='', referrer=''):
    headers = {
        'User-Agent': safe_header_value(user_agent) or 'daily-index/1.0',
        'Accept-Encoding': 'identity',
    }
    if referrer:
        headers['Referer'] = safe_referrer(referrer)
    return headers


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Fetcher:
    def __init__(self, timeout=12, budget=None):
        self.timeout = timeout
        self.budget = budget

    def get(
        self,
        url,
        strict=True,
        limit=8 * 1024 * 1024,
        sample=False,
        user_agent='',
        referrer=''
    ):
        # No cookies or authentication. Only User-Agent and Referer from an M3U
        # entry are supported. Redirect hops are validated before requesting them.
        deadline = time.monotonic() + self.timeout * 2

        for _ in range(6):
            if self.budget:
                self.budget.account()

            url_policy(url, strict)
            p = urlsplit(url)

            try:
                addresses = socket.getaddrinfo(
                    p.hostname,
                    p.port or (443 if p.scheme == 'https' else 80),
                    type=socket.SOCK_STREAM
                )
            except OSError:
                raise Reject('dns_failed')

            if (
                not addresses
                or any(
                    not ipaddress.ip_address(a[4][0]).is_global
                    for a in addresses
                )
            ):
                raise Reject('nonpublic_address')

            opener = build_opener(
                ProxyHandler({}),
                NoRedirect()
            )

            try:
                response = opener.open(
                    Request(
                        url,
                        headers=request_headers(user_agent, referrer)
                    ),
                    timeout=self.timeout
                )

            except HTTPError as e:
                if (
                    e.code in (301, 302, 303, 307, 308)
                    and e.headers.get('Location')
                ):
                    url = urljoin(url, e.headers['Location'])
                    e.close()
                    continue

                e.close()
                raise Reject('http_' + str(e.code))

            except OSError as exc:
                if isinstance(getattr(exc,'reason',exc),TimeoutError):
                    raise Reject('download_timeout')
                raise Reject('network_failed')

            with response:
                if response.status != 200:
                    raise Reject('http_status')

                chunks = []
                size = 0

                while size <= limit:
                    if time.monotonic() > deadline:
                        raise Reject('download_timeout')

                    chunk = response.read(
                        min(65536, limit + 1 - size)
                    )

                    if not chunk:
                        break

                    chunks.append(chunk)
                    size += len(chunk)

                    if self.budget:
                        self.budget.account(len(chunk))

                    if sample and size >= limit:
                        break

                if size > limit and not sample:
                    raise Reject('download_limit')

                return b''.join(chunks)[:limit], url

        raise Reject('redirect_limit')


def decode(data):
    # Некоторые IPTV/HLS-серверы возвращают gzip даже при
    # Accept-Encoding: identity.
    if data.startswith(b'\x1f\x8b'):
        import gzip

        try:
            data = gzip.decompress(data)
        except (OSError, EOFError):
            raise Reject('invalid_gzip')

    try:
        return data.decode('utf-8-sig')

    except UnicodeDecodeError:
        try:
            return data.decode('cp1251')

        except UnicodeDecodeError:
            raise Reject('text_decode_failed')


def norm(name):
    name = name.casefold().replace('ё', 'е')
    # Latin/Cyrillic spelling is an alias; HD and Prime are not.
    name = re.sub(r'\bkhl\b', 'кхл', name)
    if 'кхл' in name:
        name = re.sub(r'\bпрайм\b', 'prime', name)

    # KHL, KHL HD and KHL Prime HD can carry different programming.
    # Keep their quality tokens in the channel identity as well as Prime.
    if not re.search(r'кхл|\bkhl\b', name, re.I):
        name = re.sub(
            r'\b(?:hd|sd|fhd|uhd|4k|1080p|720p|480p|360p)\b',
            '',
            name
        )

    # Keep time shifts (+2 etc.) and regional variants distinct.
    return ' '.join(re.findall(r'[\w+]+', name))


def public_channel_name(name):
    """Return the EPG/logo-facing name without round-bracket notes.

    Matching still uses the original source name, so time-shift and regional
    variants remain distinct internally.  Only the generated M3U title and
    ``tvg-name`` are cleaned.
    """
    value = re.sub(r'\s+', ' ', str(name or '')).strip()
    if is_khl_channel(value):
        value = re.sub(
            r'\(\s*(hd|sd|fhd|uhd|4k|1080p|720p)\s*\)',
            r' \1 ', value, flags=re.I
        )
    offset_match = re.search(r'\(([+-]\d{1,2})\)\s*$', value)
    offset = offset_match.group(1) if offset_match else ''
    previous = None

    # Repeating the innermost substitution also removes nested annotations.
    while value != previous:
        previous = value
        value = re.sub(r'\s*\([^()]*\)', ' ', value)
        value = re.sub(r'\s+', ' ', value).strip()

    value = re.sub(r'[()]', ' ', value)
    value = re.sub(r'\s+', ' ', value).strip()

    if offset:
        value = (value + ' ' + offset).strip()
    return value or re.sub(r'\s+', ' ', str(name or '')).strip()


@dataclass
class Entry:
    name: str
    url: str
    group: str = 'Разное'
    tvg_id: str = ''
    tvg_logo: str = ''
    language: str = ''
    source: str = ''
    restricted: bool = False
    unsafe_options: bool = False
    user_agent: str = ''
    referrer: str = ''
    priority: int = 10
    trusted_russian: bool = False
    fallback_only: bool = False
    reference_fallback: bool = False
    catchup: dict = field(default_factory=dict)
    tvg_name: str = ''


def parse_m3u(
    text,
    base='',
    source='',
    default_user_agent='',
    default_referrer='',
    priority=10,
    trusted_russian=False,
    fallback_only=False,
    reference_fallback=False
):
    current = None

    for line in text.splitlines():
        line = line.strip()

        if line.startswith('#EXTINF:'):
            parts = re.split(
                r',(?=(?:[^"\']|"[^"]*"|\'[^\']*\')*$)',
                line,
                maxsplit=1
            )

            attrs = {
                m[0].lower(): m[1] or m[2]
                for m in ATTR.findall(parts[0])
            }

            name = (
                parts[1].strip()
                if len(parts) > 1
                else attrs.get('tvg-name', '')
            )

            current = Entry(
                name=name,
                url='',
                group=attrs.get('group-title', 'Разное'),
                tvg_id=attrs.get('tvg-id', ''),
                tvg_name=attrs.get('tvg-name', ''),
                tvg_logo=attrs.get('tvg-logo', ''),
                language=attrs.get(
                    'tvg-language',
                    attrs.get('language', '')
                ),
                source=source,
                user_agent=default_user_agent,
                referrer=default_referrer,
                priority=int(priority if priority not in (None, '') else 10),
                trusted_russian=bool(trusted_russian),
                fallback_only=bool(fallback_only),
                reference_fallback=bool(reference_fallback),
                catchup={k: v for k, v in attrs.items() if k == "timeshift" or k == "catchup" or k.startswith("catchup-")}
            )

        elif current and line.upper().startswith('#EXTGRP:'):
            if current.group in ('', 'Разное'):
                current.group = line.split(':', 1)[1].strip() or current.group

        elif current and line.startswith('#EXTVLCOPT:'):
            current.restricted = True
            option = line[len('#EXTVLCOPT:'):]

            if option.lower().startswith('http-user-agent='):
                current.user_agent = safe_header_value(
                    option.split('=', 1)[1]
                )

            elif option.lower().startswith(
                ('http-referrer=', 'http-referer=')
            ):
                current.referrer = safe_referrer(
                    option.split('=', 1)[1]
                )

            else:
                current.unsafe_options = True

        elif current and line.startswith(
            ('#KODIPROP:', '#EXTHTTP:')
        ):
            current.restricted = True
            current.unsafe_options = True

        elif current and line and not line.startswith('#'):
            current.url = urljoin(base, line)
            yield current
            current = None


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if key in ('href', 'src') and value:
                self.urls.append(value)


def parse_source_records(text, *args):
    # Invalid headers invalidate one record, never the rest of the source.
    for block in re.split(r'(?=^#EXTINF:)', text, flags=re.M):
        try:
            yield from parse_m3u(block, *args)
        except (Reject, ValueError):
            continue


def discover(text, base):
    parser = Links()
    parser.feed(text)

    urls = parser.urls + re.findall(
        r'https?://[^\s<>"\']+',
        unescape(text)
    )

    return sorted({
        urljoin(base, u)
        for u in urls
        if re.search(r'\.m3u8?(?:$|\?)', u, re.I)
    })


class LanguageIndex:
    def __init__(self, aliases, reference=()):
        self.names = {
            norm(k): v
            for k, v in aliases.items()
        }

        self.ids = {}
        self.metadata_by_name = {}
        self.metadata_by_id = {}

        for e in reference:
            key = norm(e.name)
            self.names.setdefault(
                key,
                e.name
            )
            self.metadata_by_name.setdefault(key, e)

            if e.tvg_id:
                self.ids[e.tvg_id.casefold()] = e.name
                self.metadata_by_id[e.tvg_id.casefold()] = e

    @staticmethod
    def enrich(entry, reference):
        """Fill missing iptv-org EPG/logo metadata without replacing source data."""
        if not reference:
            return

        if not entry.tvg_id and reference.tvg_id:
            entry.tvg_id = reference.tvg_id

        if not entry.tvg_logo and reference.tvg_logo:
            entry.tvg_logo = reference.tvg_logo

    def identify(self, entry):
        langs = {
            x.casefold()
            for x in re.split(r'[,; /]+', entry.language)
            if x
        }

        if langs and not langs & RUSSIAN:
            return None

        canonical = self.names.get(
            norm(entry.name)
        )

        if canonical:
            self.enrich(
                entry,
                self.metadata_by_name.get(norm(canonical))
            )
            if is_khl_channel(entry.name):
                return norm(entry.name), re.sub(r'\bkhl\b', 'КХЛ', entry.name, flags=re.I)
            return norm(canonical), canonical

        if entry.tvg_id.casefold() in self.ids:
            self.enrich(
                entry,
                self.metadata_by_id.get(entry.tvg_id.casefold())
            )
            name = (
                entry.name
                if re.search(r'\+\d', entry.name) or is_khl_channel(entry.name)
                else self.ids[entry.tvg_id.casefold()]
            )
            if is_khl_channel(name):
                name = re.sub(r'\bkhl\b', 'КХЛ', name, flags=re.I)

            return norm(name), name

        if langs & RUSSIAN:
            return norm(entry.name), entry.name

        source = (entry.source or '').casefold()

        trusted_russian_source = (
            entry.trusted_russian
            or source.startswith('[dmi3y-tv]')
            or source.startswith('[loganet]')
            or source.startswith('[static]')
            or 'твое тв' in source
            or 'твоё тв' in source
        )

        has_cyrillic_name = bool(
            re.search(
                r'[а-яё]',
                entry.name or '',
                re.IGNORECASE
            )
        )

        if trusted_russian_source and has_cyrillic_name:
            name = re.sub(
                r'\s+',
                ' ',
                entry.name
            ).strip()

            key = norm(name)

            if key:
                return key, name

        return None


def hls_plan(text, base):
    lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip()
    ]

    if not lines or lines[0] != '#EXTM3U':
        raise Reject('not_hls')

    uris = []
    variants = []
    segments = []
    init = None

    pending = False
    bandwidth = {}
    current_bandwidth = 0

    for line in lines:
        if line.startswith(
            ('#EXT-X-KEY:', '#EXT-X-SESSION-KEY:')
        ):
            if not re.search(
                r'(?:^|[:,])METHOD=NONE(?:,|$)',
                line
            ):
                raise Reject('encrypted_hls')

        if line.startswith(
            (
                '#EXT-X-BYTERANGE',
                '#EXT-X-PART:',
                '#EXT-X-PRELOAD-HINT:',
                '#EXT-X-DEFINE:'
            )
        ):
            raise Reject('unsupported_hls_feature')

        embedded = re.findall(
            r'(?:^|[, :])URI="([^"]+)"',
            line
        )

        for uri in embedded:
            full = urljoin(base, uri)
            url_policy(full)
            uris.append(full)

        if (
            line.startswith('#EXT-X-MEDIA:')
            and embedded
        ):
            if (
                'TYPE=AUDIO' in line
                or 'TYPE=VIDEO' in line
            ):
                raise Reject('external_rendition')

        if line.startswith('#EXT-X-MAP:'):
            if (
                'BYTERANGE=' in line
                or len(embedded) != 1
                or init
            ):
                raise Reject('unsupported_init')

            init = urljoin(base, embedded[0])

        if line.startswith('#EXT-X-STREAM-INF:'):
            pending = True

            match = re.search(
                r'(?:^|[:,])BANDWIDTH=(\d+)',
                line
            )

            current_bandwidth = (
                int(match[1])
                if match
                else 0
            )

        elif not line.startswith('#'):
            full = urljoin(base, line)
            url_policy(full)

            if pending:
                variants.append(full)
                bandwidth[full] = current_bandwidth
                pending = False
            else:
                segments.append(full)

    if not variants and (
        not segments
        or '#EXT-X-TARGETDURATION:' not in text
    ):
        raise Reject('not_media_playlist')

    return (
        sorted(
            variants,
            key=lambda u: bandwidth.get(u, 0)
        ),
        segments,
        init
    )


def probe_bytes(data, directory, allow_mislabeled_english=False, international=False):
    media = Path(directory) / 'sample.bin'
    media.write_bytes(data)

    base = [
        '-v',
        'error',
        '-protocol_whitelist',
        'file,pipe',
        '-threads',
        '1'
    ]

    try:
        probe = subprocess.run(
            [
                'ffprobe',
                *base,
                '-show_streams',
                '-of',
                'json',
                str(media)
            ],
            capture_output=True,
            timeout=15
        )

        streams = json.loads(
            probe.stdout
        ).get('streams', [])

        types = {
            s.get('codec_type')
            for s in streams
        }

        if (
            probe.returncode
            or not {'video', 'audio'} <= types
        ):
            raise Reject('missing_audio_video')

        result = subprocess.run(
            [
                'ffmpeg',
                '-nostdin',
                *base,
                '-i',
                str(media),
                '-t',
                '1',
                '-map',
                '0:v:0',
                '-map',
                '0:a:0',
                '-vf',
                'scale=160:-2',
                '-f',
                'null',
                '-',
                '-progress',
                'pipe:1'
            ],
            capture_output=True,
            timeout=15
        )

        frames = [
            int(n)
            for n in re.findall(
                rb'frame=(\d+)',
                result.stdout
            )
        ]

        if (
            result.returncode
            or max(frames, default=0) < 5
        ):
            raise Reject('decode_failed')

        langs = {
            s.get(
                'tags',
                {}
            ).get(
                'language',
                ''
            ).lower()
            for s in streams
            if s.get('codec_type') == 'audio'
        } - {'', 'und'}

        # NTV's Shef HLS marks both Russian audio and video as 'eng'.
        # Permit only this known false tag after the decode check above.
        if not international and langs and not langs & RUSSIAN and not (
            allow_mislabeled_english and langs == {'eng'}
        ):
            raise Reject('audio_not_russian')

    except (
        subprocess.TimeoutExpired,
        json.JSONDecodeError
    ):
        raise Reject('probe_failed')


def is_camera_entry(entry):
    """Identify camera streams by explicit source category, not vague place names."""
    group = group_key(entry.group)
    return bool(
        re.search(r'(^| )(?:камеры|камера|webcams?|cameras?)(?: |$)', group)
        or (entry.source or '').startswith('[camera]')
    )


def probe_camera_bytes(data, directory):
    """Verify at least one decoded video frame; silent/low-FPS is expected."""
    media = Path(directory) / 'camera.bin'
    # Direct snapshot JPEGs are valid image streams but cannot prove freshness.
    first = data.find(b'\xff\xd8')
    last = data.find(b'\xff\xd9', first + 2) if first >= 0 else -1
    if first >= 0 and last >= 0 and last - first >= 1024:
        media.write_bytes(data[first:last + 2])
    else:
        media.write_bytes(data)
    try:
        probe = subprocess.run(
            ['ffprobe', '-v', 'error', '-probesize', '131072',
             '-analyzeduration', '2000000', '-show_streams',
             '-of', 'json', str(media)],
            capture_output=True, timeout=10
        )
        types = {
            stream.get('codec_type')
            for stream in json.loads(probe.stdout or b'{}').get('streams', [])
        }
        if probe.returncode or 'video' not in types:
            raise Reject('camera_missing_video')
        decode_result = subprocess.run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-i', str(media),
             '-map', '0:v:0', '-frames:v', '1', '-f', 'null', '-'],
            capture_output=True, timeout=10
        )
        if decode_result.returncode:
            raise Reject('camera_decode_failed')
    except (subprocess.TimeoutExpired, ValueError, json.JSONDecodeError):
        raise Reject('camera_probe_failed')


def check_stream(
    url,
    fetcher,
    depth=0,
    user_agent='',
    referrer='',
    camera=False, international=False
):
    # Stream8 currently serves a static, silent Cinerama promotion.
    # Reject it from dynamic sources as well as the curated prefix.
    if (urlsplit(url).hostname or '').casefold() == 'stream8.cinerama.uz':
        raise Reject('known_static_promo')
    if depth > 3:
        raise Reject('hls_depth')

    kwargs = {
        'user_agent': user_agent,
        'referrer': referrer,
    }

    # First request is intentionally small.  It is enough to identify HLS
    # manifests or a transport stream without downloading megabytes per URL.
    data, final = fetcher.get(
        url,
        sample=True,
        limit=MANIFEST_SAMPLE_BYTES,
        **kwargs
    )

    # Some HLS servers ignore Accept-Encoding: identity. Inspect the
    # decompressed manifest, with a cap on expanded bytes.
    if data.startswith(b'\x1f\x8b'):
        import gzip
        from io import BytesIO
        try:
            with gzip.GzipFile(fileobj=BytesIO(data)) as compressed:
                data = compressed.read(MANIFEST_SAMPLE_BYTES + 1)
        except (OSError, EOFError):
            raise Reject('invalid_gzip')
        if len(data) > MANIFEST_SAMPLE_BYTES:
            raise Reject('manifest_limit')

    if data.lstrip(
        b'\xef\xbb\xbf \r\n'
    ).startswith(b'#EXTM3U'):

        # The first response already contains the manifest.  Do not download
        # the same manifest a second time.
        variants, segments, init = hls_plan(
            decode(data),
            final
        )

        if variants:
            failures = []
            for variant in variants:
                try:
                    return check_stream(
                        variant,
                        fetcher,
                        depth + 1,
                        user_agent,
                        referrer,
                        camera=camera, international=international
                    )
                except Reject as exc:
                    failures.append(str(exc))

            for failure in ('http_401','http_403','http_451','download_timeout'):
                if failure in failures:
                    raise Reject(failure)
            raise Reject('no_working_variant')

        sample_parts = []

        if init:
            sample_parts.append(
                fetcher.get(
                    init,
                    sample=True,
                    limit=INIT_SAMPLE_BYTES,
                    **kwargs
                )[0]
            )

        # Two recent media fragments are enough to verify that both the
        # manifest and actual media are alive.  Only a small prefix of each
        # fragment is downloaded; ffprobe/ffmpeg can validate partial TS/fMP4
        # data and this reduces daily traffic by several times.
        for segment in segments[-2:]:
            sample_parts.append(
                fetcher.get(
                    segment,
                    sample=True,
                    limit=SEGMENT_SAMPLE_BYTES,
                    **kwargs
                )[0]
            )

        data = b''.join(sample_parts)

    else:
        # Direct MPEG-TS streams are checked from the small initial sample.
        if not camera and not any(
            data[i:i + 1] == b'G'
            and data[i + 188:i + 189] == b'G'
            and data[i + 376:i + 377] == b'G'
            for i in range(
                min(188, len(data))
            )
        ):
            raise Reject('not_direct_ts_or_hls')

    with tempfile.TemporaryDirectory(
        prefix='daily-index-'
    ) as temp:
        if camera:
            probe_camera_bytes(data, temp)
        else:
            probe_bytes(
                data,
                temp,
                international=international,
                allow_mislabeled_english=(
                    urlsplit(final).hostname or ''
                ).casefold() == 'cdn-dvr.ntv.ru'
            )

    return final


def clean(value):
    return re.sub(
        r'[\x00-\x1f"<>]',
        '',
        str(value)
    ).strip()


def sorting_rules(path, aliases):
    groups = []
    lookup = {}
    group = 'Разное'

    if (
        not path
        or not Path(path).is_file()
    ):
        return groups, lookup

    for line in Path(path).read_text(
        'utf-8'
    ).splitlines():

        line = line.strip()

        if (
            line.startswith('[')
            and line.endswith(']')
        ):
            group = line[1:-1]
            groups.append(group)

        elif line:
            key = norm(line)
            if not is_khl_channel(line):
                key = norm(
                    aliases.get(key, key)
                )

            lookup.setdefault(
                key,
                (
                    group,
                    len(lookup)
                )
            )

    return groups, lookup


def natural(value):
    return [
        (0, int(p))
        if p.isdigit()
        else (1, p)
        for p in re.split(
            r'(\d+)',
            value.casefold()
        )
    ]


GROUP_EMOJI = {
    'Общие': '📺',
    'Федеральные': '📺',
    'Региональные': '🏙️',
    'Детские': '🧸',
    'Спорт': '⚽',
    'Футбол': '⚽',
    'Хоккей': '🏒',
    'Казахстан': '🇰🇿',
    'Кино': '🎬',
    'Музыкальные': '🎵',
    'Музыка': '🎵',
    'Развлекательные': '🎭',
    'Познавательные': '🧠',
    'Новостные': '📰',
    'Новости': '📰',
    'Мужские': '👨',
    'Женские': '👩',
    '4K UHD': '✨',
    '4K / UHD': '✨',
    'Relax': '🧘',
    'Для животных': '🐾',
    'Камеры': '📷',
    'Беларусь': '🇧🇾',
    'Радио': '📻',
    'Взрослые': '🔞',
    '18+': '🔞',
    'Украина': '🇺🇦',
}


def group_key(value):
    return ' '.join(
        re.findall(
            r'[a-zа-яё0-9+]+',
            str(value or '').casefold()
        )
    )


def first_existing_group(groups, *names):
    by_key = {
        group_key(g): g
        for g in groups
    }

    for name in names:
        found = by_key.get(
            group_key(name)
        )

        if found:
            return found

    return None


def filter_source_groups(entries, source):
    """Keep only explicitly selected channels from a supplemental catalog."""
    allowed_groups = source.get('include_groups')
    allowed_ids = source.get('include_tvg_ids')
    excluded_hosts = source.get('exclude_url_hosts', [])
    group_keys = {group_key(name) for name in allowed_groups or []}
    ids = {name.casefold() for name in allowed_ids or []}
    hosts = {host.casefold() for host in excluded_hosts}
    result = []
    for entry in entries:
        if allowed_groups is not None and group_key(entry.group) not in group_keys:
            continue
        if allowed_ids is not None and entry.tvg_id.casefold() not in ids:
            continue
        if hosts and urlsplit(entry.url).hostname in hosts:
            continue
        if source.get('target_group'):
            entry.group = source['target_group']
        result.append(entry)
    return result


def source_group_target(group, groups):
    """
    Map common source group names to the user's preferred order.txt groups.
    Only groups that actually exist in order.txt can be returned.
    """
    g = group_key(group)

    aliases = [
        (
            (
                'региональные', 'региональные каналы',
                'regional', 'regions', 'регионы'
            ),
            ('Региональные',)
        ),
        (
            (
                'общие', 'general', 'russia', 'россия',
                'федеральные', 'федеральные каналы',
                'эфирные'
            ),
            ('Общие', 'Федеральные')
        ),
        (
            (
                'детские', 'детское', 'детям', 'kids', 'children',
                'cartoon', 'cartoons', 'мультфильмы', 'мульт'
            ),
            ('Детские',)
        ),
        (
            ('football', 'футбол', 'soccer'),
            ('Футбол',)
        ),
        (
            ('спорт', 'sports', 'sport', 'хоккей'),
            ('Спорт',)
        ),
        (
            (
                'кино', 'movies', 'movie', 'cinema', 'films',
                'film', 'сериалы', 'series', 'кинозалы'
            ),
            ('Кино',)
        ),
        (
            (
                'музыкальные', 'музыка', 'music', 'musical'
            ),
            ('Музыкальные', 'Музыка')
        ),
        (
            (
                'развлекательные', 'развлечения',
                'entertainment', 'юмор', 'шоу'
            ),
            ('Развлекательные',)
        ),
        (
            (
                'познавательные', 'документальные',
                'documentary', 'science', 'history',
                'travel', 'путешествия'
            ),
            ('Познавательные',)
        ),
        (
            (
                'новостные', 'новости', 'news',
                'information', 'информационные'
            ),
            ('Новостные', 'Новости')
        ),
        (
            (
                'мужские', 'men', 'auto', 'авто',
                'охота', 'рыбалка'
            ),
            ('Мужские',)
        ),
        (
            (
                'женские', 'women', 'woman', 'fashion',
                'мода', 'кухня', 'food'
            ),
            ('Женские',)
        ),
        (
            (
                '4k uhd', '4k', 'uhd', 'ultra hd'
            ),
            ('4K UHD', '4K / UHD')
        ),
        (
            (
                'relax', 'релакс', 'lounge'
            ),
            ('Relax',)
        ),
        (
            (
                'для животных', 'animals', 'animal',
                'pets', 'животные'
            ),
            ('Для животных',)
        ),
        (
            (
                'камеры', 'camera', 'cameras',
                'webcam', 'webcams'
            ),
            ('Камеры',)
        ),
        (
            (
                'беларусь', 'belarus', 'by'
            ),
            ('Беларусь',)
        ),
        (
            (
                'радио', 'radio'
            ),
            ('Радио',)
        ),
        (
            (
                'взрослые', 'adult', '18+', 'xxx'
            ),
            ('Взрослые', '18+')
        ),
        (
            (
                'украина', 'ukraine', 'ua'
            ),
            ('Украина',)
        ),
        (
            ('казахстан', 'казахские', 'kazakhstan', 'qazaqstan', 'qazaq', 'kazakh'),
            ('Казахстан',)
        ),
    ]

    for source_names, targets in aliases:
        if g in source_names:
            target = first_existing_group(
                groups,
                *targets
            )

            if target:
                return target

    return None


def classify_new_channel(entry, groups):
    """
    Put channels absent from order.txt into one of the preferred groups.

    Priority:
      1. trustworthy source group-title;
      2. channel-name heuristics;
      3. "Общие" as the safe default.

    This keeps the old playlist structure while still allowing genuinely new
    channels to appear automatically.
    """
    direct = source_group_target(
        entry.group,
        groups
    )

    if direct:
        return direct

    name = group_key(entry.name)
    source_group = group_key(entry.group)
    haystack = f'{name} {source_group}'

    rules = [
        (
            (
                r'\b18\+\b', r'\badult\b', r'\bxxx\b',
                r'эрот', r'playboy', r'ночн'
            ),
            ('Взрослые', '18+')
        ),
        (
            (
                r'\bradio\b', r'\bfm\b', r'радио'
            ),
            ('Радио',)
        ),
        (
            (
                r'webcam', r'\bcamera\b', r'камер',
                r'онлайн камера'
            ),
            ('Камеры',)
        ),
        (
            (
                r'беларус', r'белорус', r'\bbelarus\b',
                r'\bбт\b'
            ),
            ('Беларусь',)
        ),
        (
            (
                r'украин', r'\bukraine\b', r'\bua\b'
            ),
            ('Украина',)
        ),
        (
            (
                r'казах', r'\bkazakhstan\b', r'\bqazaqstan\b',
                r'\bkazakh\b', r'\bqazaq\b'
            ),
            ('Казахстан',)
        ),
        (
            (
                r'\b4k\b', r'\buhd\b', r'ultra hd'
            ),
            ('4K UHD', '4K / UHD')
        ),
        (
            (
                r'мульт', r'cartoon', r'\bkids?\b',
                r'детск', r'child', r'baby',
                r'никелодеон', r'nick jr'
            ),
            ('Детские',)
        ),
        (
            (
                r'спорт', r'\bsport\b', r'футбол',
                r'football', r'хокке', r'баскет',
                r'волейбол', r'бокс', r'\bmma\b',
                r'fight', r'матч!', r'кхл'
            ),
            ('Спорт',)
        ),
        (
            (
                r'музык', r'\bmusic\b', r'\bmuz\b',
                r'mtv', r'шanson', r'шансон',
                r'клип', r'hit music'
            ),
            ('Музыкальные', 'Музыка')
        ),
        (
            (
                r'животн', r'\banimal\b', r'\bpets?\b',
                r'zoo', r'собак', r'кошк'
            ),
            ('Для животных',)
        ),
        (
            (
                r'\brelax\b', r'релакс', r'\blounge\b',
                r'myzen', r'my zen', r'meditat'
            ),
            ('Relax',)
        ),
        (
            (
                r'новост', r'\bnews\b', r'\brbk\b',
                r'\bрбк\b', r'известия', r'\brtvi\b',
                r'euronews', r'24 news'
            ),
            ('Новостные', 'Новости')
        ),
        (
            (
                r'кино', r'\bcinema\b', r'\bmovie\b',
                r'\bfilm\b', r'сериал', r'дорама',
                r'комедия', r'триллер', r'ужас',
                r'романтич', r'детектив'
            ),
            ('Кино',)
        ),
        (
            (
                r'охот', r'рыбал', r'оруж', r'авто',
                r'\bauto\b', r'motor', r'мужск'
            ),
            ('Мужские',)
        ),
        (
            (
                r'женск', r'\bfashion\b', r'мода',
                r'кухн', r'\bfood\b', r'домашн',
                r'здоровье'
            ),
            ('Женские',)
        ),
        (
            (
                r'познав', r'документ', r'discovery',
                r'history', r'science', r'national geographic',
                r'географ', r'путеше', r'\btravel\b',
                r'истори', r'наука', r'природ'
            ),
            ('Познавательные',)
        ),
        (
            (
                r'юмор', r'шоу', r'развлек',
                r'entertainment', r'comedy central',
                r'пятница', r'суббота'
            ),
            ('Развлекательные',)
        ),
    ]

    for patterns, targets in rules:
        if any(
            re.search(
                pattern,
                haystack,
                re.IGNORECASE
            )
            for pattern in patterns
        ):
            target = first_existing_group(
                groups,
                *targets
            )

            if target:
                return target

    return (
        first_existing_group(
            groups,
            'Общие',
            'Федеральные'
        )
        or (
            groups[0]
            if groups
            else 'Разное'
        )
    )


def decorate_group(group):
    group = clean(group or 'Разное')

    # Keep already decorated names as-is.
    if group and ord(group[0]) > 0x2500:
        return group

    emoji = GROUP_EMOJI.get(
        group
    )

    if emoji:
        return f'{emoji} {group}'

    g = group.casefold()

    rules = [
        (('федерал', 'общ'), '📺'),
        (('регион',), '🏙️'),
        (('новост', 'news'), '📰'),
        (('кино', 'фильм', 'сериал'), '🎬'),
        (('дет', 'мульт', 'kids'), '🧸'),
        (('спорт', 'футбол', 'хоккей', 'sport'), '⚽'),
        (('музык', 'music'), '🎵'),
        (('познав', 'документ', 'history', 'science'), '🧠'),
        (('развлек', 'юмор', 'шоу'), '🎭'),
        (('4k', 'uhd'), '✨'),
        (('радио',), '📻'),
        (('живот', 'animal', 'pets'), '🐾'),
        (('камер', 'webcam'), '📷'),
        (('relax', 'релакс'), '🧘'),
        (('беларус',), '🇧🇾'),
        (('украин',), '🇺🇦'),
        (('казах', 'kazakhstan', 'qazaqstan'), '🇰🇿'),
        (('18+', 'взросл', 'adult'), '🔞'),
    ]

    for needles, fallback_emoji in rules:
        if any(
            needle in g
            for needle in needles
        ):
            return f'{fallback_emoji} {group}'

    return f'📦 {group}'


def is_khl_channel(name):
    """Match KHL feeds without sweeping other hockey-themed channels."""
    return bool(re.search(r'кхл|\bkhl\b', str(name or ''), re.I))


def is_football_channel(name):
    """Only explicitly football-branded channels; Setanta/Match TV remain Sport."""
    return bool(re.search(
        r'футбол|футбольн|football|soccer|'
        r'матч!?\s*(?:тв\s*)?премьер|match\s*premier|^мяч(?:\s|$)',
        str(name or ''), re.I
    ))


def sport_favorite_rank(name):
    """Lead Sport with the main KHL feed, then Prime; reserves follow catalog."""
    name = clean(name)
    if re.fullmatch(r'кхл|khl', name, re.I):
        return 0
    if is_khl_channel(name) and re.search(r'prime|прайм', name, re.I):
        return 1
    if re.fullmatch(r'(?:кхл|khl)(?:\s*(?:тв|tv|hd|fhd|sd))+', name, re.I):
        return 2
    return 3


def sport_bucket(name):
    """Legacy utility for callers; ordering is now controlled by order.txt."""
    name = str(name or '').casefold()
    if is_khl_channel(name):
        return 0
    if re.search(r'волейбол|volleyball', name):
        return 1
    if re.search(r'футбол|football|soccer|setanta|матч! ?премьер|match premier', name):
        return 2
    return 3


def explicit_sport_name(name):
    """Narrow override for recognizable sport brands, not arbitrary source tags."""
    return bool(re.search(
        r'кхл|\bkhl\b|волейбол|volleyball|футбол|football|soccer|'
        r'(^|\W)матч(?:!|\W)|\bmatch\b|setanta|eurosport|'
        r'viasat sport|\bnhl\b|\bnba\b|\bsport\b|'
        r'(^|\W)спорт(?:\W|$)|(^|\W)старт(?:\W|$)',
        str(name or '').casefold()
    ))


def supplemental_source(entry):
    """Supplemental feeds extend the existing category rather than replace it."""
    return entry.source.casefold() in {'[loganet] kids', '[loganet] strawberry'}


def render(
    entries,
    order_file='',
    aliases=None
):
    out = ['#EXTM3U']
    seen = set()

    groups, lookup = sorting_rules(
        order_file,
        aliases or {}
    )

    resolved_groups = {}
    sport_group = first_existing_group(groups, 'Спорт')
    hockey_group = first_existing_group(groups, 'Хоккей')
    football_group = first_existing_group(groups, 'Футбол')

    for key, entry in entries.items():
        if entry.source.startswith('[country] ') or entry.group == '🧸 Детские':
            group = entry.group
        elif entry.source.startswith('[radio]'):
            group = '📻 Радио Record' if entry.group == '📻 Радио Record' else (first_existing_group(groups, 'Радио') or '📻 Радио')

        elif is_camera_entry(entry):
            group = first_existing_group(groups, 'Камеры') or '📷 Камеры'

        elif (hockey_group or sport_group) and is_khl_channel(entry.name):
            # Keep all KHL variants and backups out of the main Sport list.
            group = hockey_group or sport_group

        elif football_group and (
            is_football_channel(entry.name)
            or source_group_target(entry.group, groups) == football_group
        ):
            group = football_group

        elif sport_group and (
            entry.group == '⚽ Спорт'
            or explicit_sport_name(entry.name)
        ):
            group = sport_group

        elif entry.source.casefold() == '[loganet] kids' and first_existing_group(groups, 'Детские'):
            group = first_existing_group(groups, 'Детские')

        elif key in lookup:
            group = lookup[key][0]

        else:
            group = classify_new_channel(entry, groups)

        resolved_groups[key] = group

    def sort_key(item):
        key, entry = item
        group = resolved_groups[key]

        return (
            groups.index(group)
            if group in groups
            else len(groups),

            sport_favorite_rank(entry.name) if group == sport_group else 2,

            # The user's explicit children's favorite precedes every source.
            0 if group == first_existing_group(groups, 'Детские')
            and clean(entry.name).casefold() == 'мульт hd' else 1,

            lookup.get(
                norm(clean(public_channel_name(entry.name))),
                ('', 100000)
            )[1],

            # Only uncatalogued ties fall back to source preference and HD.
            1 if supplemental_source(entry) else 0,
            (0 if re.search(r'prime|прайм|\bhd\b', entry.name, re.I)
             else 1) if group == hockey_group else 0,

            natural(entry.name)
        )

    for key, entry in sorted(
        entries.items(),
        key=sort_key
    ):
        url_policy(entry.url)

        if entry.url in seen:
            continue

        seen.add(entry.url)

        group = decorate_group(
            resolved_groups[key]
        )

        logo_attr = (
            f'tvg-logo="{clean(entry.tvg_logo)}" '
            if entry.tvg_logo
            else ''
        )

        language_tag = 'und' if entry.source.startswith('[country] ') else 'Russian'
        shown = public_channel_name(entry.name)
        radio_attr = 'radio="true" ' if entry.source.startswith('[radio]') else ''

        out.append(
            f'#EXTINF:-1 '
            f'{radio_attr}'
            f'tvg-id="{clean(entry.tvg_id)}" '
            f'tvg-name="{clean(shown)}" '
            f'{logo_attr}'
            f'tvg-language="{language_tag}" '
            f'group-title="{group}",'
            f'{clean(shown)}'
        )

        if entry.user_agent:
            out.append(
                '#EXTVLCOPT:http-user-agent='
                + safe_header_value(
                    entry.user_agent
                )
            )

        if entry.referrer:
            out.append(
                '#EXTVLCOPT:http-referrer='
                + safe_referrer(
                    entry.referrer
                )
            )

        out.append(entry.url)

    return '\n'.join(out) + '\n'


def load_fixed_prefix(path):
    if not path:
        return ''

    p = Path(path)

    if not p.is_file():
        raise Reject('fixed_prefix_missing')

    text = p.read_text(
        encoding='utf-8-sig'
    ).strip()

    if not text.startswith('#EXTM3U'):
        raise Reject('fixed_prefix_not_m3u')

    return text + '\n'


def is_rossia_one_name(name):
    """Only Russia 1 (not Russia 24, Russia K or other networks)."""
    return bool(re.match(r'^россия\s*1\b', str(name or '').strip(), re.I))


def rossia_one_slot(name):
    """Return base slot 0, shifted 1..9, or None for regional GTRK variants."""
    name = str(name or '').strip()
    if not is_rossia_one_name(name):
        return None
    match = re.fullmatch(
        r'россия\s*1(?:\s+hd)?(?:\s*\(\s*([+-]\d{1,2})\s*\)\)*'
        r'|\s+([+-]\d{1,2}))?',
        name,
        re.I
    )
    if not match:
        return None
    offset = int(match.group(1) or match.group(2) or 0)
    return offset if 0 <= offset <= 9 else None


def published_fixed_prefix(fixed_text):
    """Retain pinned URLs, display time shifts, and omit identical duplicate records.

    Source fixed_prefix.m3u remains unchanged. Distinct URLs/headers are retained.
    """
    # Relabel individual pinned sports; leave their URLs and headers intact.
    header, *records = re.split(r'(?=^#EXTINF:)', fixed_text, flags=re.M)
    result = [header]
    seen = set()

    # Choose one pinned base Moscow-time feed and at most one feed per +1..+9.
    # Rank the plain WINK variant above regional GTRK variants; +6 is
    # explicitly taken from /vgtrk/6/ because a WINK +6 URL points to _7.
    preferred_rossia = {}
    for record in records:
        first = record.split('\n', 1)[0]
        if 'group-title="📺 Общие каналы WINK 🇷🇺"' not in first:
            continue
        name = first.split(',', 1)[-1].strip()
        if not is_rossia_one_name(name):
            continue
        slot = rossia_one_slot(name)
        if slot is None:
            continue
        source = next(
            (row.strip() for row in record.splitlines()
             if row.strip().startswith(('http://', 'https://'))), ''
        )
        if not source:
            continue
        if slot == 0:
            rank = 0 if '/CH_RUSSIA1/variant.m3u8' in source else 10
        elif slot == 6:
            rank = 0 if '/vgtrk/6/' in source else 10
        else:
            rank = 10 if 'vgtrkregion-reg.cdnvideo.ru/vgtrk/' in source else 0
        if slot not in preferred_rossia or rank < preferred_rossia[slot][0]:
            preferred_rossia[slot] = (rank, source)
    selected_rossia_urls = {key: value[1] for key, value in preferred_rossia.items()}

    regions = (
        ('SARATOV', 'Саратов'),
        ('OMSK', 'Омск'),
        ('_EKT', 'Екатеринбург'),
        ('_IRK', 'Иркутск'),
        ('_KRASN', 'Красноярск'),
        ('_UUDE', 'Улан-Удэ'),
        ('_ULAN', 'Улан-Удэ'),
        ('_YKT', 'Якутск'),
        ('_VLD', 'Владивосток'),
        ('_MGDN', 'Магадан'),
        ('_KAM', 'Камчатка'),
    )
    for record in records:
        rows = record.splitlines(keepends=True)
        if not rows:
            continue
        # Only one Moscow-time Russia 1 and one of each +1..+9 are published.
        # GTRK regional duplicates are deliberately excluded from General.
        first = rows[0]
        if 'group-title="📺 Общие каналы WINK 🇷🇺"' in first:
            name = first.split(',', 1)[-1].strip()
            if is_rossia_one_name(name):
                slot = rossia_one_slot(name)
                source = next(
                    (row.strip() for row in rows
                     if row.strip().startswith(('http://', 'https://'))), ''
                )
                if slot is None or selected_rossia_urls.get(slot) != source:
                    continue
                canonical = 'Россия 1' + (f' (+{slot})' if slot else ' — Москва')
                rows[0] = first[:first.rfind(',') + 1] + canonical + '\n'
        if 'group-title="📷 КАМЕРЫ (ONLINE)"' in rows[0]:
            rows[0] = rows[0].replace(
                'group-title="📷 КАМЕРЫ (ONLINE)"',
                'group-title="📷 Камеры"',
                1
            )
        if rows and 'group-title="🏆 Спорткомплекс"' in rows[0]:
            rows[0] = rows[0].replace(
                'group-title="🏆 Спорткомплекс"',
                'group-title="⚽ Спорт"',
                1
            )
        if rows and 'group-title="📺 Общие каналы WINK 🇷🇺"' in rows[0]:
            # Shifted federal feeds belong in their own displayed category.
            # Neither stream URLs nor the checked-in fixed prefix are changed.
            display_name = rows[0].split(',', 1)[-1].strip()
            if re.search(r'\([+-]\d{1,2}\)|\s[+-]\d{1,2}\s*$', display_name):
                rows[0] = rows[0].replace(
                    'group-title="📺 Общие каналы WINK 🇷🇺"',
                    'group-title="🕒 Федеральные +1/+2/+3"',
                    1
                )
        # Fold the legacy WINK folder into the same visible General category.
        # Shifted channels were moved above and keep their separate category.
        if 'group-title="📺 Общие каналы WINK 🇷🇺"' in rows[0]:
            rows[0] = rows[0].replace(
                'group-title="📺 Общие каналы WINK 🇷🇺"',
                'group-title="📺 Общие"',
                1
            )
        urls = [
            row.strip() for row in rows
            if row.strip().startswith(('http://', 'https://'))
        ]
        options = tuple(
            row.strip() for row in rows
            if row.startswith(('#EXTVLCOPT:', '#EXTHTTP:'))
        )
        key = (urls[0], options) if len(urls) == 1 else None
        if key is not None:
            if key in seen:
                continue
            seen.add(key)

        if rows and urls:
            line = rows[0]
            match = re.search(r'\(([+-]\d{1,2})\)\s*$', line.rstrip('\r\n'))
            if match:
                city = next(
                    (value for token, value in regions if token in urls[0].upper()),
                    ''
                )
                suffix = ' ' + match.group(1)
                if city:
                    suffix += ' — ' + city
                start, end = match.span()
                line = (line[:start].rstrip() + suffix + line[end:]).rstrip('\r\n') + '\n'
                rows[0] = re.sub(
                    r'(tvg-name=")([^"]*?)\s*\([+-]\d{1,2}\)(")',
                    lambda m: m.group(1) + m.group(2) + suffix + m.group(3),
                    line
                )
        result.append(''.join(rows))

    # Put navigable copies of the protected feeds into their thematic folders.
    # The original Rutube/WINK records and playback headers stay
    # intact; only exact channel names are promoted, never cameras or lookalikes.
    promotions = {
        ('▶️ Rutube (VPN)', 'Волейбол'): '⚽ Спорт',
        ('▶️ Rutube (VPN)', 'Матч ТВ HD'): '⚽ Спорт',
        ('▶️ Rutube (VPN)', 'NHL Network [US]'): '⚽ Спорт',
        ('▶️ Rutube (VPN)', 'Marvel'): '🎬 Кино',
        ('📺 Общие каналы WINK 🇷🇺', 'Матч ТВ'): '⚽ Спорт',
    }
    promoted = set()
    promoted_records = set()
    for record in records:
        first_line = record.split('\n', 1)[0]
        group_match = re.search(r'group-title="([^"]+)"', first_line)
        if not group_match:
            continue
        key = (group_match.group(1), first_line.split(',', 1)[-1].strip())
        target = promotions.get(key)
        if not target or key in promoted:
            continue
        if not any(row.strip().startswith(('http://', 'https://'))
                   for row in record.splitlines()):
            continue
        promoted.add(key)
        promoted_record = record.replace(
            'group-title="' + key[0] + '"',
            'group-title="' + target + '"',
            1
        )
        promoted_records.add(promoted_record)
        result.append(promoted_record)

    # Keep thematic sport folders contiguous; the promoted favorites lead Sport.
    sport_groups = ('⚽ Спорт',)
    sports = [
        record for record in result[1:]
        if any('group-title="' + group + '"' in record.split('\n', 1)[0]
               for group in sport_groups)
    ]
    if sports:
        first = next(
            i for i, record in enumerate(result)
            if record in sports
        )
        result = [record for record in result if record not in sports]
        sport_favorites = (
            'Волейбол', 'Матч ТВ HD', 'Матч ТВ', 'NHL Network [US]'
        )
        def pinned_sport_order(record):
            line = record.split('\n', 1)[0]
            group_rank = next(
                i for i, group in enumerate(sport_groups)
                if 'group-title="' + group + '"' in line
            )
            name = line.split(',', 1)[-1].strip()
            favorite_rank = (
                sport_favorites.index(name)
                if group_rank == 0 and name in sport_favorites
                else len(sport_favorites)
            )
            hockey_rank = (
                0 if re.search(r'prime|прайм|\\bhd\\b', name, re.I)
                else 1
            ) if group_rank == 1 else 0
            promoted_rank = 0 if record in promoted_records else 1
            return (group_rank, sport_favorite_rank(name), promoted_rank,
                    favorite_rank, hockey_rank)
        result[first:first] = sorted(sports, key=pinned_sport_order)
    published, _ = prefer_rutube_streams(''.join(result), fixed_text)
    # A promoted Rutube favorite may now coincide with a former direct sport
    # record. Keep one thematic copy while preserving its original Rutube row.
    seen_thematic = set()
    deduplicated = []
    for record in re.split(r'(?=^#EXTINF:)', published, flags=re.M):
        first, _, route = record.partition('\n')
        group = re.search(r'group-title="([^"]+)"', first)
        if first.startswith('#EXTINF:') and group and group.group(1) in RUTUBE_PREFERRED_GROUPS:
            key = (group.group(1), rutube_channel_key(first.split(',', 1)[-1]), route)
            if key in seen_thematic:
                continue
            seen_thematic.add(key)
        deduplicated.append(record)
    return ''.join(deduplicated)


RUTUBE_PREFERRED_GROUPS = frozenset({
    '⚽ Спорт', '🎬 Кино', '🧸 Детские', '🎵 Музыкальные',
    '🎭 Развлекательные', '🧠 Познавательные', '📰 Новостные',
    '🏙️ Региональные', '👨 Мужские', '👩 Женские', '✨ 4K UHD',
    '📻 Радио', '📻 Радио Record',
})


def rutube_channel_key(name):
    """Match spelling and punctuation without merging quality or time shifts."""
    name = str(name).casefold().replace('ё', 'е')
    name = re.sub(r'\bkhl\b', 'кхл', name)
    return ' '.join(re.findall(r'[\w+]+', name))


def prefer_rutube_streams(dynamic_text, fixed_text):
    """Use the user's pinned Rutube routes for exact thematic duplicates.

    Keep the target title, category and EPG metadata. Playback options and URL
    come together from the pinned record; never mix headers from two sources.
    WINK, the Rutube folder and cameras are not changed. The verified direct
    selections remain in state for subsequent refreshes, not playback failover.
    """
    preferred = {}
    for record in re.split(r'(?=^#EXTINF:)', fixed_text, flags=re.M):
        first, separator, route = record.partition('\n')
        if not first.startswith('#EXTINF:') or not separator:
            continue
        group = re.search(r'group-title="([^"]+)"', first)
        if not group or group.group(1) != '▶️ Rutube (VPN)':
            continue
        key = rutube_channel_key(first.split(',', 1)[-1])
        urls = [row for row in route.splitlines()
                if row.strip().startswith(('http://', 'https://'))]
        if key and len(urls) == 1:
            preferred.setdefault(key, route.rstrip() + '\n')

    result = []
    channels = []
    for record in re.split(r'(?=^#EXTINF:)', dynamic_text, flags=re.M):
        first, separator, route = record.partition('\n')
        group = re.search(r'group-title="([^"]+)"', first)
        name = first.split(',', 1)[-1].strip()
        preferred_route = preferred.get(rutube_channel_key(name))
        if (first.startswith('#EXTINF:') and separator and preferred_route
                and group and group.group(1) in RUTUBE_PREFERRED_GROUPS):
            result.append(first + '\n' + preferred_route)
            channels.append(name)
        else:
            result.append(record)
    return ''.join(result), channels


def combine_fixed_and_dynamic(fixed_text, dynamic_text):
    if not fixed_text:
        return dynamic_text

    fixed_text = published_fixed_prefix(fixed_text)
    dynamic_lines = dynamic_text.splitlines()

    if (
        dynamic_lines
        and dynamic_lines[0].startswith('#EXTM3U')
    ):
        dynamic_lines = dynamic_lines[1:]

    body = '\n'.join(dynamic_lines).strip()

    if body:
        return fixed_text.rstrip() + '\n' + body + '\n'

    return fixed_text


def write_atomic(path, content):
    path = Path(path)

    path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    tmp = path.with_suffix(
        path.suffix + '.tmp'
    )

    tmp.write_text(
        content,
        encoding='utf-8'
    )

    tmp.replace(path)


def merge_extra_config(cfg, config_path):
    extra_path = cfg.get(
        'extra_sources_file',
        'extra_sources.json'
    )

    p = Path(config_path).resolve().parent / extra_path

    if not p.is_file():
        return cfg

    extra = json.loads(
        p.read_text('utf-8')
    )

    merged = dict(cfg)

    merged['sources'] = list(
        cfg.get('sources', [])
    ) + list(
        extra.get('sources', [])
    )

    if extra.get('fixed_prefix'):
        merged['fixed_prefix'] = str(
            Path(config_path).resolve().parent
            / extra['fixed_prefix']
        )

    if extra.get('sports_verified_file'):
        merged['sports_verified_file'] = str(
            Path(config_path).resolve().parent
            / extra['sports_verified_file']
        )

    merged['radio_sources'] = list(extra.get('radio_sources', []))

    return merged


def main(argv=None):
    parser = argparse.ArgumentParser()

    parser.add_argument(
        '--config',
        default='sources.json'
    )

    parser.add_argument(
        '--collect-only',
        action='store_true',
        help=(
            'diagnose sources without publishing '
            'an unchecked playlist'
        )
    )

    args = parser.parse_args(argv)

    cfg = json.loads(
        Path(
            args.config
        ).read_text('utf-8')
    )

    cfg = merge_extra_config(
        cfg,
        args.config
    )

    budget = Budget(
        cfg.get(
            'max_download_mib',
            1024
        ) * 1024 * 1024,

        cfg.get(
            'max_run_seconds',
            2100
        )
    )

    fetcher = Fetcher(
        cfg.get(
            'timeout',
            8
        ),
        budget
    )

    report = {
        'checked_at': datetime.now(
            timezone.utc
        ).isoformat(),
        'status': 'running',
        'sources': [],
        'rejected': {},
        'working_channels': 0,
        'fixed_channels': 0,
        'verified_dynamic_channels': 0,
    }

    rejected = Counter()
    workers = cfg.get(
        'workers',
        8
    )

    source_by_url = {}

    for source in cfg.get(
        'sources',
        []
    ):
        if (
            isinstance(source, dict)
            and source.get('url')
        ):
            source_by_url.setdefault(
                source['url'],
                source
            )

    from catalog_v3 import catalog, foreign_index, foreign_match, identity, KIDS, hockey
    reference_groups = catalog(cfg['order_file']) if cfg.get('order_file') and Path(cfg['order_file']).is_file() else {}
    foreign = foreign_index(reference_groups)
    kids = reference_groups.get(KIDS, {})

    def read_source(item):
        url = item['url']
        name = item.get(
            'name',
            url
        )

        try:
            raw, final = fetcher.get(
                url,
                strict=False,
                limit=item.get(
                    'max_source_bytes',
                    cfg.get(
                        'max_source_bytes',
                        8388608
                    )
                )
            )

            content = decode(raw)

            entries = (
                list(
                    parse_source_records(
                        content,
                        final,
                        name,
                        item.get(
                            'default_user_agent',
                            ''
                        ),
                        item.get(
                            'default_referrer',
                            ''
                        ),
                        item.get(
                            'priority',
                            10
                        ),
                        item.get(
                            'trusted_russian',
                            False
                        ),
                        item.get(
                            'fallback_only',
                            False
                        ),
                        item.get(
                            'reference_fallback',
                            False
                        )
                    )
                )
                if content.lstrip().startswith(
                    '#EXTM3U'
                )
                else []
            )

            if item.get('include_groups') or item.get('include_tvg_ids'):
                # Defer editorial allowlists until after reference/EPG matching.
                for entry in entries:
                    entry._scope = item
            else:
                entries = filter_source_groups(entries, item)

            return entries, {
                'name': name,
                'status': (
                    'ok'
                    if entries
                    else 'not_playlist'
                ),
                'entries': len(entries)
            }

        except (Reject, OSError) as exc:
            return [], {
                'name': name,
                'status': (
                    str(exc)
                    if isinstance(exc, Reject)
                    else 'network_failed'
                ),
                'entries': 0
            }

    for page in cfg.get(
        'discovery_pages',
        []
    ):
        try:
            raw, final = fetcher.get(
                page,
                strict=False
            )

            found = discover(
                decode(raw),
                final
            )

            if len(found) > cfg.get(
                'max_discovered_playlists',
                300
            ):
                raise Reject(
                    'discovery_limit'
                )

            for url in found:
                source_by_url.setdefault(
                    url,
                    {
                        'url': url,
                        'name': (
                            urlsplit(page).hostname
                            + ' / discovered'
                        ),
                        'priority': 20,
                    }
                )

            report['sources'].append({
                'name': urlsplit(page).hostname,
                'status': 'discovered',
                'playlists': len(found)
            })

        except (Reject, OSError):
            report['sources'].append({
                'name': urlsplit(page).hostname,
                'status': 'discovery_failed'
            })

    reference, reference_status = read_source({
        'url': cfg['language_reference'],
        'name': 'Russian-language metadata reference',
        'priority': 0,
    })

    report[
        'language_reference'
    ] = reference_status

    language = LanguageIndex(
        cfg['russian_aliases'],
        reference
    )

    entries = []

    with ThreadPoolExecutor(
        max_workers=workers
    ) as executor:

        for result, status in executor.map(
            read_source,
            source_by_url.values()
        ):
            entries.extend(result)
            report['sources'].append(
                status
            )

    # These candidates were verified using real decoded video during this
    # workflow run. Move them into the same dynamic Sport group as all
    # regularly discovered channels, rather than publishing an unchecked
    # immutable Sports Complex block.
    sport_path = cfg.get('sports_verified_file')
    if sport_path:
        sport_text = Path(sport_path).read_text(encoding='utf-8-sig')
        sport_candidates = list(parse_m3u(
            sport_text, source='[verified] Fixed Sport Complex',
            priority=-1, trusted_russian=True
        ))
        for sport in sport_candidates:
            sport.group = '⚽ Спорт'
            sport.language = 'Russian'
            entries.append(sport)
        report['verified_fixed_sport_candidates'] = len(sport_candidates)

    report[
        'downloaded_entries'
    ] = len(entries)

    # Keep current-source entries separate from historical state.  The state
    # remains a useful candidate, but it must not make the archive look as if
    # a channel was found in a current primary source.
    current_entries = list(entries)
    state_entries = []

    previous = {}

    state_path = Path(
        cfg['state']
    )

    if state_path.exists():
        previous = json.loads(
            state_path.read_text(
                'utf-8'
            )
        ).get(
            'channels',
            {}
        )

        for data in previous.values():
            # Backward compatibility with state files generated before
            # header/priority support existed.
            data = dict(data)
            data.setdefault('restricted', False)
            data.setdefault('unsafe_options', False)
            data.setdefault('user_agent', '')
            data.setdefault('referrer', '')
            data.setdefault('priority', 10)
            data.setdefault('tvg_logo', '')
            data.setdefault('trusted_russian', False)
            data.setdefault('fallback_only', False)
            data.setdefault('reference_fallback', False)
            state_entries.append(
                Entry(**data)
            )

    if cfg.get('catalog_version') == 5 and not args.collect_only:
        from telik_v5 import build
        return build(cfg, report, reference, current_entries, state_entries, read_source, fetcher)

    if cfg.get('catalog_version') == 4 and not args.collect_only:
        from telik_v4 import build
        return build(cfg, report, reference, current_entries, state_entries, read_source, fetcher)

    primary_candidates = defaultdict(dict)
    reference_candidates = defaultdict(dict)
    archive_candidates = defaultdict(dict)

    from coverage_v3 import Coverage, reason
    coverage = Coverage(reference_groups, cfg['russian_aliases'], reference)
    mapped = defaultdict(set)

    def add_candidate(target, e):
        ref = coverage.match(e)
        if ref:
            coverage.events[ref]['found'] += 1
        try:
            scope = getattr(e, '_scope', None)
            if scope:
                del e._scope
                if not filter_source_groups([e],scope):
                    if not ref or not filter_source_groups([e], {'exclude_url_hosts':scope.get('exclude_url_hosts',[])}):
                        raise Reject('outside_source_scope')
                    e.trusted_russian = False
            url_policy(e.url)

            if e.unsafe_options:
                raise Reject(
                    'unsupported_custom_options'
                )

            if e.source.startswith('[country] '):
                country_match = foreign_match(e, foreign)
                if not country_match:
                    raise Reject('outside_country_catalog')
                e.group, canonical = country_match
                e.language = 'und'
                match = (e.group + '::' + identity(canonical), canonical)
            elif hockey(e.name):
                match = (norm(e.name), e.name)
            elif ref and not re.search(r'18\+|adult|xxx|взросл', e.group, re.I):
                group, title = coverage.targets.get(ref, ('',coverage.names[ref]))
                if group:
                    e.group = group
                match = (ref, title)
                language.enrich(e,language.metadata_by_name.get(norm(title)))
            else:
                match = language.identify(e)

            if not match:
                raise Reject(
                    'language_unknown_or_non_russian'
                )

            key, canonical = match
            if ref:
                mapped[key].add(ref)
            e.name = canonical

            candidate_key = (
                e.url,
                e.user_agent,
                e.referrer
            )

            existing = target[key].get(candidate_key)
            if existing is None or (supplemental_source(existing) and not supplemental_source(e)):
                target[key][candidate_key] = e

            return key

        except Reject as exc:
            if ref:
                coverage.events[ref][reason(str(exc)) if str(exc) != 'outside_source_scope' else 'filtered_out'] += 1
            rejected[str(exc)] += 1
            return None

    # Current primary sources define what is already "found" today.
    current_primary_keys = set()

    for e in current_entries:
        if e.fallback_only:
            add_candidate(archive_candidates, e)
        elif e.reference_fallback:
            add_candidate(reference_candidates, e)
        else:
            key = add_candidate(primary_candidates, e)
            if key:
                current_primary_keys.add(key)

    # Historical working URLs remain candidates, but they do not block a
    # genuinely missing channel from being supplied by the archive.
    for e in state_entries:
        if e.fallback_only:
            add_candidate(archive_candidates, e)
        elif e.reference_fallback:
            add_candidate(reference_candidates, e)
        else:
            add_candidate(primary_candidates, e)

    candidates = defaultdict(dict)

    for key, values in primary_candidates.items():
        candidates[key].update(values)

    # Fallback tiers are kept separate.  They are probed only after every
    # bounded primary candidate has failed, with the archive always last.
    for key in set(reference_candidates) | set(archive_candidates):
        candidates.setdefault(key, {})

    report['primary_candidate_channels'] = len(current_primary_keys)
    report['reference_candidate_channels'] = len(reference_candidates)
    report['archive_candidate_channels'] = len(archive_candidates)
    report['archive_added_channels'] = len(archive_candidates)
    report['archive_added_urls'] = sum(
        len(values) for values in archive_candidates.values()
    )

    report[
        'candidate_channels'
    ] = len(candidates)

    report[
        'candidate_urls'
    ] = sum(
        len(v)
        for v in candidates.values()
    )

    print(
        json.dumps(
            {
                k: report[k]
                for k in (
                    'downloaded_entries',
                    'primary_candidate_channels',
                    'reference_candidate_channels',
                    'archive_candidate_channels',
                    'archive_added_channels',
                    'candidate_channels',
                    'candidate_urls'
                )
            },
            ensure_ascii=False
        ),
        flush=True
    )

    if args.collect_only:
        report.update(
            status='collection_only',
            rejected=dict(rejected)
        )

        write_atomic(
            cfg['report'],
            json.dumps(
                report,
                ensure_ascii=False,
                indent=2
            )
        )

        return 0

    checked = {}
    checked_lock = threading.Lock()

    def check_once(entry):
        cache_key = (
            entry.url,
            entry.user_agent,
            entry.referrer,
            entry.source.startswith('[country] ')
        )

        with checked_lock:
            owner = (
                cache_key not in checked
            )

            if owner:
                checked[
                    cache_key
                ] = Future()

            future = checked[
                cache_key
            ]

        if owner:
            try:
                for attempt in range(2):
                    try:
                        kwargs = {}
                        if entry.user_agent or entry.referrer:
                            kwargs.update(
                                user_agent=entry.user_agent,
                                referrer=entry.referrer
                            )
                        if entry.source.startswith('[country] '):
                            kwargs['international'] = True
                        if is_camera_entry(entry):
                            kwargs['camera'] = True
                        result = check_stream(
                            entry.url, fetcher, **kwargs
                        )

                        future.set_result(
                            result
                        )
                        break

                    except Reject as exc:
                        if (
                            attempt == 0
                            and str(exc) in {
                                'network_failed',
                                'download_timeout',
                                'http_503',
                                'probe_failed'
                            }
                        ):
                            continue

                        raise

            except Exception as exc:
                future.set_exception(exc)

        return future.result()

    def choose(item):
        key, candidate_map = item

        prior_url = previous.get(
            key,
            {}
        ).get('url')

        def ordered(values, limit):
            rows = sorted(
                values,
                key=lambda e: (
                    e.priority,
                    e.url != prior_url,
                    not e.url.startswith('https:'),
                    e.url
                )
            )
            return rows if key in mapped else rows[:max(0, int(limit))]

        limits = cfg.get('candidate_limits', {})
        tiers = (
            ordered(
                (e for e in candidate_map.values() if not supplemental_source(e)),
                limits.get('primary', 6)
            ),
            ordered(
                (e for e in candidate_map.values() if supplemental_source(e)),
                limits.get('primary', 6)
            ),
            ordered(
                reference_candidates.get(key, {}).values(),
                limits.get('reference', 2)
            ),
            ordered(
                archive_candidates.get(key, {}).values(),
                limits.get('archive', 2)
            ),
        )

        errors = Counter()

        # A single stream URL may require different HTTP headers depending
        # on its playlist. Preserve these as distinct fallback candidates.
        seen_variants = set()
        for tier in tiers:
            for entry in tier:
                variant = (entry.url, entry.user_agent, entry.referrer)
                if variant in seen_variants:
                    continue
                seen_variants.add(variant)

                try:
                    entry.url = check_once(entry)

                    return (
                        key,
                        entry,
                        errors
                    )

                except Reject as exc:
                    errors[str(exc)] += 1

                except OSError:
                    errors['network_or_probe_error'] += 1

        return (
            key,
            None,
            errors
        )

    selected = {}
    missing = []

    with ThreadPoolExecutor(
        max_workers=workers
    ) as executor:

        for key, entry, errors in executor.map(
            choose,
            candidates.items()
        ):
            rejected.update(errors)
            for ref in mapped.get(key, ()):
                for error, count in errors.items():
                    coverage.events[ref][reason(error)] += count

            if entry:
                selected[key] = entry
            else:
                missing.append(key)

    if reference_groups and cfg.get('order_file') == 'order.txt':
        write_atomic('catalog-events.json', json.dumps(coverage.events,ensure_ascii=False))
    try:
        budget.account()
    except Reject:
        pass

    if budget.exhausted:
        report.update(
            status='failed_run_budget',
            downloaded_bytes=budget.bytes,
            rejected=dict(rejected)
        )

        write_atomic(
            cfg['report'],
            json.dumps(
                report,
                ensure_ascii=False,
                indent=2
            )
        )

        print(
            'Run limit reached; '
            'incomplete result was not published.'
        )

        return 1

    # Radio needs valid decoded audio, not the video+audio TV checker.
    # Keep radio collection isolated so one dead station cannot break TV.
    radio_reports = []
    for source in cfg.get('radio_sources', []):
        try:
            from radio_support import collect_radio, station_key
            radio_entries, radio_status = collect_radio(
                source['url'],
                cfg.get('order_file', ''),
                max_stations=source.get('max_stations', 30),
                max_probes=source.get('max_probes', 55),
                mode=source.get('mode', 'general'),
                max_seconds=source.get('max_seconds'),
                existing_keys={station_key(e.name) for k, e in selected.items()
                               if k.startswith('radio::')}
            )
            for station in radio_entries:
                selected.setdefault(
                    'radio::' + norm(station.name),
                    station
                )
            radio_reports.append({
                'source': source.get('name', 'Radio'),
                **radio_status
            })
        except (OSError, ValueError, KeyError) as exc:
            radio_reports.append({
                'source': source.get('name', 'Radio'),
                'status': 'radio_collection_error',
                'working': 0
            })
    report['radio_sources'] = radio_reports
    report['radio_verified_stations'] = sum(
        item.get('working', 0) for item in radio_reports
    )

    # The manually curated WINK prefix supplies Russia 1 Moscow and +1..+9.
    # Do not append regional dynamically discovered feeds under the same name.
    if cfg.get('fixed_prefix'):
        selected = {
            key: entry for key, entry in selected.items()
            if not is_rossia_one_name(entry.name)
        }

    dynamic_text = render(
        selected,
        cfg.get(
            'order_file',
            ''
        ),
        cfg['russian_aliases']
    )

    from epg_m3u import apply_mappings, load_mappings
    dynamic_text, epg_mapping_result = apply_mappings(
        dynamic_text, load_mappings('epg_mapping_live.json')
    )
    report['epg_mapping'] = epg_mapping_result

    try:
        fixed_text = load_fixed_prefix(
            cfg.get(
                'fixed_prefix',
                ''
            )
        )
    except Reject as exc:
        report.update(
            status=str(exc),
            downloaded_bytes=budget.bytes,
            rejected=dict(rejected)
        )

        write_atomic(
            cfg['report'],
            json.dumps(
                report,
                ensure_ascii=False,
                indent=2
            )
        )

        print(
            'Fixed prefix unavailable; '
            'existing output was not replaced.'
        )

        return 1

    # Pinned Rutube routes are user-approved sources, not newly verified
    # dynamic URLs. Report these separately and keep the verified selections
    # in state so the existing source collection and alternatives survive.
    dynamic_text, rutube_preferred = prefer_rutube_streams(dynamic_text, fixed_text)
    report['rutube_preferred_channels'] = rutube_preferred
    report['trusted_rutube_dynamic_channels'] = len(rutube_preferred)

    text = combine_fixed_and_dynamic(
        fixed_text,
        dynamic_text
    )

    fixed_channels = published_fixed_prefix(fixed_text).count(
        '#EXTINF:'
    )

    dynamic_channels = dynamic_text.count(
        '#EXTINF:'
    )

    total_channels = text.count(
        '#EXTINF:'
    )

    report[
        'downloaded_bytes'
    ] = budget.bytes

    report.update(
        status=(
            'ok'
            if selected or fixed_channels
            else 'failed_no_verified_streams'
        ),

        rejected=dict(rejected),

        fixed_channels=fixed_channels,

        dynamic_channels=dynamic_channels,

        verified_dynamic_channels=dynamic_channels - len(rutube_preferred),

        working_channels=total_channels,

        unavailable_channels=missing,

        replaced_channels=[
            k
            for k, e in selected.items()
            if (
                k in previous
                and e.url != previous[k]['url']
            )
        ],

        removed_channels=sorted(
            set(previous)
            - set(selected)
        )
    )

    report[
        'playlist_sha256'
    ] = (
        hashlib.sha256(
            text.encode()
        ).hexdigest()
        if total_channels
        else None
    )

    if total_channels:
        write_atomic(
            cfg['output'],
            text
        )

        write_atomic(
            cfg['state'],
            json.dumps(
                {
                    'checked_at': report[
                        'checked_at'
                    ],
                    'channels': {
                        k: asdict(e)
                        for k, e in selected.items()
                        if not k.startswith('radio::')
                    }
                },
                ensure_ascii=False,
                indent=2
            )
        )

    write_atomic(
        cfg['report'],
        json.dumps(
            report,
            ensure_ascii=False,
            indent=2
        )
    )

    print(
        json.dumps(
            {
                'status': report['status'],
                'working_channels': report[
                    'working_channels'
                ],
                'fixed_channels': report[
                    'fixed_channels'
                ],
                'verified_dynamic_channels': report[
                    'verified_dynamic_channels'
                ],
            },
            ensure_ascii=False
        )
    )

    return (
        0
        if total_channels
        else 1
    )


if __name__ == '__main__':
    import sys
    sys.modules.setdefault('refresh',sys.modules[__name__])
    raise SystemExit(main())


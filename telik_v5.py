"""REF v5: exact catalogue, immutable published snapshots and fresh release checks."""
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, parse_qsl
import gzip
import hashlib
import json
import os
import re
import time
import xml.etree.ElementTree as ET

import refresh as r
import route_cache
from catalog_v3 import SPORT, KIDS, FILM, COUNTRIES
from telik_v4 import key as old_key, latin, local, scope, can_export
from radio_support import audio_bytes, check_audio_sample
from coverage_v3 import reason

RU = '▶️ Rutube'
CAM = '📷 Камеры'
RADIO = '📻 Радио'
ADULT = '🔞 Взрослые'
UHD = '📺 UHD / 4K'
FROZEN = ('📺 Общие', '🕒 Федеральные +1/+2/+3', RU, CAM)
KHL = ('КХЛ', 'КХЛ Prime')
HKEY = ('кхл', 'кхл прайм')
OPTIONAL_EMPTY = ('🇮🇹 Италия',)
CRITICAL = ((SPORT, HKEY[0]), (SPORT, HKEY[1]), (KIDS, 'мульт'), (FILM, 'marvel'))
LOSS = ('not_found', 'filtered_out', 'dead_stream', 'timeout', 'geo_or_auth', 'ambiguous_match')
WINK_UA = 'WINK/1.130.1 (AndroidTV/9) HlsWinkPlayer'
FROZEN_PATH = Path(__file__).with_name('frozen_groups.m3u')
MANIFEST_PATH = Path(__file__).with_name('frozen_groups.json')
ROOT = Path(__file__).parent


def family(name):
    """Return canonical key and whether the name is a channel identity, not a numbered feed."""
    text = str(name).casefold().strip()
    text = re.sub(r'^(?:ru|rus)\s*[|:]\s*', '', text)
    text = re.sub(r'\s*[\[(](?:ru|rus|russia|россия|geo-blocked|not 24/7|offline|1080p|720p)[\])]', ' ', text)
    text = re.sub(r'(?<=khl)(?=prime|fhd|hd|sd)|(?<=кхл)(?=прайм|prime|fhd|hd|sd)|(?<=prime)(?=fhd|hd|sd)|(?<=прайм)(?=fhd|hd|sd)', ' ', text)
    text = re.sub(r'\b(?:hd|sd|fhd|uhd|4k|1080p|720p)\b', ' ', text)
    text = ' '.join(re.findall(r'[\w]+', text))
    if not re.match(r'^(?:кхл|khl)(?=\s|$|\d|prime|прайм|hd|тв)', text):
        return None
    prime = bool(re.search(r'prime|прайм', text))
    k = HKEY[int(prime)]
    numbered = bool(re.search(r'\d|резерв|reserve|backup', text))
    known = bool(re.fullmatch(r'(?:кхл|khl)(?:\s+(?:кхл|khl|тв|tv|hd|sd|fhd|uhd))*\s*(?:prime|прайм)?(?:\s+(?:тв|tv|hd|sd))?', text))
    return k, known and not numbered


def key(name):
    h = family(name)
    return h[0] if h else old_key(name)


def reference(path=ROOT/'order.txt'):
    groups = {}
    for raw in Path(path).read_text('utf-8-sig').splitlines():
        line = raw.strip()
        if line.startswith('[') and line.endswith(']'):
            group = groups.setdefault(line[1:-1], {})
        elif line:
            group.setdefault(key(line), []).append(line)
    return groups


def blocks(text):
    return re.split(r'(?=^#EXTINF:)', text, flags=re.M)


def record_group(block):
    head = block.split('\n', 1)[0]
    m = re.search(r'\bgroup-title\s*=\s*(?:"([^"]+)"|\'([^\']+)\')', head)
    if m:
        return m[1] or m[2]
    m = re.search(r'^#EXTGRP:(.*)$', block, re.M)
    return m[1].strip() if m else None


def load_frozen(path=FROZEN_PATH, manifest=MANIFEST_PATH):
    raw = Path(path).read_bytes()
    expected = json.loads(Path(manifest).read_text('utf-8'))
    if hashlib.sha256(raw).hexdigest() != expected['sha256']:
        raise ValueError('frozen snapshot digest mismatch')
    header, *records = blocks(raw.decode('utf-8'))
    by = {g: [] for g in FROZEN}
    for block in records:
        g = record_group(block)
        if g not in by:
            raise ValueError('unexpected frozen group')
        by[g].append(block)
    if {g: len(v) for g, v in by.items()} != expected['counts']:
        raise ValueError('frozen record counts mismatch')
    return header, by


def country_for(g, name=None):
    if g.endswith('Балтийские страны'):
        m = re.search(r'\[(EE|LV|LT)\]$', name or '')
        return m[1].lower() if m else None
    return scope(g)


def display(g, k, names):
    if g == SPORT and k in HKEY:
        return KHL[HKEY.index(k)]
    if g == KIDS:
        return {'мульт': 'Мульт HD', 'смайлик тв': 'Смайлик ТВ'}.get(k, names[0])
    return names[0]


def priority(g, k):
    return {(SPORT, HKEY[0]): -2, (SPORT, HKEY[1]): -1,
            (KIDS, 'мульт'): -1, (FILM, 'marvel'): -1}.get((g, k), 0)


def wink(e):
    host = (urlsplit(e.url).hostname or '').casefold()
    return 'wink' in e.source.casefold() or 'wink' in host


@lru_cache(maxsize=1)
def approved_rutube():
    # The source contains the user's already-published signed public
    # livestream URLs. Only exact entries in this authorized local file
    # qualify (never arbitrary signed URLs supplied by a discovered list).
    return {e.url for e in r.parse_source_records((ROOT/'fixed_prefix.m3u').read_text('utf-8-sig'))
            if 'rutube' in e.group.casefold()}


def approved_locator(url, now=None):
    if url not in approved_rutube():
        return None
    match = re.fullmatch(r'https://bl\.rutube\.ru/livestream/([0-9a-f]{32})/index\.m3u8(?:\?s=[\w-]+&e=(\d+)&scheme=https)?', url)
    if not match:
        return None
    if match[2] and int(match[2]) <= (time.time() if now is None else now):
        raise r.Reject('credentials_or_fragment')
    return match[1]


def eligible_url(url):
    """Syntax/security guard, not a language filter. Ordinary query parameters are allowed."""
    token = r.probe_query.set(True)
    locator = r.pinned_rutube_id.set(None)
    try:
        pinned = approved_locator(url)
        r.pinned_rutube_id.set(pinned)
        r.url_policy(url)
        if not pinned and not can_export(url):
            args = parse_qsl(urlsplit(url).query, keep_blank_values=True)
            if any(r.SECRET.search(k) or k.casefold() in ('s','e','hdnea','hdnts') for k, _ in args):
                raise r.Reject('credentials_or_fragment')
            raise r.Reject('query_parameters')
    finally:
        r.pinned_rutube_id.reset(locator)
        r.probe_query.reset(token)


@dataclass
class Candidate:
    entry: r.Entry
    method: str
    identity_confirmed: bool = True


class Index:
    def __init__(self, groups, aliases, metadata=()):
        self.groups = groups
        self.by_name = defaultdict(set)
        self.by_id = defaultdict(set)
        self.ids_by_target = defaultdict(set)
        self.by_latin = defaultdict(set)
        self.events = defaultdict(Counter)
        self.pools = defaultdict(dict)
        for g, rows in groups.items():
            if g in FROZEN:
                continue
            for k, names in rows.items():
                self.by_name[k].add((g, k))
                self.by_latin[latin(k)].add((g, k))
                for name in names:
                    code = country_for(g, name)
                    if code:
                        self.by_name[code, key(local(name))].add((g, k))
                        self.by_latin[code, latin(key(local(name)))].add((g, k))
        for a, b in aliases.items():
            if key(b) in self.by_name and key(a) not in self.by_name:
                self.by_name[key(a)].update(self.by_name[key(b)])
        for e in metadata:
            if e.tvg_id:
                targets = self.by_name.get(key(e.name), ())
                self.by_id[e.tvg_id.casefold()].update(targets)
                for target in targets:
                    self.ids_by_target[target].add(e.tvg_id)
        for m in json.loads((ROOT/'epg_mapping_live.json').read_text())['mappings']:
            targets = self.by_name.get(key(m['name']), ())
            self.by_id[m['epg_id'].casefold()].update(targets)
            for target in targets:
                if target[0] == m['group'] or (m['group'] == '⚽ Футбол' and target[0] == SPORT):
                    self.ids_by_target[target].add(m['epg_id'])

    def match(self, e):
        k = key(e.name)
        h = family(e.name)
        meta_h = family(e.tvg_name)
        if h and h[1] and meta_h and meta_h[1] and h[0] != meta_h[0]:
            for k in (h[0], meta_h[0]):
                self.events[SPORT, k]['ambiguous_match'] += 1
            return
        country = e.source.startswith('[country] ')
        code = e.source.split()[-1] if country else None
        if code == 'am':
            k = {'armenia 1': 'h1', 'armenia 2': 'h2'}.get(k, k)
        method = 'name_or_alias'
        identity = True
        if h:
            # Numbered/backup feeds can be a different match or programme.
            # Only a unique service EPG identity can make such a feed primary.
            by_epg = {t for t in self.by_id.get(e.tvg_id.casefold(), ()) if t[0] == SPORT and t[1] in HKEY}
            if not h[1] and len(by_epg) == 1:
                choices = by_epg
                method = 'epg'
            elif h[1] and by_epg and (SPORT, h[0]) not in by_epg:
                self.events[SPORT, h[0]]['ambiguous_match'] += 1
                return
            else:
                choices = {(SPORT, h[0])}
                identity = h[1]
                if not identity:
                    method = 'numbered_or_reserve'
                    self.events[SPORT, h[0]]['ambiguous_match'] += 1
        else:
            choices = set(self.by_name.get((code, k) if code else k, ()))
            # The country catalogue supplies matching thematic channels as well,
            # but never substitutes another country's identically named station.
            if code:
                choices |= {t for t in self.by_name.get(k, ()) if not country_for(t[0]) and not t[0].endswith('Балтийские страны')}
            if not choices and e.tvg_name and not re.search(r'[+-]\s*\d', e.name):
                mk = key(e.tvg_name)
                choices = set(self.by_name.get((code, mk) if code else mk, ()))
                if code:
                    choices |= {t for t in self.by_name.get(mk, ()) if not country_for(t[0]) and not t[0].endswith('Балтийские страны')}
                # Never turn arbitrary metadata on a generic programme into
                # a confirmed hockey identity; require the dedicated branch.
                choices = {t for t in choices if t[1] not in HKEY}
                method = 'tvg_name'
            if not choices and e.tvg_id and not re.search(r'[+-]\s*\d', e.name):
                choices = {t for t in self.by_id.get(e.tvg_id.casefold(), ()) if not code or country_for(t[0]) in (None, code)}
                method = 'epg'
            if not choices and len(latin(k)) >= 4:
                choices = set(self.by_latin.get((code, latin(k)) if code else latin(k), ()))
                method = 'translit'
            if len({t[1] for t in choices}) > 1 and not (code and method == 'name_or_alias' and len({t[0] for t in choices}) == len(choices)):
                for t in choices:
                    self.events[t]['ambiguous_match'] += 1
                return
        # Do not map an unqualified homonym to several countries solely
        # to inflate coverage. A country-scoped source, title suffix or
        # country TVG ID may resolve it; retain unambiguous thematic matches.
        if not code and not h:
            scoped = {t for t in choices if country_for(t[0]) or t[0].endswith('Балтийские страны')}
            scopes = {country_for(t[0]) or 'baltic' for t in scoped}
            if len(scopes) > 1:
                hint = re.search(r'\.([a-z]{2})$', e.tvg_id.casefold())
                kept = {t for t in scoped if hint and country_for(t[0]) == hint[1]}
                for t in scoped-kept:
                    self.events[t]['ambiguous_match'] += 1
                choices = (set(choices)-scoped) | kept
        adult = bool(re.search(r'18\+|adult|xxx|взросл', e.group, re.I))
        radio = e.source.startswith('[radio]') or 'радио' in e.group.lower()
        for g, ident in choices:
            t = (g, ident)
            if g not in self.groups or g in FROZEN or ident not in self.groups[g]:
                continue
            if ((g == RADIO) != radio or r.is_camera_entry(e) or (g == ADULT) != adult
                    or (g == UHD and not re.search('4k|uhd|2160|ultra', e.name, re.I))
                    or (ident in HKEY and (g != SPORT or (not h and method != 'epg')))):
                self.events[t]['filtered_out'] += 1
                continue
            source_scope = getattr(e, '_scope', {})
            try:
                if e.unsafe_options or (source_scope and not r.filter_source_groups([e], source_scope)):
                    raise r.Reject('unsafe_options')
                eligible_url(e.url)
                if e.referrer and not can_export(e.referrer):
                    raise r.Reject('credentials_or_fragment')
                if wink(e) and not e.user_agent:
                    e.user_agent = WINK_UA
                # Check supplied parameters before they become public attributes.
                for field, value in e.catchup.items():
                    if re.search(r'[\x00-\x1f"]', value):
                        raise r.Reject('unsafe_options')
                    if field == 'catchup-source' and re.search(r'[?&](?:token|auth|key|password|signature|sig)=', value, re.I):
                        raise r.Reject('credentials_or_fragment')
            except (r.Reject, ValueError) as exc:
                self.events[t]['geo_or_auth' if str(exc) in ('credentials_or_fragment','credential_like_path','opaque_path','subscription_path') else 'filtered_out'] += 1
                continue
            # Explicit catalogue match, including world channels in thematic
            # categories: do not require a Russian audio-language tag.
            route = (e.url, e.user_agent, e.referrer, g == RADIO)
            previous = self.pools[t].get(route)
            # A unique known EPG ID may enrich missing metadata without
            # mutating a shared entry matched to multiple catalogue groups.
            ids = self.ids_by_target.get(t, set())
            enriched = replace(e, tvg_id=next(iter(ids)) if not e.tvg_id and len(ids) == 1 else e.tvg_id)
            candidate = Candidate(enriched, method, identity)
            if previous is None or rank(candidate) < rank(previous):
                self.pools[t][route] = candidate


def rank(c):
    e = c.entry
    return (not c.identity_confirmed, e.source not in ('WINK', 'Rutube'),
            e.priority, not e.url.startswith('https:'), e.url)


def _probe_once(route, fetcher):
    url, ua, ref, radio = route
    token = r.probe_query.set(True)
    locator = r.pinned_rutube_id.set(None)
    try:
        eligible_url(url)
        r.pinned_rutube_id.set(approved_locator(url))
        if radio:
            audio_fetcher = type('RadioFetcher', (), {
                'get': lambda _, u, **kwargs: fetcher.get(u, user_agent=ua, referrer=ref, **kwargs)})
            check_audio_sample(audio_bytes(url, audio_fetcher()))
        else:
            r.check_stream(url, fetcher, user_agent=ua, referrer=ref, international=True)
        return 'ok', 'ok'
    except r.Reject as exc:
        code = str(exc)
        if 'timeout' in code or 'budget' in code or code == 'probe_failed':
            return 'timeout', code
        if code in ('http_401', 'http_403', 'http_407', 'http_451', 'subscription_path',
                    'credentials_or_fragment', 'credential_like_path', 'opaque_path', 'encrypted_hls'):
            return 'geo_or_auth', code
        return reason(code), code
    except TimeoutError:
        return 'timeout', 'timeout'
    except (OSError, ValueError):
        return 'dead_stream', 'io_or_value_error'
    finally:
        r.pinned_rutube_id.reset(locator)
        r.probe_query.reset(token)


def probe(route, fetcher, *, attempts=1, trace=None):
    reasons = []
    for _ in range(attempts):
        client = fetcher
        if reasons and reasons[-1] in ('download_timeout', 'timeout') and type(fetcher) is r.Fetcher:
            # Only critical streams get a retry. Keep the shared download
            # budget and do not mutate the timeout of other worker threads.
            client = r.Fetcher(timeout=max(20, fetcher.timeout), budget=fetcher.budget)
        state, code = _probe_once(route, client)
        reasons.append(code)
        if state == 'ok' or not (code in ('download_timeout', 'timeout', 'network_failed',
                                         'probe_failed', 'no_working_variant', 'http_429')
                                 or re.fullmatch(r'http_5\d\d', code)):
            break
    if trace is not None:
        trace[route] = dict(probe_reason=code, attempts=len(reasons), probe_reasons=reasons)
    return state


def add_fixed(idx, text, frozen=None):
    # Fixed snapshot groups are emitted verbatim. Existing original sources
    # are candidates only for non-frozen thematic cards; not pinned primaries.
    seen = set()
    if frozen:
        # Only the reference may assign a second, thematic home. Preserve the
        # original pinned blocks and never turn cameras into TV candidates.
        text = text.rstrip() + '\n' + '\n'.join(
            record.rstrip() for g in FROZEN if g != CAM for record in frozen[g])
    for e in r.parse_source_records(text):
        signature = (e.group, e.name, e.url, e.user_agent, e.referrer, e.tvg_id,
                     e.tvg_name, e.unsafe_options, tuple(sorted(e.catchup.items())))
        if signature in seen:
            continue
        seen.add(signature)
        if 'WINK' in e.group:
            e.source = 'WINK'
        elif 'rutube' in e.group.casefold():
            e.source = 'Rutube'
        else:
            e.source = 'fixed'
        idx.match(e)


def attr(value):
    return r.clean(str(value))


def emit(g, title, primary, alternates, pool, outcomes, observations):
    e = pool[primary].entry
    attrs = {'group-title': g, 'tvg-id': e.tvg_id, 'tvg-name': title}
    if g == RADIO:
        attrs['radio'] = 'true'
    if e.language:
        attrs['tvg-language'] = e.language
    if e.tvg_logo and can_export(e.tvg_logo):
        attrs['tvg-logo'] = e.tvg_logo
    attrs.update(e.catchup)
    line = '#EXTINF:-1 ' + ' '.join(f'{a}="{attr(v)}"' for a, v in attrs.items()) + ',' + attr(title)
    out = [line]
    for route in alternates:
        candidate = pool[route]
        # Failed/unconfirmed numbered feeds stay marked, never become live
        # fallback candidates; clients must ignore fallback_allowed=false.
        confirmed = outcomes[route] == 'ok' and candidate.identity_confirmed
        # The existing TELIK preview parser reads 'url' without consulting
        # verified. An unconfirmed entry therefore MUST NOT carry that key.
        # Retain the candidate address for diagnostics, without making it
        # usable as a fallback by old clients.
        location = {'url': route[0]} if confirmed else {'candidate_url': route[0]}
        out.append('#GWZ-ALT:' + json.dumps(dict(
            **location, user_agent=route[1], referrer=route[2],
            verified=confirmed, fallback_allowed=confirmed,
            identity_verified=candidate.identity_confirmed,
            checked_at=observations[route][1], status=outcomes[route],
            **({'catchup': candidate.entry.catchup} if candidate.entry.catchup else {}),
        ), ensure_ascii=False))
    if e.user_agent:
        out.append('#EXTVLCOPT:http-user-agent=' + r.safe_header_value(e.user_agent))
    if e.referrer:
        out.append('#EXTVLCOPT:http-referrer=' + r.safe_referrer(e.referrer))
    return '\n'.join(out + [e.url]) + '\n'


def loss(events):
    # One terminal reason per missing catalogue card, with detailed counters
    # retained separately. A verified but unidentified route is ambiguous.
    for code in ('ambiguous_match', 'geo_or_auth', 'timeout', 'dead_stream', 'filtered_out'):
        if events[code]:
            return code
    return 'not_found'


def quarantine_shared_hockey(idx):
    hp = [idx.pools.get((SPORT, k), {}) for k in HKEY]
    overlaps = {rt[0] for rt in hp[0]} & {rt[0] for rt in hp[1]}
    for k, pool in zip(HKEY, hp):
        for rt, c in pool.items():
            if rt[0] in overlaps and c.method != 'conflicting_service_url':
                c.identity_confirmed = False
                c.method = 'conflicting_service_url'
                idx.events[SPORT, k]['ambiguous_match'] += 1


def compose(groups, idx, outcomes, observations, frozen, *, header, baseline, trace=None):
    parts = [header.rstrip('\n') + '\n']
    details, stats, checks = [], {}, []
    used_hockey = set()
    quarantine_shared_hockey(idx)
    trace = trace or {}
    for g, rows in groups.items():
        counts, methods, sources = Counter(), Counter(), Counter()
        present, candidate_cards, candidate_routes = set(), 0, 0
        if g in FROZEN:
            records = frozen[g]
            parts.extend(records)
            for record in records:
                for e in r.parse_source_records(record):
                    present.add(key(e.name))
            for k, names in rows.items():
                status = 'frozen' if k in present else 'not_found'
                counts[status] += 1
                details.append(dict(group=g, channel=display(g, k, names), reference_names=names,
                    status=status, frozen=True, verified=False, routes=0, events={}))
            published = len(records)
        else:
            for k in sorted(rows, key=lambda x: priority(g, x)):
                names = rows[k]
                t = (g, k)
                title = display(g, k, names)
                pool = idx.pools.get(t, {})
                events = idx.events[t].copy()
                candidate_cards += bool(pool)
                candidate_routes += len(pool)
                for route, candidate in pool.items():
                    status = outcomes[route]
                    events[status] += 1
                    # Reports carry fingerprints and source names only, never URL/header data.
                    checks.append(dict(group=g, name=title, fingerprint=route_cache.fingerprint(route),
                        result=status, verified=status == 'ok' and candidate.identity_confirmed,
                        identity_verified=candidate.identity_confirmed, checked_at=observations[route][1],
                        method=candidate.method, source=candidate.entry.source if '://' not in candidate.entry.source else 'playlist',
                        **trace.get(route, {})))
                sorted_routes = sorted(pool, key=lambda rt: rank(pool[rt]))
                live = [rt for rt in sorted_routes if outcomes[rt] == 'ok' and pool[rt].identity_confirmed]
                if g == SPORT and k in HKEY:
                    live = [rt for rt in live if rt[0] not in used_hockey]
                    if not live and events['ok']:
                        events['ambiguous_match'] += 1
                if live:
                    primary = live[0]
                    if g == SPORT and k in HKEY:
                        used_hockey.add(primary[0])
                    alts = [rt for rt in sorted_routes if rt != primary and
                            (rt in live or (g == SPORT and k in HKEY and not pool[rt].identity_confirmed))
                            and not (g == SPORT and k in HKEY and rt[0] in used_hockey and rt[0] != primary[0])]
                    parts.append(emit(g, title, primary, alts, pool, outcomes, observations))
                    present.add(k)
                    status = 'ok'
                    sources[pool[primary].entry.source if '://' not in pool[primary].entry.source else 'playlist'] += 1
                    methods[pool[primary].method] += 1
                else:
                    # Report the reason for known service candidates, rather
                    # than the mere presence of unrelated numbered feeds.
                    known = Counter(outcomes[rt] for rt, c in pool.items() if c.identity_confirmed)
                    status = loss(known or events)
                counts[status] += 1
                details.append(dict(group=g, channel=title, reference_names=names, status=status,
                    frozen=False, verified=bool(live), routes=len(pool), events=dict(events)))
            published = len(present)
        old = baseline.get(g, set())
        stats[g] = dict(reference=sum(map(len, rows.values())), unique=len(rows),
            candidate_cards=candidate_cards, candidate_routes=candidate_routes,
            verified=counts['ok'], frozen_cards=published if g in FROZEN else 0,
            published_cards=published, previous=len(old), added=len(present-old), lost=len(old-present),
            losses={code: counts[code] for code in LOSS}, methods=dict(methods), sources=dict(sources))
    return ''.join(parts), details, stats, checks


def validate(text, groups, frozen=None):
    if frozen is None:
        _, frozen = load_frozen()
    header, *records = blocks(text)
    if not header.startswith('#EXTM3U') or 'url-tvg="' not in header:
        return False
    by = defaultdict(list)
    ordering = []
    for block in records:
        g = record_group(block)
        if g not in groups:
            return False
        by[g].append(block)
        ordering.append(g)
    if set(groups)-set(by)-set(OPTIONAL_EMPTY) or ordering != [g for g in groups for _ in by[g]]:
        return False
    if any(by[g] != frozen[g] for g in FROZEN):
        return False
    for g, group_records in by.items():
        if g in FROZEN:
            continue
        seen = set()
        expected_order = {k: i for i, k in enumerate(sorted(groups[g], key=lambda x: priority(g, x)))}
        pos = []
        for record in group_records:
            try:
                entries = list(r.parse_m3u(record))
                if len(entries) != 1:
                    return False
                e = entries[0]
                k = key(e.name)
                if k not in expected_order or k in seen or e.name != display(g, k, groups[g][k]):
                    return False
                eligible_url(e.url)
                if e.unsafe_options or (wink(e) and not e.user_agent) or (family(e.name) and g != SPORT):
                    return False
                for line in record.splitlines():
                    if line.startswith('#GWZ-ALT:'):
                        alt = json.loads(line[len('#GWZ-ALT:'):])
                        if type(alt['verified']) is not bool or alt['fallback_allowed'] != alt['verified']:
                            return False
                        if alt['verified']:
                            if 'candidate_url' in alt or not alt['identity_verified'] or alt['status'] != 'ok':
                                return False
                            eligible_url(alt['url'])
                        else:
                            if 'url' in alt:
                                return False
                            eligible_url(alt['candidate_url'])
                seen.add(k)
                pos.append(expected_order[k])
            except (r.Reject, ValueError, KeyError, TypeError):
                return False
        if pos != sorted(pos):
            return False
    sports = [e for record in by[SPORT] for e in r.parse_source_records(record)]
    hockey = [e for e in sports if family(e.name)]
    expected = list(KHL) if len(hockey) == 2 else [KHL[0]]
    if [e.name for e in hockey] != expected or [e.name for e in sports[:len(expected)]] != expected:
        return False
    if len({e.url for e in hockey}) != len(expected):
        return False
    return True


def release_checks(text, groups, frozen, stats, details, *, complete, full_scan, own_epg, epg_preview=None):
    blockers = [f'empty_category:{g}' for g, v in stats.items()
                if not v['published_cards'] and g not in OPTIONAL_EMPTY]
    # Prime may be absent, but its audit row and the emitted playlist must agree.
    emitted = {(e.group, e.name) for e in r.parse_source_records(text)}
    for title in KHL:
        matches = [d for d in details if d['group'] == SPORT and d['channel'] == title]
        required = title == KHL[0] or (SPORT, title) in emitted
        if len(matches) != 1 or matches[0]['verified'] is not required:
            blockers.append(f'no_verified_hockey:{title}')
    for group, title in ((KIDS, 'Мульт HD'), (FILM, 'Marvel')):
        # A pinned Rutube copy is neither evidence nor a requirement for a
        # thematic card. The fresh audit must match actual thematic output.
        matches = [d for d in details if d['group'] == group and d['channel'] == title]
        if len(matches) != 1 or matches[0]['verified'] is not ((group, title) in emitted):
            blockers.append(f'no_verified_favorite:{title}')
    if not validate(text, groups, frozen):
        blockers.append('playlist_validation')
    if not complete or not full_scan:
        blockers.append('network_incomplete')
    if own_epg != 'verified' and not verified_fallback(text, epg_preview):
        blockers.append('own_epg_unavailable')
    return blockers


def fill_dynamic_ids(text):
    """Match the GWZ EPG publisher's stable title-derived ID for blank IDs."""
    from epg_merge import norm
    header, *records = blocks(text)
    for i, record in enumerate(records):
        if record_group(record) in FROZEN or record_group(record) == RADIO:
            continue
        first, sep, tail = record.partition('\n')
        m = re.search(r'tvg-name="([^"]+)"', first)
        if m and 'tvg-id=""' in first:
            ident = 'gwz-' + hashlib.sha256(norm(m[1]).encode()).hexdigest()[:24]
            records[i] = first.replace('tvg-id=""', f'tvg-id="{ident}"', 1) + sep + tail
    return header + ''.join(records)


def epg_header(header, fetcher, playlist):
    """Retain fallback guides; add configured own XMLTV only on matched fresh data."""
    from epg_merge import direct_link, date, targets
    coverage = dict(playlist_ids=len(targets(playlist)), matched_active_ids=0)
    try:
        url = direct_link()
        if not url:
            return header, 'not_configured', coverage
        raw, _ = fetcher.get(url, strict=False, limit=32*1024*1024)
        import io
        data = gzip.GzipFile(fileobj=io.BytesIO(raw)).read(128*1024*1024+1) if raw.startswith(b'\x1f\x8b') else raw
        if len(data) > 128*1024*1024:
            return header, 'too_large', coverage
        if re.search(br'<!ENTITY|<!DOCTYPE', data, re.I):
            return header, 'unsafe_xml', coverage
        root = ET.fromstring(data)
        now = datetime.now(timezone.utc)
        def ongoing(p):
            try:
                return date(p.get('stop')) > now
            except (TypeError, ValueError, AttributeError):
                return False
        active = {p.get('channel') for p in root.findall('programme') if ongoing(p)}
        coverage['matched_active_ids'] = len(active & set(targets(playlist)))
        if root.tag != 'tv' or not coverage['matched_active_ids']:
            return header, 'stale_or_unmatched', coverage
        if not re.search(r'url-tvg="[^"]+"', header):
            return header, 'missing_header', coverage
        if re.search(r'["\r\n,]', url):
            return header, 'invalid_url', coverage
        header = re.sub(r'url-tvg="([^"]+)"', lambda m: 'url-tvg="' + url + ',' + m[1] + '"', header, count=1)
        return header, 'verified', coverage
    except (r.Reject, OSError, EOFError, ValueError, TypeError, ET.ParseError):
        # Never log the secret-backed public link.
        return header, 'unavailable', coverage


def guide_sources(header):
    from epg_merge import SOURCES
    urls = re.search(r'url-tvg="([^"]+)"', header)
    advertised = [u for u in (urls[1].split(',') if urls else []) if u.startswith('https://')]
    sources = [('playlist_fallback_'+str(i+1), u) for i,u in enumerate(advertised)]
    sources.extend((label, u) for label,u in SOURCES if u not in advertised)
    return sources


def fallback_header(header, report):
    # merge() counts matches only for channels with fresh, titled programmes.
    # Its IDs are rewritten for the artifact, not for the public provider.
    if (not report or report.get('status') != 'generated'
            or report.get('covered_keys', 0) < 30 or report.get('programmes', 0) < 30):
        return None
    sources = dict(guide_sources(header))
    matches = {s['name']: s['matched'] for s in report.get('sources', [])
               if s.get('status') == 'ok' and s.get('matched', 0) > 0
               and s.get('name') in sources}
    if max(matches.values(), default=0) < 30:
        return None
    urls = list(dict.fromkeys(sources[k] for k in sorted(matches, key=matches.get, reverse=True)))
    if not re.search(r'url-tvg="[^"]+"', header):
        return None
    return re.sub(r'url-tvg="[^"]+"', lambda _: 'url-tvg="' + ','.join(urls) + '"', header, count=1)


def verified_fallback(text, report):
    if not report:
        return False
    expected = fallback_header(load_frozen()[0], report)
    return bool(expected and text.partition('\n')[0] == expected.rstrip('\n'))


def build_preview_epg(text):
    """Build the own XMLTV as an artifact; do not advertise an unpublished URL."""
    from epg_merge import merge, targets
    from epg_cache import atomic
    path = Path('preview-v5-epg.xml.gz')
    path.unlink(missing_ok=True)
    try:
        # Try the public HTTPS guides already advertised in the snapshot,
        # followed by the independent GWZ guide's configured providers.
        head = text.partition('\n')[0]
        sources = guide_sources(head)
        data, report = merge(targets(text), datetime.now(timezone.utc), sources=sources)
        if not report.get('covered_keys') or not report.get('programmes'):
            raise ValueError('empty XMLTV')
        atomic(path, data)
        return dict(status='generated', sha256=hashlib.sha256(data).hexdigest(), **report)
    except (OSError, ValueError, ET.ParseError, EOFError):
        return dict(status='unavailable')


def preflight(groups, idx, fetcher, workers):
    """Check release-critical cards first; a failed check is not a full scan."""
    quarantine_shared_hockey(idx)
    targets = CRITICAL + tuple((g, k) for g in OPTIONAL_EMPTY for k in groups[g])
    pools = [idx.pools.get(t, {}) for t in targets]
    trace = {}
    observations, fresh, _ = route_cache.verify(
        pools, lambda rt: probe(rt, fetcher, attempts=2, trace=trace), workers, force_full=True)
    rows, blockers = [], []
    for t, pool in zip(targets, pools):
        g, k = t
        events = idx.events[t].copy()
        known = Counter()
        checks = []
        for rt, c in pool.items():
            state, ts = observations[rt]
            events[state] += 1
            if c.identity_confirmed:
                known[state] += 1
            checks.append(dict(fingerprint=route_cache.fingerprint(rt), result=state, checked_at=ts,
                identity_verified=c.identity_confirmed, method=c.method,
                source=c.entry.source if '://' not in c.entry.source else 'playlist', **trace[rt]))
        title = display(g, k, groups[g][k])
        status = 'ok' if known['ok'] else loss(known or events)
        if t == (SPORT, HKEY[0]) and status != 'ok':
            blockers.append('no_verified_hockey:' + title)
        rows.append(dict(group=g, channel=title, status=status, routes=len(pool),
                         verified_routes=known['ok'], events=dict(events), checks=checks))
    return dict(status='blocked' if blockers else 'ok', full_scan=False, routes=len(fresh),
                blockers=blockers, channels=rows, losses={code:sum(x['status']==code for x in rows) for code in LOSS})



def save(path, data):
    r.write_atomic(path, json.dumps(data, ensure_ascii=False, indent=2))


def build(cfg, report, metadata, entries, history, read_source, fetcher):
    groups = reference(cfg['order_file'])
    assert len(groups) == 34 and sum(len(v) for rows in groups.values() for v in rows.values()) == 5034
    header, frozen = load_frozen()
    idx = Index(groups, cfg['russian_aliases'], metadata)
    add_fixed(idx, Path(cfg['fixed_prefix']).read_text('utf-8-sig'), frozen)
    for e in entries + history:
        idx.match(e)
    for url in dict.fromkeys(s['url'] for s in cfg.get('radio_sources', [])):
        stations, status = read_source(dict(url=url, name='[radio] catalog'))
        report['sources'].append(status)
        for e in stations:
            idx.match(e)
    baseline = defaultdict(set)
    baseline_counts = Counter()
    for e in r.parse_source_records(Path(cfg['output']).read_text()):
        g = RU if 'rutube' in e.group.casefold() else SPORT if e.group in ('🏒 Хоккей', '🏆 Спорткомплекс', 'Спорт', '⚽ Футбол') else e.group
        baseline[g].add(key(e.name))
        baseline_counts[g] += 1
    pools = [list(p) for p in idx.pools.values()]
    all_routes = {rt for p in pools for rt in p}
    print('REF v5: catalogue cards with candidates:', sum(bool(p) for p in pools), 'routes:', len(all_routes), flush=True)
    started = time.monotonic()
    pre = preflight(groups, idx, fetcher, cfg['workers'])
    save('preflight.json', pre)
    print('REF v5 preflight:', pre['status'], pre['blockers'], flush=True)
    if pre['blockers'] and os.getenv('GITHUB_REF') == 'refs/heads/preview/telik-v3-5039':
        # A known release blocker makes a second full scan pointless. Keep
        # published output untouched; mark the untested routes explicitly.
        summary = dict(checked_at=datetime.now(timezone.utc).isoformat(),
            status='preflight_blocked', catalog_version=5, complete=False, full_scan=False,
            candidate_cards=sum(bool(p) for p in pools), routes=len(all_routes),
            categories={g:dict(reference=sum(map(len,rows.values())),unique=len(rows),
                candidate_cards=sum(bool(idx.pools.get((g,k))) for k in rows),
                candidate_routes=sum(len(idx.pools.get((g,k),{})) for k in rows),
                previous_cards=baseline_counts[g], frozen_cards=len(frozen.get(g,[])),
                verified=None if g not in FROZEN else 0) for g,rows in groups.items()},
            preflight_routes=pre['routes'], cached=0, fresh=pre['routes'],
            untested_routes=len(all_routes)-pre['routes'], blockers=pre['blockers'],
            reference_rows=5034, reference_cards=sum(map(len, groups.values())),
            previous_cards=sum(baseline_counts.values()), previous_categories=dict(baseline_counts),
            frozen_cards=sum(map(len, frozen.values())), losses=pre['losses'],
            loss_scope='preflight_only', source_status=report['sources'])
        save(cfg['report'], summary)
        save('coverage.json', dict(**summary, channels=pre['channels']))
        save('network.json', dict(**summary, checks=[c for row in pre['channels'] for c in row['checks']]))
        return 1
    trace = {}
    critical_routes = {rt for t in CRITICAL for rt in idx.pools.get(t, {})}
    scan_started_at = int(time.time())
    observations, fresh, _ = route_cache.verify(pools, lambda rt: probe(rt, fetcher, attempts=2 if rt in critical_routes else 1, trace=trace),
        cfg['workers'], now=scan_started_at, force_full=True)
    outcomes = {rt: v[0] for rt, v in observations.items()}
    text, details, stats, checks = compose(groups, idx, outcomes, observations, frozen,
        header=header, baseline=baseline, trace=trace)
    # EPG metadata mappings apply to dynamic entries only: frozen records must
    # remain unchanged even if an EPG mapping is newly added.
    from epg_m3u import apply_mappings, load_mappings
    mapping = load_mappings(ROOT/'epg_mapping_live.json')
    dynamic_mapping = [dict(m, group=SPORT if m['group'] == '⚽ Футбол' else m['group'])
                       for m in mapping if m['group'] not in FROZEN]
    text, epg_mapping = apply_mappings(text, dynamic_mapping)
    text = fill_dynamic_ids(text)
    new_header, own_epg, own_epg_coverage = epg_header(header, fetcher, text)
    text = new_header.rstrip('\n') + '\n' + text.partition('\n')[2]
    epg_preview = build_preview_epg(text) if own_epg != 'verified' else {'status':'not_needed'}
    fallback = fallback_header(header, epg_preview)
    if fallback:
        text = fallback.rstrip('\n') + '\n' + text.partition('\n')[2]
        print('REF v5 EPG: verified public fallback, matched keys:', epg_preview['covered_keys'], flush=True)
    countries = {s['name'].split()[-1]: s['status'] for s in report['sources'] if s['name'].startswith('[country] ')}
    full_scan = len(fresh) == len(all_routes) == len(outcomes) and not fetcher.budget.exhausted
    complete = not fetcher.budget.exhausted and full_scan and all(countries.get(c) == 'ok' for c in COUNTRIES)
    for g, st in stats.items():
        st['previous_cards'] = baseline_counts[g]
    blockers = release_checks(text, groups, frozen, stats, details, complete=complete, full_scan=full_scan,
                              own_epg=own_epg, epg_preview=epg_preview)
    for d in details:
        if d['group'] == SPORT and d['channel'] in KHL:
            print(d['channel'], d['status'], d['events'], flush=True)
    digest = hashlib.sha256(text.encode()).hexdigest()
    summary = dict(checked_at=datetime.now(timezone.utc).isoformat(), playlist_sha256=digest,
        status='ok' if not blockers else 'incomplete', catalog_version=5, complete=complete,
        full_scan=full_scan, fresh=len(fresh), cached=0, routes=len(all_routes), scan_started_at=scan_started_at,
        countries=countries, blockers=blockers, probe_seconds=round(time.monotonic()-started, 1),
        network_scope='github_runner' if os.getenv('GITHUB_ACTIONS') else 'local',
        frozen_cards=sum(v['frozen_cards'] for v in stats.values()),
        frozen_sha256=json.loads(MANIFEST_PATH.read_text())['sha256'],
        reference_rows=5034, reference_cards=sum(v['unique'] for v in stats.values()), categories=stats,
        candidate_cards=sum(v['candidate_cards'] for v in stats.values()),
        working_channels=sum(v['verified'] for v in stats.values()),
        published_cards=sum(v['published_cards'] for v in stats.values()),
        previous_cards=sum(baseline_counts.values()), previous_categories=dict(baseline_counts),
        losses={code: sum(v['losses'][code] for v in stats.values()) for code in LOSS},
        source_status=report['sources'], own_epg=own_epg, own_epg_coverage=own_epg_coverage, epg_mapping=epg_mapping,
        epg_preview=epg_preview, epg_mode='fallback' if fallback else ('own' if own_epg == 'verified' else 'unavailable'),
        allowed_empty_categories=[g for g in OPTIONAL_EMPTY if not stats[g]['published_cards']],
        outcomes=dict(Counter(outcomes.values())), downloaded_bytes=fetcher.budget.bytes)
    save('coverage.json', dict(**summary, channels=details))
    save('network.json', dict(**summary, checks=checks))
    save(cfg['report'], summary)
    r.write_atomic('preview-v5.m3u', text)
    print('REF v5 release blockers:', blockers, flush=True)
    print('REF v5 network fresh:', len(fresh), 'of', len(all_routes), 'frozen:', summary['frozen_cards'],
          'verified:', summary['working_channels'], 'published cards:', summary['published_cards'], flush=True)
    print('REF v5 losses:', summary['losses'], 'category cards:', {g: v['published_cards'] for g, v in stats.items()}, flush=True)
    if blockers:
        return 1
    r.write_atomic(cfg['output'], text)
    return 0

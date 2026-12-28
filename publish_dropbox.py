#!/usr/bin/env python3
"""Update the existing Dropbox file only from a recent, verified build."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from refresh import (
    parse_m3u, published_fixed_prefix, url_policy,
    prefer_rutube_streams, rutube_channel_key, RUTUBE_PREFERRED_GROUPS,
)


class PublishError(Exception):
    pass


def content_hash(data):
    block = 4 * 1024 * 1024
    return hashlib.sha256(
        b''.join(
            hashlib.sha256(data[i:i + block]).digest()
            for i in range(0, len(data), block)
        )
    ).hexdigest()


def request_json(url, data, headers):
    # Never log requests, tokens or Dropbox response bodies containing credentials.
    for attempt in range(3):
        try:
            with urlopen(
                Request(url, data=data, headers=headers, method='POST'),
                timeout=30
            ) as response:
                return json.loads(response.read())

        except HTTPError as exc:
            code = exc.code
            exc.close()

            if code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 ** attempt)
                continue

            raise PublishError('Dropbox HTTP ' + str(code)) from None

        except (URLError, TimeoutError, json.JSONDecodeError):
            if attempt < 2:
                time.sleep(2 ** attempt)
                continue

            raise PublishError('Dropbox network/response error') from None


def access_token():
    names = (
        'DROPBOX_APP_KEY',
        'DROPBOX_APP_SECRET',
        'DROPBOX_REFRESH_TOKEN'
    )

    values = [os.environ.get(n, '').strip() for n in names]

    if not all(values):
        raise PublishError(
            'Missing GitHub Actions secrets: '
            + ', '.join(
                n for n, v in zip(names, values) if not v
            )
        )

    data = urlencode({
        'grant_type': 'refresh_token',
        'client_id': values[0],
        'client_secret': values[1],
        'refresh_token': values[2]
    }).encode()

    response = request_json(
        'https://api.dropboxapi.com/oauth2/token',
        data,
        {'Content-Type': 'application/x-www-form-urlencoded'}
    )

    token = response.get('access_token')

    if not token:
        raise PublishError(
            'Dropbox did not return an access token'
        )

    if os.environ.get('GITHUB_ACTIONS') == 'true':
        print('::add-mask::' + token)

    return token


def metadata(token, path):
    return request_json(
        'https://api.dropboxapi.com/2/files/get_metadata',
        json.dumps({'path': path}).encode(),
        {
            'Authorization': 'Bearer ' + token,
            'Content-Type': 'application/json'
        }
    )


def load_config(path='sources.json'):
    """
    Load sources.json and merge only fixed_prefix from extra_sources.json.
    The Dropbox publisher does not need to re-load source lists themselves.
    """
    config_path = Path(path)

    config = json.loads(
        config_path.read_text('utf-8')
    )

    extra_name = config.get(
        'extra_sources_file',
        'extra_sources.json'
    )

    extra_path = config_path.resolve().parent / extra_name

    if extra_path.is_file():
        try:
            extra = json.loads(
                extra_path.read_text('utf-8')
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise PublishError(
                'Invalid extra sources configuration'
            ) from exc

        fixed_prefix = extra.get('fixed_prefix')

        if fixed_prefix:
            config['fixed_prefix'] = str(
                config_path.resolve().parent / fixed_prefix
            )

    return config


def verified_data(config):
    status = json.loads(
        Path(config['report']).read_text('utf-8')
    )

    data = Path(config['output']).read_bytes()

    if (
        status.get('status') != 'ok'
        or status.get('playlist_sha256')
        != hashlib.sha256(data).hexdigest()
    ):
        raise PublishError(
            'Playlist does not match a successful verified build'
        )

    checked = datetime.fromisoformat(
        status['checked_at']
    )

    age = (
        datetime.now(timezone.utc)
        - checked
    ).total_seconds()

    if not 0 <= age <= 7200:
        raise PublishError(
            'Build is stale or has a future timestamp'
        )

    text = data.decode('utf-8')
    if config.get('catalog_version') == 5 and status.get('catalog_version') != 5:
        raise PublishError('REF v5 requires a fresh v5 build')
    if status.get('catalog_version') == 5:
        from telik_v5 import validate, reference, load_frozen, release_checks, LOSS, MANIFEST_PATH
        groups = reference(config.get('order_file', 'order.txt'))
        _, frozen = load_frozen()
        if (not status.get('complete') or not status.get('full_scan')
                or status.get('cached') != 0 or status.get('fresh') != status.get('routes')
                or status.get('network_scope') != 'github_runner'
                or type(status.get('scan_started_at')) is not int
                or (status.get('own_epg_coverage', {}).get('matched_active_ids', 0) <= 0
                    if status.get('own_epg') == 'verified' else status.get('epg_mode') != 'fallback')
                or status.get('frozen_sha256') != json.loads(MANIFEST_PATH.read_text())['sha256']
                or status.get('published_cards') != text.count('#EXTINF:')
                or status.get('reference_rows') != 5034
                or status.get('reference_cards') != sum(map(len, groups.values()))
                or status.get('blockers') != [] or not validate(text, groups, frozen)):
            raise PublishError('Incomplete REF v5 playlist or network scan')
        coverage = json.loads(Path('coverage.json').read_text())
        network = json.loads(Path('network.json').read_text())
        for audit in (coverage, network):
            if any(audit.get(k) != v for k, v in status.items()):
                raise PublishError('REF v5 audit does not match release report')
        stats = status.get('categories', {})
        if (list(stats) != list(groups) or any(set(v['losses']) != set(LOSS) for v in stats.values())
                or sum(v['published_cards'] for v in stats.values()) != status['published_cards']
                or sum(v['verified'] for v in stats.values()) != status['working_channels']
                or sum(v['frozen_cards'] for v in stats.values()) != status['frozen_cards']):
            raise PublishError('Inconsistent REF v5 category counts')
        details = coverage.get('channels', [])
        checks = network.get('checks', [])
        if (len(details) != status['reference_cards']
                or len({c['fingerprint'] for c in checks}) != status['routes']
                or any(c.get('checked_at') != status['scan_started_at'] for c in checks)
                or release_checks(text, groups, frozen, stats, details,
                                  complete=True, full_scan=True, own_epg=status.get('own_epg'),
                                  epg_preview=status.get('epg_preview'))):
            raise PublishError('REF v5 release requirements not met')
        return data

    if status.get('catalog_version') == 4:
        from telik_v4 import validate, reference
        if not status.get('complete') or not validate(text,reference()):
            raise PublishError('Incomplete v4 playlist')
        for path in ('network.json','coverage.json'):
            audit = json.loads(Path(path).read_text())
            if audit.get('status')!='ok' or audit.get('playlist_sha256')!=status['playlist_sha256']:
                raise PublishError('Missing matching v4 audit')
        return data

    fixed_path = config.get('fixed_prefix')

    from catalog_v3 import catalog, valid_language
    groups = catalog(config.get('order_file','order.txt')) if Path(config.get('order_file','order.txt')).exists() else {}
    if fixed_path:
        # Source fixed_prefix.m3u stays unchanged. Publication may safely
        # relabel sports and time-shifted channels and omit exact URL repeats.
        # Compare the complete published prefix, including stream URLs/options.
        original_fixed = Path(fixed_path).read_text(
            encoding='utf-8-sig'
        ).strip() + '\n'
        from catalog_v3 import project
        if 'catalog_v3' in status:
            staged = Path('verified-input.m3u').read_bytes()
            if hashlib.sha256(staged).hexdigest() != status.get('input_sha256'):
                raise PublishError('Invalid staging digest')
            text = staged.decode()
            expected, stats = project(text, original_fixed, verified=Path('sports_verified.m3u').read_text())
            if expected.encode() != data or stats != status['catalog_v3'] or stats['channels'] != status['working_channels']:
                raise PublishError('Invalid v3 projection')
            status['working_channels'] = status['input_channels']
        fixed = published_fixed_prefix(original_fixed)

        if not text.startswith(fixed):
            raise PublishError(
                'Fixed playlist prefix changed or moved'
            )

        fixed_count = fixed.count('#EXTINF:')
        total_count = text.count('#EXTINF:')

        dynamic_text = text[len(fixed):]
        dynamic_count = dynamic_text.count('#EXTINF:')
        dynamic_entries = list(parse_m3u(dynamic_text))
        trusted_count = status.get('trusted_rutube_dynamic_channels', 0)
        verified_count = status.get('verified_dynamic_channels', 0)

        if (type(trusted_count) is not int or type(verified_count) is not int
                or trusted_count < 0 or verified_count < 0):
            raise PublishError('Invalid dynamic channel counts')

        if (
            total_count != status.get('working_channels')
            or fixed_count != status.get('fixed_channels')
            or dynamic_count != verified_count + trusted_count
            or dynamic_count != status.get('dynamic_channels', verified_count + trusted_count)
            or dynamic_count != len(dynamic_entries)
            or dynamic_count <= 0
        ):
            raise PublishError(
                'Invalid playlist structure'
            )

        # The same exact pinned-route check is used by workflow validation.
        # This permits the approved Rutube records, not arbitrary query URLs
        # or options merely labelled as Rutube in the generated playlist.
        expected_dynamic, preferred_channels = prefer_rutube_streams(
            dynamic_text, original_fixed
        )
        if (expected_dynamic != dynamic_text
                or preferred_channels != status.get('rutube_preferred_channels', [])
                or len(preferred_channels) != trusted_count):
            raise PublishError('Invalid preferred Rutube routes or counts')
        pinned_rutube_routes = {
            (rutube_channel_key(e.name), e.url, e.user_agent, e.referrer)
            for e in parse_m3u(original_fixed) if e.group == '▶️ Rutube (VPN)'
        }

        if (
            len({entry.url for entry in dynamic_entries})
            != len(dynamic_entries)
        ):
            raise PublishError(
                'Duplicate dynamic playlist URLs'
            )

        for entry in dynamic_entries:
            if not valid_language(entry, groups):
                raise PublishError('Invalid entry in verified playlist')
            if (entry.group in RUTUBE_PREFERRED_GROUPS
                    and (rutube_channel_key(entry.name), entry.url,
                         entry.user_agent, entry.referrer) in pinned_rutube_routes):
                continue
            url_policy(entry.url)

            # Safe User-Agent / Referer EXTVLCOPT records are allowed.
            # parse_m3u marks them as restricted, but unsafe_options remains
            # False. Other custom options are rejected.
            if (
                entry.unsafe_options
                or not valid_language(entry, groups)
            ):
                raise PublishError(
                    'Invalid entry in verified playlist'
                )

        return data

    # Backward-compatible verification for tests/configs without fixed prefix.
    entries = list(parse_m3u(text))

    if (
        not entries
        or len(entries) != status['working_channels']
        or sum(
            line.strip() == '#EXTM3U'
            for line in text.splitlines()
        ) != 1
    ):
        raise PublishError(
            'Invalid playlist structure'
        )

    for entry in entries:
        url_policy(entry.url)

        if (
            entry.unsafe_options
            or not valid_language(entry, groups)
        ):
            raise PublishError(
                'Invalid entry in verified playlist'
            )

    return data


def publish(config, token, data):
    target = config['dropbox']
    expected_id = target['expected_file_id']

    current = metadata(token, expected_id)

    if (
        current.get('id') != expected_id
        or current.get('.tag') != 'file'
    ):
        raise PublishError(
            'Dropbox destination identity does not match'
        )

    if (
        current.get('path_lower', '').casefold()
        != target['path'].casefold()
    ):
        raise PublishError(
            'Dropbox destination moved; update the configured path first'
        )

    expected_hash = content_hash(data)

    if current.get('content_hash') == expected_hash:
        print(
            'Dropbox already contains this verified build.'
        )
        return

    arg = {
        'path': target['path'],
        'mode': {
            '.tag': 'update',
            'update': current['rev']
        },
        'autorename': False,
        'mute': True,
        'strict_conflict': True
    }

    try:
        uploaded = request_json(
            'https://content.dropboxapi.com/2/files/upload',
            data,
            {
                'Authorization': 'Bearer ' + token,
                'Content-Type': 'application/octet-stream',
                'Dropbox-API-Arg': json.dumps(
                    arg,
                    ensure_ascii=True,
                    separators=(',', ':')
                )
            }
        )

    except PublishError:
        uploaded = metadata(token, expected_id)

    if (
        uploaded.get('id') != expected_id
        or uploaded.get('size') != len(data)
        or uploaded.get('content_hash') != expected_hash
    ):
        raise PublishError(
            'Dropbox upload was not confirmed; identity/hash mismatch'
        )

    remote = metadata(token, expected_id)

    if (
        remote.get('id') != expected_id
        or remote.get('content_hash') != expected_hash
    ):
        raise PublishError(
            'Dropbox read-back verification failed'
        )

    print(
        'Dropbox existing file updated and verified; shared link preserved.'
    )


def main():
    config = load_config('sources.json')

    data = verified_data(config)

    publish(
        config,
        access_token(),
        data
    )

    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())

    except (PublishError, ValueError, OSError) as exc:
        print(
            str(exc)
            if isinstance(exc, PublishError)
            else 'Invalid or missing local build data'
        )
        raise SystemExit(1)


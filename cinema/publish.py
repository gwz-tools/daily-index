"""Publish existing tv box files only. No fallback to the IPTV grant."""
import hashlib
import json
import os
from pathlib import Path
import time
from urllib.parse import urlencode

from publish_dropbox import content_hash, metadata, request_json

ROOT = '/IPTV-GWZ/cinema/'
TARGETS = {
    'catalog.json': '25d0c419000beb7a3d87d0273a00b9e52bd976fbeafe4b71a199c5b53f5c5ab8',
    'all.m3u': '215daf9d98e140c1c38ea093951b87b28eb0c67050b91884e576f2af82eaf8f4',
    'version.json': '9dde128233395328ffdcfc058012f075678ca8b88242025968968fad2d996793',
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def access():
    key, sep, refresh = os.getenv('CINEMA_DROPBOX', '').strip().partition(':')
    if not (key and sep and refresh):
        raise RuntimeError('Configure CINEMA_DROPBOX with cinema/setup.ps1')
    data = urlencode(dict(grant_type='refresh_token', client_id=key, refresh_token=refresh))
    response = request_json('https://api.dropboxapi.com/oauth2/token', data.encode(),
                            {'Content-Type': 'application/x-www-form-urlencoded'})
    token = response['access_token']
    if os.getenv('GITHUB_ACTIONS') == 'true':
        print('::add-mask::' + token)
    return token


def check_target(name, info):
    if (info.get('.tag') != 'file' or sha(info['id'].encode()) != TARGETS[name]
            or info['path_lower'] != (ROOT + name).lower()):
        raise RuntimeError('Wrong Dropbox account or changed file: ' + name)
    return info


def publish(token, folder=Path('out')):
    files = {name: (folder/name).read_bytes() for name in TARGETS}
    data = files['all.m3u']
    stats = json.loads(files['version.json'])
    rows = json.loads(files['catalog.json'])
    if (not data.startswith(b'#EXTM3U\n') or sha(data) != stats['sha256']
            or not 0 <= time.time()-stats['updated'] < 3600
            or len(rows) < 8000 or stats['count'] != len(rows)
            or data.count(b'\n#EXTINF:') != len(rows)):
        raise ValueError('Stale or inconsistent cinema build')
    current = {name: check_target(name, metadata(token, ROOT+name)) for name in TARGETS}
    if len(data) < current['all.m3u']['size'] * .70:
        raise ValueError('Unexpected fall in playlist size')
    for name, body in files.items():
        old = current[name]
        expected = content_hash(body)
        if old['content_hash'] != expected:
            arg = {'path': ROOT+name, 'mode': {'.tag':'update','update':old['rev']},
                   'strict_conflict':True, 'autorename':False, 'mute':True,
                   'content_hash':expected}
            request_json('https://content.dropboxapi.com/2/files/upload', body,
                         {'Authorization':'Bearer '+token,'Content-Type':'application/octet-stream',
                          'Dropbox-API-Arg':json.dumps(arg)})
        after = check_target(name, metadata(token, ROOT+name))
        if after['content_hash'] != expected:
            raise RuntimeError('Failed readback: '+name)
        print(name, 'verified', len(body))


if __name__ == '__main__':
    publish(access())

"""Publish only the isolated VOD files, using optimistic concurrency."""
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from publish_dropbox import access_token, content_hash, request_json


def put(token, name):
    path = '/IPTV-GWZ/cinema/' + name
    data = (Path('out') / name).read_bytes()
    auth = {'Authorization': 'Bearer ' + token}
    mode = 'add'
    try:
        req = Request('https://api.dropboxapi.com/2/files/get_metadata',
                      json.dumps({'path': path}).encode(),
                      {**auth, 'Content-Type': 'application/json'})
        with urlopen(req, timeout=30) as resp:
            current = json.load(resp)
        if current['content_hash'] == content_hash(data):
            print(name, 'unchanged')
            return
        mode = {'.tag': 'update', 'update': current['rev']}
    except HTTPError as exc:
        if exc.code != 409 or not json.load(exc)['error_summary'].startswith('path/not_found'):
            raise
    arg = {'path': path, 'mode': mode, 'autorename': False, 'mute': True}
    result = request_json('https://content.dropboxapi.com/2/files/upload', data,
                          {**auth, 'Content-Type': 'application/octet-stream',
                           'Dropbox-API-Arg': json.dumps(arg)})
    if result['content_hash'] != content_hash(data) or result['path_lower'] != path.lower():
        raise ValueError('Dropbox verification failed')
    print(name, len(data), result['content_hash'])


if __name__ == '__main__':
    token = access_token()
    for name in ['catalog.json', 'all.m3u', 'version.json']:
        put(token, name)

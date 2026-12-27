"""Rebuild TELIK VOD from independent, cached M3U feeds."""
import concurrent.futures as cf
import hashlib
import html
import json
from pathlib import Path
import random
import re
import time
from urllib.parse import urlsplit, unquote, quote, urlencode
from urllib.request import Request, urlopen

CACHE = Path('.cinema-cache')
OUT = Path('out')
SOURCES = Path(__file__).with_name('sources.txt').read_text().splitlines()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(url, limit, headers=None, timeout=10):
    with urlopen(Request(url, headers=headers or {}), timeout=timeout) as response:
        return response.read(limit)


def feed(url):
    path = CACHE / digest(url.encode())
    try:
        data = read(url, 24000001, timeout=45)
        if (len(data) > 24000000 or not data.decode('utf-8-sig').strip().startswith('#EXTM3U')
                or b'#EXTINF:' not in data or (path.exists() and len(data) < path.stat().st_size*.55)):
            raise ValueError()
        path.write_bytes(data)
    except Exception as exc:
        print(url, type(exc).__name__)
        if not path.exists() or time.time()-path.stat().st_mtime > 172800:
            return ''
    return path.read_text('utf-8-sig')


def parse(data, source):
    item = None
    for line in map(str.strip, data.splitlines()):
        if line.startswith('#EXTINF:'):
            item = None
            match = re.match(r'#EXTINF:([-0-9.]+)((?:[^",]|"[^"]*")*),(.*)', line)
            if not match:
                continue
            duration, fields, title = match.groups()
            attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', fields))
            title = ' '.join(title.split())
            group = attrs.get('group-title','')
            if not title or re.search(r'🔺|M3U-Karnei4|IPTV-RU|^RELAX$|Клипы', title+' '+group, re.I):
                continue
            if title.isdigit() and group:
                title = group + ' — ' + title
            if not group:
                group = 'Маски-шоу' if 'МАСКИ ШОУ' in title.upper() else 'Фильмы'
            year = re.search(r'\b(?:19|20)\d{2}\b', attrs.get('x-year') or title)
            logo = attrs.get('tvg-logo','')
            item = dict(title=title, group=group, year=year[0] if year else '',
                        poster=logo if logo.startswith(('https://','http://')) else '',
                        description=attrs.get('description',''), duration=duration,
                        sources=[])
            ua = ''
        elif item and line.startswith('#EXTVLCOPT:http-user-agent='):
            ua = line.partition('=')[2][:400]
        elif item and line and not line.startswith('#'):
            row, item = item, None
            try:
                url = urlsplit(line)
                host = url.hostname or ''
            except ValueError:
                continue
            if url.scheme not in ('http','https') or not host or url.username or '|' in line:
                continue
            if not re.search(r'\.(?:mp4|m3u8|webm|mkv|avi|m4v|ogv|mov)$', url.path, re.I):
                continue
            expiry = re.search(r'/hls-vod/[^/]+/(\d{10})/',url.path)
            if expiry and int(expiry[1]) < time.time()+900:
                continue
            row['sources'].append(dict(url=line, user_agent=ua, feed=source))
            yield row


def merge(feeds):
    rows, seen = {}, set()
    for i, data in enumerate(feeds):
        for row in parse(data, SOURCES[i]):
            stream = row['sources'][0]
            key = unquote(stream['url'])
            if key in seen:
                continue
            seen.add(key)
            title = re.sub(r'\W+', ' ', row['title'].casefold()).strip()
            identity = [title, row['year'] or row['group']]
            if 'series.m3u' in SOURCES[i] or title.isdigit():
                identity.append(row['group'])
            uid = digest(json.dumps(identity).encode())[:24]
            if uid in rows:
                rows[uid]['sources'].append(stream)
                if not rows[uid]['poster']:
                    rows[uid]['poster'] = row['poster']
            else:
                rows[uid] = dict(id=uid, **row)
    return list(rows.values())


def probe(stream):
    url = stream['url']
    host = urlsplit(url).hostname
    if not (host == 'archive.org' or host.endswith(('.rtbcdn.ru','.mvzd.ru','.tom-dzherri.net','.kinoprofi.vip','.datalock.ru'))):
        return
    try:
        data = read(url, 2048, {'Range':'bytes=0-2047','User-Agent':stream['user_agent'] or 'TELIK/1'}, 5)
        stream['probe'] = 'media' if (b'ftyp' in data[:48] or data.strip().startswith((b'#EXTM3U',b'RIFF',b'\x1aE\xdf\xa3'))) else 'unknown'
    except Exception:
        stream['probe'] = 'unavailable'


def describe(batch):
    query = {'q':'identifier:('+' OR '.join(batch)+')','fl[]':'identifier,description','rows':50,'output':'json'}
    try:
        docs = json.loads(read('https://archive.org/advancedsearch.php?'+urlencode(query), 3000000))['response']['docs']
        for doc in docs:
            value = doc.get('description') or ''
            if isinstance(value,list):
                value = ' '.join(value)
            desc = ' '.join(re.sub('<[^>]*>', ' ', html.unescape(value)).split())[:1000]
            if desc:
                yield doc['identifier'], desc
    except Exception:
        return


CATALOGS = {
    'dearbulut': 'https://dearbulut.github.io/iptv/api/v1/vod.json',
    'legalfree': 'https://theitguyglobal.github.io/legalFreeIPTVplaylist/catalog.json',
}


def catalog_metadata(rows):
    by_url = {unquote(s['url']): (r,s) for r in rows for s in r['sources']}
    for provider, url in CATALOGS.items():
        path = CACHE / (provider+'.json')
        try:
            data = read(url, 24000000, timeout=40)
            obj = json.loads(data)
            if not obj.get('items' if provider=='legalfree' else 'movies'):
                raise ValueError()
            path.write_bytes(data)
        except Exception as exc:
            print(provider,type(exc).__name__)
            if not path.exists():
                continue
            obj = json.loads(path.read_bytes())
        if provider == 'dearbulut':
            items = list(obj['movies'])
            for series in obj.get('series',[]):
                for ep in series.get('episodes',[]):
                    items.append({**series,**ep,'series_id':series['id']})
        else:
            items = [i for i in obj['items'] if i.get('kind')=='movie']
        for info in items:
            key = unquote(info.get('url') or '')
            if key not in by_url:
                if provider!='legalfree' or not info.get('id'):
                    continue
                title = ' '.join((info.get('title') or '').split())
                link = info['url']
                if not title or len(link.splitlines())!=1 or not link.startswith('https://'):
                    continue
                sample = next(parse('#EXTINF:-1,'+title+'\n'+link,url),None)
                if not sample:
                    continue
                sample.update(id=digest((provider+info['id']).encode())[:24],
                              group=info.get('group') or 'Movies',
                              year=str(info.get('year') or ''),
                              duration=str(info.get('duration') or -1))
                rows.append(sample)
                by_url[key] = (sample,sample['sources'][0])
            row,stream = by_url[key]
            meta = {k:info[k] for k in ('id','number','series_id','episode','license','legal','languages','language') if info.get(k)!=None}
            meta['page'] = info.get('page') or info.get('source_url')
            stream.setdefault('metadata',{})[provider] = meta
            picture = info.get('poster') or info.get('logo') or ''
            if not row['poster'] and picture.startswith('https://'):
                row['poster'] = picture
            if info.get('description'):
                row['description'] = ' '.join(info['description'].split())[:1500]


def enrich(rows):
    path = CACHE/'descriptions.json'
    known = json.loads(path.read_text()) if path.exists() else {}
    ids = {}
    for row in rows:
        match = re.match(r'https?://archive.org/download/([\w.-]+)/',row['sources'][0]['url'])
        if match:
            ids.setdefault(match[1],[]).append(row)
    todo = sorted(ids.keys()-known.keys())
    random.shuffle(todo)
    with cf.ThreadPoolExecutor(3) as pool:
        for result in pool.map(lambda batch: dict(describe(batch)),[todo[i:i+30] for i in range(0,min(600,len(todo)),30)]):
            known.update(result)
    path.write_text(json.dumps(known,ensure_ascii=False))
    for k in ids.keys() & known.keys():
        for row in ids[k]:
            row['description'] = row['description'] or known[k]


def render(rows):
    lines = ['#EXTM3U']
    for row in rows:
        stream = row['sources'][0]
        attrs = {'tvg-id':row['id'],'group-title':row['group'],'tvg-logo':row['poster'],
                 'x-year':row['year'],'description':row['description'][:350]}
        fields = ' '.join('%s="%s"'%(k,' '.join(v.split()).replace('"','’')) for k,v in attrs.items() if v)
        lines.append(f"#EXTINF:{row['duration']} {fields},{row['title']}")
        if stream['user_agent']:
            lines.append('#EXTVLCOPT:http-user-agent='+stream['user_agent'])
        lines.append(stream['url'])
    return ('\n'.join(lines)+'\n').encode()


def main():
    CACHE.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    with cf.ThreadPoolExecutor(6) as pool:
        feeds = list(pool.map(feed,SOURCES))
    rows = merge(feeds)
    if len(rows)<8000 or sum(r['sources'][0]['feed']==SOURCES[0] for r in rows)<1000:
        raise ValueError('Incomplete refresh; retaining previous publication')
    catalog_metadata(rows)
    enrich(rows)
    with cf.ThreadPoolExecutor(10) as pool:
        for src in SOURCES + [CATALOGS['legalfree']]:
            candidates = [r['sources'][0] for r in rows if r['sources'][0]['feed']==src]
            list(pool.map(probe,random.sample(candidates,min(12,len(candidates)))))
    for r in rows:
        r['sources'].sort(key=lambda s:s.get('probe')=='unavailable')
    playlist = render(rows)
    (OUT/'all.m3u').write_bytes(playlist)
    (OUT/'catalog.json').write_text(json.dumps(rows,ensure_ascii=False))
    stats = dict(updated=int(time.time()),count=len(rows),sha256=digest(playlist),
                 posters=sum(bool(r['poster']) for r in rows),
                 descriptions=sum(bool(r['description']) for r in rows),
                 media_headers=sum(s.get('probe')=='media' for r in rows for s in r['sources']))
    print(stats)
    (OUT/'version.json').write_text(json.dumps(stats))


if __name__ == '__main__':
    main()

"""Reference-first matching. Reports never contain stream URLs or headers."""
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from catalog_v3 import identity, hockey, foreign_index, foreign_match, KIDS, SPORT, FILM, ICE


def key(name):
    return hockey(name) or identity(name)


def reason(error):
    if error in ('http_401','http_403','http_451','http_407','subscription_path',
                 'credentials_or_fragment','credential_like_path','opaque_path'):
        return 'geo_or_auth'
    if error.startswith(('audio_not_', 'unsupported_', 'known_static', 'language_', 'url_')) or error in (
            'query_parameters','nonpublic_address','outside_country_catalog','unsafe_options'):
        return 'filtered_out'
    return 'dead_stream'


class Coverage:
    def __init__(self, groups, aliases, metadata=()):
        self.names = {}
        self.groups = defaultdict(list)
        self.foreign = foreign_index(groups)
        self.aliases = {key(a):key(b) for a,b in aliases.items()}
        self.ids = defaultdict(set)
        self.events = defaultdict(Counter)
        self.targets = {}
        for g, names in groups.items():
            for name in names.values():
                k = key(name)
                self.names.setdefault(k,name)
                self.groups[k].append(g)
                if g in (KIDS, SPORT, FILM, ICE):
                    self.targets[k] = (SPORT if g == ICE else g, name)
        for e in metadata:
            self.learn(e.tvg_id, e.name)
        path = Path('epg_mapping_live.json')
        if path.exists():
            for m in json.loads(path.read_text())['mappings']:
                self.learn(m['epg_id'],m['name'])

    def learn(self, epg, name):
        k = key(name)
        if epg and k in self.names:
            self.ids[epg.casefold()].add(k)

    def match(self, e):
        if e.source.startswith('[country] '):
            found = foreign_match(e,self.foreign)
            return key(found[1]) if found else None
        k = key(re.sub(r'\s*\[(?:Geo-blocked|Not 24/7|Offline)\]', '', e.name, flags=re.I))
        if k in self.names:
            return k
        if self.aliases.get(k) in self.names:
            return self.aliases[k]
        ids = self.ids.get(e.tvg_id.casefold(), ())
        if len(ids)==1 and not re.search(r'[+-]\s*\d', e.name):
            return next(iter(ids))

    def report(self, entries):
        present = {key(e.name) for e in entries}
        details = []
        for k,name in self.names.items():
            events = self.events.get(k,{})
            state = 'present' if k in present else next(
                (r for r in ('geo_or_auth','dead_stream','filtered_out') if events.get(r)),
                'filtered_out' if events else 'not_found')
            details.append(dict(key=k,name=name,groups=self.groups[k],status=state,events=dict(events)))
        return dict(total=len(details),counts=dict(Counter(d['status'] for d in details)),channels=details)


def audit():
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    from catalog_v3 import catalog, blocks, item, KHL
    from refresh import Budget, Fetcher, Reject, check_stream, is_camera_entry, url_policy, write_atomic
    from radio_support import audio_bytes, check_audio_sample
    raw = Path('playlistRU.m3u').read_bytes()
    status = json.loads(Path('strict_status.json').read_text())
    digest = hashlib.sha256(raw).hexdigest()
    if digest != status['catalog_v3']['sha256']:
        raise ValueError('Not the final playlist')
    coverage = Coverage(catalog(),{})
    coverage.events.update(json.loads(Path('catalog-events.json').read_text()))
    entries, routes = [], []
    for block in blocks(raw.decode())[1:]:
        e = item(block)
        entries.append(e)
        routes.append((e,e.url,e.user_agent,e.referrer,True))
        for line in block.splitlines():
            if line.startswith('#GWZ-ALT:'):
                alt = json.loads(line.split(':',1)[1])
                routes.append((e,alt['url'],alt['user_agent'],alt['referrer'],False))
    result = coverage.report(entries)
    if result['total'] != 4358:
        raise ValueError('Reference cardinality changed')
    result.update(sha256=digest, checked_at=status['checked_at'])
    write_atomic('coverage.json',json.dumps(result,ensure_ascii=False,indent=2))
    print(result['counts'],flush=True)
    budget = Budget(4096*1024**2,5400)
    fetcher = Fetcher(8,budget)

    def probe(route):
        e,url,agent,ref,primary = route
        try:
            url_policy(url)
            if e.unsafe_options:
                raise Reject('unsafe_options')
            if e.group.startswith('📻'):
                check_audio_sample(audio_bytes(url,fetcher))
            else:
                check_stream(url,fetcher,user_agent=agent,referrer=ref,
                             camera=is_camera_entry(e),international=e.language=='und')
            outcome = 'ok'
        except Reject as exc:
            outcome = reason(str(exc))
        except (OSError,ValueError):
            outcome = 'dead_stream'
        return dict(group=e.group,name=e.name,primary=primary,result=outcome)

    with ThreadPoolExecutor(max_workers=8) as pool:
        checks = list(pool.map(probe,routes))
    counts = Counter(c['result'] for c in checks)
    live = {c['name'] for c in checks if c['result']=='ok'}
    ready = not budget.exhausted and set(KHL)<=live and len(checks)==len(routes)
    summary = dict(sha256=digest,complete=not budget.exhausted,counts=dict(counts),
                   checked_at=status['checked_at'],ready=ready)
    write_atomic('network.json',json.dumps(dict(**summary,checks=checks),ensure_ascii=False,indent=2))
    print(summary)
    if not ready:
        raise SystemExit('Incomplete audit or no verified route for a KHL card; publication blocked')


if __name__ == '__main__':
    audit()

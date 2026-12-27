"""TELIK v4. One index of candidates; emit in reference order only."""
from collections import defaultdict, Counter
import os
import time
import route_cache
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, parse_qsl
import hashlib, json, re
import refresh as r
from catalog_v3 import KHL, SPORT, KIDS, FILM, COUNTRIES
from coverage_v3 import reason
from radio_support import audio_bytes, check_audio_sample

RU = 'Rutube'
RADIO = '📻 Радио'
CAM = '📷 Камеры'
ADULT = '🔞 Взрослые'
TRANS = str.maketrans(dict(zip('абвгдеёжзийклмнопрстуфхцчшщъыьэюя',
    'a b v g d e e zh z i y k l m n o p r s t u f kh ts ch sh shch - y - e yu ya'.split())))


def key(name):
    name = re.sub(r'\s*\[(?:Geo-blocked|Not 24/7|Offline)\]', '', name, flags=re.I)
    k = re.sub(r'\b(?:hd|sd|fhd|uhd|4k|1080p|720p|480p|360p)\b','',name.casefold().replace('ё','е'))
    k = ' '.join(re.findall(r'[\w+]+',k))
    if re.fullmatch(r'(?:кхл|khl) *(?:prime|прайм)(?: тв| tv)?(?: резерв)?\s*\d*',k):
        return 'кхл прайм'
    if re.fullmatch(r'(?:кхл|khl)(?: (?:тв|tv|khl|резерв|prime|прайм))*\s*\d*',k):
        return 'кхл прайм' if re.search('prime|прайм',k) else 'кхл'
    return {'смайл тв':'смайлик тв','стс кидс':'стс kids','jim jam':'jimjam',
            'tiji tv':'tiji','канал о':'о'}.get(k,k) or name.casefold()


def latin(k):
    return re.sub(r'[\s-]','',k.translate(TRANS))


def reference():
    groups = {}
    for line in Path('order.txt').read_text().splitlines():
        if line.startswith('[') and line.endswith(']'):
            group_name = line[1:-1]
            group = groups.setdefault(RU if group_name == '▶️ Rutube' else group_name,{})
        elif line.strip():
            group.setdefault(key(line),[]).append(line)
    return groups


def local(name):
    return re.sub(r'^[A-Z]{2}\s*\|\s*|\s*\[[A-Z]{2}\]$', '',name)


def scope(g):
    return next((code for code,n in COUNTRIES.items() if g.endswith(' '+n)),None)


class Index:
    def __init__(self,groups,aliases,metadata):
        self.by_name = defaultdict(set)
        self.by_id = defaultdict(set)
        self.by_latin = defaultdict(set)
        self.events = defaultdict(Counter)
        self.pools = defaultdict(dict)
        self.pins = defaultdict(dict)
        for g,rows in groups.items():
            for k,names in rows.items():
                self.by_name[k].add((g,k))
                self.by_latin[latin(k)].add((g,k))
                for name in names:
                    code = scope(g)
                    if g.endswith('Балтийские страны'):
                        match = re.search(r'\[(EE|LV|LT)\]$',name)
                        code = match[1].lower() if match else None
                    if code:
                        self.by_name[code,key(local(name))].add((g,k))
                        self.by_latin[code,latin(key(local(name)))].add((g,k))
        for a,b in aliases.items():
            if key(b) in self.by_name and key(a) not in self.by_name:
                self.by_name[key(a)].update(self.by_name[key(b)])
        for e in metadata:
            if e.tvg_id:
                self.by_id[e.tvg_id.casefold()].update(self.by_name.get(key(e.name),()))
        for m in json.loads(Path('epg_mapping_live.json').read_text())['mappings']:
            self.by_id[m['epg_id'].casefold()].update(self.by_name.get(key(m['name']),()))

    def match(self,e):
        k = key(e.name)
        country = e.source.startswith('[country] ')
        code = e.source.split()[-1] if country else None
        if code=='am':
            k = {'armenia 1':'h1','armenia 2':'h2'}.get(k,k)
        choices = self.by_name.get((code,k) if code else k,set())
        method = 'name_or_alias'
        if not choices and e.tvg_id and not re.search(r'[+-]\s*\d',e.name):
            choices = {t for t in self.by_id.get(e.tvg_id.casefold(),()) if not code or scope(t[0])==code}
            method = 'epg'
        if not choices and len(latin(k))>=4:
            choices = self.by_latin.get((code,latin(k)) if code else latin(k),set())
            method = 'translit'
        if len({t[1] for t in choices})>1 and not (code and method=='name_or_alias'
                and len({t[0] for t in choices})==len(choices)):
            for t in choices:
                self.events[t]['ambiguous_match'] += 1
            return
        adult = bool(re.search(r'18\+|adult|xxx|взросл',e.group,re.I))
        for g,ident in choices:
            t = (g,ident)
            if ((g==RU and not (getattr(e,'_fixed',False) and e.source=='Rutube'))
                or (g==RADIO) != (e.source.startswith('[radio]') or 'радио' in e.group.lower())
                or (g==CAM) != r.is_camera_entry(e)
                or (g==ADULT) != adult
                or (g.endswith('UHD / 4K') and not re.search('4k|uhd|2160|ultra',e.name,re.I))
                or (ident.startswith('кхл') and g!=SPORT)):
                self.events[t]['filtered_out'] += 1
                continue
            try:
                if e.unsafe_options or urlsplit(e.url).hostname in getattr(e,'_scope',{}).get('exclude_url_hosts',[]):
                    raise r.Reject('unsafe_options')
                r.url_policy(e.url,False)
            except (r.Reject,ValueError):
                self.events[t]['filtered_out'] += 1
                continue
            route = (e.url,e.user_agent,e.referrer,g==CAM,g==RADIO,
                     bool(scope(g) or g.endswith('Балтийские страны')))
            self.pools[t].setdefault(route,(e,method))


def can_export(url):
    query = urlsplit(url).query
    if not query:
        return True
    args = parse_qsl(query,keep_blank_values=True)
    return bool(args) and all(k.lower() in ('quality','format','lang','audio','resolution','channel','id','version')
                             and re.fullmatch(r'[\w.-]{1,20}',v) for k,v in args)


def probe(route,fetcher):
    url,ua,ref,cam,radio,international = route
    token = r.probe_query.set(True)
    try:
        r.url_policy(url)
        if radio:
            audio_bytes_fetcher = type('RadioFetcher',(),{
                'get':lambda _,u,**kwargs:fetcher.get(u,user_agent=ua,referrer=ref,**kwargs)})
            check_audio_sample(audio_bytes(url,audio_bytes_fetcher()))
        else:
            r.check_stream(url,fetcher,user_agent=ua,referrer=ref,camera=cam,international=international)
        return 'ok' if can_export(url) and can_export(ref) else 'filtered_out'
    except r.Reject as exc:
        code = str(exc)
        if code in ('opaque_path','credential_like_path','subscription_path','credentials_or_fragment'):
            return 'filtered_out'
        if code in ('network_failed','http_429','http_status') or code.startswith('http_5'):
            return 'network_error'
        return 'timeout' if 'timeout' in code else reason(code)
    except TimeoutError:
        return 'timeout'
    except (OSError,ValueError):
        return 'network_error'
    finally:
        r.probe_query.reset(token)


def label(g,k,names):
    if g==SPORT and k in ('кхл','кхл прайм'):
        return KHL[int(k=='кхл прайм')]
    if g==KIDS:
        return {'мульт':'Мульт HD','смайлик тв':'Смайлик ТВ'}.get(k,names[0])
    return names[0]


def priority(g,k):
    return {(SPORT,'кхл'):-2,(SPORT,'кхл прайм'):-1,(KIDS,'мульт'):-1,(FILM,'marvel'):-1}.get((g,k),0)


def add_fixed(idx, groups, fixed):
    origins = {}
    for e in r.parse_source_records(fixed):
        if e.unsafe_options:
            continue
        host = urlsplit(e.url).hostname or ''
        if host == 'stream8.cinerama.uz':
            continue
        rutube = ('Rutube' in e.group and re.fullmatch(
            r'https://bl\.rutube\.ru/livestream/[0-9a-f]{32}/index\.m3u8(?:\?s=[\w-]+&e=\d+&scheme=https)?',e.url))
        if rutube:
            expiry = dict(parse_qsl(urlsplit(e.url).query)).get('e')
            if expiry and int(expiry) <= time.time():
                continue
            origin = RU
        elif 'WINK' in e.group:
            origin = 'WINK'
        elif r.is_camera_entry(e):
            origin = CAM
        else:
            e.source = 'fixed'
            idx.match(e)
            continue
        origins[e.url,e.user_agent,e.referrer] = origin
        e.source = origin
        e._fixed = True
        if origin != RU:
            idx.match(e)
    general, federal = list(groups)[:2]
    for e in r.parse_m3u(r.published_fixed_prefix(fixed)):
        origin = origins.get((e.url,e.user_agent,e.referrer))
        if not origin or e.unsafe_options:
            continue
        g = RU if 'rutube' in e.group.lower() else e.group
        k = key(e.name)
        if k.startswith('кхл'):
            continue
        if origin == RU:
            if g not in (RU,FILM,SPORT):
                continue
        elif origin == CAM:
            if g != CAM:
                continue
        elif g not in (general,federal,SPORT):
            continue
        if g in (SPORT,FILM) and k not in groups[g]:
            continue
        try:
            r.url_policy(e.url,False)
            r.safe_header_value(e.user_agent)
            r.safe_referrer(e.referrer)
        except (ValueError,r.Reject):
            continue
        e.source = origin
        groups[g].setdefault(k,[e.name])
        route = (e.url,e.user_agent,e.referrer,g==CAM,False,False)
        idx.pins[g,k][route] = (e,'fixed_prefix')


def add_italy(groups):
    # Supplemental rows only, after the original Sky Cinema Due entry.
    rows = groups['🇮🇹 Италия']
    for name in ('Rai 1','Rai 2','Rai 3','Rai News 24','Rai Storia','Rai Sport',
                 'Rai Scuola','Rai Gulp','Rai Yoyo','Rai Movie','Rai Premium',
                 'Sky TG24','Sportitalia','TV2000','Tele Lombardia','Canale Italia'):
        title = 'IT | '+name
        rows.setdefault(key(title),[title])


def rank(pool,route):
    e = pool[route][0]
    return (e.source not in ('WINK','Rutube'),e.priority,not route[0].startswith('https:'))


def emit(g,name,live,pool,observed=None,fresh=None):
    e = pool[live[0]][0]
    attrs = {'group-title':g,'tvg-id':e.tvg_id,'tvg-name':name}
    if g==RADIO:
        attrs['radio']='true'
    if e.tvg_logo and can_export(e.tvg_logo):
        attrs['tvg-logo']=e.tvg_logo
    head = ' '.join(f'{a}="{r.clean(v)}"' for a,v in attrs.items())
    lines = [f'#EXTINF:-1 {head},{r.clean(name)}']
    for route in live[1:]:
        url,ua,ref,*_ = route
        confirmed = (fresh is None or route in fresh) and (observed is None or observed.get(route,[None])[0]=='ok')
        alt = dict(url=url,user_agent=ua,referrer=ref,verified=confirmed)
        if observed and route in observed:
            alt['checked_at'] = observed[route][1]
        lines.append('#GWZ-ALT:'+json.dumps(alt,ensure_ascii=False))
    if e.user_agent:
        lines.append('#EXTVLCOPT:http-user-agent='+r.safe_header_value(e.user_agent))
    if e.referrer:
        lines.append('#EXTVLCOPT:http-referrer='+r.safe_referrer(e.referrer))
    return lines+[e.url]


def compose(groups,idx,results,baseline,observed=None,fresh=None):
    lines = ['#EXTM3U']
    details,stats,checks = [],{},[]
    for g,rows in groups.items():
        counts,methods,sources = Counter(),Counter(),Counter()
        old = baseline.get(g,set())
        present = set()
        for k in sorted(rows,key=lambda x:priority(g,x)):
            t = (g,k)
            name = label(g,k,rows[k])
            pool = idx.pools[t]
            pins = idx.pins[t]
            events = idx.events[t].copy()
            live = []
            for route,(e,method) in pool.items():
                state = results[route]
                events[state] += 1
                checks.append(dict(group=g,name=name,source=e.source if '://' not in e.source else 'playlist',
                                   result=state,verified=state=='ok' and (fresh is None or route in fresh),
                                   cached=fresh is not None and route not in fresh,
                                   checked_at=observed[route][1] if observed else None,method=method))
                if state=='ok':
                    live.append(route)
            live.sort(key=lambda x:(fresh is not None and x not in fresh,rank(pool,x)))
            verified = bool(live and (fresh is None or live[0] in fresh))
            if not verified:
                live = []
            if pins:
                live = list(dict.fromkeys([*pins,*live]))
                pool = {**pool,**pins}
                verified = results.get(live[0])=='ok' and (fresh is None or live[0] in fresh)
            status = next((s for s in ('ok','geo_or_auth','timeout','network_error','dead_stream','ambiguous_match','filtered_out') if events[s]),'not_found')
            if pins and not verified:
                status = 'pinned_unverified'
            elif status=='ok' and not verified:
                status = 'cached_only'
            counts[status] += 1
            if live:
                present.add(k)
                e,method = pool[live[0]]
                sources[e.source if '://' not in e.source else 'playlist'] += 1
                methods[method] += 1
                lines.extend(emit(g,name,live,pool,observed,fresh))
            details.append(dict(group=g,channel=name,reference_names=rows[k],status=status,
                                verified=verified,pinned=bool(pins),routes=len(live),events=dict(events)))
        stats[g]=dict(reference=sum(map(len,rows.values())),unique=len(rows),verified=counts['ok'],published_cards=len(present),
                      previous=len(old),added=len(present-old),lost=len(old-present),
                      counts=dict(counts),methods=dict(methods),sources=dict(sources))
    return '\n'.join(lines)+'\n',details,stats,checks


def validate(text,groups,*,verified_hockey=None):
    entries = list(r.parse_m3u(text))
    counts = Counter(e.group for e in entries)
    if len(counts)!=34 or [e.group for e in entries] != [g for g in groups for _ in range(counts[g])]:
        return False
    if len(set((e.group,key(e.name)) for e in entries))!=len(entries):
        return False
    hockey = [e.name for e in entries if key(e.name) in ('кхл','кхл прайм')]
    available = hockey if verified_hockey is None else verified_hockey
    expected = [name for name in KHL if name in available]
    if hockey != expected:
        return False
    if [e.name for e in entries if e.group==SPORT][:len(expected)] != expected:
        return False
    return all(next(e.name for e in entries if e.group==g)==title for g,title in ((KIDS,'Мульт HD'),(FILM,'Marvel')))


def release_checks(text,groups,stats,details,complete):
    blockers = [g for g,v in stats.items() if not v['published_cards']]
    warnings = []
    hockey = {}
    for d in details:
        if (d['group'],d['channel']) in ((SPORT,KHL[0]),(SPORT,KHL[1]),(KIDS,'Мульт HD'),(FILM,'Marvel')):
            print(d['channel'],d['status'],d['events'],flush=True)
            if d['channel'] in KHL:
                name = d['channel']
                if name in hockey:
                    blockers.append('duplicate_hockey_report')
                hockey[name] = d['verified']
                if not d['verified'] and not d['routes']:
                    warnings.append(name + ': нет подтверждённого потока, карточка пропущена')
                    continue
            if not d['routes'] or (d['channel'] in KHL and not d['verified']):
                blockers.append(d['channel'])
    if set(hockey) != set(KHL):
        blockers.append('missing_hockey_report')
    if not validate(text,groups,verified_hockey={name for name in hockey if hockey[name]}):
        blockers.append('playlist_validation')
    if not complete:
        blockers.append('network_incomplete')
    return blockers,warnings


def save(path,data):
    r.write_atomic(path,json.dumps(data,ensure_ascii=False,indent=2))


def build(cfg,report,metadata,entries,history,read_source,fetcher):
    groups = reference()
    assert len(groups)==34 and sum(len(v) for rows in groups.values() for v in rows.values())==5034
    original = {g:dict(rows) for g,rows in groups.items()}
    add_italy(groups)
    idx = Index(groups,cfg['russian_aliases'],metadata)
    fixed = Path(cfg['fixed_prefix']).read_text('utf-8-sig')
    add_fixed(idx,groups,fixed)
    for e in entries+history:
        idx.match(e)
    for url in dict.fromkeys(s['url'] for s in cfg.get('radio_sources',[])):
        stations,_ = read_source(dict(url=url,name='[radio] catalog'))
        for e in stations:
            idx.match(e)
    old = defaultdict(set)
    for e in r.parse_m3u(Path(cfg['output']).read_text()):
        g = RU if 'rutube' in e.group.lower() else SPORT if e.group in ('🏒 Хоккей','🏆 Спорткомплекс','Спорт','⚽ Футбол') else e.group
        old[g].add(key(e.name))
    routes = list(dict.fromkeys(route for p in idx.pools.values() for route in p))
    print('Reference cards with candidates:',len(idx.pools),'routes:',len(routes),flush=True)
    started = time.monotonic()
    pools = [sorted(p,key=lambda x:rank(p,x)) for p in idx.pools.values()]
    critical = [p for (g,k),p in idx.pools.items() if
                (g,k) in ((SPORT,'кхл'),(SPORT,'кхл прайм'),(KIDS,'мульт'),(FILM,'marvel'))
                or scope(g)=='it']
    observed,fresh,payload = route_cache.verify(pools,lambda x:probe(x,fetcher),cfg['workers'],critical=critical)
    results = {x:v[0] for x,v in observed.items()}
    text,details,stats,checks = compose(groups,idx,results,old,observed,fresh)
    for g,rows in original.items():
        stats[g]['reference'] = sum(map(len,rows.values()))
        stats[g]['supplemental'] = len(groups[g])-len(rows)
    from epg_m3u import apply_mappings,load_mappings
    text,_ = apply_mappings(text,load_mappings('epg_mapping_live.json'))
    countries = {s['name'].split()[-1]:s['status'] for s in report['sources'] if s['name'].startswith('[country] ')}
    complete = not fetcher.budget.exhausted and len(results)==len(routes) and all(countries.get(c)=='ok' for c in COUNTRIES)
    if complete:
        save('.routes-v1.json',payload)
    blockers,warnings = release_checks(text,groups,stats,details,complete)
    for warning in warnings:
        print('::warning::'+warning,flush=True)
    ready = not blockers
    print('Release blockers:',blockers,flush=True)
    digest = hashlib.sha256(text.encode()).hexdigest()
    summary = dict(checked_at=datetime.now(timezone.utc).isoformat(),playlist_sha256=digest,
                   status='ok' if ready else 'incomplete',complete=complete,catalog_version=4,
                   countries=countries,working_channels=sum(v['verified'] for v in stats.values()),
                   blockers=blockers,warnings=warnings,probe_seconds=round(time.monotonic()-started,1),
                   network_scope='github_runner' if os.getenv('GITHUB_ACTIONS') else 'local',
                   pinned_unverified=sum(d['status']=='pinned_unverified' for d in details),
                   full_scan=len(fresh)==len(routes),fresh=len(fresh),cached=len(routes)-len(fresh),
                   published_cards=sum(v['published_cards'] for v in stats.values()),
                   routes=len(routes),outcomes=dict(Counter(results[x] for x in fresh)),categories=stats)
    save('coverage.json',dict(**summary,channels=details))
    save('network.json',dict(**summary,checks=checks))
    save(cfg['report'],summary)
    print('Network:',summary['network_scope'],'fresh:',len(fresh),'cached:',summary['cached'],
          'seconds:',summary['probe_seconds'],'pinned unverified:',summary['pinned_unverified'],flush=True)
    r.write_atomic('preview-v4.m3u',text)
    print(summary['status'],summary['outcomes'],{g:s['published_cards'] for g,s in stats.items()})
    if not ready:
        return 1
    r.write_atomic(cfg['output'],text)
    return 0

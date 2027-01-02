"""TELIK v3: project strictly selected streams and the pinned prefix into public cards."""
import collections
import hashlib
import json
import re
from pathlib import Path

from refresh import norm, parse_m3u, public_channel_name, published_fixed_prefix, write_atomic

KIDS = '🧸 Детские'
SPORT = '⚽ Спорт'
ICE = '🏒 Хоккей'
FILM = '🎬 Кино'
COMPLEX = '🏆 Спорткомплекс'
GENERAL = '📺 Общие'
WINK = '📺 Общие каналы WINK 🇷🇺'
RU = 'Rutube'
PINS = [GENERAL, '🕒 Федеральные +1/+2/+3', RU, WINK, '📷 Камеры']
DISPLAY_FIRST = [
    GENERAL, '🕒 Федеральные +1/+2/+3', RU, SPORT, '📷 Камеры',
    '🏙️ Региональные', KIDS, FILM, '🎵 Музыкальные', '🎭 Развлекательные',
    '🧠 Познавательные', '📰 Новостные', '👨 Мужские', '👩 Женские',
    '🇧🇾 Беларусь', '🇺🇦 Украина', '🇰🇿 Казахстан', '📻 Радио', '🔞 Взрослые',
]
KHL = ['КХЛ', 'КХЛ Прайм']
COUNTRIES = {"de":"Германия","pl":"Польша","uk":"Великобритания","tr":"Турция","il":"Израиль","ro":"Румыния","md":"Молдова","lv":"Латвия","lt":"Литва","ee":"Эстония","az":"Азербайджан","am":"Армения","it":"Италия"}


def hockey(name):
    if re.match(r'^(?:кхл|khl)(?=$|[\W\d_]|тв|prime|прайм|hd)', name.strip(), re.I):
        return KHL[int(bool(re.search('prime|прайм', name, re.I)))]


def identity(name):
    key = norm(public_channel_name(name))
    return {'смайл тв': 'смайлик тв', 'tiji tv': 'tiji', 'family jam': 'familyjam',
            'канал о': 'о', 'jim jam': 'jimjam', 'стс кидс': 'стс kids'}.get(key, key)


def catalog(path='order.txt'):
    groups = {}
    for line in Path(path).read_text('utf-8').splitlines():
        line = line.strip()
        if line.startswith('[') and line.endswith(']'):
            group = groups.setdefault(line[1:-1], {})
        elif line:
            group.setdefault(identity(line), line)
    return groups


def foreign_index(groups):
    index = {}
    for code, country in COUNTRIES.items():
        for group, names in groups.items():
            if group.split(' — ')[0].endswith(' '+country):
                for key, name in names.items():
                    local = re.sub(r'^[A-Z]{2}\s*\|\s*|\s*\[[A-Z]{2}\]$', '', name)
                    index.setdefault((code, identity(local)), (group, name))
                    index.setdefault((code, key), (group, name))
    return index


def foreign_match(entry, index):
    code = entry.source.removeprefix('[country] ')
    name = re.sub(r'\s*\[(?:Geo-blocked|Not 24/7|Offline)\]', '', entry.name, flags=re.I)
    key = identity(name)
    if code == 'am':
        key = {'armenia 1': 'h1', 'armenia 2': 'h2'}.get(key, key)
    return index.get((code, key))


def valid_language(entry, groups):
    return entry.language == 'Russian' or (
        entry.language == 'und' and entry.group in groups and
        entry.group.split(' — ')[0].split(' ', 1)[-1] in COUNTRIES.values() and
        identity(entry.name) in groups[entry.group])


def blocks(text):
    return re.split(r'(?=^#EXTINF:)', text, flags=re.M)


def item(block):
    rows = list(parse_m3u(block))
    if len(rows) != 1:
        raise ValueError('Malformed M3U record')
    return rows[0]


def rename(block, group, name):
    head, *rest = block.strip().splitlines()
    attrs = re.split(r',(?=(?:[^"]*"[^"]*")*[^"]*$)', head, maxsplit=1)[0]
    attrs = re.sub(r'\s+(?:group-title|tvg-name)="[^"]*"', '', attrs, flags=re.I)
    safe = name.replace('"', "'")
    head = f'{attrs} tvg-name="{safe}" group-title="{group}",{safe}'
    return '\n'.join([head]+[x for x in rest if not x.startswith('#EXTGRP:')])+'\n'


def project(raw, fixed, path='order.txt', verified=''):
    groups = catalog(path)
    from coverage_v3 import Coverage
    index = Coverage(groups,{})
    prefix = published_fixed_prefix(fixed)
    if not raw.startswith(prefix):
        raise ValueError('Unexpected fixed prefix')
    trusted = {(e.url, e.user_agent, e.referrer) for e in parse_m3u(verified)}
    head, *pinned = blocks(prefix)
    dynamic = blocks(raw[len(prefix):])[1:]
    by_group = collections.defaultdict(list)
    pools = collections.defaultdict(dict)
    ranks = {g: {key:i for i,key in enumerate(names)} for g,names in groups.items()}
    child = dict(groups[KIDS])
    for g, names in groups.items():
        if 'rutube /' in g.lower() and 'детск' in g.lower():
            child.update({k:v for k,v in names.items() if k not in child})
    child.update({'карусель':'Карусель'})
    sport_routes = {e.url for e in parse_m3u(fixed) if e.group == COMPLEX}
    sport_names = {}
    wink = {e.url for e in parse_m3u(fixed) if e.group == WINK}
    for pinned_row, records in ((True, pinned), (False, dynamic)):
        for block in records:
            e = item(block)
            g, name = e.group, e.name
            key = identity(name)
            route = (e.url, e.user_agent, e.referrer)
            ice = hockey(name)
            if ice:
                priority = 0 if not pinned_row or route in trusted else 2 if name.strip().casefold() in ('кхл','кхл prime','кхл прайм') else 3
                pools[ICE, ice].setdefault(route, (priority, block))
                if not pinned_row or route in trusted:
                    pools[ICE, ice][route] = (0, block)
                continue
            if g == 'Разное' and key in groups.get('Без категории', {}):
                g = 'Без категории'
            elif re.fullmatch(r'(?:▶️?\s*)?rutube(?:\s*\(vpn\))?', g, re.I) or g.startswith('▶️ Rutube /'):
                g = RU
            elif g == GENERAL and pinned_row and e.url in wink:
                g = WINK
            elif re.fullmatch(r'(?:⚽\s*)?спорт(?:\s+2)?', g, re.I):
                g = COMPLEX if pinned_row and e.url in sport_routes else SPORT
            if g in (RU,WINK,GENERAL) and key in index.targets:
                target,title = index.targets[key]
                if target in (SPORT,FILM):
                    pools[target, 'Marvel' if key == 'marvel' else title].setdefault(route,(0 if route in trusted else 1,block))
                    if target == SPORT:
                        sport_names.setdefault(key,title)
            if g == FILM:
                title = 'Marvel' if key == 'marvel' else groups[FILM].get(key,name)
                pools[FILM,title].setdefault(route,(0,block))
                continue
            if g in (KIDS, RU, WINK, GENERAL, '🕒 Федеральные +1/+2/+3') and (key in child or g == KIDS):
                title = {'мульт':'Мульт HD','смайлик тв':'Смайлик ТВ'}.get(key, child.get(key,name))
                pools[KIDS, title].setdefault(route, (0 if g == RU else 1, block))
                if g == KIDS:
                    continue
            if g in (SPORT, COMPLEX, ICE, '⚽ Футбол'):
                if g == '⚽ Футбол' or key in groups.get('⚽ Футбол',{}):
                    football = by_group['⚽ Футбол']
                    if not any(item(b).url == e.url for b in football):
                        football.append(rename(block, '⚽ Футбол', name))
                    if g != COMPLEX:
                        continue
                if name.endswith(('(США)', '(Латинский)')):
                    key = norm(name)
                title = sport_names.setdefault(key, name)
                priority = 0 if not pinned_row or route in trusted else (2 if g == COMPLEX else 1)
                pool = pools[SPORT, title]
                if route not in pool or priority < pool[route][0]:
                    pool[route] = (priority, block)
                continue
            by_group[g].append(rename(block, g, name))
    stats = {}
    for (g, name), pool in pools.items():
        routes = sorted(pool.items(), key=lambda p:p[1][0])
        (_, (priority, first)), *others = routes
        if g == ICE:
            stats[name] = dict(routes=len(routes), verified=sum(v[0]==0 for v in pool.values()),
                               pinned_only=priority>0)
            g = SPORT
        lines = rename(first, g, name).splitlines()
        for (url, agent, ref), (rank, _) in others:
            # Comment only: legacy M3U readers ignore it. No extra EXTINF card.
            lines.insert(-1, '#GWZ-ALT:'+json.dumps(dict(url=url, user_agent=agent, referrer=ref,
                         pinned_only=rank>1), ensure_ascii=False))
        by_group[g].append('\n'.join(lines)+'\n')
    for g in groups:
        if g in PINS or g.startswith('▶️ Rutube'):
            continue
        def rank(block):
            name = item(block).name
            if g == SPORT and name in KHL:
                return KHL.index(name) - 2
            if (g,name) in ((KIDS,'Мульт HD'),(FILM,'Marvel')):
                return -1
            return ranks[g].get(identity(name),100000)
        by_group.get(g, []).sort(key=rank)
    order = list(dict.fromkeys(DISPLAY_FIRST + PINS + list(groups) + list(by_group)))
    out = head + ''.join(b for g in order for b in by_group.get(g, []))
    entries = list(parse_m3u(out))
    counts = collections.Counter(e.group for e in entries)
    if list(counts) != [g for g in order if by_group.get(g)]:
        raise ValueError('Unexpected public group order')
    if [(e.group,e.name) for e in entries if hockey(e.name)] != [(SPORT,n) for n in KHL]:
        raise ValueError('Missing or duplicated hockey card')
    if not counts[RU] or not counts[SPORT] or not counts[KIDS] or item(by_group[KIDS][0]).name!='Мульт HD':
        raise ValueError('Missing required categories or favorite')
    if any('vpn' in g.lower() or g in ('Спорт','Спорт 2',ICE,COMPLEX) for g in counts):
        raise ValueError('Legacy group label')
    return out, dict(categories=dict(counts), missing=[g for g in groups if g not in counts and g != ICE and not g.startswith('▶️ Rutube')],
                     hockey=stats, channels=len(entries), sha256=hashlib.sha256(out.encode()).hexdigest())


def finalize():
    source = Path('playlistRU.m3u')
    report = Path('strict_status.json')
    status = json.loads(report.read_text())
    raw = source.read_bytes()
    if status['status'] != 'ok' or hashlib.sha256(raw).hexdigest() != status['playlist_sha256']:
        raise ValueError('Unverified input')
    out, stats = project(raw.decode(), Path('fixed_prefix.m3u').read_text('utf-8-sig').strip()+'\n',
                         verified=Path('sports_verified.m3u').read_text())
    write_atomic('verified-input.m3u', raw.decode())
    status['input_sha256'] = status['playlist_sha256']
    status['input_channels'] = status['working_channels']
    status['catalog_v3'] = stats
    status['playlist_sha256'] = stats['sha256']
    status['working_channels'] = stats['channels']
    write_atomic(str(source), out)
    write_atomic(str(report), json.dumps(status, ensure_ascii=False, indent=2))
    print(json.dumps(stats, ensure_ascii=False))


if __name__ == '__main__':
    raw = Path('playlistRU.m3u').read_text('utf-8')
    fixed = Path('fixed_prefix.m3u').read_text('utf-8-sig').strip()+'\n'
    verified = Path('sports_verified.m3u')
    out, stats = project(raw, fixed, verified=verified.read_text() if verified.exists() else '')
    write_atomic('preview.m3u', out)
    print(json.dumps(stats, ensure_ascii=False, indent=2))

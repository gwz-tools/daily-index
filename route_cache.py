"""Only fingerprints and observations are persisted; never URLs or headers."""
import hashlib
import json
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

WEEK = 7 * 86400
STATES = {'ok','timeout','geo_or_auth','dead_stream','filtered_out','network_error'}


def fingerprint(route):
    return hashlib.sha256(json.dumps(route, separators=(',', ':')).encode()).hexdigest()


def read(path, now):
    try:
        data = json.loads(path.read_text())
        full = data['full']
        if not (0 <= now-full < WEEK):
            return 0, {}
        for state, checked in data['results'].values():
            if state not in STATES or not full <= checked <= now:
                return 0, {}
        return full, data['results']
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return 0, {}


def verify(pools, probe, workers, path=Path('.routes-v1.json'), now=None, critical=(), force_full=False):
    now = int(time.time()) if now is None else now
    full, history = (0, {}) if force_full else read(path, now)
    ids = {x:fingerprint(x) for pool in pools for x in pool}
    fresh = {}
    needed = {x for x in ids if ids[x] not in history}
    for pool in critical:
        if not any(history.get(ids[x], [None])[0]=='ok' for x in pool):
            needed.update(pool)
    backups = []
    for pool in pools:
        previous = [x for x in pool if history.get(ids[x], [None])[0]=='ok']
        if previous:
            needed.add(previous[0])
            backups.append((previous[0],pool))
    def batch(routes):
        tasks = {executor.submit(probe,x):x for x in ids if x in routes and x not in fresh}
        for task in as_completed(tasks):
            state = task.result()
            if state not in STATES:
                raise ValueError('unknown probe result')
            fresh[tasks[task]] = state
            if len(fresh)%500 == 0:
                print('Probed',len(fresh),'of',len(ids),flush=True)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        batch(needed)
        batch({x for primary,pool in backups if fresh[primary]!='ok' for x in pool})
    observations = {x:([fresh[x],now] if x in fresh else history[ids[x]]) for x in ids}
    payload = dict(full=full or now,results={ids[x]:v for x,v in observations.items()})
    return observations, set(fresh), payload

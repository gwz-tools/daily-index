import collections
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from tempfile import TemporaryDirectory
import telik_v5 as v
import route_cache
from refresh import Entry, Reject, parse_m3u


class Ref5(unittest.TestCase):
    def setUp(self):
        self.groups = v.reference()
        self.header, self.frozen = v.load_frozen()

    def fixture(self, *, prime=True, extra=True, favorites=True):
        idx = v.Index(self.groups, {}, [])
        for g, rows in self.groups.items():
            if g in v.FROZEN:
                continue
            keys = sorted(rows, key=lambda k: v.priority(g, k))
            selected = keys[:2] if g == v.SPORT else keys[:1]
            if not favorites and g in (v.FILM, v.KIDS):
                selected = keys[1:2]
            for k in selected:
                if g == v.SPORT and k == v.HKEY[1] and not prime:
                    continue
                route = 'https://example.org/' + str(len(idx.pools) + 1)
                name = v.display(g,k,rows[k])
                # The country-qualified fixture uses the exact reference name.
                idx.match(Entry(name, route, group='Радио' if g == v.RADIO else '18+' if g == v.ADULT else g,
                                source='[radio] catalog' if g == v.RADIO else 'fixture'))
                t = (g, k)
                # Synthetic fixture directly ensures one legitimate entry for
                # every group, independent of cross-category name ambiguity.
                if not idx.pools.get(t):
                    idx.pools[t][(route, '', '', g == v.RADIO)] = v.Candidate(Entry(name, route, group=g), 'fixture')
        if extra:
            idx.match(Entry('КХЛ (KHL)15', 'https://example.org/numbered'))
            idx.match(Entry('KHL TV HD', 'https://example.org/khl-alt', user_agent='FixtureUA'))
        outcomes = {rt: 'ok' for p in idx.pools.values() for rt in p}
        obs = {rt: [status, 1000000] for rt, status in outcomes.items()}
        return v.compose(self.groups, idx, outcomes, obs, self.frozen,
                         header=self.header, baseline={})

    def test_reference_v5(self):
        self.assertEqual(len(self.groups), 34)
        self.assertEqual(sum(len(x) for g in self.groups.values() for x in g.values()), 5034)
        self.assertEqual(sum(map(len,self.groups.values())), 4682)
        self.assertEqual(list(self.groups)[:5], ['📺 Общие','🕒 Федеральные +1/+2/+3','▶️ Rutube','⚽ Спорт','📷 Камеры'])
        self.assertEqual(self.groups[v.KIDS]['мульт'][0], 'Мульт HD')
        self.assertEqual(list(self.groups['🇮🇹 Италия'].values()), [['IT | Sky Cinema Due HD']])
        self.assertEqual({g:len(vv) for g,vv in self.frozen.items()},
            {'📺 Общие':437,'🕒 Федеральные +1/+2/+3':178,'▶️ Rutube':224,'📷 Камеры':127})
        self.assertEqual(hashlib.sha256(v.FROZEN_PATH.read_bytes()).hexdigest(),
                         'e28c26c54c88341ba39160ce96a11dc7b380e43340d8d456a84ef5ce99827265')

    def test_release_requires_main_hockey_and_full_fresh_scan(self):
        text, details, stats, _ = self.fixture()
        self.assertTrue(v.validate(text, self.groups, self.frozen))
        self.assertEqual(v.release_checks(text, self.groups, self.frozen, stats, details,
                                        complete=True, full_scan=True, own_epg='verified'), [])
        for kwargs, blocker in [({'full_scan':False}, 'network_incomplete'),
                                 ({'complete':False}, 'network_incomplete'),
                                 ({'own_epg':'not_configured'}, 'own_epg_unavailable')]:
            params = dict(complete=True,full_scan=True,own_epg='verified')
            params.update(kwargs)
            self.assertIn(blocker, v.release_checks(text,self.groups,self.frozen,stats,details,**params))
        no_prime, no_details, no_stats, _ = self.fixture(prime=False)
        self.assertTrue(v.validate(no_prime,self.groups,self.frozen))
        self.assertEqual([],v.release_checks(no_prime,self.groups,self.frozen,no_stats,no_details,
            complete=True,full_scan=True,own_epg='verified'))
        for playlist, audit in [(text, no_details), (no_prime, details)]:
            self.assertIn('no_verified_hockey:КХЛ Prime',v.release_checks(playlist,self.groups,self.frozen,stats,audit,
                complete=True,full_scan=True,own_epg='verified'))
        self.assertFalse(v.validate(no_prime.replace(',КХЛ\n', ',КХЛ Prime\n'),self.groups,self.frozen))
        for group in (v.RU, v.FILM):
            self.assertEqual(sum(e.name == 'Marvel' and e.group == group for e in v.r.parse_source_records(no_prime)),1)
        self.assertFalse(v.validate(text.replace('group-title="▶️ Rutube"', 'group-title="▶️ Rutube (VPN)"', 1), self.groups,self.frozen))
        record = self.frozen['📺 Общие'][0]
        self.assertFalse(v.validate(text.replace(record, '', 1),self.groups,self.frozen))
        self.assertFalse(v.validate(text + '#EXTINF:-1 group-title="⚽ Спорт",КХЛ ТВ HD\nhttps://example.org/bad\n',self.groups,self.frozen))

    def test_only_italy_may_be_empty(self):
        text, details, stats, _ = self.fixture()
        italy = v.OPTIONAL_EMPTY[0]
        missing = [b for b in v.blocks(text)[1:] if v.record_group(b)==italy]
        self.assertEqual(len(missing), 1)
        for block in missing:
            text = text.replace(block, '', 1)
        stats[italy]['published_cards'] = 0
        self.assertTrue(v.validate(text, self.groups, self.frozen))
        self.assertEqual(v.release_checks(text,self.groups,self.frozen,stats,details,
            complete=True,full_scan=True,own_epg='verified'),[])
        other=next(g for g in self.groups if g not in v.FROZEN and g not in (v.SPORT,v.KIDS,v.FILM,italy))
        for block in v.blocks(text)[1:]:
            if v.record_group(block)==other:
                text=text.replace(block,'',1)
        self.assertFalse(v.validate(text,self.groups,self.frozen))

    def test_pinned_sources_supply_thematic_candidates_once(self):
        idx = v.Index(self.groups, {}, [])
        v.add_fixed(idx, '#EXTM3U\n', self.frozen)
        self.assertIn((v.FILM, 'marvel'), idx.pools)
        self.assertTrue(any(g == '🧠 Познавательные' for g, _ in idx.pools))
        sizes = {t: len(pool) for t, pool in idx.pools.items()}
        v.add_fixed(idx, '#EXTM3U\n', self.frozen)
        self.assertEqual(sizes, {t: len(pool) for t, pool in idx.pools.items()})
        self.assertFalse(any(g in v.FROZEN for g, _ in idx.pools))

    def test_optional_favorites_require_consistent_audit(self):
        missing, audit, counts, _ = self.fixture(prime=False, favorites=False)
        self.assertEqual([], v.release_checks(missing,self.groups,self.frozen,counts,audit,
            complete=True,full_scan=True,own_epg='verified'))
        rows = {(e.group,e.name) for e in v.r.parse_source_records(missing)}
        self.assertIn((v.RU,'Marvel'),rows)
        self.assertIn((v.RU,'Мульт'),rows)
        self.assertNotIn((v.FILM,'Marvel'),rows)
        self.assertNotIn((v.KIDS,'Мульт HD'),rows)
        full, _, stats, _ = self.fixture(prime=False)
        blockers = v.release_checks(full,self.groups,self.frozen,stats,audit,
            complete=True,full_scan=True,own_epg='verified')
        for title in ('Marvel','Мульт HD'):
            self.assertIn('no_verified_favorite:'+title,blockers)

    def test_favorite_audit_row_required(self):
        text, details, stats, _ = self.fixture()
        details=[d for d in details if not (d['group']==v.FILM and d['channel']=='Marvel')]
        self.assertIn('no_verified_favorite:Marvel',v.release_checks(text,self.groups,self.frozen,stats,details,
            complete=True,full_scan=True,own_epg='verified'))

    def test_hockey_aliases_and_conflicting_metadata(self):
        for name in ('RU | KHLPrimeHD','КХЛ Prime FHD [RU]','КХЛ Прайм (720p)'):
            self.assertEqual(v.family(name),(v.HKEY[1],True))
        self.assertEqual(v.family('KHL TV HD [Geo-blocked]'),(v.HKEY[0],True))
        self.assertFalse(v.family('КХЛ РЕЗЕРВ 4')[1])
        idx=v.Index(self.groups,{},[])
        e=next(parse_m3u('#EXTINF:-1 tvg-name="KHL Prime",КХЛ\nhttps://example.org/conflict\n'))
        self.assertEqual(e.tvg_name,'KHL Prime')
        idx.match(e)
        self.assertFalse(any(idx.pools.values()))
        self.assertEqual(idx.events[v.SPORT,v.HKEY[0]]['ambiguous_match'],1)
        idx.match(Entry('unmatched display label','https://example.org/movie',tvg_name='Marvel'))
        self.assertTrue(idx.pools[v.FILM,'marvel'])

    def test_preflight_retry_transient_not_auth_and_report(self):
        idx=v.Index(self.groups,{},[])
        for g,k in v.CRITICAL:
            if g in (v.KIDS, v.FILM):
                continue
            idx.match(Entry(v.display(g,k,self.groups[g][k]),'https://example.org/'+str(len(idx.pools))))
        idx.match(Entry('КХЛ РЕЗЕРВ 1','https://example.org/reserve'))
        route=next(iter(idx.pools[v.SPORT,v.HKEY[1]]))
        trace={}
        with patch.object(v.r,'check_stream',side_effect=[Reject('download_timeout'),None]) as check:
            self.assertEqual(v.probe(route,None,attempts=2,trace=trace),'ok')
            self.assertEqual(trace[route]['probe_reasons'],['download_timeout','ok'])
            self.assertEqual(check.call_count,2)
        with patch.object(v.r,'check_stream',side_effect=Reject('http_403')) as check:
            self.assertEqual(v.probe(route,None,attempts=2,trace=trace),'geo_or_auth')
            self.assertEqual(check.call_count,1)
        def check(url,*args,**kwargs):
            if url==route[0]:
                raise Reject('http_403')
        with patch.object(v.r,'check_stream',side_effect=check):
            pre=v.preflight(self.groups,idx,None,2)
        self.assertEqual(pre['status'],'ok')
        self.assertEqual(pre['blockers'],[])
        self.assertFalse(pre['full_scan'])
        self.assertEqual(set(pre['losses']),set(v.LOSS))
        self.assertEqual(next(row for row in pre['channels'] if row['channel']=='КХЛ Prime')['status'],'geo_or_auth')

    def test_preview_epg_is_artifact_only(self):
        from datetime import datetime, timezone
        from epg_merge import targets
        import os, gzip
        text,_,_,_=self.fixture()
        data=gzip.compress(b'<tv/>')
        old=Path.cwd()
        try:
            with TemporaryDirectory() as d:
                os.chdir(d)
                with patch('epg_merge.merge',return_value=(data,dict(covered_keys=1,programmes=1))) as merge:
                    result=v.build_preview_epg(text)
                self.assertEqual(result['status'],'generated')
                self.assertEqual(Path('preview-v5-epg.xml.gz').read_bytes(),data)
                self.assertEqual(result['sha256'],hashlib.sha256(data).hexdigest())
                self.assertEqual(merge.call_args.args[0],targets(text))
                self.assertIn('https://iptvx.one/epg/epg.xml.gz',[url for _,url in merge.call_args.kwargs['sources']])
                with patch('epg_merge.merge',side_effect=ValueError('network')):
                    self.assertEqual(v.build_preview_epg(text)['status'],'unavailable')
                self.assertFalse(Path('preview-v5-epg.xml.gz').exists())
        finally:
            os.chdir(old)

    def test_numbered_feed_never_primary_and_alt_flags(self):
        text, _, _, _ = self.fixture()
        rows = [e for e in parse_m3u(text) if e.group==v.SPORT]
        self.assertEqual([e.name for e in rows], list(v.KHL))
        alts = [json.loads(l[len('#GWZ-ALT:'):]) for l in text.splitlines() if l.startswith('#GWZ-ALT:')]
        reserve = next(a for a in alts if a.get('candidate_url','').endswith('/numbered'))
        self.assertFalse(reserve['verified'])
        self.assertFalse(reserve['fallback_allowed'])
        self.assertNotIn('url', reserve) # older TELIK parser must ignore the candidate
        known = next(a for a in alts if a.get('url','').endswith('/khl-alt'))
        self.assertTrue(known['verified'])
        self.assertEqual(known['user_agent'],'FixtureUA')

    def test_numbered_requires_unique_epg_identity(self):
        idx = v.Index(self.groups, {}, [Entry('KHL Prime HD','https://example.org/meta',tvg_id='prime.id')])
        idx.match(Entry('КХЛ (KHL)15','https://example.org/one',tvg_id='prime.id'))
        self.assertTrue(next(iter(idx.pools[v.SPORT,v.HKEY[1]].values())).identity_confirmed)
        self.assertFalse(idx.pools.get((v.SPORT,v.HKEY[0])))
        idx.match(Entry('КХЛ РЕЗЕРВ 1','https://example.org/two'))
        self.assertFalse(next(iter(idx.pools[v.SPORT,v.HKEY[0]].values())).identity_confirmed)

    def test_overlap_between_services_blocks_primary(self):
        idx = v.Index(self.groups, {}, [])
        for name in v.KHL:
            idx.match(Entry(name,'https://example.org/same'))
        outcomes={rt:'ok' for p in idx.pools.values() for rt in p}
        text,details,_,_=v.compose(self.groups,idx,outcomes,{rt:['ok',10] for rt in outcomes},self.frozen,header=self.header,baseline={})
        self.assertFalse(any(e.group==v.SPORT and v.family(e.name) for e in parse_m3u(text)))
        self.assertEqual([d['status'] for d in details if d['group']==v.SPORT and d['channel'] in v.KHL],['ambiguous_match','ambiguous_match'])

    def test_ordinary_queries_and_international_audio_no_credentials(self):
        with patch.object(v.r,'check_stream') as check:
            route=('https://example.org/feed?quality=hd','ua','',False)
            self.assertEqual(v.probe(route,None),'ok')
            self.assertTrue(check.call_args.kwargs['international'])
            check.reset_mock()
            self.assertEqual(v.probe(('https://example.org/feed?token=abc','ua','',False),None),'geo_or_auth')
            check.assert_not_called()
            self.assertEqual(v.probe(('https://example.org/feed?unknown=abc','ua','',False),None),'filtered_out')

    def test_wink_and_catchup_preserved(self):
        raw='#EXTINF:-1 tvg-id="KHL.id" catchup="append" catchup-days="3" catchup-source="?utc={utc}",КХЛ\nhttps://wink.example.org/live\n'
        e=next(parse_m3u(raw,source='WINK'))
        idx=v.Index(self.groups,{},[])
        idx.match(e)
        rt,c=next(iter(idx.pools[v.SPORT,v.HKEY[0]].items()))
        self.assertEqual(c.entry.user_agent,v.WINK_UA)
        self.assertEqual(c.entry.catchup['catchup-source'],'?utc={utc}')
        emitted=v.emit(v.SPORT,'КХЛ',rt,[],{rt:c},{rt:'ok'},{rt:['ok',10]})
        self.assertIn('catchup-days="3"',emitted)
        self.assertIn('#EXTVLCOPT:http-user-agent='+v.WINK_UA,emitted)

    def test_full_scan_ignores_saved_week_cache(self):
        a,b=[('https://example.org/'+s,'ua','',False) for s in 'ab']
        with TemporaryDirectory() as d:
            path=Path(d)/'state'
            _,_,history=route_cache.verify([[a,b]],lambda _: 'ok',2,path,1000)
            path.write_text(json.dumps(history))
            _,fresh,_=route_cache.verify([[a,b]],lambda _: 'ok',2,path,1001,force_full=True)
            self.assertEqual(fresh,{a,b})

    def test_exact_pinned_rutube_locator_only(self):
        token='a'*32
        url='https://bl.rutube.ru/livestream/'+token+'/index.m3u8?s=sample&e=4102444800&scheme=https'
        with patch.object(v,'approved_rutube',return_value={url}), patch.object(v.r,'check_stream') as check:
            self.assertEqual(v.probe((url,'','',False),None),'ok')
            check.reset_mock()
            self.assertNotEqual(v.probe((url.replace('/index.m3u8','/other.m3u8'),'','',False),None),'ok')
            check.assert_not_called()
        self.assertIsNone(v.r.pinned_rutube_id.get())

    def test_pinned_edge_only_accepts_same_id_and_no_other_secrets(self):
        content = 'ab12' * 8
        token = v.r.pinned_rutube_id.set(content)
        try:
            path = 'https://edge.rutube.ru/hls/' + content + '/index.m3u8'
            v.r.url_policy(path)
            for other in (path.replace(content, 'ab34'*8), path.replace('edge.', 'edge.not'),
                          path.replace('https:', 'http:'), path.replace('index', 'f'*32),
                          path.replace('index','token'), path.replace('index',content)):
                with self.assertRaises(Reject):
                    v.r.url_policy(other)
        finally:
            v.r.pinned_rutube_id.reset(token)

    def test_critical_retry_keeps_budget_and_does_not_change_other_workers(self):
        client = v.r.Fetcher(timeout=8, budget=object())
        with patch.object(v, '_probe_once', side_effect=[('timeout','timeout'),('ok','ok')]) as probe:
            self.assertEqual(v.probe(('https://example.org/a','','',False),client,attempts=2),'ok')
            retry = probe.call_args.args[1]
            self.assertEqual(client.timeout,8)
            self.assertEqual(retry.timeout,20)
            self.assertIs(client.budget,retry.budget)

    def test_epg_header_matches_generated_ids(self):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        text, _, _, _ = self.fixture()
        text=v.fill_dynamic_ids(text)
        from epg_merge import targets
        target=next(iter(targets(text)))
        date=(datetime.now(timezone.utc)+timedelta(days=1)).strftime('%Y%m%d%H%M%S +0000')
        data=f'<tv><programme channel="{target}" stop="{date}"/></tv>'.encode()
        with patch('epg_merge.direct_link', return_value='https://www.dropbox.com/s/example?dl=1'):
            head,status,cov=v.epg_header(self.header,SimpleNamespace(get=lambda *_,**__: (data,'')),text)
        self.assertEqual(status,'verified')
        self.assertEqual(cov['matched_active_ids'],1)
        self.assertIn('https://www.dropbox.com/s/example?dl=1,',head)
        self.assertNotEqual(head,self.header)
        for g,records in self.frozen.items():
            self.assertTrue(all(b in text for b in records))

    def test_dropbox_gate_rejects_cache_and_wrong_audit(self):
        from datetime import datetime, timezone
        from publish_dropbox import verified_data, PublishError
        import os
        text,details,stats,checks=self.fixture()
        summary=dict(checked_at=datetime.now(timezone.utc).isoformat(),
            playlist_sha256=hashlib.sha256(text.encode()).hexdigest(), status='ok',catalog_version=5,
            complete=True,full_scan=True,cached=0,routes=len({c['fingerprint'] for c in checks}),
            network_scope='github_runner', scan_started_at=1000000,
            own_epg='verified',own_epg_coverage={'matched_active_ids':1},
            frozen_sha256=json.loads(v.MANIFEST_PATH.read_text())['sha256'],
            published_cards=sum(s['published_cards'] for s in stats.values()),
            reference_rows=5034,reference_cards=4682,blockers=[],categories=stats,
            working_channels=sum(s['verified'] for s in stats.values()),
            frozen_cards=sum(s['frozen_cards'] for s in stats.values()))
        summary['fresh']=summary['routes']
        previous=Path.cwd()
        with TemporaryDirectory() as d:
            try:
                os.chdir(d)
                Path('p.m3u').write_text(text)
                def save(s):
                    Path('report.json').write_text(json.dumps(s))
                    Path('coverage.json').write_text(json.dumps(dict(**s,channels=details)))
                    Path('network.json').write_text(json.dumps(dict(**s,checks=checks)))
                cfg={'report':'report.json','output':'p.m3u','catalog_version':5,'order_file':str(v.ROOT/'order.txt')}
                save(summary)
                self.assertEqual(verified_data(cfg),text.encode())
                preview=dict(status='generated',covered_keys=498,programmes=41305,sources=[
                    dict(name='playlist_fallback_1',status='ok',matched=470),
                    dict(name='playlist_fallback_2',status='ok',matched=0),
                    dict(name='EPG.ONE HTTPS',status='ok',matched=204)])
                head=v.fallback_header(self.header,preview)
                self.assertIn('url-tvg="https://iptvx.one/epg/epg.xml.gz,https://epg.one/ru.xml.gz"',head)
                fallback=head.rstrip('\n')+'\n'+text.partition('\n')[2]
                report=dict(summary,own_epg='not_configured',own_epg_coverage={'matched_active_ids':0},
                    epg_mode='fallback',epg_preview=preview)
                save(report)
                with self.assertRaises(PublishError): verified_data(cfg)
                Path('p.m3u').write_text(fallback)
                report['playlist_sha256']=hashlib.sha256(fallback.encode()).hexdigest()
                save(report)
                self.assertEqual(verified_data(cfg),fallback.encode())
                for bad in (dict(status='unavailable'),dict(covered_keys=0),dict(sources=[]),
                            dict(sources=[dict(name='unknown',status='ok',matched=470)])):
                    save(dict(report,epg_preview=dict(preview,**bad)))
                    with self.assertRaises(PublishError): verified_data(cfg)
                Path('p.m3u').write_text(text)
                save(dict(summary,cached=1))
                with self.assertRaises(PublishError): verified_data(cfg)
                save(summary)
                Path('network.json').write_text(json.dumps(dict(summary,working_channels=0,checks=checks)))
                with self.assertRaises(PublishError): verified_data(cfg)
            finally: os.chdir(previous)

import unittest
from unittest.mock import patch
import telik_v4 as v
from refresh import Entry,Reject


class Catalog4(unittest.TestCase):
    def test_dropbox_release_requires_complete_ordered_catalog(self):
        groups = v.reference()
        lines = ['#EXTM3U']
        for g,rows in groups.items():
            for k in sorted(rows,key=lambda x:v.priority(g,x))[:2]:
                name = v.label(g,k,rows[k])
                lines.extend([f'#EXTINF:-1 group-title="{g}",{name}',f'https://example.org/{len(lines)}'])
        text = '\n'.join(lines)+'\n'
        self.assertTrue(v.validate(text,groups))
        i = next(i for i,line in enumerate(lines) if line.endswith(',КХЛ Прайм'))
        single = '\n'.join(lines[:i]+lines[i+2:])+'\n'
        self.assertTrue(v.validate(single,groups))
        self.assertFalse(v.validate(single,groups,verified_hockey=v.KHL))
        self.assertFalse(v.validate(text,groups,verified_hockey=v.KHL[:1]))
        self.assertFalse(v.validate(single+'\n'.join(lines[i:i+2])+'\n',groups))
        prime = dict(group=v.SPORT,channel='КХЛ Прайм',verified=False,routes=0,status='timeout',events={})
        other = [f'#EXTINF:-1 group-title="{v.SPORT}",Матч ТВ','https://example.org/match']
        for available in ([],v.KHL[:1],v.KHL[1:],v.KHL):
            reports = [dict(prime,channel=name,verified=name in available,
                            routes=int(name in available),status='ok' if name in available else 'timeout')
                       for name in v.KHL]
            sports = [s for n,name in enumerate(v.KHL) if name in available
                      for s in lines[i-2+2*n:i+2*n]]
            candidate = '\n'.join(lines[:i-2]+sports+other+lines[i+2:])+'\n'
            blockers,warnings = v.release_checks(candidate,groups,{},reports,True)
            self.assertEqual(blockers,[])
            self.assertEqual(len(warnings),2-len(available))
            self.assertTrue(v.validate(candidate,groups))
            if sports:
                misplaced = '\n'.join(lines[:i-2]+other+sports+lines[i+2:])+'\n'
                self.assertFalse(v.validate(misplaced,groups))
        self.assertIn('network_incomplete',v.release_checks(text,groups,{},reports,False)[0])
        self.assertTrue(v.release_checks(single,groups,{},[prime],True)[0])
        self.assertTrue(v.release_checks(text,groups,{},[reports[0],dict(prime,routes=1)],True)[0])
        self.assertFalse(v.validate('\n'.join(lines[:-4]),groups))
        self.assertFalse(v.validate(text.replace('Rutube','Rutube (VPN)'),groups))
        self.assertFalse(v.validate(text.replace('КХЛ Прайм','КХЛ РЕЗЕРВ 1'),groups))
        self.assertFalse(v.validate(text+'#EXTINF:-1 group-title="Спорт",Матч ТВ\nhttps://example.org/extra\n',groups))

    def test_sports(self):
        groups=v.reference()
        self.assertEqual(len(groups),34)
        self.assertEqual(sum(len(x) for g in groups.values() for x in g.values()),5034)
        self.assertEqual(list(groups)[2],'Rutube')
        self.assertEqual(len(groups[v.SPORT]['кхл']),20)
        idx=v.Index(groups,{},[])
        for i,name in enumerate(['KHL','КХЛ (KHL)15','KHL Prime HD','Смайлик ТВ','Смайл ТВ']):
            idx.match(Entry(name,'https://example.org/'+str(i)))
        text,details,stats,_=v.compose(groups,idx,{r:'ok' for p in idx.pools.values() for r in p},{})
        self.assertEqual([e.name for e in v.r.parse_m3u(text) if e.group==v.SPORT],v.KHL)
        self.assertEqual(stats[v.KIDS]['verified'],1)
        self.assertGreaterEqual(text.count('#GWZ-ALT:'),2)
        self.assertFalse(v.validate(text,groups))

    def test_country_and_translit(self):
        idx=v.Index(v.reference(),{},[])
        idx.match(Entry('ETV (720p)','https://example.org/1',source='[country] ee'))
        self.assertEqual(len(idx.pools),2)
        idx.match(Entry('Multimuzyka','https://example.org/2'))
        self.assertTrue(idx.pools[v.KIDS,'мультимузыка'])

    def test_token_not_leaked(self):
        route=('https://example.org/a?token=test','ua','https://example.org/',False,False,False)
        with patch.object(v.r,'check_stream') as check:
            self.assertEqual(v.probe(route,None),'filtered_out')
            self.assertEqual(check.call_args.kwargs['user_agent'],'ua')
            self.assertEqual(check.call_args.kwargs['referrer'],route[2])
            check.side_effect=Reject('download_timeout')
            self.assertEqual(v.probe(route,None),'timeout')
        self.assertFalse(v.r.probe_query.get())

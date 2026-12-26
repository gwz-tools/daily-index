import unittest
from unittest.mock import patch
import telik_v4 as v
from refresh import Entry,Reject


class Catalog4(unittest.TestCase):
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

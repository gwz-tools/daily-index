import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
import route_cache as cache
import telik_v4 as v


class RouteTests(unittest.TestCase):
    def test_schedule(self):
        a,b,c = [('https://example.org/'+s,'ua') for s in 'abc']
        with TemporaryDirectory() as d:
            path = Path(d)/'state'
            def run(day,pool,fail=(),critical=False):
                _,fresh,data = cache.verify([pool],lambda x:'timeout' if x in fail else 'ok',
                    2,path,1000000+day*86400,critical=[pool] if critical else [])
                path.write_text(json.dumps(data))
                self.assertNotIn('example.org',path.read_text())
                return fresh
            self.assertEqual(run(0,[a,b]),{a,b})
            self.assertEqual(run(1,[a,b,c]),{a,c})
            self.assertEqual(run(2,[a,b,c],[a]),{a,b,c})
            self.assertEqual(run(3,[a,b,c]),{b})
            self.assertEqual(run(7,[a,b,c],[a,b,c]),{a,b,c})
            self.assertEqual(run(8,[a,b,c],critical=True),{a,b,c})
            changed = (a[0],'ua2')
            self.assertEqual(run(9,[a,b,c,changed]),{a,changed})
            path.write_text('broken')
            self.assertEqual(run(10,[a,b]),{a,b})

    def test_fixed_provenance(self):
        groups=v.reference()
        idx=v.Index(groups,{},[])
        v.add_fixed(idx,groups,Path('fixed_prefix.m3u').read_text())
        self.assertIn((v.FILM,'marvel'),idx.pins)
        self.assertGreater(sum(g==v.RU for g,k in idx.pins),170)
        self.assertGreater(sum(g==v.CAM for g,k in idx.pins),100)
        self.assertNotIn((v.SPORT,'кхл прайм'),idx.pins)
        idx.match(v.r.Entry('Marvel','https://example.org/bad',group='Rutube',source='Rutube'))
        self.assertFalse(idx.pools[v.RU,'marvel'])
        self.assertEqual(v.key('KHLPrime HD'),'кхл прайм')

    def test_cached_prime_is_not_a_live_primary(self):
        groups=v.reference()
        idx=v.Index(groups,{},[])
        idx.match(v.r.Entry('KHL Prime HD','https://example.org/live'))
        route=next(iter(idx.pools[v.SPORT,'кхл прайм']))
        text,details,_,_=v.compose(groups,idx,{route:'ok'},{},{route:['ok',10]},set())
        self.assertNotIn('КХЛ Прайм',text)
        self.assertEqual(next(d['status'] for d in details if d['channel']=='КХЛ Прайм'),'cached_only')

    def test_italy(self):
        g=v.reference()
        v.add_italy(g)
        idx=v.Index(g,{},[])
        idx.match(v.r.Entry('Rai 1 (720p)','https://example.org/1',source='[country] it'))
        self.assertEqual(list(idx.pools),[('🇮🇹 Италия','it rai 1')])

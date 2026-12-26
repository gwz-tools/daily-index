import unittest
from pathlib import Path
from catalog_v3 import (catalog, foreign_index, foreign_match, hockey, project,
                        KIDS, ICE, SPORT, RU, KHL, FILM)
from refresh import Entry, parse_m3u, parse_source_records, published_fixed_prefix


class CatalogTests(unittest.TestCase):
    def test_reference_audit(self):
        from coverage_v3 import Coverage,reason
        idx = Coverage(catalog(),{'Cartoons':'Мульт HD'},[Entry('Мульт HD','',tvg_id='special')])
        self.assertEqual(idx.match(Entry('Cartoons','')), 'мульт')
        self.assertEqual(idx.match(Entry('Unknown','',tvg_id='SPECIAL')), 'мульт')
        self.assertIsNone(idx.match(Entry('Unknown +2','',tvg_id='special')))
        idx.learn('special','Супергерои')
        self.assertIsNone(idx.match(Entry('Unknown','',tvg_id='special')))
        for k,r in zip(list(idx.names)[:3],['http_403','network_failed','query_parameters']):
            idx.events[k][reason(r)] += 1
        self.assertEqual(idx.report([])['counts'],dict(geo_or_auth=1,dead_stream=1,filtered_out=1,not_found=len(idx.names)-3))

    def test_records(self):
        rows = list(parse_source_records('#EXTM3U\n#EXTINF:-1,One\n#EXTGRP:Kids\nhttps://example.org/a\n'
                                         '#EXTINF:-1 group-title="Sports",Two\n#EXTGRP:Other\nhttps://example.org/b\n'))
        self.assertEqual([x.group for x in rows], ['Kids', 'Sports'])

    def test_routes(self):
        for name in ['КХЛ ТВ HD', 'KHL', 'КХЛ (KHL)15', 'КХЛ РЕЗЕРВ 4']:
            self.assertEqual(hockey(name), KHL[0])
        self.assertEqual(hockey('KHL Prime HD'), KHL[1])
        self.assertIsNone(hockey('NHL Network'))

    def test_country(self):
        idx = foreign_index(catalog())
        e = Entry('Das Erste (720p)', 'https://example.org/a', source='[country] de')
        self.assertEqual(foreign_match(e,idx)[0], '🇩🇪 Германия')
        e.source = '[country] it'
        self.assertIsNone(foreign_match(e,idx))

    def test_projection(self):
        fixed = Path('fixed_prefix.m3u').read_text('utf-8-sig').strip()+'\n'
        raw = published_fixed_prefix(fixed) + '#EXTINF:-1 group-title="Спорт",KHL HD\nhttps://example.org/a\n'
        out, report = project(raw, fixed)
        rows = list(parse_m3u(out))
        self.assertEqual([(x.group,x.name) for x in rows if hockey(x.name)], [(SPORT,k) for k in KHL])
        self.assertEqual(next(x for x in rows if x.group == SPORT).url, 'https://example.org/a')
        self.assertIn('#GWZ-ALT:',out)
        self.assertEqual(next(x.name for x in rows if x.group == KIDS), 'Мульт HD')
        self.assertEqual(next(x.name for x in rows if x.group == FILM), 'Marvel')
        self.assertIn(RU,report['categories'])
        self.assertIn(SPORT,report['categories'])
        from catalog_v3 import DISPLAY_FIRST
        self.assertEqual(len(DISPLAY_FIRST), 19)
        visible = list(dict.fromkeys(x.group for x in rows))
        first = [g for g in DISPLAY_FIRST if g in visible]
        self.assertEqual(visible[:len(first)], first)
        self.assertNotIn(ICE, visible)
        self.assertNotIn('🏆 Спорткомплекс', visible)
        self.assertEqual([x.name for x in rows if x.group == SPORT][:2], KHL)
        self.assertNotIn('(VPN)',out)

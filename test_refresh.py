import json
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import refresh as r
import apply_runtime_overrides as runtime


class PolicyTests(unittest.TestCase):
    def test_stream8_promo_rejected_before_network(self):
        class Fetcher:
            def get(self, *args, **kwargs):
                self.fail('should not fetch static promo')
        with self.assertRaisesRegex(r.Reject, 'known_static_promo'):
            r.check_stream('https://stream8.cinerama.uz/1235/tracks-v1a1/mono.m3u8', Fetcher())

    def test_promoted_rutube_wink_sport_and_marvel_keep_originals(self):
        fixed = (
            '#EXTM3U\n'
            '#EXTINF:-1 group-title="📺 Общие каналы WINK 🇷🇺",Матч ТВ\n'
            '#EXTVLCOPT:http-user-agent=WINK/1\n'
            'https://example.org/match.m3u8\n'
            '#EXTINF:-1 group-title="▶️ Rutube (VPN)",Волейбол\n'
            '#EXTVLCOPT:http-user-agent=WINK/1\n'
            'https://example.org/volley.m3u8\n'
            '#EXTINF:-1 group-title="▶️ Rutube (VPN)",Marvel\n'
            '#EXTVLCOPT:http-user-agent=Browser/1\n'
            'https://example.org/marvel.m3u8\n'
            '#EXTINF:-1 group-title="🏆 Спорткомплекс",КХЛ ТВ HD\n'
            'https://example.org/khl.m3u8\n'
        )
        out = r.published_fixed_prefix(fixed)
        self.assertIn('group-title="📺 Общие",Матч ТВ', out)
        self.assertIn('group-title="▶️ Rutube (VPN)",Волейбол', out)
        self.assertIn('group-title="▶️ Rutube (VPN)",Marvel', out)
        self.assertIn('group-title="⚽ Спорт",Матч ТВ', out)
        self.assertIn('group-title="⚽ Спорт",Волейбол', out)
        self.assertIn('group-title="⚽ Спорт",КХЛ ТВ HD', out)
        self.assertIn('group-title="🎬 Кино",Marvel', out)
        self.assertEqual(out.count('https://example.org/marvel.m3u8'), 2)
        self.assertEqual(out.count('#EXTVLCOPT:http-user-agent=Browser/1'), 2)
        self.assertEqual(out.count('#EXTINF:'), 7)
        sports = [
            line.split(',', 1)[-1]
            for line in out.splitlines()
            if line.startswith('#EXTINF:') and 'group-title="⚽ Спорт"' in line
        ]
        self.assertEqual(sports[:3], ['КХЛ ТВ HD', 'Волейбол', 'Матч ТВ'])

    def test_marvel_rutube_remains_in_fixed_prefix(self):
        fixed = Path('fixed_prefix.m3u').read_text(encoding='utf-8')
        self.assertIn('group-title="▶️ Rutube (VPN)",Marvel', fixed)
        self.assertNotIn('stream8.cinerama.uz', fixed)

    def test_redirect_to_signed_url_is_never_requested(self):
        class Opener:
            def open(self, request, **kwargs):
                raise HTTPError(request.full_url, 302, 'redirect', {'Location': 'https://example.org/video.m3u8?token=x'}, None)
        with patch.object(r.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('8.8.8.8', 443))]), patch.object(r, 'build_opener', return_value=Opener()) as factory:
            with self.assertRaisesRegex(r.Reject, 'query_parameters'):
                r.Fetcher().get('https://example.org/clean.m3u8')
            self.assertEqual(factory.call_count, 1)

    def test_dns_private_address_is_never_requested(self):
        with patch.object(r.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('192.168.1.1', 443))]), patch.object(r, 'build_opener') as factory:
            with self.assertRaisesRegex(r.Reject, 'nonpublic_address'):
                r.Fetcher().get('https://example.org/a')
            factory.assert_not_called()

    def test_plain_domain_and_ip(self):
        for url in ['https://example.org/live/index.m3u8', 'http://8.8.8.8:8080/channel/12', 'https://example.org/segment_1758000000.ts']:
            r.url_policy(url)

    def test_secrets_and_nonpublic_rejected(self):
        for tail in ['?token=x', '?key=x', '?foo=x', '#x', '?sig=x']:
            with self.subTest(tail=tail), self.assertRaises(r.Reject):
                r.url_policy('https://example.org/a.m3u8' + tail)
        for url in ['https://user:pass@example.org/a', 'https://example.org/token/foo/live.m3u8', 'https://example.org/%2574oken/foo/a', 'https://example.org/1234567890abcdef1234567890abcdef/a', 'https://example.org/live/user/pass/12.ts', 'http://127.0.0.1/a', 'http://10.0.0.1/a', 'http://[::1]/a', 'file:///etc/passwd', 'https://example.org/a|User-Agent=foo']:
            with self.subTest(url=url), self.assertRaises(r.Reject):
                r.url_policy(url)

    def test_keys_are_rejected_without_removing_them(self):
        with self.assertRaisesRegex(r.Reject, 'encrypted_hls'):
            r.hls_plan('#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n#EXTINF:6,\na.ts', 'https://example.org/a.m3u8')

    def test_late_token_segment_is_rejected(self):
        with self.assertRaisesRegex(r.Reject, 'query_parameters'):
            r.hls_plan('#EXTM3U\n#EXT-X-TARGETDURATION:6\na.ts\nb.ts\nc.ts\nsecret.ts?auth=x', 'https://example.org/a.m3u8')

    def test_clean_hls_relative_segments(self):
        variants, segments, init = r.hls_plan('#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\na.ts\n#EXTINF:6,\nb.ts', 'https://example.org/live/index.m3u8')
        self.assertEqual(segments, ['https://example.org/live/a.ts', 'https://example.org/live/b.ts'])
        self.assertFalse(variants)
        self.assertIsNone(init)

    def test_external_audio_fails_closed(self):
        with self.assertRaisesRegex(r.Reject, 'external_rendition'):
            r.hls_plan('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,URI="audio.m3u8"\n#EXT-X-STREAM-INF:BANDWIDTH=400000\nvideo.m3u8', 'https://example.org/master.m3u8')

    def test_parse_quoted_comma_and_custom_header(self):
        entries = list(r.parse_m3u('#EXTM3U\n#EXTINF:-1 group-title="Кино, сериалы" tvg-language="Russian",Первый канал HD\n#EXTVLCOPT:http-user-agent=foo\nhttps://example.org/a.m3u8'))
        self.assertEqual(entries[0].name, 'Первый канал HD')
        self.assertEqual(entries[0].group, 'Кино, сериалы')
        self.assertTrue(entries[0].restricted)

    def test_language_and_time_shifts(self):
        index = r.LanguageIndex({'первый канал': 'Первый канал'})
        self.assertEqual(index.identify(r.Entry('Первый канал HD', 'x'))[0], 'первый канал')
        self.assertIsNone(index.identify(r.Entry('Український канал', 'x')))
        self.assertIsNone(index.identify(r.Entry('Первый канал', 'x', language='English')))
        self.assertNotEqual(r.norm('Первый канал +2'), r.norm('Первый канал'))

    def test_render_sanitizes_and_deduplicates(self):
        out = r.render({'a': r.Entry('Test\n#fake', 'https://example.org/a'), 'b': r.Entry('Duplicate', 'https://example.org/a')})
        self.assertEqual(out.count('#EXTINF:'), 1)
        self.assertNotIn('\n#fake', out)

    def test_public_name_removes_all_round_bracket_annotations(self):
        self.assertEqual(
            r.public_channel_name(
                'Пятый канал HD (1080p) (резерв)'
            ),
            'Пятый канал HD'
        )
        self.assertEqual(
            r.public_channel_name(
                'Канал (пометка (тест))'
            ),
            'Канал'
        )

    def test_render_uses_clean_title_and_tvg_name(self):
        out = r.render({
            'пятый': r.Entry(
                'Пятый канал HD (1080p)',
                'https://example.org/five.m3u8'
            )
        })
        extinf = next(
            line for line in out.splitlines()
            if line.startswith('#EXTINF:')
        )
        self.assertIn('tvg-name="Пятый канал HD"', extinf)
        self.assertTrue(extinf.endswith(',Пятый канал HD'))
        self.assertNotIn('(1080p)', extinf)

    def test_iptv_org_reference_adds_missing_logo_and_id(self):
        reference = r.Entry(
            'Пятый канал',
            'https://example.org/reference.m3u8',
            tvg_id='5TV.ru',
            tvg_logo='https://i.example/5tv.png'
        )
        candidate = r.Entry(
            'Пятый канал HD (1080p)',
            'https://example.org/live.m3u8'
        )
        index = r.LanguageIndex(
            {'пятый канал': 'Пятый канал'},
            [reference]
        )

        self.assertEqual(index.identify(candidate)[1], 'Пятый канал')
        self.assertEqual(candidate.tvg_id, '5TV.ru')
        self.assertEqual(candidate.tvg_logo, 'https://i.example/5tv.png')

    def test_catalog_order_matches_supplied_spreadsheet(self):
        lines = [
            line.strip()
            for line in Path('order.txt').read_text('utf-8').splitlines()
            if line.strip()
        ]
        groups, lookup = r.sorting_rules(
            'order.txt',
            {}
        )
        self.assertEqual(len(groups), 46)
        self.assertNotIn('⚽ Футбол', groups)
        self.assertNotIn('🏆 Спорткомплекс', groups)
        self.assertNotIn('🏒 Хоккей', groups)
        self.assertEqual(lines[lines.index('[🧸 Детские]') + 1], 'Мульт HD')
        self.assertEqual(lookup[r.norm('КХЛ')][0], '⚽ Спорт')
        self.assertEqual(lookup[r.norm('Marvel')][0], '🎬 Кино')
        self.assertLess(lookup[r.norm('Кинопремьера')][1],
                        lookup[r.norm('Мосфильм. Золотая коллекция')][1])
        # The curated catalog grows when new sources or channel aliases are
        # added. Validate a sensible minimum and uniqueness per category,
        # rather than freezing the historic spreadsheet's exact row count.
        names = [
            line for line in lines
            if not (line.startswith('[') and line.endswith(']'))
        ]
        self.assertGreaterEqual(len(names), 2103)
        current_group = None
        seen = set()
        for line in lines:
            if line.startswith('[') and line.endswith(']'):
                current_group = line
                continue
            identity = (current_group, line.casefold())
            self.assertNotIn(identity, seen)
            seen.add(identity)
        self.assertGreaterEqual(len(lookup), 2087)
        self.assertEqual(groups[0], '📺 Общие')
        self.assertNotIn('🏒 Хоккей', groups)
        self.assertEqual(lookup[r.norm('Setanta Sports 1 HD')][0], '⚽ Спорт')
        self.assertEqual(lookup[r.norm('Удар')][0], '⚽ Спорт')
        self.assertEqual(groups[-1], '🔞 Взрослые')
        self.assertEqual(groups[3], '🧸 Детские')
        self.assertLess(groups.index('🇧🇾 Беларусь'), groups.index('🇺🇦 Украина'))
        self.assertLess(groups.index('🇺🇦 Украина'), groups.index('🇰🇿 Казахстан'))
        self.assertLess(groups.index('🇰🇿 Казахстан'), groups.index('📻 Радио'))
        self.assertEqual(lookup[r.norm('Astana TV')][0], '🇰🇿 Казахстан')
        self.assertEqual(lookup[r.norm('КТК')][0], '🇰🇿 Казахстан')
        self.assertEqual(lookup[r.norm('24 KZ')][0], '🇰🇿 Казахстан')
        self.assertEqual(lookup[r.norm('Дождь')][0], '📰 Новостные')

    def test_loganet_kids_excludes_promos(self):
        from types import SimpleNamespace
        promo = SimpleNamespace(group='Общие')
        child = SimpleNamespace(group='Детям')
        other = SimpleNamespace(group='Other')
        self.assertEqual(r.filter_source_groups([promo, child, other],
                         {'include_groups': ['Детям']}), [child])
        self.assertEqual(r.filter_source_groups([promo, child], {}), [promo, child])
        self.assertEqual(r.source_group_target('Детям', ['🧸 Детские']), '🧸 Детские')

    def test_catalog_rank_precedes_supplemental_source_preference(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'order.txt'
            path.write_text('[🧸 Детские]\nA New\nZ Existing\n[📰 Новостные]\n', encoding='utf-8')
            entries = {
                r.norm('A New'): r.Entry('A New', 'https://example.org/new', group='Детям', source='[loganet] kids'),
                r.norm('Z Existing'): r.Entry('Z Existing', 'https://example.org/old', group='🧸 Детские', source='primary'),
                r.norm('B Other'): r.Entry('B Other', 'https://example.org/other', group='Детям', source='[loganet] kids'),
            }
            rows = list(r.parse_m3u(r.render(entries, order_file=str(path))))
            self.assertEqual([e.name for e in rows], ['A New', 'Z Existing', 'B Other'])
            self.assertTrue(all(e.group == '🧸 Детские' for e in rows))
            self.assertTrue(r.supplemental_source(entries[r.norm('A New')]))
            self.assertFalse(r.supplemental_source(entries[r.norm('Z Existing')]))

    def test_khl_and_prime_lead_unified_sport_before_catalog(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'order.txt'
            path.write_text(
                '[⚽ Спорт]\nМатч! Футбол 1\n'
                'Setanta Sports 1\nViasat Sport\nВолейбол\n'
                'КХЛ Prime HD\nКХЛ\n'
                '[📰 Новостные]\n',
                encoding='utf-8'
            )
            entries = {
                'football': r.Entry('Матч! Футбол 1', 'https://example.org/f.m3u8'),
                'volleyball': r.Entry('Волейбол', 'https://example.org/v.m3u8'),
                'hockey': r.Entry('КХЛ', 'https://example.org/h.m3u8'),
                'prime': r.Entry('КХЛ Prime HD', 'https://example.org/p.m3u8'),
                'setanta': r.Entry('Setanta Sports 1', 'https://example.org/s.m3u8'),
                'viasat': r.Entry('Viasat Sport', 'https://example.org/vi.m3u8'),
                'other': r.Entry('Eurosport 1', 'https://example.org/e.m3u8', group='⚽ Спорт'),
            }
            rows = list(r.parse_m3u(r.render(entries, order_file=str(path))))
            self.assertEqual(rows[0].name, 'КХЛ')
            self.assertEqual(rows[0].group, '⚽ Спорт')
            self.assertEqual(rows[1].name, 'КХЛ Prime HD')
            self.assertEqual(
                [e.name for e in rows[2:]],
                ['Матч! Футбол 1', 'Setanta Sports 1',
                 'Viasat Sport', 'Волейбол', 'Eurosport 1']
            )
            self.assertTrue(all(e.group == '⚽ Спорт' for e in rows))

    def test_mult_hd_leads_children_even_from_supplemental_source(self):
        entries = {
            'mult': r.Entry('Мульт HD', 'https://example.org/mult',
                            group='Детям', source='[loganet] kids'),
            'carousel': r.Entry('Карусель HD', 'https://example.org/carousel',
                                group='🧸 Детские', source='primary'),
        }
        rows = list(r.parse_m3u(r.render(entries, order_file='order.txt')))
        self.assertEqual([e.name for e in rows if e.group == '🧸 Детские'],
                         ['Мульт HD', 'Карусель HD'])

    def test_pinned_football_and_khl_share_sport(self):
        fixed = (
            '#EXTM3U\n'
            '#EXTINF:-1 group-title="🏆 Спорткомплекс",Футбол\n'
            '#EXTVLCOPT:http-user-agent=Player/1\n'
            'https://example.org/football\n'
            '#EXTINF:-1 group-title="🏆 Спорткомплекс",КХЛ\n'
            'https://example.org/khl\n'
        )
        out = r.published_fixed_prefix(fixed)
        self.assertIn('group-title="⚽ Спорт",Футбол', out)
        self.assertNotIn('group-title="🏒 Хоккей"', out)
        self.assertIn('group-title="⚽ Спорт",КХЛ', out)
        self.assertNotIn('group-title="⚽ Футбол"', out)
        self.assertNotIn('group-title="🏆 Спорткомплекс"', out)
        self.assertEqual(out.count('#EXTINF:'), 2)
        self.assertIn('#EXTVLCOPT:http-user-agent=Player/1\n'
                      'https://example.org/football\n', out)

    def test_khl_hd_prime_have_separate_identities_even_with_shared_epg_id(self):
        names = ['КХЛ', 'КХЛ HD', 'КХЛ Prime', 'КХЛ Prime HD']
        reference = r.Entry('КХЛ', 'https://example.org/ref',
                            tvg_id='KHL.ru', language='Russian')
        index = r.LanguageIndex(runtime.ALIASES, [reference])
        entries = {}
        for i, name in enumerate(names):
            entry = r.Entry(name, f'https://example.org/khl-{i}',
                            tvg_id='KHL.ru', language='Russian')
            identity, canonical = index.identify(entry)
            entry.name = canonical
            entries[identity] = entry
        self.assertEqual(len(entries), 4)
        rows = list(r.parse_m3u(r.render(entries, order_file='order.txt')))
        self.assertEqual(len(rows), 4)
        self.assertEqual({e.name for e in rows}, set(names))
        self.assertEqual(len({r.norm(e.name) for e in rows}), 4)
        self.assertTrue(all(e.group == '⚽ Спорт' for e in rows))
        self.assertEqual(r.sport_favorite_rank(rows[0].name), 0)
        self.assertEqual(r.norm('КХЛ (HD)'), r.norm('КХЛ HD'))
        self.assertEqual(r.public_channel_name('КХЛ (HD)'), 'КХЛ HD')
        for russian, latin in zip(names, ['KHL', 'KHL HD', 'KHL Prime', 'KHL Prime HD']):
            self.assertEqual(r.norm(russian), r.norm(latin))
            alias = r.Entry(latin, 'https://example.org/alias',
                            tvg_id='KHL.ru', language='Russian')
            identity, canonical = index.identify(alias)
            self.assertEqual(identity, r.norm(russian))
            self.assertEqual(canonical, russian)

    def test_preferred_source_priorities(self):
        self.assertEqual(
            runtime.preferred_priority({
                'url': 'http://dmi3y-tv6.ru/iptv/region/ZABAVA_SPB.m3u'
            }),
            0
        )
        self.assertEqual(
            runtime.preferred_priority({
                'name': '[loganet] news'
            }),
            1
        )

    def test_slava_reference_is_bounded_fallback(self):
        extra = json.loads(Path('extra_sources.json').read_text('utf-8'))
        source = next(
            item for item in extra['sources']
            if item['name'] == '[reference] slava-67 IPTV'
        )
        self.assertTrue(source['reference_fallback'])
        self.assertFalse(source['trusted_russian'])
        self.assertLessEqual(source['max_source_bytes'], 4 * 1024 * 1024)
        self.assertLess(source['priority'], 100)

        sport = next(
            item for item in extra['sources']
            if item['name'] == '[reference:sport] slava-67 SPORT'
        )
        self.assertTrue(sport['reference_fallback'])
        self.assertFalse(sport['trusted_russian'])
        self.assertLessEqual(sport['max_source_bytes'], 512 * 1024)
        self.assertLess(sport['priority'], source['priority'])

    def test_pinned_sports_publish_in_unified_sport_group(self):
        fixed = (
            '#EXTM3U\n'
            '#EXTINF:-1 group-title="🏆 Спорткомплекс",КХЛ ТВ HD\n'
            'http://8.8.8.8/khl\n'
            '#EXTINF:-1 group-title="📷 КАМЕРЫ (ONLINE)",Камера\n'
            'http://8.8.4.4/cam\n'
        )
        published = r.combine_fixed_and_dynamic(fixed, '#EXTM3U\n')
        self.assertIn('group-title="⚽ Спорт",КХЛ ТВ HD', published)
        self.assertNotIn('group-title="🏆 Спорткомплекс"', published)
        self.assertIn('http://8.8.8.8/khl', published)
        self.assertIn('group-title="📷 Камеры"', published)
        self.assertEqual(fixed.count('#EXTINF:'), published.count('#EXTINF:'))
        self.assertIn('group-title="🏆 Спорткомплекс"', fixed)

    def test_russia_one_keeps_only_base_and_nine_shifts(self):
        fixed = Path('fixed_prefix.m3u').read_text('utf-8-sig')
        published = r.published_fixed_prefix(fixed)
        records = [
            x for x in re.split(r'(?=^#EXTINF:)', published, flags=re.M)
            if x.startswith('#EXTINF:')
        ]
        russia = [
            record for record in records
            if r.is_rossia_one_name(record.split('\n')[0].split(',')[-1])
        ]
        self.assertEqual(len(russia), 10)
        names = [x.split('\n')[0].split(',')[-1] for x in russia]
        self.assertEqual(names.count('Россия 1 — Москва'), 1)
        for hour in range(1, 10):
            self.assertEqual(
                sum(name.startswith(f'Россия 1 +{hour}')
                    for name in names),
                1, f'missing or duplicate +{hour}'
            )
        self.assertFalse(any('ГТРК' in name for name in names))

        original_cameras = fixed.count('group-title="📷 КАМЕРЫ (ONLINE)"')
        self.assertGreater(original_cameras, 100)
        # The publishing layer removes four exact duplicate camera URLs.
        # Distinct camera streams remain in the unified visible category.
        self.assertEqual(
            published.count('group-title="📷 Камеры"'),
            118
        )
        self.assertNotIn('group-title="📷 КАМЕРЫ (ONLINE)"', published)

    def test_pinned_federal_timeshifts_have_own_category(self):
        fixed = (
            '#EXTM3U\n'
            '#EXTINF:-1 group-title="📺 Общие каналы WINK 🇷🇺",Россия 1\n'
            'https://example.org/rossia-base.m3u8\n'
            '#EXTINF:-1 group-title="📺 Общие каналы WINK 🇷🇺",Россия 1 (+3)\n'
            'https://example.org/rossia-plus3.m3u8\n'
            '#EXTINF:-1 group-title="📺 Общие каналы WINK 🇷🇺",НТВ +4\n'
            'https://example.org/ntv-plus4.m3u8\n'
        )
        result = r.published_fixed_prefix(fixed)
        self.assertIn('group-title="📺 Общие",Россия 1', result)
        self.assertIn('group-title="🕒 Федеральные +1/+2/+3",Россия 1 +3', result)
        self.assertIn('group-title="🕒 Федеральные +1/+2/+3",НТВ +4', result)
        self.assertEqual(result.count('#EXTINF:'), 3)

    def test_pinned_territorial_channels_keep_visible_offsets(self):
        fixed = (
            '#EXTM3U\n'
            '#EXTINF:-1 group-title="📺 Общие",Россия 1 (+1)\n'
            'https://rt-vlg-saratov-htlive.cdn.ngenix.net/hls/ch1.m3u8\n'
            '#EXTINF:-1 group-title="📺 Общие",Россия 1 (+1)\n'
            'https://rt-vlg-saratov-htlive.cdn.ngenix.net/hls/ch1.m3u8\n'
            '#EXTINF:-1 group-title="📺 Общие",Россия 1 (+2)\n'
            'https://zabava-htlive.cdn.ngenix.net/hls/ch2.m3u8\n'
        )
        out = r.published_fixed_prefix(fixed)
        self.assertEqual(out.count('#EXTINF:'), 2)
        self.assertIn(',Россия 1 +1 — Саратов', out)
        self.assertIn(',Россия 1 +2', out)
        self.assertEqual(fixed.count('#EXTINF:'), 3)
        self.assertEqual(
            r.public_channel_name('Первый канал (+3)'),
            'Первый канал +3'
        )

    def test_fixed_sport_source_archive_keeps_khl_and_football(self):
        # The fixed Sports Complex is a protected user-managed section.  Its
        # entries remain in the published prefix while live copies may also be
        # promoted into the dynamic Sport group.
        fixed = Path('fixed_prefix.m3u').read_text('utf-8-sig')
        sport_names = [
            line.rsplit(',', 1)[-1].strip().casefold()
            for line in fixed.splitlines()
            if line.startswith('#EXTINF:')
            and 'group-title="🏆 Спорткомплекс"' in line
        ]
        # This is the manually curated 41-stream pinned collection.
        # Removed offline streams must not become mandatory again.
        # Three Stream8 promotional feeds were removed; all other pinned
        # sports entries and KHL alternatives remain intact.
        self.assertEqual(len(sport_names), 38)
        for needle in (
            'кхл тв', 'кхл prime', 'матч! футбол 3', 'волейбол',
        ):
            with self.subTest(channel=needle):
                self.assertTrue(
                    any(needle in name for name in sport_names),
                    f'Main sports section is missing {needle}'
                )

        for url in (
            'https://stream1.cinerama.uz/1028/tracks-v1a1/mono.m3u8',
            'https://stream1.cinerama.uz/1422/tracks-v1a1/mono.m3u8',
            'https://stream2.cinerama.uz/1028/tracks-v1a1/mono.m3u8',
            'https://stream2.cinerama.uz/1422/tracks-v1a1/mono.m3u8',
        ):
            with self.subTest(khl_fallback=url):
                self.assertIn(url, fixed)

        groups = [
            '📺 Общие каналы WINK 🇷🇺',
            '▶️ Rutube (VPN)',
            '🏆 Спорткомплекс',
            '📷 КАМЕРЫ (ONLINE)',
        ]
        positions = [fixed.find(f'group-title="{group}"') for group in groups]
        self.assertTrue(all(position >= 0 for position in positions))
        self.assertEqual(positions, sorted(positions))

    def test_discovery(self):
        self.assertEqual(r.discover('<a href="/test.m3u">test</a>', 'https://example.org/'), ['https://example.org/test.m3u'])


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg')
class MediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        path = Path(cls.temp.name) / 'test.ts'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=25', '-f', 'lavfi', '-i', 'sine=frequency=440', '-t', '5', '-c:v', 'mpeg2video', '-c:a', 'mp2', '-metadata:s:a:0', 'language=rus', '-f', 'mpegts', str(path)], check=True)
        cls.media = path.read_bytes()

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_actual_video_and_audio_decode(self):
        r.probe_bytes(self.media, self.temp.name)

    def test_html_200_is_not_a_working_stream(self):
        class Fake:
            def get(self, url, **kw):
                return b'<html>Pay for subscription</html>', url
        with self.assertRaisesRegex(r.Reject, 'not_direct'):
            r.check_stream('https://example.org/a', Fake())

    def test_manifest_and_media_are_both_checked(self):
        media = self.media
        calls = []
        class Fake:
            def get(self, url, **kw):
                r.url_policy(url)
                calls.append(url)
                if url.endswith('.m3u8'):
                    return b'#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\na.ts\n#EXTINF:5,\nb.ts\n', url
                return media, url
        self.assertEqual(r.check_stream('https://example.org/index.m3u8', Fake()), 'https://example.org/index.m3u8')
        self.assertIn('https://example.org/a.ts', calls)
        self.assertIn('https://example.org/b.ts', calls)


class RutubePreferenceTests(unittest.TestCase):
    def test_exact_thematic_match_keeps_metadata_and_all_playback_options(self):
        fixed = (
            '#EXTM3U\n'
            '#EXTINF:-1 group-title="▶️ Rutube (VPN)",Канал HD\n'
            '#EXTVLCOPT:http-user-agent=Rutube/1\n'
            '#EXTVLCOPT:http-referrer=https://example.org/rutube\n'
            '#EXTHTTP:{"X-Test":"pinned"}\n'
            'https://example.org/pinned?route=user-provided\n'
        )
        first = '#EXTINF:-1 tvg-id="Test.ru" tvg-name="Канал HD" group-title="🎬 Кино",Канал HD\n'
        dynamic = '#EXTM3U\n' + first + '#EXTVLCOPT:http-user-agent=Direct/1\nhttps://example.org/direct\n'
        out, preferred = r.prefer_rutube_streams(dynamic, fixed)
        self.assertEqual(preferred, ['Канал HD'])
        self.assertIn(first, out)
        self.assertIn('#EXTHTTP:{"X-Test":"pinned"}\n', out)
        self.assertIn('#EXTVLCOPT:http-referrer=https://example.org/rutube\n', out)
        self.assertNotIn('Direct/1', out)
        self.assertNotIn('https://example.org/direct', out)
        self.assertEqual(r.prefer_rutube_streams(out, fixed), (out, preferred))

    def test_wink_general_rutube_cameras_and_shifts_are_not_overridden(self):
        fixed = '#EXTM3U\n#EXTINF:-1 group-title="▶️ Rutube (VPN)",Канал HD\nhttps://example.org/pinned\n'
        for group in ['📺 Общие', '📺 Общие каналы WINK 🇷🇺', '▶️ Rutube (VPN)',
                      '📷 Камеры', '🕒 Федеральные +1/+2/+3']:
            with self.subTest(group=group):
                original = f'#EXTM3U\n#EXTINF:-1 group-title="{group}",Канал HD\nhttps://example.org/original\n'
                self.assertEqual(r.prefer_rutube_streams(original, fixed), (original, []))

    def test_quality_prime_and_offsets_are_distinct(self):
        fixed = '#EXTM3U\n#EXTINF:-1 group-title="▶️ Rutube (VPN)",КХЛ\nhttps://example.org/pinned\n'
        for name in ['КХЛ HD', 'KHL Prime', 'КХЛ +2', 'КХЛ РЕЗЕРВ 1']:
            with self.subTest(name=name):
                original = f'#EXTM3U\n#EXTINF:-1 group-title="⚽ Спорт",{name}\nhttps://example.org/original\n'
                self.assertEqual(r.prefer_rutube_streams(original, fixed), (original, []))
        self.assertEqual(r.rutube_channel_key('KHL HD'), r.rutube_channel_key('КХЛ HD'))

    def test_unrelated_pinned_groups_do_not_become_rutube_sources(self):
        fixed = '#EXTM3U\n#EXTINF:-1 group-title="📷 КАМЕРЫ (ONLINE)",Канал HD\nhttps://example.org/camera\n'
        original = '#EXTM3U\n#EXTINF:-1 group-title="🎬 Кино",Канал HD\nhttps://example.org/original\n'
        self.assertEqual(r.prefer_rutube_streams(original, fixed), (original, []))

    def test_pinned_sport_prefers_rutube_and_keeps_one_thematic_copy(self):
        fixed = (
            '#EXTM3U\n'
            '#EXTINF:-1 group-title="▶️ Rutube (VPN)",Волейбол\n'
            '#EXTVLCOPT:http-user-agent=Rutube/1\n'
            'https://example.org/rutube\n'
            '#EXTINF:-1 group-title="🏆 Спорткомплекс",Волейбол\n'
            'https://example.org/direct\n'
        )
        entries = list(r.parse_m3u(r.published_fixed_prefix(fixed)))
        sports = [e for e in entries if e.group == '⚽ Спорт']
        rutube = [e for e in entries if e.group == '▶️ Rutube (VPN)']
        self.assertEqual(len(sports), 1)
        self.assertEqual(len(rutube), 1)
        self.assertEqual(sports[0].url, 'https://example.org/rutube')
        self.assertEqual(sports[0].user_agent, 'Rutube/1')
        self.assertIn('https://example.org/direct', fixed)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = {'sources': [{'name': 'source', 'url': 'https://example.org/source.m3u'}], 'language_reference': 'https://example.org/rus.m3u', 'russian_aliases': {'первый': 'Первый'}, 'output': str(self.root/'out.m3u'), 'state': str(self.root/'state.json'), 'report': str(self.root/'report.json'), 'workers': 1}
        self.path = self.root/'config.json'
        self.path.write_text(json.dumps(self.config))

    def tearDown(self):
        self.temp.cleanup()

    def test_rutube_default_keeps_verified_direct_selection_in_state(self):
        fixed = self.root / 'fixed.m3u'
        fixed.write_text('#EXTM3U\n#EXTINF:-1 group-title="▶️ Rutube (VPN)",Канал HD\n'
                         '#EXTVLCOPT:http-user-agent=Rutube/1\n'
                         'https://example.org/pinned?route=user-provided\n')
        order = self.root / 'order.txt'
        order.write_text('[🎬 Кино]\nКанал HD\n')
        self.config.update(fixed_prefix=str(fixed), order_file=str(order))
        self.path.write_text(json.dumps(self.config))
        data = '#EXTM3U\n#EXTINF:-1 tvg-language="Russian",Канал HD\nhttps://example.org/direct.m3u8\n'
        with patch.object(r.Fetcher, 'get', return_value=(data.encode(), 'https://example.org/source.m3u')), \
             patch.object(r, 'check_stream', side_effect=lambda url, fetcher: url):
            self.assertEqual(r.main(['--config', str(self.path)]), 0)
        entries = list(r.parse_m3u(Path(self.config['output']).read_text()))
        cinema = [e for e in entries if e.group == '🎬 Кино']
        self.assertEqual(len(cinema), 1)
        self.assertEqual(cinema[0].url, 'https://example.org/pinned?route=user-provided')
        state = json.loads(Path(self.config['state']).read_text())
        self.assertEqual(state['channels'][r.norm('Канал HD')]['url'], 'https://example.org/direct.m3u8')
        report = json.loads(Path(self.config['report']).read_text())
        self.assertEqual(report['trusted_rutube_dynamic_channels'], 1)
        self.assertEqual(report['verified_dynamic_channels'], 0)
        self.assertEqual(report['dynamic_channels'], 1)
        self.assertEqual(report['working_channels'], 2)

    def test_dead_primary_replaced_and_token_never_probed(self):
        data = '#EXTM3U\n#EXTINF:-1,Первый\nhttps://example.org/0.m3u8\n#EXTINF:-1,Первый\nhttps://example.org/1.m3u8\n#EXTINF:-1,Первый\nhttps://example.org/2.m3u8?key=x\n'
        calls = []
        def check(url, fetcher):
            calls.append(url)
            if url.endswith('0.m3u8'):
                raise r.Reject('decode_failed')
            return url
        with patch.object(r.Fetcher, 'get', return_value=(data.encode(), 'https://example.org/source.m3u')), patch.object(r, 'check_stream', side_effect=check):
            self.assertEqual(r.main(['--config', str(self.path)]), 0)
        self.assertEqual(len(calls), 2)
        out = Path(self.config['output']).read_text()
        self.assertIn('1.m3u8', out)
        self.assertNotIn('key=', out)
        self.assertNotIn('0.m3u8', out)

    def test_reference_then_archive_are_true_fallback_tiers(self):
        self.config['sources'] = [
            {
                'name': 'primary',
                'url': 'https://example.org/primary.m3u',
                'trusted_russian': True,
                'priority': 1,
            },
            {
                'name': 'reference',
                'url': 'https://example.org/reference.m3u',
                'trusted_russian': True,
                'reference_fallback': True,
                'priority': 100,
            },
            {
                'name': 'archive',
                'url': 'https://example.org/archive.m3u',
                'trusted_russian': True,
                'fallback_only': True,
                'priority': 200,
            },
        ]
        self.config['candidate_limits'] = {
            'primary': 6,
            'reference': 2,
            'archive': 2,
        }
        self.path.write_text(json.dumps(self.config))

        playlists = {
            'https://example.org/rus.m3u': (
                '#EXTM3U\n#EXTINF:-1 tvg-language="Russian",Первый\n'
                'https://example.org/meta.m3u8\n'
            ),
            'https://example.org/primary.m3u': (
                '#EXTM3U\n#EXTINF:-1,Первый\n'
                'https://example.org/primary.m3u8\n'
            ),
            'https://example.org/reference.m3u': (
                '#EXTM3U\n#EXTINF:-1,Первый\n'
                'https://example.org/reference.m3u8\n'
            ),
            'https://example.org/archive.m3u': (
                '#EXTM3U\n#EXTINF:-1,Первый\n'
                'https://example.org/archive.m3u8\n'
            ),
        }

        def fetch(url, **kwargs):
            return playlists[url].encode(), url

        calls = []

        def check(url, fetcher):
            calls.append(url)
            if url.endswith(('primary.m3u8', 'reference.m3u8')):
                raise r.Reject('decode_failed')
            return url

        with patch.object(r.Fetcher, 'get', side_effect=fetch), patch.object(
            r,
            'check_stream',
            side_effect=check
        ):
            self.assertEqual(r.main(['--config', str(self.path)]), 0)

        self.assertEqual(calls, [
            'https://example.org/primary.m3u8',
            'https://example.org/reference.m3u8',
            'https://example.org/archive.m3u8',
        ])
        self.assertIn(
            'https://example.org/archive.m3u8',
            Path(self.config['output']).read_text()
        )

    def test_same_url_with_different_headers_is_retried(self):
        # A URL that fails without a User-Agent must not suppress the
        # same URL when another source provides the required header.
        data = (
            '#EXTM3U\n'
            '#EXTINF:-1 tvg-language="Russian",Первый\n'
            'https://example.org/live.m3u8\n'
            '#EXTINF:-1 tvg-language="Russian",Первый\n'
            '#EXTVLCOPT:http-user-agent=IPTVClient/1.0\n'
            'https://example.org/live.m3u8\n'
        )
        calls = []

        def check(url, fetcher, user_agent='', referrer=''):
            calls.append(user_agent)
            if user_agent != 'IPTVClient/1.0':
                raise r.Reject('http_403')
            return url

        with patch.object(
            r.Fetcher, 'get',
            return_value=(data.encode(), 'https://example.org/source.m3u')
        ), patch.object(r, 'check_stream', side_effect=check):
            self.assertEqual(r.main(['--config', str(self.path)]), 0)

        self.assertEqual(calls, ['', 'IPTVClient/1.0'])
        out = Path(self.config['output']).read_text()
        self.assertIn('https://example.org/live.m3u8', out)
        self.assertIn('#EXTVLCOPT:http-user-agent=IPTVClient/1.0', out)
        report = json.loads(Path(self.config['report']).read_text())
        self.assertEqual(report['verified_dynamic_channels'], 1)

    def test_outage_does_not_publish_empty_or_claim_success(self):
        out = Path(self.config['output'])
        out.write_text('previous bytes')
        with patch.object(r.Fetcher, 'get', side_effect=r.Reject('network_failed')):
            self.assertEqual(r.main(['--config', str(self.path)]), 1)
        self.assertEqual(out.read_text(), 'previous bytes')
        self.assertEqual(json.loads(Path(self.config['report']).read_text())['status'], 'failed_no_verified_streams')


if __name__ == '__main__':
    unittest.main()


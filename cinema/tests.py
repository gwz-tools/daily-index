import unittest
from .build import merge, render, parse


class Tests(unittest.TestCase):
    def test_merge_and_render(self):
        sample = ('#EXTINF:-1 group-title="A,B" tvg-logo="https://img.ru/a",Кино (2020)\n'
                  '#EXTVLCOPT:http-user-agent=TELIK\nhttps://archive.org/a.mp4\n')
        rows = merge([sample*2, sample.replace('a.mp4','b.mp4')])
        self.assertEqual(len(rows),1)
        self.assertEqual(len(rows[0]['sources']),2)
        row = next(parse(render(rows).decode(),'local'))
        self.assertEqual(row['group'],'A,B')
        self.assertEqual(row['sources'][0]['user_agent'],'TELIK')

    def test_reject(self):
        for url in ['file:///a.mp4','https://x/hls-vod/y/1000000000/a.m3u8','https://x/']:
            self.assertFalse(merge(['#EXTINF:-1,X\n'+url]))

    def test_episodes(self):
        rows = merge(['#EXTINF:-1 group-title="Шоу",1\nhttps://x/a.mp4\n#EXTINF:-1 group-title="Шоу",2\nhttps://x/b.mp4'])
        self.assertEqual(len(rows),2)


class PublisherTest(unittest.TestCase):
    def test_account_guard(self):
        from .publish import check_target
        with self.assertRaises(RuntimeError):
            check_target('all.m3u', {'.tag':'file','id':'wrong','path_lower':'/iptv-gwz/cinema/all.m3u'})

    def test_missing_secret(self):
        from unittest.mock import patch
        from .publish import access
        with patch.dict('os.environ',{'CINEMA_DROPBOX':''}):
            with self.assertRaises(RuntimeError):
                access()

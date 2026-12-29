import gzip
import hashlib
import io
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import parse_qs

import epg_merge as epg


class EpgPublishTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
        self.id = "id:test"
        self.data = gzip.compress(b'<tv><programme channel="one" start="20261229110000 +0000" stop="20261229130000 +0000"><title>One</title></programme><programme channel="two" start="20261229110000 +0000" stop="20261229130000 +0000"><title>Two</title></programme></tv>')
        self.info = {".tag":"file", "id":self.id, "path_lower":epg.EPG_PATH.lower(), "rev":"test-rev", "size":len(self.data), "content_hash":epg.content_hash(self.data)}
        self.link = "https://www.dropbox.com/s/test?dl=1"
        self.addCleanup(patch.stopall)
        patch.object(epg, "EPG_ID_SHA256", hashlib.sha256(self.id.encode()).hexdigest()).start()

    def test_epg_refresh_grant_only(self):
        with patch.dict(os.environ, {"EPG_DROPBOX":"appkey:refresh", "GITHUB_ACTIONS":"false"}, clear=True):
            with patch.object(epg, "request_json", return_value={"access_token":"new"}) as method:
                self.assertEqual(epg.epg_access_token(), "new")
                self.assertEqual(parse_qs(method.call_args.args[1].decode()), {"grant_type":["refresh_token"], "client_id":["appkey"], "refresh_token":["refresh"]})

    def test_no_fallback_to_old_secrets(self):
        with patch.dict(os.environ, {"DROPBOX_APP_KEY":"old", "DROPBOX_APP_SECRET":"old", "DROPBOX_REFRESH_TOKEN":"old"}, clear=True):
            with self.assertRaises(epg.PublishError):
                epg.epg_access_token()

    def test_read_only_never_uploads(self):
        with patch.object(epg, "epg_access_token", return_value="token"), patch.object(epg, "metadata", return_value=self.info), patch.object(epg, "direct_link", return_value=self.link), patch.object(epg, "urlopen", side_effect=[io.BytesIO(self.data), io.BytesIO(self.data)]), patch.object(epg, "request_json") as upload:
            report = {"covered_keys":2}
            epg.publish(b"new", report, self.now, verify_only=True)
            self.assertEqual(report["publication"], "preflight_verified_read_only")
            self.assertEqual(report["previous_live_keys"], 2)
            upload.assert_not_called()

    def test_wrong_identity_blocks(self):
        with patch.object(epg, "metadata", return_value=dict(self.info, id="wrong")), patch.object(epg, "urlopen") as download:
            with self.assertRaisesRegex(epg.PublishError, "Wrong Dropbox EPG file"):
                epg.preflight("token", {"covered_keys":2}, self.now)
            download.assert_not_called()

    def test_wrong_public_link_blocks(self):
        with patch.object(epg, "metadata", return_value=self.info), patch.object(epg, "direct_link", return_value=self.link), patch.object(epg, "urlopen", side_effect=[io.BytesIO(self.data), io.BytesIO(b"wrong")]):
            with self.assertRaisesRegex(epg.PublishError, "Public link does not match"):
                epg.preflight("token", {"covered_keys":2}, self.now)

    def test_coverage_regression_blocks(self):
        with patch.object(epg, "metadata", return_value=self.info), patch.object(epg, "direct_link", return_value=self.link), patch.object(epg, "urlopen", side_effect=[io.BytesIO(self.data), io.BytesIO(self.data)]):
            with self.assertRaisesRegex(epg.PublishError, "coverage dropped"):
                epg.preflight("token", {"covered_keys":1}, self.now)


if __name__ == "__main__":
    unittest.main()

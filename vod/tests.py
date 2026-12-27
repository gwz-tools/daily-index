import copy
import json
import tempfile
import unittest
from pathlib import Path
from .build import ROOT, admission_index, canonical_catalog, fallback, outputs, publish, read_json, sha


class VodTests(unittest.TestCase):
    def setUp(self):
        self.records = read_json(ROOT/"records.json")
        self.registry = read_json(ROOT/"registry.json")

    def catalog(self):
        return canonical_catalog(self.records, self.registry)

    def unit(self, wid):
        return next(w for w in self.catalog()["works"] if w["id"] == wid)["units"][0]

    def test_seed_counts(self):
        catalog = self.catalog()
        self.assertEqual(len(catalog["works"]), 6)
        status = json.loads(outputs(catalog)["status.json"])
        self.assertEqual(status["native_source_count"], 12)
        self.assertEqual(status["page_source_count"], 1)
        self.assertEqual(status["playback_test"], "NOT_RUN")

    def test_one_card_multiple_sources(self):
        unit = self.unit("open-bbb-2008")
        self.assertEqual([s["id"] for s in unit["sources"]],
                         ["open-bbb-2008-720", "open-bbb-2008-480", "open-bbb-2008-1080"])
        self.assertEqual(outputs(self.catalog())["movies.m3u"].count(b"#EXTINF:"), 5)

    def test_episode_keeps_unknown_season(self):
        unit = self.unit("open-caminandes")
        self.assertEqual(unit["episode"], 3)
        self.assertIsNone(unit["season"])
        m3u = outputs(self.catalog())["series.m3u"]
        self.assertIn(b'episode="3"', m3u)
        self.assertNotIn(b'season="', m3u)

    def test_multitag_does_not_duplicate_cards(self):
        out = outputs(self.catalog())
        self.assertEqual(out["all.m3u"].count(b"#EXTINF:"), 6)
        self.assertEqual(out["cartoons.m3u"].count(b"#EXTINF:"), 5)
        self.assertEqual(out["movies4k.m3u"], b"#EXTM3U\n")

    def test_page_not_stream(self):
        unit = self.unit("open-spring-2019")
        self.assertEqual([s["mode"] for s in unit["sources"]], ["native", "page"])
        self.assertNotIn(b"studio.blender.org", outputs(self.catalog())["all.m3u"])

    def test_unapproved_reference_rejects(self):
        self.records["works"][0]["units"][0]["source_ids"].append("not-approved")
        with self.assertRaises(ValueError):
            self.catalog()

    def test_identity_mismatch_rejects(self):
        self.registry["approved_sources"][0]["edition_id"] = "alternate-cut"
        with self.assertRaises(ValueError):
            self.catalog()

    def test_duplicate_episode_edition_rejects(self):
        self.records["works"][-1]["units"].append(copy.deepcopy(self.records["works"][-1]["units"][0]))
        with self.assertRaises(ValueError):
            self.catalog()

    def test_duplicate_source_id_rejects(self):
        self.registry["approved_sources"].append(copy.deepcopy(self.registry["approved_sources"][0]))
        with self.assertRaises(ValueError):
            self.catalog()

    def test_revoked_provider_removed_from_publication(self):
        self.registry["providers"]["wikimedia-commons"]["status"] = "revoked"
        c = self.catalog()
        self.assertEqual(len(c["works"]), 1)  # official page only
        self.assertEqual(outputs(c)["all.m3u"], b"#EXTM3U\n")

    def test_individual_revocation_removes_playable_url(self):
        revoked = self.registry["approved_sources"][0]
        self.registry["revoked_source_ids"] = [revoked["id"]]
        c = self.catalog()
        self.assertNotIn(revoked["url"], outputs(c)["vod.json"].decode())
        self.assertEqual(json.loads(outputs(c)["status.json"])["native_source_count"], 11)

    def test_known_language_cross_provider_fallback(self):
        unit = self.unit("open-bbb-2008")
        unit["sources"][0]["audio_language"] = "ru"
        unit["sources"][1]["provider"] = "other-provider"
        unit["sources"][1]["audio_language"] = "ru"
        unit["sources"][2]["audio_language"] = "en"
        self.assertEqual(fallback(unit, unit["sources"][0]["id"], "timeout"), [unit["sources"][1]["id"]])

    def test_missing_or_unsupported_license_rejects(self):
        for bad in ("", "public", "https://creativecommons.org/licenses/by-nc/4.0/"):
            with self.subTest(bad=bad):
                self.registry["approved_sources"][0]["rights"]["license"] = bad
                with self.assertRaises(ValueError):
                    self.catalog()

    def test_private_or_token_or_wrong_file_rejects(self):
        original = self.registry["approved_sources"][0]["url"]
        for bad in ("http://upload.wikimedia.org/a.webm", "https://127.0.0.1/a.webm",
                    original+"?token=secret", "https://upload.wikimedia.org@evil.invalid/a.webm",
                    "https://upload.wikimedia.org/wikipedia/commons/other.webm",
                    "https://upload.wikimedia.org/a/%0a.webm"):
            with self.subTest(bad=bad):
                self.registry["approved_sources"][0]["url"] = bad
                with self.assertRaises(ValueError):
                    self.catalog()

    def test_not_run_not_faked(self):
        self.registry["approved_sources"][0]["availability"] = "PASS"
        with self.assertRaises(ValueError):
            self.catalog()

    def test_4k_claim_rejected(self):
        self.records["works"][0]["categories"].append("movies4k")
        with self.assertRaises(ValueError):
            self.catalog()

    def test_fallback_technical_only(self):
        unit = self.unit("open-bbb-2008")
        first = unit["sources"][0]["id"]
        self.assertEqual(len(fallback(unit, first, "timeout")), 2)
        for reason in ("403", "drm", "geo", "policy", "401"):
            self.assertEqual(fallback(unit, first, reason), [])
        self.assertEqual(fallback(unit, "unknown", "timeout"), [])

    def test_fallback_unknown_language_cross_provider_rejected(self):
        unit = self.unit("open-bbb-2008")
        unit["sources"][1]["provider"] = "other-provider"
        self.assertEqual(fallback(unit, unit["sources"][0]["id"], "stall"), [unit["sources"][2]["id"]])

    def test_output_integrity_and_idempotence(self):
        files = outputs(self.catalog())
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            first = publish(files, root)
            pointer = (root/"current.json").read_bytes()
            self.assertEqual(publish(files, root), first)
            self.assertEqual((root/"current.json").read_bytes(), pointer)
            for name,h in json.loads(pointer)["files"].items():
                self.assertEqual(sha((root/"snapshots"/first/name).read_bytes()), h)

    def test_corruption_does_not_replace_last_pointer(self):
        files = outputs(self.catalog())
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            first = publish(files, root)
            pointer = (root/"current.json").read_bytes()
            (root/"snapshots"/first/"vod.json").write_bytes(b"corrupt")
            with self.assertRaises(ValueError):
                publish(files, root)
            self.assertEqual((root/"current.json").read_bytes(), pointer)

    def test_validation_failure_preserves_good_generation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            first = publish(outputs(self.catalog()), root)
            self.records["works"] = []
            with self.assertRaises(ValueError):
                publish(outputs(self.catalog()), root)
            self.assertEqual(json.loads((root/"current.json").read_bytes())["generation"], first)


if __name__ == "__main__":
    unittest.main()

import hashlib
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pack_feed as pf


class ManifestMergeTest(unittest.TestCase):
    def test_region_merge_preserves_other_layers(self):
        remote = {"schemaVersion": 2, "generatedAt": "old", "layers": {"gfs": {"v": 1}, "radar": {"v": 1}}}
        local = {"schemaVersion": 2, "generatedAt": "new", "layers": {"gfs": {"v": 1}, "radar": {"v": 2}}}
        merged = pf.merge_manifest_for_upload(local, remote, {"kind": "region", "layer_keys": ["radar"]})
        self.assertEqual({"v": 1}, merged["layers"]["gfs"])
        self.assertEqual({"v": 2}, merged["layers"]["radar"])
        self.assertEqual("new", merged["generatedAt"])

    def test_root_merge_unions_regions_and_changed_layers(self):
        remote = {"schemaVersion": 2, "regions": {"a": {"id": "a"}}, "layers": {"gfs": {"v": 1}, "radar": {"v": 1}}}
        local = {
            "schemaVersion": 2,
            "regions": {"a": {"id": "a"}, "b": {"id": "b"}},
            "layers": {"gfs": {"v": 2}, "radar": {"v": 1}},
        }
        merged = pf.merge_manifest_for_upload(local, remote, {"kind": "root", "layer_keys": ["gfs"]})
        self.assertEqual({"v": 2}, merged["layers"]["gfs"])
        self.assertEqual({"v": 1}, merged["layers"]["radar"])
        self.assertIn("b", merged["regions"])


    def test_root_merge_without_layer_keys_preserves_remote_layers(self):
        remote = {"schemaVersion": 2, "regions": {"a": {"id": "a"}}, "layers": {"gfs": {"v": "remote"}}}
        local = {"schemaVersion": 2, "regions": {"a": {"id": "a"}, "b": {"id": "b"}}, "layers": {"gfs": {"v": "stale"}}}
        merged = pf.merge_manifest_for_upload(local, remote, {"kind": "root", "layer_keys": []})
        self.assertEqual({"v": "remote"}, merged["layers"]["gfs"])
        self.assertIn("b", merged["regions"])


class RemovalMergeTest(unittest.TestCase):
    def test_region_merge_can_remove_retired_layer(self):
        remote = {"schemaVersion": 2, "layers": {"radar": {"v": 1}, "gfs": {"v": 1}}}
        local = {"schemaVersion": 2, "layers": {"gfs": {"v": 1}}}
        merged = pf.merge_manifest_for_upload(local, remote, {"kind": "region", "layer_keys": ["radar"]})
        self.assertNotIn("radar", merged["layers"])
        self.assertIn("gfs", merged["layers"])


class GeometryTest(unittest.TestCase):
    def test_equirect_rows_warp_keeps_endpoints_and_shape(self):
        src = np.arange(10, dtype=np.float32)[:, None] * np.ones((1, 3), dtype=np.float32)
        warped = pf.warp_equirect_rows_to_mercator(src, 50.0, 25.0, 7)
        self.assertEqual((7, 3), warped.shape)
        self.assertAlmostEqual(0.0, float(warped[0, 0]), places=4)
        self.assertAlmostEqual(9.0, float(warped[-1, 0]), places=4)

    def test_hrrr_wind_rotation_preserves_speed_and_zero_at_central_meridian(self):
        u = np.array([[10.0, 10.0]], dtype=np.float32)
        v = np.array([[0.0, 0.0]], dtype=np.float32)
        ue, ve = pf.rotate_hrrr_winds_to_earth(u, v, np.array([pf.HRRR_LOV, -74.006], dtype=np.float32))
        self.assertAlmostEqual(10.0, float(ue[0, 0]), places=3)
        self.assertAlmostEqual(0.0, float(ve[0, 0]), places=3)
        self.assertAlmostEqual(10.0, float(np.hypot(ue[0, 1], ve[0, 1])), places=3)


class GfsCacheTest(unittest.TestCase):
    def test_fields_downloaded_once_per_fhr(self):
        idx = "\n".join([
            "1:0:d=2026121900:PRMSL:mean sea level:0 hour fcst:",
            "2:10:d=2026121900:REFC:entire atmosphere:0 hour fcst:",
            "3:20:d=2026121900:TMP:2 m above ground:0 hour fcst:",
            "4:30:d=2026121900:UGRD:10 m above ground:0 hour fcst:",
            "5:40:d=2026121900:VGRD:10 m above ground:0 hour fcst:",
            "6:50:d=2026121900:PRATE:surface:0 hour fcst:",
        ]).encode()
        deps = {
            "PRMSL:mean sea level",
            "REFC:entire atmosphere",
            "TMP:2 m above ground",
            "UGRD:10 m above ground",
            "VGRD:10 m above ground",
            "PRATE:surface",
        }
        calls = {"n": 0}
        grid = np.zeros((4, 4), dtype=np.float32)

        def fake_get(url, byte_range=None, timeout=30):
            if url.endswith(".idx"):
                return idx
            calls["n"] += 1
            return b"grib"

        def fake_decode(raw):
            return grid, 2.0, 0.0, 1.0, 1.0, 4, 4

        pf._GFS_FIELDS_CACHE.clear()
        try:
            with mock.patch.object(pf, "http_get_bytes", fake_get), mock.patch.object(pf, "decode_grib2_message", fake_decode):
                a = pf.fetch_gfs_fields_for_fhr("20261219", "00", 0, deps)
                b = pf.fetch_gfs_fields_for_fhr("20261219", "00", 0, deps)
            self.assertEqual(6, calls["n"])
            self.assertEqual(set(deps), set(a.keys()))
            self.assertIs(a, b)
        finally:
            pf._GFS_FIELDS_CACHE.clear()


class RadarSlotGeometryTest(unittest.TestCase):
    def test_north_america_north_slot_matches_alaska_canada_bounds(self):
        slot = next(s for s in pf.RADAR_REGIONS["north-america"] if s["id"] == "north-america-north")
        self.assertEqual((3, 0, 2, 1, 2), (slot["zoom"], slot["xMin"], slot["xMax"], slot["yMin"], slot["yMax"]))
        # z=3, x=0..2, y=1..2 spans 40.98-79.17N and 180-45W.
        self.assertAlmostEqual(40.979898, slot["bounds"]["latMin"], places=5)
        self.assertAlmostEqual(79.171335, slot["bounds"]["latMax"], places=5)
        self.assertAlmostEqual(-180.0, slot["bounds"]["lonMin"], places=5)
        self.assertAlmostEqual(-45.0, slot["bounds"]["lonMax"], places=5)

    def test_every_radar_slot_bounds_match_mercator_tiles(self):
        import math
        def tile_lat(z, y):
            n = 2 ** z
            return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
        def tile_lon(z, x):
            return x / (2 ** z) * 360.0 - 180.0

        for region, slots in pf.RADAR_REGIONS.items():
            for slot in slots:
                z = slot["zoom"]
                b = slot["bounds"]
                self.assertAlmostEqual(tile_lon(z, slot["xMin"]), b["lonMin"], places=4, msg=f"{region}/{slot['id']} lonMin")
                self.assertAlmostEqual(tile_lon(z, slot["xMax"] + 1), b["lonMax"], places=4, msg=f"{region}/{slot['id']} lonMax")
                self.assertAlmostEqual(tile_lat(z, slot["yMax"] + 1), b["latMin"], places=4, msg=f"{region}/{slot['id']} latMin")
                self.assertAlmostEqual(tile_lat(z, slot["yMin"]), b["latMax"], places=4, msg=f"{region}/{slot['id']} latMax")


class TyphoonLayerRetentionTest(unittest.TestCase):
    def _list_payload(self):
        return json.dumps({"typhoonList": []}).encode("utf-8")

    def _digest(self):
        return hashlib.sha256(json.dumps([], separators=(",", ":")).encode()).hexdigest()[:12]

    def test_same_day_unchanged_payload_skips_upload(self):
        now = datetime(2026, 12, 22, 16, 32, tzinfo=timezone.utc)
        digest = self._digest()
        existing = {
            "version": digest,
            "activeCount": 0,
            "publishedAt": "2026-12-22T00:00:00Z",
            "nextExpectedAt": "2026-12-22T03:00:00Z",
            "file": f"typhoons/20261222/{digest}.json",
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            pf, "http_get_bytes", return_value=self._list_payload()
        ):
            layer, files, changed = pf.pack_typhoons_layer(now, existing, Path(tmp), False)
        self.assertFalse(changed)
        self.assertEqual([], files)
        self.assertEqual(existing, layer)

    def test_next_utc_day_republishes_new_dated_path(self):
        digest = self._digest()
        existing = {
            "version": digest,
            "activeCount": 0,
            "publishedAt": "2026-12-22T16:32:00Z",
            "nextExpectedAt": "2026-12-22T19:32:00Z",
            "file": f"typhoons/20261222/{digest}.json",
        }
        now = datetime(2026, 12, 23, 0, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            pf, "http_get_bytes", return_value=self._list_payload()
        ):
            layer, files, changed = pf.pack_typhoons_layer(now, existing, Path(tmp), False)
            self.assertTrue(changed)
            self.assertEqual(1, len(files))
            self.assertEqual(f"typhoons/20261223/{digest}.json", layer["file"])
            self.assertEqual(digest, layer["version"])
            self.assertTrue(files[0].is_file())
            self.assertEqual(b"[]", files[0].read_bytes())

    def test_legacy_undated_path_is_migrated_immediately(self):
        digest = self._digest()
        existing = {
            "version": digest,
            "activeCount": 0,
            "publishedAt": "2026-12-19T16:32:00Z",
            "nextExpectedAt": "2026-12-19T19:32:00Z",
            "file": f"typhoons/{digest}.json",
        }
        now = datetime(2026, 12, 22, 16, 40, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            pf, "http_get_bytes", return_value=self._list_payload()
        ):
            layer, files, changed = pf.pack_typhoons_layer(now, existing, Path(tmp), False)
        self.assertTrue(changed)
        self.assertEqual(1, len(files))
        self.assertEqual(f"typhoons/20261222/{digest}.json", layer["file"])

    def test_missing_typhoon_list_key_keeps_existing_layer(self):
        existing = {
            "version": "keep-me",
            "activeCount": 0,
            "publishedAt": "2026-12-22T00:00:00Z",
            "nextExpectedAt": "2026-12-22T03:00:00Z",
            "file": "typhoons/20261222/keep-me.json",
        }
        now = datetime(2026, 12, 22, 16, 32, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            pf, "http_get_bytes", return_value=b"{}"
        ):
            layer, files, changed = pf.pack_typhoons_layer(now, existing, Path(tmp), False)
        self.assertFalse(changed)
        self.assertEqual([], files)
        self.assertEqual(existing, layer)

    def test_prefixed_cdn_url_is_recognized_as_same_day_path(self):
        now = datetime(2026, 12, 22, 16, 32, tzinfo=timezone.utc)
        digest = self._digest()
        existing = {
            "version": digest,
            "activeCount": 0,
            "publishedAt": "2026-12-22T00:00:00Z",
            "nextExpectedAt": "2026-12-22T03:00:00Z",
            "file": f"https://cdn.example.test/feed/typhoons/20261222/{digest}.json",
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            pf, "http_get_bytes", return_value=self._list_payload()
        ):
            layer, files, changed = pf.pack_typhoons_layer(now, existing, Path(tmp), False)
        self.assertFalse(changed)
        self.assertEqual([], files)
        self.assertEqual(existing, layer)


class HttpDownloadDeadlineTest(unittest.TestCase):
    def test_slow_trickle_download_hits_total_deadline(self):
        class SlowResponse:
            status_code = 200
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def iter_content(self, chunk_size=1):
                yield b"a" * 16
                yield b"b" * 16
        with mock.patch.object(pf.SESSION, "get", return_value=SlowResponse()), \
             mock.patch.object(pf.time, "monotonic", side_effect=[0.0, 0.2, 2.0]):
            with self.assertRaises(Exception):
                pf.http_get_bytes("https://example.test/slow", timeout=1)


class RadarStitchBudgetTest(unittest.TestCase):
    def test_exhausted_stitch_budget_returns_none_without_network(self):
        slot = {"zoom": 4, "xMin": 0, "xMax": 0, "yMin": 0, "yMax": 0}
        previous = pf._RADAR_STITCH_DEADLINE
        pf._RADAR_STITCH_DEADLINE = pf.time.monotonic() - 1
        try:
            with mock.patch.object(pf.SESSION, "get", side_effect=AssertionError("network call")):
                with mock.patch("requests.Session.get", side_effect=AssertionError("network call")):
                    out = pf.stitch_rainviewer_frame("https://example.test", "/v2/radar/0", slot)
            self.assertIsNone(out)
        finally:
            pf._RADAR_STITCH_DEADLINE = previous


class MrmsMidnightTest(unittest.TestCase):
    def test_early_utc_uses_previous_day_frames(self):
        now = datetime(2026, 12, 20, 0, 5, tzinfo=timezone.utc)
        keys = []
        for day, hhmm_list in [
            ("20261219", ["2350", "2340", "2330", "2320"]),
            ("20261220", ["0000"]),
        ]:
            for hhmm in hhmm_list:
                keys.append(f"<Key>CONUS/MergedReflectivityQCComposite_00.50/{day}/MRMS_MergedReflectivityQCComposite_00.50_{day}-{hhmm}00.grib2.gz</Key>")
        xml = "<ListBucketResult>" + "".join(keys) + "</ListBucketResult>"

        with mock.patch.object(pf, "http_get_bytes", return_value=xml.encode()):
            recent = pf.mrms_list_recent(now)
        self.assertEqual(4, len(recent))
        times = [datetime.fromtimestamp(ts, tz=timezone.utc) for ts, _ in recent]
        self.assertEqual(["2026-12-19T23:30", "2026-12-19T23:40", "2026-12-19T23:50", "2026-12-20T00:00"],
                         [t.strftime("%Y-%m-%dT%H:%M") for t in times])


if __name__ == "__main__":
    unittest.main()

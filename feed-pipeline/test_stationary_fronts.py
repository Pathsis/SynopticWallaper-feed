import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import pack_feed as pf
import stationary_fronts as sf

TESTDATA = Path(__file__).parent / "testdata"
# The stationary front as the Japan Meteorological Agency drew it for 8 June 2026, 00 UTC
OFFICIAL = np.array([(112.8, 25.2), (116, 27.0), (120, 27.7), (124, 28.5), (128, 30.0), (131, 30.6), (134, 30.2)])


def real_day(name):
    """NOAA GFS (public domain), 95-160 E and 12-48 N, half a degree apart."""
    z = np.load(TESTDATA / f"{name}.npz")

    def fields(when):
        return {"T": z[f"{when}_T"] / 100 + 200, "RH": z[f"{when}_RH"] / 2, "U": z[f"{when}_U"] / 10, "V": z[f"{when}_V"] / 10}

    return sf.find(95.0, 12.0, fields("now"), fields("before"), z["rain"] / 10)


class FindTest(unittest.TestCase):
    def test_the_meiyu_front_is_where_the_weather_service_drew_it(self):
        fronts = real_day("meiyu_20260608_00z")
        self.assertTrue(fronts)
        line = sf._dense(fronts[0])
        there = line[(line[:, 0] > 113) & (line[:, 0] < 131)]
        self.assertGreater(len(there), 25)
        off = sf._apart(there, sf._dense(OFFICIAL))
        self.assertLess(off.mean(), 100)
        self.assertLess(off.max(), 200)

    def test_typhoons_are_no_fronts(self):
        self.assertEqual([], real_day("typhoons_20260810_00z"))

    def test_nothing_west_of_where_it_could_be_checked(self):
        line = np.array([(98.0 + k, 27.0) for k in range(20)])
        self.assertGreaterEqual(sf.clip_west(line)[:, 0].min(), 105.0)
        self.assertIsNone(sf.clip_west(line[:9]))


class LayerTest(unittest.TestCase):
    JUNE = datetime(2026, 6, 20, 4, 30, tzinfo=timezone.utc)
    CYCLE = datetime(2026, 6, 20, 0, tzinfo=timezone.utc)

    def pack(self, now, existing=None, region="east-asia", force=False, cycle=CYCLE):
        self.asked = []

        def fields(c, fhr, wanted):
            self.asked.append((c, fhr, tuple(sorted(wanted.values()))))
            return {name: np.zeros((3, 3)) for name in wanted.values()}

        front = np.array([(100.0 + k, 27.0 + k / 10) for k in range(31)])
        with mock.patch.object(pf, "probe_latest_gfs_cycle", return_value=(cycle, "", "")), \
                mock.patch.object(pf, "http_head_ok", return_value=True), \
                mock.patch.object(pf, "fetch_fronts_fields", side_effect=fields), \
                mock.patch.object(pf.stationary_fronts, "find", return_value=[front]):
            return pf.pack_fronts_layer(now, existing, Path("."), force, region=region)

    def test_season(self):
        for month, day, inside in ((4, 30, False), (5, 1, True), (6, 20, True), (7, 20, True), (7, 21, False), (12, 26, False)):
            self.assertEqual(inside, pf.fronts_in_season(datetime(2026, month, day)), (month, day))

    def test_three_frames_each_compared_with_the_analysis_twelve_hours_before(self):
        layer, files, changed = self.pack(self.JUNE)
        self.assertTrue(changed)
        self.assertEqual([], files)
        self.assertEqual(["2026-06-20T00:00:00Z", "2026-06-20T06:00:00Z", "2026-06-20T12:00:00Z"], [f["validUtc"] for f in layer["frames"]])
        now_and_before = [a for a in self.asked if a[2] != ("rain",)]
        for (c, fhr, _), (before, zero, _) in zip(now_and_before[::2], now_and_before[1::2]):
            self.assertEqual(0, zero)
            self.assertEqual(timedelta(hours=12), c + timedelta(hours=fhr) - before)
        self.assertEqual([6, 12, 18], [a[1] for a in self.asked if a[2] == ("rain",)])
        points = [tuple(map(float, p.split(","))) for p in layer["frames"][0]["stationary"][0]["line"].split()]
        self.assertGreaterEqual(points[0][0], 105.0)
        self.assertEqual((130.0, 30.0), points[-1])

    def test_only_east_asia_and_only_a_new_cycle(self):
        self.assertEqual((None, [], False), self.pack(self.JUNE, region="europe"))
        layer, _, _ = self.pack(self.JUNE)
        self.assertEqual((layer, [], False), self.pack(self.JUNE, existing=layer))
        self.assertTrue(self.pack(self.JUNE, existing=layer, force=True)[2])

    def test_the_season_over_empties_the_layer_once(self):
        layer, _, _ = self.pack(self.JUNE)
        july = datetime(2026, 7, 21, 1, tzinfo=timezone.utc)
        empty, _, changed = self.pack(july, existing=layer)
        self.assertTrue(changed)
        self.assertEqual([], empty["frames"])
        self.assertEqual((empty, [], False), self.pack(july, existing=empty))
        self.assertEqual((None, [], False), self.pack(datetime(2026, 12, 26, tzinfo=timezone.utc)))

    def test_the_rain_of_the_right_six_hours_is_read(self):
        idx = "\n".join([
            "1:0:d=2026062000:TMP:850 mb:12 hour fcst:",
            "2:100:d=2026062000:APCP:surface:0-12 hour acc fcst:",
            "3:200:d=2026062000:APCP:surface:6-12 hour acc fcst:",
            "4:300:d=2026062000:RH:2 m above ground:12 hour fcst:",
        ]).encode()
        ranges = []

        def get(url, byte_range=None, timeout=0):
            if url.endswith(".idx"):
                return idx
            ranges.append(byte_range)
            return b""

        world = (np.zeros((361, 720), np.float32), 90.0, 0.0, 0.5, 0.5, 720, 361)
        with mock.patch.object(pf, "http_get_bytes", side_effect=get), mock.patch.object(pf, "decode_grib2_message", return_value=world):
            fields = pf.fetch_fronts_fields(self.CYCLE, 12, {"APCP:surface:6-12 hour acc fcst": "rain"})
            self.assertEqual([(200, 299)], ranges)
            self.assertEqual((121, 181), fields["rain"].shape)
            with self.assertRaises(RuntimeError):
                pf.fetch_fronts_fields(self.CYCLE, 12, {"RH:850 mb": "RH"})

    def test_a_layer_without_files_passes_through_the_manifest(self):
        layer, _, _ = self.pack(self.JUNE)
        manifest = {"layers": {"fronts": layer, "gfs": {"frames": [{"file": "gfs/a.png"}]}}}
        self.assertEqual({"gfs/a.png"}, pf._manifest_referenced_files(manifest))
        self.assertEqual(layer, pf.apply_asset_base(manifest, "https://cdn.example")["layers"]["fronts"])
        remote = {"layers": {"gfs": {"version": "new"}, "typhoons": {"version": "t"}}}
        merged = pf.merge_manifest_for_upload(manifest, remote, {"kind": "region", "layer_keys": ["fronts"]})
        self.assertEqual({"gfs": {"version": "new"}, "typhoons": {"version": "t"}, "fronts": layer}, merged["layers"])


if __name__ == "__main__":
    unittest.main()

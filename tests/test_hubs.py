import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Config  # noqa: E402
from app.geo import corridor_keep, haversine_km  # noqa: E402
from app.hubs import (  # noqa: E402
    default_hub_specs,
    eligible_city_names,
    resolve_selected_hubs,
)
from app.station import StationIndex  # noqa: E402


def build_real_index():
    stations = [
        ("上海", "SHH", "上海"),
        ("上海虹桥", "AOH", "上海"),
        ("信阳", "XUN", "信阳"),
        ("潢川", "KCN", "信阳"),
        ("南京", "NJH", "南京"),
        ("南京南", "NKH", "南京"),
        ("北京", "BJP", "北京"),
        ("南昌", "NCH", "南昌"),
        ("杭州", "HZH", "杭州"),
    ]
    by_city, by_code = {}, {}
    for name, code, city in stations:
        st = {"name": name, "code": code, "city": city, "city_code": city}
        by_city.setdefault(city, []).append(st)
        by_code[code] = st
    return StationIndex(by_city, by_code)


class FakeCrawler:
    def __init__(self, entries=None, error=None):
        self.entries = entries or []
        self.error = error
        self.calls = []

    def fetch_official_candidates(self, from_code, to_code, day):
        self.calls.append((from_code, to_code, day))
        if self.error is not None:
            raise self.error
        return list(self.entries)


class TestGeo(unittest.TestCase):
    def test_haversine_known_distance(self):
        # 上海 -> 北京 直线距离约 1067 km
        d = haversine_km((31.2304, 121.4737), (39.9042, 116.4074))
        self.assertAlmostEqual(d, 1067, delta=30)

    def test_corridor_keeps_reasonable_hubs_and_prunes_far_cities(self):
        hubs = ["南京", "合肥", "武汉", "北京", "哈尔滨", "乌鲁木齐"]
        kept = corridor_keep("上海", "信阳", hubs, detour_ratio=1.5, margin_km=150.0)
        self.assertIn("南京", kept)
        self.assertIn("合肥", kept)
        self.assertIn("武汉", kept)
        self.assertNotIn("北京", kept)
        self.assertNotIn("哈尔滨", kept)
        self.assertNotIn("乌鲁木齐", kept)

    def test_corridor_missing_coords_keeps_safely(self):
        hubs = ["南京", "不存在市"]
        self.assertEqual(corridor_keep("不存在A", "上海", hubs), hubs)
        self.assertEqual(corridor_keep("上海", "信阳", hubs), ["南京", "不存在市"])


class TestHubSelection(unittest.TestCase):
    def setUp(self):
        self.index = build_real_index()
        self.place_a = self.index.resolve("上海站")
        self.place_b = self.index.resolve("潢川站")

    def test_eligible_cities_exclude_city_inputs_only(self):
        # 车站输入不排除所属城市，6 个城市都可作为候选
        self.assertEqual(len(eligible_city_names(self.index, self.place_a, self.place_b)), 6)
        city_a = self.index.resolve("上海")
        city_b = self.index.resolve("信阳")
        self.assertNotIn("上海", eligible_city_names(self.index, city_a, city_b))
        self.assertNotIn("信阳", eligible_city_names(self.index, city_a, city_b))

    def test_resolve_selected_hubs_city_and_station(self):
        specs, unknown = resolve_selected_hubs(self.index, ["南京", "南京南", "南京站"])
        self.assertEqual(unknown, [])
        # 选择城市后同城具体车站被聚合覆盖
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].key, "city:南京")
        self.assertEqual(specs[0].kind, "city")
        self.assertEqual(specs[0].place["allowed_codes"], {"NJH", "NKH"})

        specs, unknown = resolve_selected_hubs(self.index, ["南京南", "南京站"])
        self.assertEqual(unknown, [])
        self.assertEqual({s.key for s in specs}, {"station:NKH", "station:NJH"})
        for spec in specs:
            self.assertEqual(spec.kind, "station")
            self.assertEqual(spec.city, "南京")
            self.assertEqual(len(spec.place["allowed_codes"]), 1)

    def test_resolve_station_token_disambiguation(self):
        specs, _ = resolve_selected_hubs(self.index, ["上海站", "上海火车站", "上海虹桥"])
        self.assertTrue(all(s.kind == "station" for s in specs))
        self.assertEqual({s.key for s in specs}, {"station:SHH", "station:AOH"})

    def test_unknown_tokens(self):
        specs, unknown = resolve_selected_hubs(self.index, ["南京", "不存在市", "不存在站"])
        self.assertEqual([s.key for s in specs], ["city:南京"])
        self.assertEqual(unknown, ["不存在市", "不存在站"])

    def test_prefixed_tokens_are_unambiguous(self):
        specs, unknown = resolve_selected_hubs(
            self.index, ["city:南京", "station:HZH", "station:NKH"]
        )
        self.assertEqual(unknown, [])
        # 城市聚合覆盖同城具体车站；station:HZH 是杭州站而非杭州城市
        self.assertEqual([s.key for s in specs], ["city:南京", "station:HZH"])
        self.assertEqual(specs[0].kind, "city")
        self.assertEqual(specs[0].place["allowed_codes"], {"NJH", "NKH"})
        self.assertEqual(specs[1].name, "杭州")
        self.assertEqual(specs[1].city, "杭州")
        self.assertEqual(specs[1].kind, "station")
        self.assertEqual(specs[1].place["allowed_codes"], {"HZH"})

        specs, unknown = resolve_selected_hubs(
            self.index, ["station:UNKNOWN", "city:不存在市", "station:NKH"]
        )
        self.assertEqual([s.key for s in specs], ["station:NKH"])
        self.assertEqual(unknown, ["station:UNKNOWN", "city:不存在市"])

    def test_default_hubs_use_official_cities_aggregated(self):
        config = Config(data_dir=Path("."), official_hubs_enabled=True)
        crawler = FakeCrawler(
            entries=[
                {"code": "NKH", "name": "南京南"},
                {"code": "HZH", "name": "杭州"},
                {"code": "BJP", "name": "北京"},
                {"code": "NKH", "name": "南京南"},
                {"code": "SHH", "name": "上海"},
                {"code": "XXX", "name": "不存在站"},
            ]
        )
        specs, meta = default_hub_specs(
            self.index, self.place_a, self.place_b, "2026-12-16", crawler, config
        )
        self.assertEqual(len(crawler.calls), 1)
        self.assertEqual(
            [s.key for s in specs],
            ["city:南京", "city:杭州", "city:北京"],
        )
        expected_official_stations = {
            "city:南京": ("南京南",),
            "city:杭州": ("杭州",),
            "city:北京": ("北京",),
        }
        for spec in specs:
            self.assertEqual(spec.kind, "city")
            self.assertEqual(spec.source, "official")
            self.assertEqual(spec.official_stations, expected_official_stations[spec.key])
        self.assertEqual(specs[0].place["allowed_codes"], {"NJH", "NKH"})
        self.assertEqual(meta["candidate_source"], "official")
        self.assertEqual(meta["official_count"], 3)
        self.assertEqual(meta["official_station_count"], 3)
        self.assertEqual(meta["corridor_count"], 0)
        self.assertEqual(meta["total_candidates"], 6)
        self.assertFalse(meta["fallback"])
        self.assertFalse(meta["coord_missing"])
        self.assertIsNone(meta["official_error"])

    def test_official_stations_same_city_merge_into_one_candidate(self):
        config = Config(data_dir=Path("."), official_hubs_enabled=True)
        crawler = FakeCrawler(
            entries=[
                {"code": "NKH", "name": "南京南"},
                {"code": "NJH", "name": "南京"},
            ]
        )
        specs, meta = default_hub_specs(
            self.index, self.place_a, self.place_b, "2026-12-16", crawler, config
        )
        self.assertEqual([s.key for s in specs], ["city:南京"])
        self.assertEqual(specs[0].kind, "city")
        self.assertEqual(specs[0].official_stations, ("南京南", "南京"))
        self.assertEqual(specs[0].place["allowed_codes"], {"NJH", "NKH"})
        self.assertEqual(meta["official_count"], 1)
        self.assertEqual(meta["official_station_count"], 2)

    def test_default_hubs_official_failure_degrades_to_corridor(self):
        config = Config(data_dir=Path("."), official_hubs_enabled=True)
        crawler = FakeCrawler(error=RuntimeError("官方接口失败"))
        specs, meta = default_hub_specs(
            self.index, self.place_a, self.place_b, "2026-12-16", crawler, config
        )
        keys = [s.key for s in specs]
        self.assertIn("city:南京", keys)
        self.assertNotIn("city:北京", keys)
        self.assertTrue(all(s.kind == "city" and s.source == "corridor" for s in specs))
        self.assertEqual(meta["candidate_source"], "corridor_fallback")
        self.assertTrue(meta["fallback"])
        self.assertEqual(meta["official_count"], 0)
        self.assertEqual(meta["official_station_count"], 0)
        self.assertGreater(meta["corridor_count"], 0)
        self.assertIn("官方接口失败", meta["official_error"])

    def test_default_hubs_official_disabled(self):
        config = Config(data_dir=Path("."), official_hubs_enabled=False)
        crawler = FakeCrawler(entries=[{"code": "BJP", "name": "北京"}])
        specs, meta = default_hub_specs(
            self.index, self.place_a, self.place_b, "2026-12-16", crawler, config
        )
        self.assertEqual(crawler.calls, [])
        self.assertNotIn("city:北京", [s.key for s in specs])
        self.assertTrue(meta["fallback"])
        self.assertEqual(meta["candidate_source"], "corridor_fallback")
        self.assertIsNone(meta["official_error"])

    def test_default_hubs_empty_official_degrades_to_corridor(self):
        config = Config(data_dir=Path("."), official_hubs_enabled=True)
        crawler = FakeCrawler(entries=[])
        specs, meta = default_hub_specs(
            self.index, self.place_a, self.place_b, "2026-12-16", crawler, config
        )
        self.assertTrue(specs)
        self.assertTrue(meta["fallback"])
        self.assertEqual(meta["candidate_source"], "corridor_fallback")


if __name__ == "__main__":
    unittest.main()

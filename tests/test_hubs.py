import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Config  # noqa: E402
from app.geo import corridor_keep, haversine_km  # noqa: E402
from app.hubs import (  # noqa: E402
    eligible_city_names,
    resolve_selected_hubs,
    smart_hub_cities,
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

    def test_smart_hubs_corridor_plus_official(self):
        config = Config(
            data_dir=Path("."),
            corridor_detour_ratio=1.5,
            corridor_margin_km=150.0,
            official_hubs_enabled=True,
        )
        crawler = FakeCrawler(
            entries=[
                {"code": "BJP", "name": "北京"},
                {"code": "NCH", "name": "南昌"},
            ]
        )
        hubs, meta = smart_hub_cities(
            self.index, self.place_a, self.place_b, "2026-12-16", crawler, config
        )
        self.assertEqual(len(crawler.calls), 1)
        # 走廊保留南京/南昌/杭州，官方补充北京
        self.assertIn("南京", hubs)
        self.assertIn("南昌", hubs)
        self.assertIn("北京", hubs)
        self.assertEqual(meta["official_added"], 1)
        self.assertEqual(meta["total_candidates"], 6)
        self.assertFalse(meta["coord_missing"])
        self.assertIsNone(meta["official_error"])

    def test_smart_hubs_official_failure_degrades_to_corridor(self):
        config = Config(data_dir=Path("."), official_hubs_enabled=True)
        crawler = FakeCrawler(error=RuntimeError("官方接口失败"))
        hubs, meta = smart_hub_cities(
            self.index, self.place_a, self.place_b, "2026-12-16", crawler, config
        )
        self.assertIn("南京", hubs)
        self.assertNotIn("北京", hubs)
        self.assertEqual(meta["official_added"], 0)
        self.assertIn("官方接口失败", meta["official_error"])

    def test_smart_hubs_official_disabled(self):
        config = Config(data_dir=Path("."), official_hubs_enabled=False)
        crawler = FakeCrawler(entries=[{"code": "BJP", "name": "北京"}])
        hubs, meta = smart_hub_cities(
            self.index, self.place_a, self.place_b, "2026-12-16", crawler, config
        )
        self.assertEqual(crawler.calls, [])
        self.assertNotIn("北京", hubs)
        self.assertIsNone(meta["official_error"])


if __name__ == "__main__":
    unittest.main()

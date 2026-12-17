import sqlite3
import sys
import tempfile
import time
import unittest
from argparse import Namespace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Config  # noqa: E402
from app.crawler import RateLimitError  # noqa: E402
from app.db import Database  # noqa: E402
from app.search import SearchError, SearchParams, _adaptive_profile, search_transfers  # noqa: E402
from app.station import StationIndex  # noqa: E402
from app.stitch import plan_price  # noqa: E402

DAY = "2026-12-16"

STATIONS = [
    {"name": "甲", "code": "AAA", "city": "甲市", "city_code": "jia"},
    {"name": "甲东", "code": "AAB", "city": "甲市", "city_code": "jia"},
    {"name": "中", "code": "HHA", "city": "中市", "city_code": "zhong"},
    {"name": "中东", "code": "HHB", "city": "中市", "city_code": "zhong"},
    {"name": "乙", "code": "BBB", "city": "乙市", "city_code": "yi"},
    {"name": "丙", "code": "CCC", "city": "丙市", "city_code": "bing"},
]


def build_index():
    by_city, by_code = {}, {}
    for st in STATIONS:
        by_city.setdefault(st["city"], []).append(st)
        by_code[st["code"]] = st
    return StationIndex(by_city, by_code)


def mk_leg(
    train_no,
    train_code,
    from_code,
    to_code,
    from_city,
    to_city,
    from_station,
    to_station,
    dep,
    arr,
):
    dep_dt = datetime.strptime(dep, "%Y-%m-%d %H:%M")
    arr_dt = datetime.strptime(arr, "%Y-%m-%d %H:%M")
    return {
        "train_no": train_no,
        "train_code": train_code,
        "from_code": from_code,
        "to_code": to_code,
        "from_city": from_city,
        "to_city": to_city,
        "from_station": from_station,
        "to_station": to_station,
        "dep_date": dep[:10],
        "depart_date": dep[:10],
        "arrive_date": arr[:10],
        "depart_time": dep[11:],
        "arrive_time": arr[11:],
        "dep": dep,
        "arr": arr,
        "duration_min": int((arr_dt - dep_dt).total_seconds() // 60),
        "tickets": {"二等座": "有"},
        "seat_types": "O",
        "from_station_no": "01",
        "to_station_no": "02",
        "can_buy": "Y",
    }


class FakeCrawler:
    def __init__(
        self,
        legs_map=None,
        price_map=None,
        leg_errors=None,
        price_errors=None,
        official_candidates=None,
        official_error=None,
    ):
        self.calls = []
        self.price_calls = []
        self.official_calls = []
        self.legs_map = dict(legs_map or {})
        self.price_map = dict(price_map or {})
        self.leg_errors = dict(leg_errors or {})
        self.price_errors = dict(price_errors or {})
        self.official_candidates = list(official_candidates or [])
        self.official_error = official_error

    def fetch_official_candidates(self, from_code, to_code, day):
        self.official_calls.append((from_code, to_code, day))
        if self.official_error is not None:
            raise self.official_error
        return list(self.official_candidates)

    def query_raw_legs(self, frm_code, to_code, day):
        key = (frm_code, to_code, day)
        self.calls.append(key)
        exc = self.leg_errors.get(key)
        if exc is not None:
            raise exc
        return list(self.legs_map.get(key, []))

    def fetch_price(self, leg):
        self.price_calls.append(leg["train_no"])
        exc = self.price_errors.get(leg["train_no"])
        if exc is not None:
            raise exc
        return dict(self.price_map.get(leg["train_no"], {}))


# 合成车次
L1 = mk_leg("T1", "D1", "AAA", "HHA", "甲市", "中市", "甲", "中", "2026-12-16 08:00", "2026-12-16 10:00")
L2 = mk_leg("T2", "D2", "HHA", "BBB", "中市", "乙市", "中", "乙", "2026-12-16 10:20", "2026-12-16 12:00")
DIRECT = mk_leg("T0", "D0", "AAA", "BBB", "甲市", "乙市", "甲", "乙", "2026-12-16 07:00", "2026-12-16 09:00")
DIRECT_NOISE = mk_leg(
    "N0", "D9", "AAB", "BBB", "甲市", "乙市", "甲东", "乙", "2026-12-16 07:10", "2026-12-16 09:10"
)
L1_STATION_NOISE = mk_leg(
    "N1", "N1", "AAB", "HHA", "甲市", "中市", "甲东", "中", "2026-12-16 07:00", "2026-12-16 09:00"
)
L1_BING = mk_leg("T11", "D11", "AAA", "CCC", "甲市", "丙市", "甲", "丙", "2026-12-16 08:00", "2026-12-16 09:00")
L2_BING = mk_leg("T12", "D12", "CCC", "BBB", "丙市", "乙市", "丙", "乙", "2026-12-16 09:30", "2026-12-16 11:00")


class SearchTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.index = build_index()
        self.config = Config(
            data_dir=self.tmp_path,
            db_path=self.tmp_path / "test.db",
            leg_cache_ttl_hours=12.0,
            price_cache_ttl_minutes=10.0,
            max_online_requests_per_search=800,
        )
        self.db = Database(self.config.db_path)
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def seed_full_route(self):
        self.db.put_legs("AAA", "BBB", DAY, [DIRECT, DIRECT_NOISE])
        self.db.put_legs("AAA", "HHA", DAY, [L1])
        self.db.put_legs("AAA", "CCC", DAY, [])
        self.db.put_legs("HHA", "BBB", DAY, [L2])

    def params(self, **overrides):
        data = dict(city_a="甲市", city_b="乙市", date=DAY, price=False)
        data.update(overrides)
        return SearchParams(**data)

    def test_all_cached_no_network_and_stitch_correct(self):
        self.seed_full_route()
        crawler = FakeCrawler()
        result = search_transfers(self.index, crawler, self.db, self.params(), self.config)

        self.assertEqual(crawler.calls, [])
        self.assertEqual(crawler.price_calls, [])
        summary = result["summary"]
        self.assertEqual(summary["cache_hits"], 4)
        self.assertEqual(summary["network_fetches"], 0)
        self.assertFalse(summary["partial"])
        self.assertEqual(summary["missing_pairs_total"], 0)
        self.assertFalse(summary["rate_limited"])
        self.assertEqual(summary["from_kind"], "city")
        self.assertEqual(summary["to_kind"], "city")
        self.assertEqual(summary["direct_count"], 2)
        self.assertEqual(summary["transfer_plan_count"], 1)
        self.assertEqual(summary["same_station_count"], 1)
        self.assertEqual(summary["same_city_count"], 0)

        plan = result["plans"][0]
        self.assertEqual(plan["kind"], "同站换乘")
        self.assertEqual(plan["transfer_city"], "中市")
        self.assertEqual([l["train_code"] for l in plan["legs"]], ["D1", "D2"])
        self.assertEqual(result["same_train_plans"], [])

    def test_missing_pairs_are_fetched_and_cached(self):
        self.db.put_legs("AAA", "BBB", DAY, [])
        self.db.put_legs("AAA", "HHA", DAY, [L1])
        crawler = FakeCrawler(
            legs_map={
                ("AAA", "CCC", DAY): [L1_BING],
                ("CCC", "BBB", DAY): [L2_BING],
                ("HHA", "BBB", DAY): [L2],
            }
        )
        result = search_transfers(self.index, crawler, self.db, self.params(), self.config)
        summary = result["summary"]

        self.assertEqual(
            set(crawler.calls),
            {("AAA", "CCC", DAY), ("CCC", "BBB", DAY), ("HHA", "BBB", DAY)},
        )
        self.assertEqual(len(crawler.calls), 3)
        self.assertEqual(summary["cache_hits"], 2)  # 直达 + 甲->中
        self.assertEqual(summary["network_fetches"], 3)
        self.assertFalse(summary["partial"])
        self.assertFalse(summary["rate_limited"])
        self.assertEqual(summary["transfer_plan_count"], 2)
        self.assertEqual({p["transfer_city"] for p in result["plans"]}, {"中市", "丙市"})

        # 抓取结果立即写入 leg_cache
        self.assertEqual(self.db.get_legs("CCC", "BBB", DAY, 12), [L2_BING])
        self.assertEqual(self.db.get_legs("HHA", "BBB", DAY, 12), [L2])

    def test_rate_limit_returns_partial_with_cached_plans(self):
        self.db.put_legs("AAA", "BBB", DAY, [])
        self.db.put_legs("AAA", "HHA", DAY, [L1])
        self.db.put_legs("HHA", "BBB", DAY, [L2])
        crawler = FakeCrawler(leg_errors={("AAA", "CCC", DAY): RateLimitError("12306 返回错误页")})
        result = search_transfers(self.index, crawler, self.db, self.params(), self.config)
        summary = result["summary"]

        # 遇到限流后停止后续抓取
        self.assertEqual(crawler.calls, [("AAA", "CCC", DAY)])
        self.assertEqual(summary["cache_hits"], 3)
        self.assertEqual(summary["network_fetches"], 0)
        self.assertTrue(summary["partial"])
        self.assertTrue(summary["rate_limited"])
        self.assertEqual(summary["missing_pairs_total"], 1)
        missing = summary["missing_pairs"][0]
        self.assertEqual(missing["phase"], "A->H")
        self.assertEqual(missing["hub"], "丙市")
        self.assertEqual(missing["date"], DAY)
        self.assertEqual(missing["reason"], "rate_limited")
        # 已缓存的方案仍可用
        self.assertEqual(len(result["plans"]), 1)
        self.assertEqual(result["plans"][0]["transfer_city"], "中市")

    def test_total_failure_raises_readable_error(self):
        crawler = FakeCrawler(
            leg_errors={
                ("AAA", "BBB", DAY): RateLimitError("12306 限流保护中"),
            }
        )
        with self.assertRaises(SearchError) as cm:
            search_transfers(self.index, crawler, self.db, self.params(), self.config)
        self.assertIn("未获得任何可用数据", str(cm.exception))
        # 熔断/限流后不再继续发请求
        self.assertEqual(crawler.calls, [("AAA", "BBB", DAY)])

    def test_budget_limit_degrades_to_partial(self):
        config = Config(
            data_dir=self.tmp_path,
            db_path=self.tmp_path / "budget.db",
            max_online_requests_per_search=1,
        )
        db = Database(config.db_path)
        db.init()
        crawler = FakeCrawler()  # 所有键返回空列表
        try:
            result = search_transfers(self.index, crawler, db, self.params(), config)
        finally:
            db.close()
        summary = result["summary"]
        self.assertEqual(len(crawler.calls), 1)  # 仅直达消耗 1 次额度
        self.assertTrue(summary["partial"])
        self.assertEqual(summary["missing_pairs_total"], 2)
        self.assertEqual({m["reason"] for m in summary["missing_pairs"]}, {"budget"})
        self.assertEqual(summary["network_fetches"], 1)

    def test_zero_budget_without_cache_raises(self):
        config = Config(
            data_dir=self.tmp_path,
            db_path=self.tmp_path / "budget0.db",
            max_online_requests_per_search=0,
        )
        db = Database(config.db_path)
        db.init()
        crawler = FakeCrawler()
        try:
            with self.assertRaises(SearchError) as cm:
                search_transfers(self.index, crawler, db, self.params(), config)
        finally:
            db.close()
        self.assertIn("在线抓取已达上限", str(cm.exception))
        self.assertEqual(crawler.calls, [])

    def test_price_cache_and_fetch(self):
        self.seed_full_route()
        self.db.put_price("T1", "01", "02", "O", DAY, {"二等座": 100.0, "一等座": 160.0})
        crawler = FakeCrawler(price_map={"T2": {"二等座": 50.0, "一等座": 80.0}})
        result = search_transfers(
            self.index, crawler, self.db, self.params(price=True, price_top=30), self.config
        )
        summary = result["summary"]
        self.assertEqual(crawler.price_calls, ["T2"])
        self.assertEqual(summary["price_cache_hits"], 1)
        self.assertEqual(summary["price_fetches"], 1)
        plan = result["plans"][0]
        self.assertEqual(plan_price(plan, "二等座"), 150.0)
        self.assertEqual(plan_price(plan, "一等座"), 240.0)
        self.assertEqual(self.db.get_legs("AAA", "BBB", DAY, 12)[0]["train_no"], "T0")
        self.assertEqual(
            self.db.get_price("T2", "01", "02", "O", DAY, 10),
            {"二等座": 50.0, "一等座": 80.0},
        )

    def test_price_failure_does_not_break_plans(self):
        self.seed_full_route()
        self.db.put_price("T1", "01", "02", "O", DAY, {"二等座": 100.0})
        crawler = FakeCrawler(price_errors={"T2": RuntimeError("price boom")})
        result = search_transfers(
            self.index, crawler, self.db, self.params(price=True, price_top=30), self.config
        )
        self.assertEqual(len(result["plans"]), 1)
        plan = result["plans"][0]
        self.assertIsNone(plan_price(plan, "二等座"))
        self.assertTrue(any(e["phase"] == "price" for e in result["summary"]["errors"]))
        self.assertEqual(result["summary"]["price_fetches"], 0)

    def test_station_input_filters_noise_legs(self):
        self.db.put_legs("AAA", "BBB", DAY, [DIRECT, DIRECT_NOISE])
        self.db.put_legs("AAA", "HHA", DAY, [L1, L1_STATION_NOISE])
        self.db.put_legs("HHA", "BBB", DAY, [L2])
        crawler = FakeCrawler()
        result = search_transfers(
            self.index,
            crawler,
            self.db,
            self.params(city_a="甲站", city_b="乙站", hubs="中市", hubs_mode="selected"),
            self.config,
        )
        summary = result["summary"]
        self.assertEqual(crawler.calls, [])
        self.assertEqual(summary["from_kind"], "station")
        self.assertEqual(summary["to_kind"], "station")
        self.assertEqual(summary["cache_hits"], 3)
        self.assertEqual([leg["train_code"] for leg in result["direct"]], ["D0"])
        self.assertEqual(len(result["plans"]), 1)
        first_leg = result["plans"][0]["legs"][0]
        self.assertEqual(first_leg["from_code"], "AAA")
        self.assertEqual(first_leg["from_station"], "甲")

    def test_station_hub_selects_only_that_station(self):
        l1_other = mk_leg(
            "T7", "D7", "AAA", "HHB", "甲市", "中市", "甲", "中东", "2026-12-16 08:05", "2026-12-16 10:05"
        )
        l2_other = mk_leg(
            "T8", "D8", "HHB", "BBB", "中市", "乙市", "中东", "乙", "2026-12-16 10:30", "2026-12-16 12:10"
        )
        self.db.put_legs("AAA", "BBB", DAY, [])
        self.db.put_legs("AAA", "HHA", DAY, [L1, l1_other])
        self.db.put_legs("HHA", "BBB", DAY, [L2, l2_other])
        crawler = FakeCrawler()
        result = search_transfers(
            self.index,
            crawler,
            self.db,
            self.params(city_a="甲市", city_b="乙市", hubs="中", hubs_mode="selected"),
            self.config,
        )
        summary = result["summary"]
        self.assertEqual(crawler.calls, [])
        self.assertEqual(summary["hub_mode"], "selected")
        self.assertEqual(summary["hub_cities_queried"], 1)
        self.assertEqual(len(result["plans"]), 1)
        self.assertEqual(result["plans"][0]["transfer_city"], "中市")
        self.assertEqual(result["plans"][0]["transfer_out"], "中")
        self.assertEqual(result["plans"][0]["transfer_in"], "中")

    def test_city_then_station_hub_selection_uses_city_once(self):
        self.seed_full_route()
        crawler = FakeCrawler()
        result = search_transfers(
            self.index,
            crawler,
            self.db,
            self.params(city_a="甲市", city_b="乙市", hubs="中市,中站", hubs_mode="selected"),
            self.config,
        )
        self.assertEqual(crawler.calls, [])
        self.assertEqual(result["summary"]["hub_cities_queried"], 1)
        self.assertEqual(result["summary"]["hub_mode"], "selected")
        self.assertEqual(len(result["plans"]), 1)

    def test_prefixed_station_hub_token_selects_station(self):
        self.db.put_legs("AAA", "BBB", DAY, [])
        self.db.put_legs("AAA", "HHA", DAY, [L1])
        self.db.put_legs("HHA", "BBB", DAY, [L2])
        crawler = FakeCrawler()
        result = search_transfers(
            self.index,
            crawler,
            self.db,
            self.params(
                city_a="甲市", city_b="乙市", hubs=["station:HHA"], hubs_mode="selected"
            ),
            self.config,
        )
        summary = result["summary"]
        self.assertEqual(crawler.calls, [])
        self.assertEqual(summary["hub_mode"], "selected")
        self.assertEqual(summary["hub_cities_queried"], 1)
        self.assertEqual(len(result["plans"]), 1)
        self.assertEqual(result["plans"][0]["transfer_out"], "中")

    def test_default_hubs_use_official_station_candidates(self):
        self.db.put_legs("AAA", "BBB", DAY, [])
        self.db.put_legs("AAA", "HHA", DAY, [L1])
        self.db.put_legs("HHA", "BBB", DAY, [L2])
        crawler = FakeCrawler(official_candidates=[{"code": "HHA", "name": "中"}])
        result = search_transfers(
            self.index, crawler, self.db, self.params(city_a="甲市", city_b="乙市"), self.config
        )
        summary = result["summary"]
        self.assertEqual(crawler.official_calls, [("AAA", "BBB", DAY)])
        self.assertEqual(crawler.calls, [])
        self.assertEqual(summary["hub_mode"], "official")
        self.assertEqual(summary["hub_candidate_source"], "official")
        self.assertEqual(summary["hub_official_count"], 1)
        self.assertEqual(summary["hub_official_station_count"], 1)
        self.assertEqual(summary["hub_cities_queried"], 1)
        self.assertFalse(summary["hub_fallback"])
        self.assertEqual(len(result["plans"]), 1)
        self.assertEqual(result["plans"][0]["transfer_out"], "中")

    def test_default_hubs_official_failure_falls_back_to_corridor(self):
        self.seed_full_route()
        crawler = FakeCrawler(official_error=RuntimeError("官方接口失败"))
        result = search_transfers(
            self.index, crawler, self.db, self.params(city_a="甲市", city_b="乙市"), self.config
        )
        summary = result["summary"]
        self.assertEqual(crawler.official_calls, [("AAA", "BBB", DAY)])
        self.assertEqual(summary["hub_mode"], "official")
        self.assertEqual(summary["hub_candidate_source"], "corridor_fallback")
        self.assertTrue(summary["hub_fallback"])
        self.assertEqual(summary["hub_official_count"], 0)
        self.assertGreater(summary["hub_corridor_count"], 0)
        self.assertIn("官方接口失败", summary["hub_official_error"])
        self.assertEqual(len(result["plans"]), 1)

    def test_expired_leg_cache_triggers_refetch(self):
        self.seed_full_route()
        old = time.time() - 20 * 3600
        conn = sqlite3.connect(self.db.path)
        try:
            with conn:
                conn.execute(
                    "UPDATE leg_cache SET fetched_at = ? WHERE from_code = 'AAA' AND to_code = 'HHA'",
                    (old,),
                )
        finally:
            conn.close()
        self.assertIsNone(self.db.get_legs("AAA", "HHA", DAY, 12))
        # 旧的 stage2 依赖 L1，仍可用；只补抓过期的 A->H
        self.db.put_legs("HHA", "BBB", DAY, [L2])
        crawler = FakeCrawler(legs_map={("AAA", "HHA", DAY): [L1]})
        result = search_transfers(self.index, crawler, self.db, self.params(), self.config)
        summary = result["summary"]
        self.assertEqual(crawler.calls, [("AAA", "HHA", DAY)])
        self.assertEqual(summary["network_fetches"], 1)
        self.assertEqual(summary["cache_hits"], 3)
        self.assertEqual(summary["transfer_plan_count"], 1)

    def test_unknown_hub_raises_before_network(self):
        crawler = FakeCrawler()
        with self.assertRaises(SearchError):
            search_transfers(
                self.index, crawler, self.db, self.params(hubs="不存在市"), self.config
            )
        self.assertEqual(crawler.calls, [])

    def test_unknown_place_and_same_place(self):
        crawler = FakeCrawler()
        with self.assertRaises(SearchError):
            search_transfers(
                self.index,
                crawler,
                self.db,
                SearchParams(city_a="不存在", city_b="乙市", date=DAY, price=False),
                self.config,
            )
        with self.assertRaises(SearchError):
            search_transfers(
                self.index,
                crawler,
                self.db,
                SearchParams(city_a="甲站", city_b="甲", date=DAY, price=False),
                self.config,
            )

    def test_adaptive_profile_by_hub_count(self):
        small = _adaptive_profile(self.config, 3)
        self.assertEqual(small["tier"], "small")
        self.assertEqual(small["workers"], 4)
        self.assertAlmostEqual(small["start_rate"], 6.0)
        self.assertEqual(small["recover_interval"], 20)
        self.assertAlmostEqual(small["recover_step"], 0.5)

        medium = _adaptive_profile(self.config, 10)
        self.assertEqual(medium["tier"], "medium")
        self.assertEqual(medium["workers"], 4)
        self.assertAlmostEqual(medium["start_rate"], 5.0)

        large = _adaptive_profile(self.config, 30)
        self.assertEqual(large["tier"], "large")
        self.assertEqual(large["workers"], 3)
        self.assertAlmostEqual(large["start_rate"], 4.0)
        self.assertAlmostEqual(large["min_rate"], 1.5)

        fixed_cfg = Config(
            data_dir=self.tmp_path,
            db_path=self.tmp_path / "fixed.db",
            adaptive_rate_enabled=False,
            rate_per_sec=2.0,
        )
        fixed = _adaptive_profile(fixed_cfg, 30)
        self.assertEqual(fixed["tier"], "fixed")
        self.assertEqual(fixed["workers"], 1)
        self.assertAlmostEqual(fixed["start_rate"], 2.0)
        self.assertEqual(fixed["recover_interval"], 0)
        self.assertAlmostEqual(fixed["recover_step"], 0.0)

    def test_clear_all_caches(self):
        self.db.put_legs("AAA", "BBB", DAY, [])
        self.db.put_price("T1", "01", "02", "O", DAY, {"二等座": {"price": "10"}})
        self.assertIsNotNone(self.db.get_legs("AAA", "BBB", DAY, 12))
        self.assertIsNotNone(self.db.get_price("T1", "01", "02", "O", DAY, 10))

        counts = self.db.clear_caches()
        self.assertEqual(counts["leg_cache_entries"], 1)
        self.assertEqual(counts["price_cache_entries"], 1)
        self.assertIsNone(self.db.get_legs("AAA", "BBB", DAY, 12))
        self.assertIsNone(self.db.get_price("T1", "01", "02", "O", DAY, 10))

    def test_params_from_dict_and_namespace(self):
        sp = SearchParams.from_dict(
            {"from": "甲市", "to": "乙市", "date": DAY, "no_price": True, "hubs": ["中市"]}
        )
        self.assertEqual(sp.city_a, "甲市")
        self.assertEqual(sp.city_b, "乙市")
        self.assertFalse(sp.price)
        self.assertEqual(sp.hubs, "中市")

        ns = Namespace(
            city_a="甲市",
            city_b="乙市",
            date=DAY,
            min_same=20,
            min_cross=90,
            max_wait=600,
            sort="wait",
            seat="一等座",
            price_top=10,
            no_price=True,
            compare_official=False,
            hubs=None,
            workers=2,
            limit=50,
            no_cache=False,
            refresh=False,
        )
        sp2 = SearchParams.from_namespace(ns)
        self.assertEqual(sp2.min_same, 20)
        self.assertEqual(sp2.seat, "一等座")
        self.assertFalse(sp2.price)


if __name__ == "__main__":
    unittest.main()

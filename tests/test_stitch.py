import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.stitch import (  # noqa: E402
    KIND_SAME_CITY,
    KIND_SAME_STATION,
    KIND_SAME_TRAIN,
    dedupe_plans,
    plan_identity,
    plan_price,
    sort_plans,
    stitch_hub,
)

ARGS = SimpleNamespace(min_same=15, min_cross=60, max_wait=720)


def mk_leg(
    train_no,
    train_code,
    from_code,
    to_code,
    from_city,
    to_city,
    dep,
    arr,
    from_station=None,
    to_station=None,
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
        "from_station": from_station or from_code,
        "to_station": to_station or to_code,
        "dep_date": dep[:10],
        "depart_date": dep[:10],
        "arrive_date": arr[:10],
        "depart_time": dep[11:],
        "arrive_time": arr[11:],
        "dep": dep,
        "arr": arr,
        "duration_min": int((arr_dt - dep_dt).total_seconds() // 60),
        "tickets": {},
        "seat_types": "",
        "from_station_no": "01",
        "to_station_no": "02",
        "can_buy": "Y",
    }


def leg_in(arr="2026-12-16 10:00", train_no="T1", dep="2026-12-16 08:00"):
    return mk_leg(
        train_no,
        "D1",
        "AAA",
        "HHA",
        "甲市",
        "中转市",
        dep,
        arr,
        from_station="甲",
        to_station="中转",
    )


def leg_out_same(dep="2026-12-16 10:20", train_no="T2", arr="2026-12-16 12:00"):
    return mk_leg(
        train_no,
        "D2",
        "HHA",
        "BBB",
        "中转市",
        "乙市",
        dep,
        arr,
        from_station="中转",
        to_station="乙",
    )


def leg_out_cross(dep="2026-12-16 11:00", train_no="T3", arr="2026-12-16 12:30"):
    return mk_leg(
        train_no,
        "D3",
        "HHB",
        "BBB",
        "中转市",
        "乙市",
        dep,
        arr,
        from_station="中转东",
        to_station="乙",
    )


class TestStitch(unittest.TestCase):
    def test_same_station_min_boundary(self):
        # 14 分钟不满足
        plans = stitch_hub("中转市", [leg_in()], [leg_out_same(dep="2026-12-16 10:14")], ARGS)
        self.assertEqual(plans, [])
        # 15 分钟满足
        plans = stitch_hub("中转市", [leg_in()], [leg_out_same(dep="2026-12-16 10:15")], ARGS)
        self.assertEqual(len(plans), 1)
        plan = plans[0]
        self.assertEqual(plan["kind"], KIND_SAME_STATION)
        self.assertEqual(plan["wait_min"], 15)
        self.assertEqual(plan["transfer_city"], "中转市")
        self.assertEqual(plan["transfer_out"], "中转")
        self.assertEqual(plan["transfer_in"], "中转")
        self.assertEqual(plan["depart"], "2026-12-16 08:00")
        self.assertEqual(plan["arrive"], "2026-12-16 12:00")
        self.assertEqual(plan["total_min"], 240)

    def test_cross_station_min_boundary(self):
        # 59 分钟不满足跨站 60 分钟
        plans = stitch_hub("中转市", [leg_in()], [leg_out_cross(dep="2026-12-16 10:59")], ARGS)
        self.assertEqual(plans, [])
        # 60 分钟满足
        plans = stitch_hub("中转市", [leg_in()], [leg_out_cross(dep="2026-12-16 11:00")], ARGS)
        self.assertEqual(len(plans), 1)
        plan = plans[0]
        self.assertEqual(plan["kind"], KIND_SAME_CITY)
        self.assertEqual(plan["wait_min"], 60)
        self.assertEqual(plan["transfer_out"], "中转")
        self.assertEqual(plan["transfer_in"], "中转东")

    def test_same_train_exempt_from_min_wait(self):
        l1 = leg_in(train_no="T9")
        l2 = leg_out_same(dep="2026-12-16 10:05", train_no="T9")
        plans = stitch_hub("中转市", [l1], [l2], ARGS)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["kind"], KIND_SAME_TRAIN)
        self.assertEqual(plans[0]["wait_min"], 5)

    def test_max_wait(self):
        # 720 分钟满足
        plans = stitch_hub("中转市", [leg_in()], [leg_out_same(dep="2026-12-16 22:00")], ARGS)
        self.assertEqual(len(plans), 1)
        # 721 分钟不满足
        plans = stitch_hub("中转市", [leg_in()], [leg_out_same(dep="2026-12-16 22:01")], ARGS)
        self.assertEqual(plans, [])

    def test_cross_midnight_next_day(self):
        l1 = leg_in(dep="2026-12-16 21:00", arr="2026-12-16 23:30")
        l2 = leg_out_same(dep="2026-12-17 00:20", arr="2026-12-17 02:00")
        plans = stitch_hub("中转市", [l1], [l2], ARGS)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["wait_min"], 50)
        self.assertEqual(plans[0]["arrive"], "2026-12-17 02:00")

    def test_legs_filtered_by_hub_city(self):
        l1_other = mk_leg(
            "T4", "D4", "AAA", "XXX", "甲市", "别市", "2026-12-16 08:00", "2026-12-16 09:00"
        )
        l2_other = mk_leg(
            "T5", "D5", "XXX", "BBB", "别市", "乙市", "2026-12-16 10:30", "2026-12-16 12:00"
        )
        self.assertEqual(stitch_hub("中转市", [l1_other], [leg_out_same()], ARGS), [])
        self.assertEqual(stitch_hub("中转市", [leg_in()], [l2_other], ARGS), [])
        # 空输入
        self.assertEqual(stitch_hub("中转市", [], [leg_out_same()], ARGS), [])

    def test_dedupe_and_sort(self):
        p1 = stitch_hub("中转市", [leg_in()], [leg_out_same(dep="2026-12-16 11:00", train_no="T2")], ARGS)[0]
        p2 = stitch_hub("中转市", [leg_in()], [leg_out_same(dep="2026-12-16 11:00", train_no="T2")], ARGS)[0]
        p3 = stitch_hub("中转市", [leg_in()], [leg_out_cross(dep="2026-12-16 11:10")], ARGS)[0]
        plans = dedupe_plans([p1, p2, p3])
        self.assertEqual(len(plans), 2)
        self.assertEqual(len({plan_identity(p) for p in plans}), 2)

        early = dict(p1, depart="2026-12-16 07:00", total_min=300, wait_min=10)
        short = dict(p1, depart="2026-12-16 09:00", total_min=120, wait_min=5)
        sorted_by_duration = sort_plans([early, short], "duration")
        self.assertIs(sorted_by_duration[0], short)
        sorted_by_depart = sort_plans([short, early], "depart")
        self.assertIs(sorted_by_depart[0], early)
        sorted_by_wait = sort_plans([early, short], "wait")
        self.assertIs(sorted_by_wait[0], short)

    def test_plan_price(self):
        plan = {"legs": [{"prices": {"二等座": 100.0, "一等座": 160.0}}, {"prices": {"二等座": 50.0}}]}
        self.assertEqual(plan_price(plan, "二等座"), 150.0)
        self.assertEqual(plan_price(plan, "一等座"), 210.0)
        # 席别缺失时取最低价
        plan2 = {"legs": [{"prices": {"二等座": 80.0}}, {"prices": {"一等座": 120.0}}]}
        self.assertEqual(plan_price(plan2, "二等座"), 200.0)
        self.assertIsNone(plan_price({"legs": [{"prices": {}}]}))
        self.assertIsNone(plan_price({"legs": [{}]}))


if __name__ == "__main__":
    unittest.main()

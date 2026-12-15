"""换乘方案拼接规则。"""

from __future__ import annotations

from bisect import bisect_left
from datetime import datetime, timedelta
from typing import Any

KIND_SAME_STATION = "同站换乘"
KIND_SAME_CITY = "同城换乘"
KIND_SAME_TRAIN = "同车换乘"


def plan_identity(plan: dict[str, Any]) -> tuple:
    return tuple(
        (leg["train_code"], leg["from_station"], leg["to_station"], leg["depart_time"], leg["arrive_time"])
        for leg in plan["legs"]
    )


def leg_identity(leg: dict[str, Any]) -> tuple:
    return (leg["train_code"], leg["from_station"], leg["to_station"], leg["depart_time"], leg["arrive_time"])


def stitch_hub(
    hub: str,
    legs_in: list[dict[str, Any]],
    legs_out: list[dict[str, Any]],
    args: Any,
) -> list[dict[str, Any]]:
    """把一个换乘城市的两段车次按换乘规则拼接。"""
    if not legs_in or not legs_out:
        return []
    legs_in = [l for l in legs_in if l["to_city"] == hub]
    legs_out = [l for l in legs_out if l["from_city"] == hub]
    if not legs_in or not legs_out:
        return []

    legs_out = sorted(legs_out, key=lambda l: l["dep"])
    dep_times = [datetime.strptime(l["dep"], "%Y-%m-%d %H:%M") for l in legs_out]
    max_wait = timedelta(minutes=args.max_wait)

    plans = []
    for l1 in legs_in:
        arr_dt = datetime.strptime(l1["arr"], "%Y-%m-%d %H:%M")
        start = bisect_left(dep_times, arr_dt)
        for j in range(start, len(legs_out)):
            l2 = legs_out[j]
            dep_dt = dep_times[j]
            wait_td = dep_dt - arr_dt
            if wait_td > max_wait:
                break
            wait_min = int(wait_td.total_seconds() // 60)
            if wait_min <= 0:
                continue

            same_station = l1["to_code"] == l2["from_code"]
            if l1["train_no"] == l2["train_no"]:
                kind = KIND_SAME_TRAIN
            elif same_station:
                if wait_min < args.min_same:
                    continue
                kind = KIND_SAME_STATION
            else:
                if wait_min < args.min_cross:
                    continue
                kind = KIND_SAME_CITY

            arr_dt2 = datetime.strptime(l2["arr"], "%Y-%m-%d %H:%M")
            dep_dt1 = datetime.strptime(l1["dep"], "%Y-%m-%d %H:%M")
            plans.append(
                {
                    "kind": kind,
                    "transfer_city": hub,
                    "transfer_out": l1["to_station"],
                    "transfer_in": l2["from_station"],
                    "wait_min": wait_min,
                    "depart": l1["dep"],
                    "arrive": l2["arr"],
                    "total_min": int((arr_dt2 - dep_dt1).total_seconds() // 60),
                    "legs": [l1, l2],
                }
            )
    return plans


def dedupe_plans(plans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    uniq: dict[tuple, dict[str, Any]] = {}
    for plan in plans:
        uniq[plan_identity(plan)] = plan
    return list(uniq.values())


def sort_plans(plans: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    if sort == "depart":
        return sorted(plans, key=lambda p: (p["depart"], p["total_min"]))
    if sort == "wait":
        return sorted(plans, key=lambda p: (p["wait_min"], p["total_min"]))
    return sorted(plans, key=lambda p: (p["total_min"], p["depart"]))


def plan_price(plan: dict[str, Any], seat: str = "二等座") -> float | None:
    total = 0.0
    for leg in plan["legs"]:
        prices = leg.get("prices") or {}
        if not prices:
            return None
        if seat in prices:
            total += prices[seat]
        else:
            total += min(prices.values())
    return round(total, 1)

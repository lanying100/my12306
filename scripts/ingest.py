#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""低峰预热指定线路/日期的时刻表缓存（写入 leg_cache）。

用法示例：
  python scripts/ingest.py --from 上海站 --to 潢川站 --date 2026-12-16 --hubs 南京,合肥,阜阳,徐州,郑州
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import load_config  # noqa: E402
from app.crawler import Crawler, RateLimitError  # noqa: E402
from app.db import Database  # noqa: E402
from app.station import city_place, city_rep_code, load_station_index  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="预热 my12306 本地时刻表缓存")
    parser.add_argument("--from", dest="city_a", required=True, help="出发城市或车站，如 上海站")
    parser.add_argument("--to", dest="city_b", required=True, help="到达城市或车站，如 潢川站")
    parser.add_argument(
        "--date",
        action="append",
        help="出发日期 YYYY-MM-DD，可重复或逗号分隔；默认明天",
    )
    parser.add_argument("--hubs", help="仅预热指定换乘城市（逗号分隔）")
    parser.add_argument("--min-same", type=int, default=15, help="同站换乘最短等待分钟数，默认 15")
    parser.add_argument("--min-cross", type=int, default=60, help="同城跨站最短换乘分钟数，默认 60")
    parser.add_argument("--max-wait", type=int, default=720, help="最长等待分钟数，默认 720")
    return parser.parse_args(argv)


def collect_dates(values) -> list[str]:
    if not values:
        return [(date.today() + timedelta(days=1)).strftime("%Y-%m-%d")]
    result = []
    for raw in values:
        for part in str(raw).split(","):
            part = part.strip()
            if not part:
                continue
            try:
                datetime.strptime(part, "%Y-%m-%d")
            except ValueError:
                raise SystemExit(f"日期格式错误（应为 YYYY-MM-DD）: {part}")
            if part not in result:
                result.append(part)
    if not result:
        raise SystemExit("未提供有效日期")
    return result


def main(argv=None) -> int:
    args = parse_args(argv)
    dates = collect_dates(args.date)
    config = load_config()
    config.ensure_dirs()
    db = Database(config.db_path)
    db.init()
    index = load_station_index(config, db)
    crawler = Crawler(index.by_city, index.by_code, config)

    place_a = index.resolve(args.city_a)
    place_b = index.resolve(args.city_b)
    if not place_a:
        raise SystemExit(f"未找到城市或车站: {args.city_a}")
    if not place_b:
        raise SystemExit(f"未找到城市或车站: {args.city_b}")
    if place_a["allowed_codes"] == place_b["allowed_codes"]:
        raise SystemExit("出发地与到达地不能相同")

    excluded_cities = set()
    if place_a["kind"] == "city":
        excluded_cities.add(place_a["city"])
    if place_b["kind"] == "city":
        excluded_cities.add(place_b["city"])
    all_hubs = [c for c in index.by_city if c not in excluded_cities]
    hubs = all_hubs
    if args.hubs:
        wanted = {h.strip() for h in args.hubs.split(",") if h.strip()}
        unknown = wanted - set(index.by_city)
        if unknown:
            raise SystemExit(f"--hubs 中存在未知城市: {sorted(unknown)}")
        hubs = [h for h in hubs if h in wanted]
    hub_places = {hub: city_place(index.by_city, hub) for hub in hubs}

    stats = {"cached": 0, "fetched": 0, "failed": 0}
    errors: list[str] = []

    def warm_pair(frm_code: str, to_code: str, day: str) -> list[dict] | None:
        cached = db.get_legs(frm_code, to_code, day, config.leg_cache_ttl_hours)
        if cached is not None:
            stats["cached"] += 1
            return cached
        try:
            legs = crawler.query_raw_legs(frm_code, to_code, day)
        except RateLimitError:
            stats["failed"] += 1
            raise
        except Exception as exc:  # noqa: BLE001 - 单个区间失败继续
            stats["failed"] += 1
            errors.append(f"{frm_code}->{to_code} {day}: {exc}")
            print(f"[失败] {frm_code}->{to_code} {day}: {exc}", flush=True)
            return None
        db.put_legs(frm_code, to_code, day, legs)
        stats["fetched"] += 1
        print(
            f"[抓取] {frm_code}->{to_code} {day}: {len(legs)} 趟直达车次",
            flush=True,
        )
        return legs

    def warm_direct(place_from: dict, place_to: dict, day: str) -> list[dict] | None:
        allowed_from = place_from["allowed_codes"]
        allowed_to = place_to["allowed_codes"]
        legs = warm_pair(place_from["query_code"], place_to["query_code"], day)
        if legs is None:
            return None
        result = [
            leg for leg in legs if leg["from_code"] in allowed_from and leg["to_code"] in allowed_to
        ]
        if not result and (place_from["kind"] == "station" or place_to["kind"] == "station"):
            frm_code = (
                city_rep_code(index.by_city, place_from["city"])
                if place_from["kind"] == "station"
                else place_from["query_code"]
            )
            to_code = (
                city_rep_code(index.by_city, place_to["city"])
                if place_to["kind"] == "station"
                else place_to["query_code"]
            )
            if (frm_code, to_code) != (place_from["query_code"], place_to["query_code"]):
                legs2 = warm_pair(frm_code, to_code, day)
                if legs2 is None:
                    return []
                result = [
                    leg
                    for leg in legs2
                    if leg["from_code"] in allowed_from and leg["to_code"] in allowed_to
                ]
        return result

    aborted = None
    for day in dates:
        print(
            f"预热 {place_a['name']} -> {place_b['name']} {day}，候选换乘城市 {len(hubs)} 个",
            flush=True,
        )
        try:
            warm_direct(place_a, place_b, day)

            legs_in_map: dict[str, list[dict]] = {}
            for hub in hubs:
                legs = warm_direct(place_a, hub_places[hub], day)
                legs_in_map[hub] = legs or []

            job_set: set[tuple[str, str]] = set()
            for hub, legs in legs_in_map.items():
                for leg in legs:
                    arr_date = datetime.strptime(leg["arrive_date"], "%Y-%m-%d")
                    job_set.add((hub, arr_date.strftime("%Y-%m-%d")))
                    if datetime.strptime(leg["arr"], "%Y-%m-%d %H:%M") + timedelta(
                        minutes=args.max_wait
                    ) > (arr_date + timedelta(days=1)):
                        job_set.add((hub, (arr_date + timedelta(days=1)).strftime("%Y-%m-%d")))
            for hub, d in sorted(job_set):
                warm_direct(hub_places[hub], place_b, d)
        except RateLimitError as exc:
            aborted = str(exc)
            print(f"[中止] {exc}", flush=True)
            break

    print("-" * 72)
    print(
        f"预热统计: 已缓存命中 {stats['cached']} 个区间键，"
        f"新抓取 {stats['fetched']} 个，失败 {stats['failed']} 个"
    )
    if errors:
        print("失败示例:")
        for line in errors[:5]:
            print(f"  {line}")
    if aborted:
        print(f"因限流/熔断提前中止: {aborted}")
        return 1
    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

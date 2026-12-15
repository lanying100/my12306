"""查询编排：本地时刻表库优先 + 缺失区间慢速补抓 + 拼接 + 排序 + 票价。"""

from __future__ import annotations

import argparse
import logging
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping, Optional

from .config import Config
from .crawler import RateLimitError
from .hubs import (
    eligible_city_names,
    hub_from_city,
    resolve_selected_hubs,
    smart_hub_cities,
)
from .official import attach_official_compare
from .station import StationIndex, city_rep_code
from .stitch import (
    KIND_SAME_TRAIN,
    dedupe_plans,
    leg_identity,
    plan_price,
    sort_plans,
    stitch_hub,
)

logger = logging.getLogger(__name__)


class SearchError(ValueError):
    """查询参数/地点解析等可读错误。"""


@dataclass
class SearchParams:
    city_a: str
    city_b: str
    date: str
    min_same: int = 15
    min_cross: int = 60
    max_wait: int = 720
    sort: str = "duration"
    seat: str = "二等座"
    price_top: int = 30
    price: bool = True
    compare_official: bool = False
    hubs: Optional[str] = None
    hubs_mode: str = "smart"
    workers: int = 2
    limit: int = 50
    no_cache: bool = False
    refresh: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SearchParams":
        def get(*names: str, default: Any = None) -> Any:
            for name in names:
                if name in data and data[name] is not None:
                    return data[name]
            return default

        hubs = get("hubs")
        if isinstance(hubs, (list, tuple)):
            hubs = ",".join(str(h).strip() for h in hubs if str(h).strip()) or None
        elif hubs is not None:
            hubs = str(hubs).strip() or None
        price_val = get("price")
        if price_val is None:
            price_val = not bool(get("no_price", default=False))
        return cls(
            city_a=str(get("city_a", "from", default="") or "").strip(),
            city_b=str(get("city_b", "to", default="") or "").strip(),
            date=str(get("date", default="") or "").strip(),
            min_same=int(get("min_same", default=15)),
            min_cross=int(get("min_cross", default=60)),
            max_wait=int(get("max_wait", default=720)),
            sort=str(get("sort", default="duration") or "duration"),
            seat=str(get("seat", default="二等座") or "二等座"),
            price_top=int(get("price_top", default=30)),
            price=bool(price_val),
            compare_official=bool(get("compare_official", default=False)),
            hubs=hubs,
            hubs_mode=str(get("hubs_mode", default="smart") or "smart").strip().lower(),
            workers=int(get("workers", default=2)),
            limit=int(get("limit", default=50)),
            no_cache=bool(get("no_cache", default=False)),
            refresh=bool(get("refresh", default=False)),
        )

    @classmethod
    def from_namespace(cls, ns: argparse.Namespace) -> "SearchParams":
        return cls(
            city_a=(getattr(ns, "city_a", "") or "").strip(),
            city_b=(getattr(ns, "city_b", "") or "").strip(),
            date=(getattr(ns, "date", "") or "").strip(),
            min_same=int(getattr(ns, "min_same", 15)),
            min_cross=int(getattr(ns, "min_cross", 60)),
            max_wait=int(getattr(ns, "max_wait", 720)),
            sort=getattr(ns, "sort", "duration") or "duration",
            seat=getattr(ns, "seat", "二等座") or "二等座",
            price_top=int(getattr(ns, "price_top", 30)),
            price=not bool(getattr(ns, "no_price", False)),
            compare_official=bool(getattr(ns, "compare_official", False)),
            hubs=getattr(ns, "hubs", None),
            hubs_mode=str(getattr(ns, "hubs_mode", "smart") or "smart").strip().lower(),
            workers=int(getattr(ns, "workers", 2)),
            limit=int(getattr(ns, "limit", 50)),
            no_cache=bool(getattr(ns, "no_cache", False)),
            refresh=bool(getattr(ns, "refresh", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_params(params: Any) -> SearchParams:
    if isinstance(params, SearchParams):
        return params
    if isinstance(params, Mapping):
        return SearchParams.from_dict(params)
    return SearchParams.from_namespace(params)


@dataclass
class _Stats:
    cache_hits: int = 0
    network_fetches: int = 0
    price_cache_hits: int = 0
    price_fetches: int = 0
    online_requests: int = 0
    rate_limited: bool = False
    stop_fetching: bool = False
    budget_exhausted: bool = False

    @property
    def available_keys(self) -> int:
        return self.cache_hits + self.network_fetches


class _FetchSkipped(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason
        self.message = message


class _Fetcher:
    """区间键读取：DB 优先，缺失时按全局限速补抓并回写。"""

    def __init__(self, crawler, db, config, params, stats, errors):
        self.crawler = crawler
        self.db = db
        self.config = config
        self.params = params
        self.stats = stats
        self.errors = errors

    def get_legs(
        self, frm_code: str, to_code: str, day: str, phase: str, hub: str
    ) -> list[dict[str, Any]]:
        if not self.params.no_cache and not self.params.refresh:
            cached = self.db.get_legs(
                frm_code, to_code, day, self.config.leg_cache_ttl_hours
            )
            if cached is not None:
                self.stats.cache_hits += 1
                return cached

        if self.stats.stop_fetching:
            raise _FetchSkipped("rate_limited" if self.stats.rate_limited else "stopped")
        if self.stats.online_requests >= self.config.max_online_requests_per_search:
            self.stats.budget_exhausted = True
            raise _FetchSkipped("budget")

        self.stats.online_requests += 1
        try:
            legs = self.crawler.query_raw_legs(frm_code, to_code, day)
        except RateLimitError as exc:
            self.stats.rate_limited = True
            self.stats.stop_fetching = True
            self.errors.append({"phase": phase, "hub": hub, "date": day, "error": str(exc)})
            raise _FetchSkipped("rate_limited", str(exc))
        except Exception as exc:  # noqa: BLE001 - 单个区间失败记录后继续
            self.errors.append({"phase": phase, "hub": hub, "date": day, "error": str(exc)})
            raise _FetchSkipped("error", str(exc))

        self.stats.network_fetches += 1
        if not self.params.no_cache:
            try:
                self.db.put_legs(frm_code, to_code, day, legs)
            except Exception as exc:  # noqa: BLE001 - 写缓存失败不影响本次结果
                logger.warning("写入 leg_cache 失败: %s", exc)
        return legs


def _filter_legs(
    legs: list[dict[str, Any]], allowed_from: set[str], allowed_to: set[str]
) -> list[dict[str, Any]]:
    return [
        leg for leg in legs if leg["from_code"] in allowed_from and leg["to_code"] in allowed_to
    ]


def _fetch_direct(
    fetcher: _Fetcher,
    index: StationIndex,
    place_from: dict[str, Any],
    place_to: dict[str, Any],
    day: str,
    phase: str,
    hub_label: str,
    missing: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    allowed_from = place_from["allowed_codes"]
    allowed_to = place_to["allowed_codes"]
    try:
        legs = fetcher.get_legs(place_from["query_code"], place_to["query_code"], day, phase, hub_label)
        result = _filter_legs(legs, allowed_from, allowed_to)
        if not result and (place_from["kind"] == "station" or place_to["kind"] == "station"):
            # 兜底：个别车站电报码直接查询可能返回异常，改用其所属城市代表站查询后按车站过滤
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
                legs2 = fetcher.get_legs(frm_code, to_code, day, phase, hub_label)
                result = _filter_legs(legs2, allowed_from, allowed_to)
        return result
    except _FetchSkipped as exc:
        missing.append({"phase": phase, "hub": hub_label, "date": day, "reason": exc.reason})
        return []


def _attach_prices(
    plans: list[dict[str, Any]],
    crawler,
    db,
    config: Config,
    params: SearchParams,
    stats: _Stats,
    errors: list[dict[str, Any]],
) -> None:
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for plan in plans:
        for leg in plan["legs"]:
            key = (
                leg["train_no"],
                leg["from_station_no"],
                leg["to_station_no"],
                leg["seat_types"],
                leg["dep_date"],
            )
            groups.setdefault(key, []).append(leg)

    for key, legs in groups.items():
        train_no, from_no, to_no, seat_types, dep_date = key
        prices = None
        if not params.no_cache and not params.refresh:
            cached = db.get_price(
                train_no, from_no, to_no, seat_types, dep_date, config.price_cache_ttl_minutes
            )
            if cached is not None:
                prices = cached
                stats.price_cache_hits += 1
        if prices is None:
            if stats.stop_fetching:
                continue
            if stats.online_requests >= config.max_online_requests_per_search:
                stats.budget_exhausted = True
                continue
            stats.online_requests += 1
            try:
                prices = crawler.fetch_price(legs[0])
            except RateLimitError as exc:
                stats.rate_limited = True
                stats.stop_fetching = True
                errors.append({"phase": "price", "train": train_no, "date": dep_date, "error": str(exc)})
                continue
            except Exception as exc:  # noqa: BLE001 - 单个票价失败不影响主流程
                errors.append({"phase": "price", "train": train_no, "date": dep_date, "error": str(exc)})
                continue
            stats.price_fetches += 1
            if not params.no_cache:
                try:
                    db.put_price(train_no, from_no, to_no, seat_types, dep_date, prices)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("写入 price_cache 失败: %s", exc)
        for leg in legs:
            leg["prices"] = prices


def search_transfers(
    index: StationIndex,
    crawler,
    db,
    params: Any,
    config: Optional[Config] = None,
    progress=None,
) -> dict[str, Any]:
    params = normalize_params(params)
    if config is None:
        config = getattr(crawler, "config", None) or Config()
    day = params.date

    place_a = index.resolve(params.city_a)
    place_b = index.resolve(params.city_b)
    if not place_a:
        raise SearchError(f"未找到城市或车站: {params.city_a}（可输入城市名或车站名，如 上海、潢川）")
    if not place_b:
        raise SearchError(f"未找到城市或车站: {params.city_b}（可输入城市名或车站名，如 上海、潢川）")
    if place_a["allowed_codes"] == place_b["allowed_codes"]:
        raise SearchError("出发地与到达地不能相同")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise SearchError(f"出发日期格式应为 YYYY-MM-DD: {day}")

    def emit(stage: str, label: str, done: int, total: int) -> None:
        logger.info("[%s] %s %d/%d", stage, label, done, total)
        if progress:
            progress(stage, label, done, total)

    started = time.time()
    stats = _Stats()
    errors: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    fetcher = _Fetcher(crawler, db, config, params, stats, errors)

    # 候选中转点：默认智能候选（经纬度走廊 + 官方候选），可指定全部城市或手动选择
    all_hubs = eligible_city_names(index, place_a, place_b)
    hub_meta: dict[str, Any] = {
        "hub_mode": "smart",
        "total_candidates": len(all_hubs),
        "corridor_count": len(all_hubs),
        "official_count": 0,
        "official_added": 0,
        "official_error": None,
        "coord_missing": False,
    }
    if params.hubs:
        hub_specs, unknown = resolve_selected_hubs(index, params.hubs)
        if unknown:
            raise SearchError(f"存在未知的中转城市或车站: {'、'.join(unknown)}")
        hub_meta["hub_mode"] = "smart" if str(params.hubs_mode).lower() == "smart" else "selected"
        hub_meta["corridor_count"] = 0
        hub_meta["total_candidates"] = len(all_hubs)
    elif str(params.hubs_mode or "smart").lower() == "all":
        hub_specs = [hub_from_city(index, c, source="all") for c in all_hubs]
        hub_meta["hub_mode"] = "all"
    else:
        city_names, meta = smart_hub_cities(
            index, place_a, place_b, day, crawler, config, use_official=True
        )
        hub_specs = [hub_from_city(index, c, source="smart") for c in city_names]
        hub_meta.update(meta)
    hub_by_key = {spec.key: spec for spec in hub_specs}

    # 直达
    emit("直达", "查询 出发地 -> 到达地 直达车次", 0, 1)
    direct = _fetch_direct(
        fetcher, index, place_a, place_b, day, "A->B", place_b["name"], missing
    )

    # 阶段 1：A -> 各候选枢纽
    hub_total = len(hub_specs)
    emit("阶段1/2", "查询 出发地 -> 各候选换乘点", 0, hub_total)
    legs_in_map: dict[str, list[dict[str, Any]]] = {}
    done = 0
    for spec in hub_specs:
        legs_in_map[spec.key] = _fetch_direct(
            fetcher, index, place_a, spec.place, day, "A->H", spec.label, missing
        )
        done += 1
        if done % 25 == 0 or done == hub_total:
            emit("阶段1/2", "查询 出发地 -> 各候选换乘点", done, hub_total)

    # 阶段 2：H -> B（按 A->H 到达日期自适应，含跨零点等待）
    job_set: set[tuple[str, str]] = set()
    for hub_key, legs in legs_in_map.items():
        for leg in legs:
            arr_date = datetime.strptime(leg["arrive_date"], "%Y-%m-%d")
            job_set.add((hub_key, arr_date.strftime("%Y-%m-%d")))
            if datetime.strptime(leg["arr"], "%Y-%m-%d %H:%M") + timedelta(minutes=params.max_wait) > (
                arr_date + timedelta(days=1)
            ):
                job_set.add((hub_key, (arr_date + timedelta(days=1)).strftime("%Y-%m-%d")))
    jobs = sorted(job_set)
    emit("阶段2/2", "查询 各候选换乘点 -> 到达地", 0, len(jobs))
    legs_out_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
    done = 0
    for hub_key, d in jobs:
        spec = hub_by_key[hub_key]
        legs_out_map[(hub_key, d)] = _fetch_direct(
            fetcher, index, spec.place, place_b, d, "H->B", spec.label, missing
        )
        done += 1
        if done % 25 == 0 or done == len(jobs):
            emit("阶段2/2", "查询 各候选换乘点 -> 到达地", done, len(jobs))

    # 完全没有可用数据时的错误提示
    if stats.available_keys == 0:
        if stats.rate_limited:
            msg = errors[-1]["error"] if errors else "12306 触发限流保护"
            raise SearchError(f"{msg}（未获得任何可用数据，请稍后重试）")
        if stats.budget_exhausted:
            raise SearchError(
                "本地缓存未命中，且本次在线抓取已达上限，请稍后重试或先使用 scripts/ingest.py 预热"
            )
        if errors:
            raise SearchError(f"查询失败：{errors[-1]['error']}")

    # 拼接
    plans: list[dict[str, Any]] = []
    for spec in hub_specs:
        legs_in = legs_in_map.get(spec.key, [])
        legs_out: list[dict[str, Any]] = []
        for (h, _d), legs in legs_out_map.items():
            if h == spec.key:
                legs_out.extend(legs)
        plans.extend(stitch_hub(spec.city, legs_in, legs_out, params))

    plans = dedupe_plans(plans)
    real_plans = [p for p in plans if p["kind"] != KIND_SAME_TRAIN]
    same_train_plans = [p for p in plans if p["kind"] == KIND_SAME_TRAIN]
    real_plans = sort_plans(real_plans, params.sort)

    # 票价：默认补前 price_top 个方案
    priced_pool = real_plans
    if params.sort == "price":
        priced_pool = real_plans[: max(params.price_top, params.limit)]
    if params.price and priced_pool:
        emit("收尾", "补充实时票价与余票", 0, 1)
        target = priced_pool[: params.price_top] if params.sort != "price" else priced_pool
        if target:
            _attach_prices(target, crawler, db, config, params, stats, errors)
        if params.sort == "price":
            real_plans = sorted(
                priced_pool,
                key=lambda p: (
                    plan_price(p, params.seat) is None,
                    plan_price(p, params.seat) or 0,
                    p["total_min"],
                ),
            )

    all_leg_identity = set()
    for legs in list(legs_in_map.values()) + list(legs_out_map.values()) + [direct]:
        for leg in legs:
            all_leg_identity.add(leg_identity(leg))

    summary = {
        "from_city": place_a["name"],
        "to_city": place_b["name"],
        "from_kind": place_a["kind"],
        "to_kind": place_b["kind"],
        "date": day,
        "stations_from": place_a["station_count"],
        "stations_to": place_b["station_count"],
        "hub_cities_total": len(all_hubs),
        "hub_cities_queried": len(hub_specs),
        "hub_mode": hub_meta.get("hub_mode", "smart"),
        "hub_corridor_count": hub_meta.get("corridor_count", 0),
        "hub_official_count": hub_meta.get("official_count", 0),
        "hub_official_added": hub_meta.get("official_added", 0),
        "hub_official_error": hub_meta.get("official_error"),
        "hub_coord_missing": hub_meta.get("coord_missing", False),
        "requests": {"phase1_A_to_H": len(hub_specs), "phase2_H_to_B": len(jobs)},
        "errors": errors,
        "direct_count": len(direct),
        "transfer_plan_count": len(real_plans),
        "same_station_count": sum(1 for p in real_plans if p["kind"] == "同站换乘"),
        "same_city_count": sum(1 for p in real_plans if p["kind"] == "同城换乘"),
        "same_train_count": len(same_train_plans),
        "constraints": {
            "max_transfers": 1,
            "min_same_station_min": params.min_same,
            "min_same_city_cross_station_min": params.min_cross,
            "max_wait_min": params.max_wait,
        },
        "partial": bool(missing),
        "missing_pairs": missing[:50],
        "missing_pairs_total": len(missing),
        "cache_hits": stats.cache_hits,
        "network_fetches": stats.network_fetches,
        "price_cache_hits": stats.price_cache_hits,
        "price_fetches": stats.price_fetches,
        "rate_limited": stats.rate_limited,
        "elapsed_sec": round(time.time() - started, 1),
    }

    result = {
        "summary": summary,
        "direct": direct,
        "plans": real_plans,
        "same_train_plans": same_train_plans,
    }

    if params.compare_official:
        emit("收尾", "对比 12306 官方中转结果", 0, 1)
        try:
            attach_official_compare(
                result, crawler, place_a["query_code"], place_b["query_code"], day, all_leg_identity
            )
        except Exception as exc:  # noqa: BLE001 - 官方对比失败不影响主结果
            logger.warning("官方对比失败（已跳过）: %s", exc)
            result["official_compare"] = {"error": f"官方对比接口查询失败: {exc}"}
            summary["official_compare"] = {"error": str(exc)}

    summary["elapsed_sec"] = round(time.time() - started, 1)
    return result

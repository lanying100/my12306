"""候选中转点（城市/车站）解析、官方中转车站与走廊回退。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from .geo import corridor_keep, city_coord
from .station import StationIndex, city_place, resolve_place

logger = logging.getLogger(__name__)


@dataclass
class HubSpec:
    key: str
    name: str
    city: str
    kind: str
    place: dict[str, Any]
    source: str = "selected"
    official_stations: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return self.name


def normalize_hub_mode(value: Any) -> str:
    mode = str(value or "official").strip().lower()
    if mode == "smart":
        return "official"
    if mode == "direct":
        return "none"
    if mode in ("official", "selected", "all", "none"):
        return mode
    return "official"


def excluded_city_names(place_a: dict[str, Any], place_b: dict[str, Any]) -> set[str]:
    excluded = set()
    if place_a["kind"] == "city":
        excluded.add(place_a["city"])
    if place_b["kind"] == "city":
        excluded.add(place_b["city"])
    return excluded


def eligible_city_names(
    index: StationIndex, place_a: dict[str, Any], place_b: dict[str, Any]
) -> list[str]:
    excluded = excluded_city_names(place_a, place_b)
    return [c for c in index.by_city if c not in excluded]


def hub_from_city(index: StationIndex, city: str, source: str = "official") -> HubSpec:
    return HubSpec(
        key=f"city:{city}",
        name=city,
        city=city,
        kind="city",
        place=city_place(index.by_city, city),
        source=source,
    )


def _station_place(st: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": st["name"],
        "kind": "station",
        "city": st["city"],
        "query_code": st["code"],
        "allowed_codes": {st["code"]},
        "station_count": 1,
    }


def hub_from_station_code(
    index: StationIndex, code: str, source: str = "official"
) -> Optional[HubSpec]:
    st = index.by_code.get((code or "").strip())
    if not st:
        return None
    return HubSpec(
        key=f"station:{st['code']}",
        name=st["name"],
        city=st["city"],
        kind="station",
        place=_station_place(st),
        source=source,
    )


def hub_display_label(index: StationIndex, spec: HubSpec) -> str:
    if spec.kind == "station" and spec.name in index.by_city:
        return spec.name + "站"
    return spec.name


def resolve_selected_hubs(
    index: StationIndex, raw_hubs: Any
) -> tuple[list[HubSpec], list[str]]:
    """把用户选择的中转点 token 解析为 HubSpec。

    支持：
    - 带前缀：city:<城市名>、station:<电报码>（无歧义，官方候选前端使用）；
    - 旧写法：不带“站”按城市优先（如 南京），带“站/火车站”仅匹配该站（如 南京站/上海站），
      普通站名（如 南京南）按车站匹配。
    """
    if raw_hubs is None:
        tokens: list[str] = []
    elif isinstance(raw_hubs, str):
        tokens = [part.strip() for part in raw_hubs.split(",")]
    elif isinstance(raw_hubs, (list, tuple, set)):
        tokens = [str(part).strip() for part in raw_hubs]
    else:
        tokens = [str(raw_hubs).strip()]
    tokens = [t for t in tokens if t]

    specs: list[HubSpec] = []
    seen: set[str] = set()
    unknown: list[str] = []
    for token in tokens:
        spec: Optional[HubSpec] = None
        if token.startswith("city:"):
            city = token[5:].strip()
            if city in index.by_city:
                spec = hub_from_city(index, city, source="selected")
        elif token.startswith("station:"):
            spec = hub_from_station_code(index, token[8:], source="selected")
        else:
            place = resolve_place(index.by_city, index.by_code, token)
            if place:
                if place["kind"] == "city":
                    spec = hub_from_city(index, place["city"], source="selected")
                else:
                    spec = HubSpec(
                        key=f"station:{place['query_code']}",
                        name=place["name"],
                        city=place["city"],
                        kind="station",
                        place=place,
                        source="selected",
                    )
        if spec is None:
            if token not in unknown:
                unknown.append(token)
            continue
        if spec.key in seen:
            continue
        seen.add(spec.key)
        specs.append(spec)

    # 已选整个城市时，同城的具体车站选项被城市聚合覆盖，去重减少查询
    selected_cities = {s.city for s in specs if s.kind == "city"}
    specs = [s for s in specs if s.kind == "city" or s.city not in selected_cities]
    return specs, unknown


def official_candidate_hubs(
    index: StationIndex,
    place_a: dict[str, Any],
    place_b: dict[str, Any],
    day: str,
    crawler: Any,
    config: Any,
    refresh: bool = False,
) -> tuple[list[HubSpec], int, Optional[str]]:
    """请求 12306 官方中转候选车站，按所属城市聚合去重为城市级 HubSpec。

    返回 (城市级候选列表, 去重后的官方车站数, 错误信息)；
    城市聚合可覆盖同城跨站换乘（如官方给“阜阳西”，实际去潢川需从“阜阳”发车）。
    refresh=True 时跳过 crawler 的官方候选内存缓存，强制重新请求。
    """
    if not getattr(config, "official_hubs_enabled", True) or crawler is None:
        return [], 0, None
    fetch = getattr(crawler, "fetch_official_candidates", None)
    if fetch is None:
        return [], 0, None
    try:
        if refresh:
            try:
                entries = fetch(place_a["query_code"], place_b["query_code"], day, force=True) or []
            except TypeError:
                # 兼容只接受 3 个参数的测试桩/旧实现
                entries = fetch(place_a["query_code"], place_b["query_code"], day) or []
        else:
            entries = fetch(place_a["query_code"], place_b["query_code"], day) or []
    except Exception as exc:  # noqa: BLE001 - 官方候选失败时回退走廊
        logger.warning("获取官方中转候选车站失败（将回退走廊候选）: %s", exc)
        return [], 0, str(exc)

    city_order: list[str] = []
    city_stations: dict[str, list[str]] = {}
    seen_codes: set[str] = set()
    for entry in entries:
        if isinstance(entry, dict):
            code = str(entry.get("code") or "").strip()
            name = str(entry.get("name") or "").strip()
        else:
            text = str(entry or "").strip()
            code, _, name = text.partition("#")
            code, name = code.strip(), name.strip()
        st = index.by_code.get(code) if code else None
        if st is None and name:
            place = resolve_place(index.by_city, index.by_code, name)
            if place and place["kind"] == "station":
                st = index.by_code.get(place["query_code"])
        if not st:
            continue
        if st["code"] in place_a["allowed_codes"] or st["code"] in place_b["allowed_codes"]:
            continue
        if st["code"] in seen_codes:
            continue
        seen_codes.add(st["code"])
        city = st["city"]
        if city not in city_stations:
            city_order.append(city)
            city_stations[city] = []
        if st["name"] not in city_stations[city]:
            city_stations[city].append(st["name"])

    specs: list[HubSpec] = []
    for city in city_order:
        if city not in index.by_city:
            continue
        spec = hub_from_city(index, city, source="official")
        spec.official_stations = tuple(city_stations[city])
        specs.append(spec)
    return specs, len(seen_codes), None


def corridor_fallback_hubs(
    index: StationIndex,
    place_a: dict[str, Any],
    place_b: dict[str, Any],
    config: Any,
) -> tuple[list[HubSpec], dict[str, Any]]:
    """按经纬度走廊筛选城市级候选，作为官方候选不可用时的兜底。"""
    all_hubs = eligible_city_names(index, place_a, place_b)
    coord_missing = city_coord(place_a["city"]) is None or city_coord(place_b["city"]) is None
    city_names = corridor_keep(
        place_a["city"],
        place_b["city"],
        all_hubs,
        detour_ratio=getattr(config, "corridor_detour_ratio", 1.5),
        margin_km=getattr(config, "corridor_margin_km", 150.0),
    )
    specs = [hub_from_city(index, city, source="corridor") for city in city_names]
    meta = {
        "total_candidates": len(all_hubs),
        "candidate_source": "corridor_fallback",
        "official_count": 0,
        "official_station_count": 0,
        "corridor_count": len(city_names),
        "official_error": None,
        "fallback": True,
        "coord_missing": coord_missing,
    }
    return specs, meta


def default_hub_specs(
    index: StationIndex,
    place_a: dict[str, Any],
    place_b: dict[str, Any],
    day: str,
    crawler: Any,
    config: Any,
    use_official: bool = True,
    refresh: bool = False,
) -> tuple[list[HubSpec], dict[str, Any]]:
    """默认候选中转点：优先 12306 官方中转车站，失败/为空时回退经纬度走廊城市。"""
    all_hubs = eligible_city_names(index, place_a, place_b)
    official_specs: list[HubSpec] = []
    official_station_count = 0
    official_error: Optional[str] = None
    if use_official:
        official_specs, official_station_count, official_error = official_candidate_hubs(
            index, place_a, place_b, day, crawler, config, refresh=refresh
        )
    if official_specs:
        return official_specs, {
            "total_candidates": len(all_hubs),
            "candidate_source": "official",
            "official_count": len(official_specs),
            "official_station_count": official_station_count,
            "corridor_count": 0,
            "official_error": official_error,
            "fallback": False,
            "coord_missing": False,
        }
    specs, meta = corridor_fallback_hubs(index, place_a, place_b, config)
    meta["official_error"] = official_error
    return specs, meta

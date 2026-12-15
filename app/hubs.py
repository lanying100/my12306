"""候选中转点（城市/车站）解析、智能裁剪与官方候选合并。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from .geo import corridor_keep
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

    @property
    def label(self) -> str:
        return self.name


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


def hub_from_city(index: StationIndex, city: str, source: str = "smart") -> HubSpec:
    return HubSpec(
        key=f"city:{city}",
        name=city,
        city=city,
        kind="city",
        place=city_place(index.by_city, city),
        source=source,
    )


def resolve_selected_hubs(
    index: StationIndex, raw_hubs: Any
) -> tuple[list[HubSpec], list[str]]:
    """把用户选择的中转点 token 解析为 HubSpec。

    token 遵循地点解析规则：不带“站”按城市优先（如 南京），
    带“站”仅匹配该站（如 南京站 / 上海站）；普通站名（如 南京南）按车站匹配。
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
        place = resolve_place(index.by_city, index.by_code, token)
        if not place:
            if token not in unknown:
                unknown.append(token)
            continue
        if place["kind"] == "city":
            key = f"city:{place['city']}"
            if key in seen:
                continue
            seen.add(key)
            specs.append(hub_from_city(index, place["city"], source="selected"))
        else:
            key = f"station:{place['query_code']}"
            if key in seen:
                continue
            seen.add(key)
            specs.append(
                HubSpec(
                    key=key,
                    name=place["name"],
                    city=place["city"],
                    kind="station",
                    place=place,
                    source="selected",
                )
            )

    # 已选整个城市时，同城的具体车站选项被城市聚合覆盖，去重减少查询
    selected_cities = {s.city for s in specs if s.kind == "city"}
    specs = [s for s in specs if s.kind == "city" or s.city not in selected_cities]
    return specs, unknown


def official_candidate_cities(
    index: StationIndex,
    place_a: dict[str, Any],
    place_b: dict[str, Any],
    day: str,
    crawler: Any,
    config: Any,
) -> tuple[list[str], Optional[str]]:
    """请求 12306 官方中转候选枢纽并映射为城市名；失败返回空列表与错误信息。"""
    if not getattr(config, "official_hubs_enabled", True) or crawler is None:
        return [], None
    fetch = getattr(crawler, "fetch_official_candidates", None)
    if fetch is None:
        return [], None
    try:
        entries = fetch(place_a["query_code"], place_b["query_code"], day) or []
    except Exception as exc:  # noqa: BLE001 - 官方候选仅作补充，失败降级
        logger.warning("获取官方中转候选枢纽失败（已降级）: %s", exc)
        return [], str(exc)

    excluded = excluded_city_names(place_a, place_b)
    cities: list[str] = []
    for entry in entries:
        if isinstance(entry, dict):
            code = str(entry.get("code") or "").strip()
            name = str(entry.get("name") or "").strip()
        else:
            text = str(entry or "").strip()
            code, _, name = text.partition("#")
            code, name = code.strip(), name.strip()
        city = None
        if code and code in index.by_code:
            city = index.by_code[code]["city"]
        elif name:
            place = resolve_place(index.by_city, index.by_code, name)
            if place:
                city = place["city"]
        if city and city in index.by_city and city not in excluded and city not in cities:
            cities.append(city)
    return cities, None


def smart_hub_cities(
    index: StationIndex,
    place_a: dict[str, Any],
    place_b: dict[str, Any],
    day: str,
    crawler: Any,
    config: Any,
    use_official: bool = True,
) -> tuple[list[str], dict[str, Any]]:
    """智能候选：经纬度走廊初筛并合并官方候选，返回城市名列表与统计元信息。"""
    all_hubs = eligible_city_names(index, place_a, place_b)
    coord_missing = False
    from .geo import city_coord

    if city_coord(place_a["city"]) is None or city_coord(place_b["city"]) is None:
        coord_missing = True
    corridor = corridor_keep(
        place_a["city"],
        place_b["city"],
        all_hubs,
        detour_ratio=getattr(config, "corridor_detour_ratio", 1.5),
        margin_km=getattr(config, "corridor_margin_km", 150.0),
    )
    corridor_set = set(corridor)
    official: list[str] = []
    official_error: Optional[str] = None
    if use_official:
        official, official_error = official_candidate_cities(
            index, place_a, place_b, day, crawler, config
        )
    official_set = set(official)
    merged_set = corridor_set | official_set
    merged = [c for c in all_hubs if c in merged_set]
    meta = {
        "total_candidates": len(all_hubs),
        "corridor_count": len(corridor),
        "official_count": len(official),
        "official_added": len(official_set - corridor_set),
        "official_error": official_error,
        "coord_missing": coord_missing,
    }
    return merged, meta

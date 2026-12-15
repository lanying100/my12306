"""城市坐标与换乘走廊裁剪。"""

from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Optional

_COORDS_PATH = Path(__file__).resolve().parent / "city_coords.json"


@lru_cache(maxsize=1)
def load_city_coords() -> dict[str, tuple[float, float]]:
    try:
        raw = json.loads(_COORDS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    result: dict[str, tuple[float, float]] = {}
    if not isinstance(raw, dict):
        return result
    for name, value in raw.items():
        try:
            lat, lon = float(value[0]), float(value[1])
        except (TypeError, ValueError, IndexError):
            continue
        result[str(name)] = (lat, lon)
    return result


def city_coord(city: str) -> Optional[tuple[float, float]]:
    return load_city_coords().get(city)


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(h)))


def corridor_keep(
    city_a: str,
    city_b: str,
    hub_cities: list[str],
    detour_ratio: float = 1.5,
    margin_km: float = 150.0,
) -> list[str]:
    """按 A→H→B 直线绕行程度保留候选换乘城市。

    坐标缺失时保守处理：A/B 缺坐标不裁剪；单个 H 缺坐标保留该 H。
    """
    coord_a = city_coord(city_a)
    coord_b = city_coord(city_b)
    if coord_a is None or coord_b is None:
        return list(hub_cities)
    direct = haversine_km(coord_a, coord_b)
    limit = direct * max(1.0, detour_ratio) + max(0.0, margin_km)
    kept: list[str] = []
    for hub in hub_cities:
        coord_h = city_coord(hub)
        if coord_h is None:
            kept.append(hub)
            continue
        detour = haversine_km(coord_a, coord_h) + haversine_km(coord_h, coord_b)
        if detour <= limit:
            kept.append(hub)
    return kept

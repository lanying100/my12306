"""站点数据加载与地点解析规则。"""

from __future__ import annotations

import logging
import os
import time
import urllib.request
import threading
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

BASE = "https://kyfw.12306.cn"
STATION_URL = BASE + "/otn/resources/js/framework/station_name.js"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


class StationIndex:
    def __init__(self, by_city: dict[str, list[dict[str, Any]]], by_code: dict[str, dict[str, Any]]):
        self.by_city = by_city
        self.by_code = by_code

    def resolve(self, raw: str) -> Optional[dict[str, Any]]:
        return resolve_place(self.by_city, self.by_code, raw)

    def list_places(self) -> dict[str, Any]:
        cities = sorted(self.by_city.keys())
        stations = sorted(
            (
                {
                    "name": st["name"],
                    "code": st["code"],
                    "city": st["city"],
                    "is_city_name": st["name"] in self.by_city,
                }
                for st in self.by_code.values()
            ),
            key=lambda item: item["name"],
        )
        return {"cities": cities, "stations": stations}


def parse_station_text(text: str) -> StationIndex:
    by_city: dict[str, list[dict[str, Any]]] = {}
    by_code: dict[str, dict[str, Any]] = {}
    for item in text.split("@")[1:]:
        fields = item.split("|")
        if len(fields) < 8:
            continue
        st = {
            "name": fields[1],
            "code": fields[2],
            "city": fields[7],
            "city_code": fields[6],
        }
        by_city.setdefault(st["city"], []).append(st)
        by_code[st["code"]] = st
    return StationIndex(by_city, by_code)


def index_from_db(rows: list[dict[str, Any]]) -> StationIndex:
    by_city: dict[str, list[dict[str, Any]]] = {}
    by_code: dict[str, dict[str, Any]] = {}
    for row in rows:
        st = {
            "name": row["name"],
            "code": row["code"],
            "city": row["city"],
            "city_code": row.get("city_code", ""),
        }
        by_city.setdefault(st["city"], []).append(st)
        by_code[st["code"]] = st
    return StationIndex(by_city, by_code)


def _atomic_write(path: Path, content: str) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _download_station_text(timeout: float = 25.0) -> str:
    req = urllib.request.Request(STATION_URL, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8-sig")


def load_station_index(
    config: Any,
    database: Any = None,
    refresh: bool = False,
    download: bool = True,
) -> StationIndex:
    """加载站点索引：优先本地文件（按刷新天数联网更新），失败时回退旧文件或数据库。"""
    path: Path = config.station_file
    text: Optional[str] = None

    if path.exists() and not refresh:
        age_days = (time.time() - path.stat().st_mtime) / 86400.0
        if config.station_refresh_days <= 0 or age_days <= config.station_refresh_days:
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                text = None

    if text is None and download:
        try:
            text = _download_station_text()
            config.data_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, text)
        except Exception as exc:  # noqa: BLE001 - 网络失败时回退本地数据
            logger.warning("下载 station_name.js 失败(%s)，尝试使用本地缓存", exc)
            if path.exists():
                try:
                    text = path.read_text(encoding="utf-8")
                except OSError:
                    text = None

    if text is None and path.exists() and not download:
        text = path.read_text(encoding="utf-8")

    if text is not None and text.strip():
        index = parse_station_text(text)
        if database is not None and index.by_code:
            try:
                database.replace_stations(list(index.by_code.values()))
            except Exception as exc:  # noqa: BLE001 - 站点落库失败不影响查询
                logger.warning("站点写入数据库失败: %s", exc)
        return index

    if database is not None:
        rows = database.load_stations()
        if rows:
            return index_from_db(rows)

    raise RuntimeError(
        "缺少站点数据 station_name.js，且无法联网下载或从数据库读取，请检查网络后重试"
    )


# --------------------------------------------------------------------------
# 地点解析规则
# --------------------------------------------------------------------------
def city_rep_code(by_city: dict[str, list[dict[str, Any]]], city: str) -> str:
    """城市代表站：优先与城市同名的站，其次以城市名开头的站，最后取第一个。"""
    stations = by_city[city]
    for st in stations:
        if st["name"] == city:
            return st["code"]
    for st in stations:
        if st["name"].startswith(city):
            return st["code"]
    return stations[0]["code"]


def city_place(by_city: dict[str, list[dict[str, Any]]], city: str) -> dict[str, Any]:
    """把城市包装成查询地点：查询用代表站电报码，结果保留同城所有车站。"""
    return {
        "name": city,
        "kind": "city",
        "city": city,
        "query_code": city_rep_code(by_city, city),
        "allowed_codes": {st["code"] for st in by_city[city]},
        "station_count": len(by_city[city]),
    }


def normalize_place_name(raw: str) -> str:
    """兼容口语写法：去掉“火车站 / 站”后缀与空格（如 上海火车站 -> 上海、潢川站 -> 潢川）。"""
    name, _ = split_station_suffix(raw)
    return name


def split_station_suffix(raw: str) -> tuple[str, bool]:
    """返回 (去掉后缀后的名称, 是否带“站/火车站”后缀)。"""
    name = (raw or "").strip().replace(" ", "")
    if name.endswith("火车站") and len(name) > 3:
        return name[:-3], True
    if name.endswith("站") and len(name) > 1:
        return name[:-1], True
    return name, False


def _match_city(by_city: dict[str, list[dict[str, Any]]], name: str) -> Optional[dict[str, Any]]:
    if name in by_city:
        return city_place(by_city, name)
    return None


def _match_station(by_code: dict[str, dict[str, Any]], name: str) -> Optional[dict[str, Any]]:
    for st in by_code.values():
        if st["name"] == name:
            return {
                "name": st["name"],
                "kind": "station",
                "city": st["city"],
                "query_code": st["code"],
                "allowed_codes": {st["code"]},
                "station_count": 1,
            }
    return None


def resolve_place(
    by_city: dict[str, list[dict[str, Any]]],
    by_code: dict[str, dict[str, Any]],
    raw: str,
) -> Optional[dict[str, Any]]:
    """解析用户输入：
    - 不带后缀：城市优先（如 上海 = 上海同城全部车站），否则按车站名匹配（如 潢川）；
    - 带“站/火车站”后缀：车站优先（如 上海站 / 上海火车站 = 仅上海火车站，潢川站 = 仅潢川站）。
    """
    raw_name = (raw or "").strip()
    if not raw_name:
        return None
    name, has_suffix = split_station_suffix(raw_name)
    if has_suffix:
        return _match_station(by_code, name) or _match_city(by_city, name)
    return _match_city(by_city, name) or _match_station(by_code, name)

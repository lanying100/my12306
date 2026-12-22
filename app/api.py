"""FastAPI 路由与静态页面。"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from .crawler import RateLimitError, normalize_prices
from .hubs import (
    default_hub_specs,
    hub_display_label,
    normalize_hub_mode,
    resolve_selected_hubs,
)
from .search import SearchParams

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
ICON_PATH = Path(__file__).resolve().parent.parent / "icon.png"
logger = logging.getLogger(__name__)


def _int_field(payload: dict[str, Any], name: str, default: int, lo: int, hi: int, label: str) -> int:
    raw = payload.get(name, default)
    if raw is None or raw == "":
        raw = default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{label} 必须是整数")
    if not lo <= value <= hi:
        raise ValueError(f"{label} 需在 {lo}–{hi} 之间")
    return value


def create_app(config, db, index, crawler, job_manager) -> FastAPI:
    app = FastAPI(title="my12306 城际换乘查询")

    @app.get("/")
    def index_page():
        # 禁止浏览器缓存页面，避免手机端继续使用旧版样式
        return FileResponse(
            WEB_DIR / "index.html",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    @app.get("/pinyin_data.js")
    def pinyin_data():
        return FileResponse(WEB_DIR / "pinyin_data.js", media_type="application/javascript")

    @app.get("/icon.png")
    @app.get("/favicon.png")
    @app.get("/favicon.ico")
    def site_icon():
        return FileResponse(
            ICON_PATH,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/api/cities")
    def api_cities():
        places = index.list_places()
        return {
            "cities": places["cities"],
            "stations": places["stations"],
            "default_date": (date.today() + timedelta(days=1)).strftime("%Y-%m-%d"),
        }

    @app.get("/api/candidates")
    def api_candidates(request: Request):
        qs = request.query_params
        from_city = (qs.get("from") or "").strip()
        to_city = (qs.get("to") or "").strip()
        day = (qs.get("date") or "").strip() or (date.today() + timedelta(days=1)).strftime("%Y-%m-%d")
        place_a = index.resolve(from_city)
        place_b = index.resolve(to_city)
        if not place_a:
            return JSONResponse(
                status_code=400, content={"error": f"未找到出发城市或车站: {from_city}"}
            )
        if not place_b:
            return JSONResponse(
                status_code=400, content={"error": f"未找到到达城市或车站: {to_city}"}
            )
        if place_a["allowed_codes"] == place_b["allowed_codes"]:
            return JSONResponse(status_code=400, content={"error": "出发地与到达地不能相同"})
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            return JSONResponse(status_code=400, content={"error": "出发日期格式应为 YYYY-MM-DD"})
        use_official = (qs.get("official") or "1").strip().lower() not in ("0", "false", "no", "off")
        refresh = (qs.get("refresh") or "").strip().lower() in ("1", "true", "yes", "on")
        specs, meta = default_hub_specs(
            index, place_a, place_b, day, crawler, config, use_official=use_official, refresh=refresh
        )
        hubs = [
            {
                "value": spec.key,
                "name": spec.name,
                "label": hub_display_label(index, spec),
                "kind": spec.kind,
                "city": spec.city,
                "code": spec.place["query_code"] if spec.kind == "station" else None,
                "station_count": spec.place.get("station_count", 1),
                "official_stations": list(spec.official_stations),
                "source": spec.source,
            }
            for spec in specs
        ]
        return {
            "from": place_a["name"],
            "to": place_b["name"],
            "from_kind": place_a["kind"],
            "to_kind": place_b["kind"],
            "date": day,
            "hubs": hubs,
            **meta,
        }

    @app.post("/api/search")
    async def api_search(request: Request):
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"error": "请求体必须是 JSON"})
        if not isinstance(payload, dict):
            return JSONResponse(status_code=400, content={"error": "请求体必须是 JSON 对象"})

        from_city = str(payload.get("from") or "").strip()
        to_city = str(payload.get("to") or "").strip()
        day = str(payload.get("date") or "").strip()
        place_a = index.resolve(from_city)
        place_b = index.resolve(to_city)
        if not place_a:
            return JSONResponse(
                status_code=400,
                content={"error": f"未找到出发城市或车站: {from_city}（支持城市名或车站名，如 上海、潢川）"},
            )
        if not place_b:
            return JSONResponse(
                status_code=400,
                content={"error": f"未找到到达城市或车站: {to_city}（支持城市名或车站名，如 上海、潢川）"},
            )
        if place_a["allowed_codes"] == place_b["allowed_codes"]:
            return JSONResponse(status_code=400, content={"error": "出发地与到达地不能相同"})
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            return JSONResponse(status_code=400, content={"error": "出发日期格式应为 YYYY-MM-DD"})

        try:
            min_same = _int_field(payload, "min_same", 15, 1, 240, "同站最短换乘")
            min_cross = _int_field(payload, "min_cross", 60, 1, 480, "跨站最短换乘")
            max_wait = _int_field(payload, "max_wait", 720, 30, 2880, "最长等待")
            price_top = _int_field(payload, "price_top", 30, 0, 300, "补票价方案数")
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

        sort = payload.get("sort")
        if sort not in ("duration", "depart", "wait", "price"):
            sort = "duration"
        hubs = payload.get("hubs")
        if isinstance(hubs, (list, tuple)):
            hubs = ",".join(str(h).strip() for h in hubs if str(h).strip()) or None
        elif hubs is not None:
            hubs = str(hubs).strip() or None
        raw_mode = payload.get("hubs_mode")
        if raw_mode is None or not str(raw_mode).strip():
            hubs_mode = "selected" if hubs else "official"
        else:
            hubs_mode = normalize_hub_mode(raw_mode)

        params = SearchParams(
            city_a=from_city,
            city_b=to_city,
            date=day,
            min_same=min_same,
            min_cross=min_cross,
            max_wait=max_wait,
            sort=sort,
            seat=str(payload.get("seat") or "二等座"),
            price_top=price_top,
            price=bool(payload.get("price", True)),
            compare_official=bool(payload.get("compare_official", False)),
            hubs=hubs,
            hubs_mode=hubs_mode,
            no_cache=bool(payload.get("no_cache", False)),
            refresh=bool(payload.get("refresh", False)),
        )
        if params.hubs:
            _, unknown = resolve_selected_hubs(index, params.hubs)
            if unknown:
                return JSONResponse(
                    status_code=400,
                    content={"error": f"存在未知的中转城市或车站: {'、'.join(unknown)}"},
                )

        job_id = job_manager.create_job(params)
        return JSONResponse(status_code=202, content={"job_id": job_id})

    @app.get("/api/search/{job_id}")
    def api_search_status(job_id: str):
        status = job_manager.get_job_status(job_id)
        if status is None:
            return JSONResponse(status_code=404, content={"error": "任务不存在"})
        return status

    @app.get("/api/search/{job_id}/result")
    def api_search_result(job_id: str):
        job = db.get_job(job_id, include_result=True)
        if job is None:
            return JSONResponse(status_code=404, content={"error": "任务不存在"})
        if job["status"] == "done" and job.get("result") is not None:
            result = job["result"]
            # 兼容历史任务结果中已落库的旧席别编码（如 A1/A4）与 MIN 字段
            for plan in result.get("plans") or []:
                for leg in plan.get("legs") or []:
                    if isinstance(leg.get("prices"), dict):
                        leg["prices"] = normalize_prices(leg["prices"])
            return JSONResponse(content=result)
        if job["status"] == "error":
            return JSONResponse(status_code=409, content={"error": job.get("error") or "查询失败"})
        return JSONResponse(status_code=409, content={"error": "任务尚未完成"})

    def _query_prices_sync(raw_legs: list[Any]) -> dict[str, Any]:
        """同步执行票价查询；由接口放到线程池，避免阻塞事件循环。"""
        results: list[dict[str, Any]] = []
        for raw in raw_legs:
            if not isinstance(raw, dict):
                results.append({"prices": {}, "error": "车次参数格式错误"})
                continue
            leg = {
                key: str(raw.get(key) or "").strip()
                for key in (
                    "train_no",
                    "from_station_no",
                    "to_station_no",
                    "seat_types",
                    "dep_date",
                )
            }
            if not all(leg.values()):
                results.append({"prices": {}, "error": "缺少车次票价参数"})
                continue
            try:
                cached = db.get_price(
                    leg["train_no"],
                    leg["from_station_no"],
                    leg["to_station_no"],
                    leg["seat_types"],
                    leg["dep_date"],
                    config.price_cache_ttl_minutes,
                )
            except Exception:  # noqa: BLE001 - 缓存读取失败时回退在线查询
                cached = None
            if cached:
                results.append({"prices": normalize_prices(cached), "cached": True})
                continue
            try:
                prices = crawler.fetch_price(leg)
            except RateLimitError as exc:
                results.append({"prices": {}, "error": str(exc)})
                continue
            except Exception as exc:  # noqa: BLE001 - 单个区间失败不影响其他区间
                results.append(
                    {"prices": {}, "error": f"票价查询失败：{type(exc).__name__}: {exc}"}
                )
                continue
            if prices:
                try:
                    db.put_price(
                        leg["train_no"],
                        leg["from_station_no"],
                        leg["to_station_no"],
                        leg["seat_types"],
                        leg["dep_date"],
                        prices,
                    )
                except Exception as exc:  # noqa: BLE001 - 写缓存失败不影响返回
                    logger.warning("写入 price_cache 失败: %s", exc)
            results.append({"prices": prices or {}})
        return {"legs": results}

    @app.post("/api/price")
    async def api_price(request: Request):
        """按需查询指定车次区间的实时票价，优先读取票价缓存并回写。"""
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"error": "请求体必须是 JSON"})
        raw_legs = payload.get("legs") if isinstance(payload, dict) else None
        if not isinstance(raw_legs, list) or not raw_legs:
            return JSONResponse(status_code=400, content={"error": "缺少要查询票价的车次"})
        if len(raw_legs) > 60:
            return JSONResponse(status_code=400, content={"error": "一次最多查询 60 段车次"})
        return await run_in_threadpool(_query_prices_sync, raw_legs)

    @app.post("/api/cache/clear")
    def api_cache_clear():
        try:
            counts = db.clear_caches()
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(status_code=500, content={"error": f"清空缓存失败: {exc}"})
        official_cleared = 0
        clear_official = getattr(crawler, "clear_caches", None)
        if callable(clear_official):
            try:
                official_cleared = int(clear_official())
            except Exception:  # noqa: BLE001 - 内存缓存清理失败不阻塞 SQLite 清理
                official_cleared = 0
        return {
            "ok": True,
            **counts,
            "official_candidates_entries": official_cleared,
        }

    @app.get("/api/health")
    def api_health():
        if not db.ping():
            return JSONResponse(status_code=503, content={"status": "error", "error": "数据库不可用"})
        return {
            "status": "ok",
            "station_count": len(index.by_code),
            "city_count": len(index.by_city),
            "circuit_open": crawler.circuit.is_open,
            "pending_jobs": db.count_pending_jobs(),
            "db_path": str(config.db_path),
        }

    return app

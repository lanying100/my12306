#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""my12306 技术验证：A 城市 -> B 城市 最多 1 次换乘方案的全量枚举。

核心验证点：
1. station_name.js 给出 车站 -> 城市 映射（431 个城市、3423 个车站）。
2. 12306 leftTicket/queryG 按城市返回直达车（传城市内任一主要站点的电报码即可得到同城各站车次）。
3. 枚举全部候选换乘城市 H：查询 A->H 与 H->B（H->B 按 A->H 的到达日期自适应），
   再按最短换乘间隔 / 最长等待时间拼接两段车次，得到不受官方候选枢纽限制的换乘方案。
4. 可选对比 12306 官方 lcquery 中转结果，验证“官方缺失、自建可补齐”。
5. 可选 queryTicketPrice 补充实时票价与余票，支持排序、筛选、JSON 导出。
"""

import argparse
import http.cookiejar
import json
import os
import random
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta

BASE = "https://kyfw.12306.cn"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
INIT_URL = BASE + "/otn/leftTicket/init?linktypeid=dc"
STATION_URL = BASE + "/otn/resources/js/framework/station_name.js"

# leftTicket 结果行中余票字段下标（0-based，split("|") 后）
SEAT_FIELDS = [
    (32, "商务座"),
    (25, "特等座"),
    (31, "一等座"),
    (30, "二等座"),
    (21, "高级软卧"),
    (23, "软卧"),
    (28, "硬卧"),
    (24, "软座"),
    (29, "硬座"),
    (26, "无座"),
    (33, "其他"),
]
# 票价接口返回的席别编码
SEAT_CODE_NAME = {
    "9": "商务座",
    "A9": "商务座",
    "P": "特等座",
    "M": "一等座",
    "O": "二等座",
    "6": "高级软卧",
    "4": "软卧",
    "3": "硬卧",
    "2": "软座",
    "1": "硬座",
    "WZ": "无座",
    "OT": "动卧",
}
KIND_SAME_STATION = "同站换乘"
KIND_SAME_CITY = "同城换乘"
KIND_SAME_TRAIN = "同车换乘"

_tls = threading.local()
_print_lock = threading.Lock()


def log(msg):
    with _print_lock:
        print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# HTTP 会话与缓存
# --------------------------------------------------------------------------
def _new_session():
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [
        ("User-Agent", UA),
        ("Referer", BASE + "/otn/leftTicket/init"),
    ]
    op.open(INIT_URL, timeout=25).read()
    return op


class RateLimitError(RuntimeError):
    """12306 返回错误页 / 非 JSON 内容，通常是被临时限流。"""


def http_json(url, retries=4):
    """每个线程复用 cookie 会话；定期轮换会话，遇到错误页时换新会话重试。"""
    last = None
    for attempt in range(retries):
        try:
            op = getattr(_tls, "op", None)
            if op is None or getattr(_tls, "count", 0) >= 10:
                op = _new_session()
                _tls.op = op
                _tls.count = 0
            time.sleep(random.uniform(0.25, 0.75))
            resp = op.open(url, timeout=25)
            body = resp.read().decode("utf-8-sig")
            if "error.html" in resp.geturl() or body.lstrip().startswith("<"):
                raise RateLimitError("12306 返回错误页（请求过于频繁，被临时限制访问），请稍后重试")
            data = json.loads(body)
            _tls.count = getattr(_tls, "count", 0) + 1
            return data
        except RateLimitError as exc:
            last = exc
            _tls.op = None
            time.sleep(0.8 + random.random() * 0.5)
        except Exception as exc:  # noqa: BLE001 - 网络错误统一重试
            last = exc
            _tls.op = None
            time.sleep((1.5 ** attempt) + random.random())
    if isinstance(last, (json.JSONDecodeError, RateLimitError)):
        raise RateLimitError("12306 返回错误页或非 JSON 内容（请求过于频繁被临时限制），请稍后重试")
    raise RuntimeError(f"{type(last).__name__}: {last}")


def _atomic_write(path, content):
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp, path)


def _read_cache(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001 - 缓存损坏视为未命中
        return None


# --------------------------------------------------------------------------
# 站点索引
# --------------------------------------------------------------------------
def load_station_index(cache_dir, refresh=False):
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, "station_name.js")
    text = None
    if not refresh and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    if not text:
        req = urllib.request.Request(STATION_URL, headers={"User-Agent": UA})
        text = urllib.request.urlopen(req, timeout=25).read().decode("utf-8")
        _atomic_write(path, text)

    by_city, by_code = {}, {}
    for item in text.split("@")[1:]:
        fields = item.split("|")
        if len(fields) < 8:
            continue
        st = {"name": fields[1], "code": fields[2], "city": fields[7], "city_code": fields[6]}
        by_city.setdefault(st["city"], []).append(st)
        by_code[st["code"]] = st
    return by_city, by_code


def city_rep_code(by_city, city):
    """城市代表站：优先与城市同名的站，其次以城市名开头的站，最后取第一个。"""
    stations = by_city[city]
    for st in stations:
        if st["name"] == city:
            return st["code"]
    for st in stations:
        if st["name"].startswith(city):
            return st["code"]
    return stations[0]["code"]


def city_place(by_city, city):
    """把城市包装成查询地点：查询用代表站电报码，结果保留同城所有车站。"""
    return {
        "name": city,
        "kind": "city",
        "city": city,
        "query_code": city_rep_code(by_city, city),
        "allowed_codes": {st["code"] for st in by_city[city]},
        "station_count": len(by_city[city]),
    }


def normalize_place_name(raw):
    """兼容口语写法：去掉“火车站 / 站”后缀与空格（如 上海火车站 -> 上海、潢川站 -> 潢川）。"""
    name, _ = split_station_suffix(raw)
    return name


def split_station_suffix(raw):
    """返回 (去掉后缀后的名称, 是否带“站/火车站”后缀)。"""
    name = (raw or "").strip().replace(" ", "")
    if name.endswith("火车站") and len(name) > 3:
        return name[:-3], True
    if name.endswith("站") and len(name) > 1:
        return name[:-1], True
    return name, False


def _match_city(by_city, name):
    if name in by_city:
        return city_place(by_city, name)
    return None


def _match_station(by_code, name):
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


def resolve_place(by_city, by_code, raw):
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


# --------------------------------------------------------------------------
# 直达车查询与解析
# --------------------------------------------------------------------------
def parse_leg(row, query_date, by_code):
    fields = row.split("|")
    if len(fields) < 40:
        return None
    try:
        dep_hm, arr_hm, lishi = fields[8], fields[9], fields[10]
        dh, dm = (int(x) for x in dep_hm.split(":"))
        lh, lm = (int(x) for x in lishi.split(":"))
        dep_dt = datetime.strptime(query_date, "%Y-%m-%d").replace(hour=dh, minute=dm)
        arr_dt = dep_dt + timedelta(minutes=lh * 60 + lm)
    except Exception:  # noqa: BLE001 - 解析异常行直接跳过
        return None

    from_code, to_code = fields[6], fields[7]
    from_st, to_st = by_code.get(from_code), by_code.get(to_code)
    if not from_st or not to_st:
        return None

    tickets = {}
    for idx, name in SEAT_FIELDS:
        if idx < len(fields) and fields[idx].strip():
            tickets[name] = fields[idx].strip()

    return {
        "train_no": fields[2],
        "train_code": fields[3],
        "from_code": from_code,
        "to_code": to_code,
        "from_station": from_st["name"],
        "to_station": to_st["name"],
        "from_city": from_st["city"],
        "to_city": to_st["city"],
        "dep_date": query_date,
        "depart_date": dep_dt.strftime("%Y-%m-%d"),
        "arrive_date": arr_dt.strftime("%Y-%m-%d"),
        "depart_time": dep_hm,
        "arrive_time": arr_hm,
        "dep": dep_dt.strftime("%Y-%m-%d %H:%M"),
        "arr": arr_dt.strftime("%Y-%m-%d %H:%M"),
        "duration_min": lh * 60 + lm,
        "tickets": tickets,
        "seat_types": fields[35] if len(fields) > 35 else "",
        "from_station_no": fields[16],
        "to_station_no": fields[17],
        "can_buy": fields[11],
    }


def query_raw_legs(by_code, cache_dir, frm_code, to_code, day, refresh=False, use_cache=True):
    """按两个电报码查询 12306 返回的全部直达车次（未做地点过滤，便于按城市/车站复用缓存）。"""
    cache_path = os.path.join(cache_dir, f"direct_{frm_code}_{to_code}_{day}.json")

    if use_cache and not refresh:
        cached = _read_cache(cache_path)
        if isinstance(cached, list):
            return cached

    url = (
        f"{BASE}/otn/leftTicket/queryG?leftTicketDTO.train_date={urllib.parse.quote(day)}"
        f"&leftTicketDTO.from_station={frm_code}&leftTicketDTO.to_station={to_code}"
        "&purpose_codes=ADULT"
    )
    payload = http_json(url)
    data = payload.get("data")
    if not isinstance(data, dict) or "result" not in data:
        raise RuntimeError(f"unexpected leftTicket response: {str(payload)[:120]}")
    rows = data.get("result") or []

    legs, seen = [], set()
    for row in rows:
        leg = parse_leg(row, day, by_code)
        if not leg:
            continue
        key = (leg["train_no"], leg["from_code"], leg["to_code"], leg["dep"], leg["arr"])
        if key in seen:
            continue
        seen.add(key)
        legs.append(leg)

    if use_cache:
        _atomic_write(cache_path, json.dumps(legs, ensure_ascii=False))
    return legs


def fetch_direct(by_city, by_code, cache_dir, from_place, to_place, day, refresh=False, use_cache=True):
    """查询 from_place -> to_place 某日的全部直达车，并按地点允许的车站集合过滤。"""
    allowed_from = from_place["allowed_codes"]
    allowed_to = to_place["allowed_codes"]

    def _run(frm_code, to_code):
        legs = query_raw_legs(by_code, cache_dir, frm_code, to_code, day, refresh, use_cache)
        return [
            leg
            for leg in legs
            if leg["from_code"] in allowed_from and leg["to_code"] in allowed_to
        ]

    result = _run(from_place["query_code"], to_place["query_code"])
    if not result and (from_place["kind"] == "station" or to_place["kind"] == "station"):
        # 兜底：个别车站电报码直接查询可能返回异常，改用其所属城市代表站查询后按车站过滤
        frm_code = city_rep_code(by_city, from_place["city"]) if from_place["kind"] == "station" else from_place["query_code"]
        to_code = city_rep_code(by_city, to_place["city"]) if to_place["kind"] == "station" else to_place["query_code"]
        if (frm_code, to_code) != (from_place["query_code"], to_place["query_code"]):
            result = _run(frm_code, to_code)
    return result


# --------------------------------------------------------------------------
# 官方中转接口（仅用于对比验证）
# --------------------------------------------------------------------------
def fetch_official_plans(from_code, to_code, day, max_pages=40):
    frm, to = from_code, to_code
    idx, pages, plans, seen = 0, 0, [], set()
    candidates = []
    while pages < max_pages:
        url = (
            f"{BASE}/lcquery/queryG?train_date={day}&from_station_telecode={frm}"
            f"&to_station_telecode={to}&middle_station=&result_index={idx}"
            "&can_query=Y&isShowWZ=N&purpose_corporation=0&channel=E"
        )
        payload = http_json(url)
        data = payload.get("data") or {}
        if not data.get("flag"):
            break
        candidates = data.get("middleStationList") or candidates
        middle_list = data.get("middleList") or []
        for item in middle_list:
            segments = []
            for seg in item.get("fullList") or []:
                segments.append(
                    {
                        "train_code": seg.get("station_train_code"),
                        "train_no": seg.get("train_no"),
                        "from_station": seg.get("from_station_name"),
                        "to_station": seg.get("to_station_name"),
                        "depart_time": seg.get("start_time"),
                        "arrive_time": seg.get("arrive_time"),
                    }
                )
            key = tuple(
                (s["train_code"], s["from_station"], s["to_station"], s["depart_time"], s["arrive_time"])
                for s in segments
            )
            if not key or key in seen:
                continue
            seen.add(key)
            plans.append(
                {
                    "segments": segments,
                    "train_count": item.get("train_count"),
                    "wait_minutes": item.get("wait_time_minutes"),
                    "all_lishi_minutes": item.get("all_lishi_minutes"),
                    "same_station": item.get("same_station"),
                    "same_train": item.get("same_train"),
                    "transfer_station": item.get("middle_station_name"),
                }
            )
        pages += 1
        nxt = data.get("result_index")
        if not middle_list or str(data.get("can_query", "")).upper() != "Y" or not nxt or nxt <= idx:
            break
        idx = nxt
    return {"pages": pages, "candidate_hubs": candidates, "plans": plans}


# --------------------------------------------------------------------------
# 方案拼接
# --------------------------------------------------------------------------
def plan_identity(plan):
    return tuple(
        (leg["train_code"], leg["from_station"], leg["to_station"], leg["depart_time"], leg["arrive_time"])
        for leg in plan["legs"]
    )


def leg_identity(leg):
    return (leg["train_code"], leg["from_station"], leg["to_station"], leg["depart_time"], leg["arrive_time"])


def stitch_hub(hub, legs_in, legs_out, args):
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


# --------------------------------------------------------------------------
# 票价 / 余票补充
# --------------------------------------------------------------------------
def _price_value(raw):
    if isinstance(raw, str):
        raw = raw.strip()
        if raw.startswith("¥"):
            try:
                return float(raw[1:])
            except ValueError:
                return None
        if raw.replace(".", "", 1).isdigit():
            return round(int(raw) / 10.0, 1)
    return None


def fetch_price(leg, cache_dir, refresh=False):
    key = (
        f"price_{leg['train_no']}_{leg['from_station_no']}_{leg['to_station_no']}"
        f"_{leg['seat_types']}_{leg['dep_date']}.json"
    )
    path = os.path.join(cache_dir, key)
    if not refresh:
        cached = _read_cache(path)
        if isinstance(cached, dict):
            return cached
    url = (
        f"{BASE}/otn/leftTicket/queryTicketPrice?train_no={leg['train_no']}"
        f"&from_station_no={leg['from_station_no']}&to_station_no={leg['to_station_no']}"
        f"&seat_types={leg['seat_types']}&train_date={leg['dep_date']}"
    )
    payload = http_json(url)
    data = payload.get("data") or {}
    prices = {}
    for code, raw in data.items():
        if code == "train_no":
            continue
        value = _price_value(raw)
        if value is None:
            continue
        name = SEAT_CODE_NAME.get(code, code)
        prices[name] = min(prices[name], value) if name in prices else value
    _atomic_write(path, json.dumps(prices, ensure_ascii=False))
    return prices


def attach_prices(plans, cache_dir, workers, refresh=False):
    unique = {}
    for plan in plans:
        for leg in plan["legs"]:
            unique.setdefault((leg["train_no"], leg["from_station_no"], leg["to_station_no"], leg["dep_date"]), leg)
    if not unique:
        return

    def task(leg):
        return leg, fetch_price(leg, cache_dir, refresh=refresh)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(task, leg) for leg in unique.values()]
        for fut in as_completed(futures):
            try:
                leg, prices = fut.result()
                leg["prices"] = prices
            except Exception as exc:  # noqa: BLE001 - 单个票价失败不影响主流程
                log(f"[price] 失败: {exc}")


def plan_price(plan, seat="二等座"):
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


# --------------------------------------------------------------------------
# 主搜索流程
# --------------------------------------------------------------------------
def search_transfers(by_city, by_code, args, progress=None):
    city_a, city_b, day = args.city_a, args.city_b, args.date
    place_a = resolve_place(by_city, by_code, city_a)
    place_b = resolve_place(by_city, by_code, city_b)
    if not place_a:
        raise SystemExit(f"未找到城市或车站: {city_a}（可输入城市名或车站名，如 上海、潢川）")
    if not place_b:
        raise SystemExit(f"未找到城市或车站: {city_b}（可输入城市名或车站名，如 上海、潢川）")
    if place_a["allowed_codes"] == place_b["allowed_codes"]:
        raise SystemExit("出发地与到达地不能相同")

    def emit(stage, label, done, total):
        log(f"[{stage}] {label} {done}/{total}")
        if progress:
            progress(stage, label, done, total)

    started = time.time()
    direct = fetch_direct(by_city, by_code, args.cache_dir, place_a, place_b, day, args.refresh, not args.no_cache)

    excluded_cities = set()
    if place_a["kind"] == "city":
        excluded_cities.add(place_a["city"])
    if place_b["kind"] == "city":
        excluded_cities.add(place_b["city"])
    all_hubs = [c for c in by_city if c not in excluded_cities]
    hubs = all_hubs
    if args.hubs:
        wanted = {h.strip() for h in args.hubs.split(",") if h.strip()}
        unknown = wanted - set(by_city)
        if unknown:
            raise SystemExit(f"--hubs 中存在未知城市: {sorted(unknown)}")
        hubs = [h for h in hubs if h in wanted]
    hub_places = {hub: city_place(by_city, hub) for hub in hubs}

    errors = []
    # 阶段 1：A -> 各候选枢纽
    emit("阶段1/2", "查询 出发地 -> 各候选换乘城市", 0, len(hubs))
    legs_in_map = {}
    done = 0
    ok_count = 0
    error_count = 0
    aborted_msg = None
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {
            ex.submit(fetch_direct, by_city, by_code, args.cache_dir, place_a, hub_places[hub], day, args.refresh, not args.no_cache): hub
            for hub in hubs
        }
        for fut in as_completed(futures):
            hub = futures[fut]
            done += 1
            try:
                legs_in_map[hub] = fut.result()
                ok_count += 1
            except Exception as exc:  # noqa: BLE001
                legs_in_map[hub] = []
                error_count += 1
                errors.append({"phase": "A->H", "hub": hub, "date": day, "error": str(exc)})
                if error_count >= 10 and ok_count == 0:
                    aborted_msg = str(exc)
                    for f in futures:
                        f.cancel()
                    break
            if done % 25 == 0 or done == len(hubs):
                emit("阶段1/2", "查询 出发地 -> 各候选换乘城市", done, len(hubs))
    if aborted_msg:
        raise SystemExit(f"{aborted_msg}（连续多次失败，已中止本次查询）")

    # 阶段 2：H -> B（按 A->H 到达日期自适应，含跨零点等待）
    jobs = set()
    for hub, legs in legs_in_map.items():
        for leg in legs:
            arr_date = datetime.strptime(leg["arrive_date"], "%Y-%m-%d")
            jobs.add((hub, arr_date.strftime("%Y-%m-%d")))
            if datetime.strptime(leg["arr"], "%Y-%m-%d %H:%M") + timedelta(minutes=args.max_wait) > (
                arr_date + timedelta(days=1)
            ):
                jobs.add((hub, (arr_date + timedelta(days=1)).strftime("%Y-%m-%d")))
    jobs = sorted(jobs)
    emit("阶段2/2", "查询 各候选换乘城市 -> 到达地", 0, len(jobs))

    legs_out_map = {}
    done = 0
    ok_count = 0
    error_count = 0
    aborted_msg = None
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {
            ex.submit(fetch_direct, by_city, by_code, args.cache_dir, hub_places[hub], place_b, d, args.refresh, not args.no_cache): (hub, d)
            for hub, d in jobs
        }
        for fut in as_completed(futures):
            key = futures[fut]
            done += 1
            try:
                legs_out_map[key] = fut.result()
                ok_count += 1
            except Exception as exc:  # noqa: BLE001
                legs_out_map[key] = []
                error_count += 1
                errors.append({"phase": "H->B", "hub": key[0], "date": key[1], "error": str(exc)})
                if error_count >= 10 and ok_count == 0:
                    aborted_msg = str(exc)
                    for f in futures:
                        f.cancel()
                    break
            if done % 25 == 0 or done == len(jobs):
                emit("阶段2/2", "查询 各候选换乘城市 -> 到达地", done, len(jobs))
    if aborted_msg:
        raise SystemExit(f"{aborted_msg}（连续多次失败，已中止本次查询）")

    # 拼接
    plans = []
    for hub, legs_in in legs_in_map.items():
        legs_out = []
        for d in {key[1] for key in legs_out_map if key[0] == hub}:
            legs_out.extend(legs_out_map.get((hub, d), []))
        plans.extend(stitch_hub(hub, legs_in, legs_out, args))

    # 去重
    uniq = {}
    for plan in plans:
        uniq[plan_identity(plan)] = plan
    plans = list(uniq.values())

    real_plans = [p for p in plans if p["kind"] != KIND_SAME_TRAIN]
    same_train_plans = [p for p in plans if p["kind"] == KIND_SAME_TRAIN]

    # 排序
    if args.sort == "depart":
        real_plans.sort(key=lambda p: (p["depart"], p["total_min"]))
    elif args.sort == "wait":
        real_plans.sort(key=lambda p: (p["wait_min"], p["total_min"]))
    else:
        real_plans.sort(key=lambda p: (p["total_min"], p["depart"]))

    # 票价：默认补前 price_top 个方案
    priced_pool = real_plans
    if args.sort == "price":
        priced_pool = real_plans[: max(args.price_top, args.limit)]
    if not args.no_price and priced_pool:
        emit("收尾", "补充实时票价与余票", 0, 1)
        target = priced_pool[: args.price_top] if args.sort != "price" else priced_pool
        attach_prices(target, args.cache_dir, min(args.workers, 4), args.refresh)
        if args.sort == "price":
            real_plans = sorted(
                priced_pool,
                key=lambda p: (plan_price(p, args.seat) is None, plan_price(p, args.seat) or 0, p["total_min"]),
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
        "hub_cities_queried": len(hubs),
        "requests": {"phase1_A_to_H": len(hubs), "phase2_H_to_B": len(jobs)},
        "errors": errors,
        "direct_count": len(direct),
        "transfer_plan_count": len(real_plans),
        "same_station_count": sum(1 for p in real_plans if p["kind"] == KIND_SAME_STATION),
        "same_city_count": sum(1 for p in real_plans if p["kind"] == KIND_SAME_CITY),
        "same_train_count": len(same_train_plans),
        "constraints": {
            "max_transfers": 1,
            "min_same_station_min": args.min_same,
            "min_same_city_cross_station_min": args.min_cross,
            "max_wait_min": args.max_wait,
        },
        "elapsed_sec": round(time.time() - started, 1),
    }

    result = {
        "summary": summary,
        "direct": direct,
        "plans": real_plans,
        "same_train_plans": same_train_plans,
    }

    if args.compare_official:
        emit("收尾", "对比 12306 官方中转结果", 0, 1)
        try:
            attach_official_compare(result, place_a["query_code"], place_b["query_code"], day, all_leg_identity)
        except Exception as exc:  # noqa: BLE001 - 官方对比失败不影响主结果
            log(f"[对比] 官方对比失败（已跳过）: {exc}")
            result["official_compare"] = {"error": f"官方对比接口查询失败: {exc}"}
            summary["official_compare"] = {"error": str(exc)}

    summary["elapsed_sec"] = round(time.time() - started, 1)
    return result


def attach_official_compare(result, from_code, to_code, day, all_leg_identity):
    log("[对比] 查询 12306 官方中转接口分页...")
    official = fetch_official_plans(from_code, to_code, day)
    our_map = {plan_identity(p): p for p in result["plans"] + result["same_train_plans"]}
    matched, official_only, ours_only = 0, [], []
    official_keys = set()
    for op in official["plans"]:
        segs = op["segments"]
        key = tuple(
            (s["train_code"], s["from_station"], s["to_station"], s["depart_time"], s["arrive_time"])
            for s in segs
        )
        official_keys.add(key)
        if key in our_map:
            matched += 1
        else:
            seg_ids = {
                (s["train_code"], s["from_station"], s["to_station"], s["depart_time"], s["arrive_time"])
                for s in segs
            }
            if not seg_ids.issubset(all_leg_identity):
                reason = "官方车次未出现在自建枚举结果（站点覆盖或查询差异）"
            else:
                reason = "车次已查到但换乘间隔不满足约束（或同车/多段规则差异）"
            official_only.append({**op, "reason": reason})
    for key, plan in our_map.items():
        if key not in official_keys:
            ours_only.append(
                {
                    "kind": plan["kind"],
                    "transfer_city": plan["transfer_city"],
                    "transfer_out": plan["transfer_out"],
                    "transfer_in": plan["transfer_in"],
                    "wait_min": plan["wait_min"],
                    "total_min": plan["total_min"],
                    "depart": plan["depart"],
                    "arrive": plan["arrive"],
                    "segments": [
                        {
                            "train_code": leg["train_code"],
                            "from_station": leg["from_station"],
                            "to_station": leg["to_station"],
                            "depart_time": leg["depart_time"],
                            "arrive_time": leg["arrive_time"],
                        }
                        for leg in plan["legs"]
                    ],
                }
            )
    result["official_compare"] = {
        "pages": official["pages"],
        "candidate_hubs": official["candidate_hubs"],
        "official_plan_count": len(official["plans"]),
        "matched_count": matched,
        "official_only_count": len(official_only),
        "ours_only_count": len(ours_only),
        "official_only": official_only,
        "ours_only_sample": ours_only[:20],
    }
    result["summary"]["official_compare"] = {
        "official_plan_count": len(official["plans"]),
        "matched_count": matched,
        "official_only_count": len(official_only),
        "ours_only_count": len(ours_only),
        "candidate_hub_count": len(official["candidate_hubs"]),
        "pages": official["pages"],
    }


# --------------------------------------------------------------------------
# 输出
# --------------------------------------------------------------------------
def fmt_dur(minutes):
    return f"{minutes // 60}h{minutes % 60:02d}m"


def print_result(result, args):
    summary = result["summary"]
    print("=" * 100)
    print(
        f"查询: {summary['from_city']} -> {summary['to_city']}  {summary['date']}  |  "
        f"耗时 {summary['elapsed_sec']}s"
    )
    print(
        f"候选换乘城市: {summary['hub_cities_queried']}/{summary['hub_cities_total']}  |  "
        f"请求: A->H {summary['requests']['phase1_A_to_H']} 次, H->B {summary['requests']['phase2_H_to_B']} 次  |  "
        f"失败: {len(summary['errors'])}"
    )
    print(
        f"直达车次: {summary['direct_count']}  |  "
        f"换乘方案: 同站 {summary['same_station_count']}, 同城跨站 {summary['same_city_count']}, "
        f"同车 {summary['same_train_count']}"
    )
    if "official_compare" in summary:
        oc = summary["official_compare"]
        print(
            f"官方对比: 官方 {oc['official_plan_count']} 个(候选枢纽 {oc['candidate_hub_count']} 个, {oc['pages']} 页) | "
            f"交集 {oc['matched_count']} | 官方独有 {oc['official_only_count']} | 自建独有 {oc['ours_only_count']}"
        )
    print("=" * 100)

    plans = result["plans"]
    if args.include_same_train:
        plans = sorted(plans + result["same_train_plans"], key=lambda p: (p["total_min"], p["depart"]))
    shown = plans[: args.limit]
    if not shown:
        print("没有满足条件的换乘方案。")
    for i, plan in enumerate(shown, 1):
        l1, l2 = plan["legs"]
        wait = fmt_dur(plan["wait_min"])
        transfer = plan["transfer_out"]
        if plan["transfer_in"] != plan["transfer_out"]:
            transfer += f" -> {plan['transfer_in']}"
        dep = plan["depart"][5:]
        arr = plan["arrive"][5:]
        segs = (
            f"{l1['train_code']} {l1['from_station']}{l1['depart_time']}->{l1['to_station']}{l1['arrive_time']} | "
            f"{l2['train_code']} {l2['from_station']}{l2['depart_time']}->{l2['to_station']}{l2['arrive_time']}"
        )
        price = plan_price(plan, args.seat)
        price_str = f"¥{price:.0f}" if price is not None else "—"
        print(
            f"{i:>3}. {plan['kind']}  {fmt_dur(plan['total_min']):>7}  {dep}->{arr}  "
            f"换乘:{transfer} 等待{wait}  {segs}  票价[{args.seat}]:{price_str}"
        )

    if args.show_direct:
        print("-" * 100)
        print(f"直达车次（{len(result['direct'])}）:")
        for leg in result["direct"][: args.limit]:
            tickets = " ".join(f"{k}:{v}" for k, v in leg["tickets"].items())
            print(
                f"  {leg['train_code']} {leg['from_station']}{leg['depart_time']} -> "
                f"{leg['to_station']}{leg['arrive_time']} ({fmt_dur(leg['duration_min'])}) {tickets}"
            )

    oc = result.get("official_compare")
    if oc and oc.get("error"):
        print("-" * 100)
        print(f"官方对比失败（不影响上方自建结果）: {oc['error']}")
    elif oc:
        if oc["official_only"]:
            print("-" * 100)
            print(f"官方独有方案（前 8 个，共 {oc['official_only_count']}）:")
            for item in oc["official_only"][:8]:
                segs = " | ".join(
                    f"{s['train_code']} {s['from_station']}{s['depart_time']}->{s['to_station']}{s['arrive_time']}"
                    for s in item["segments"]
                )
                print(f"  {segs}  换乘站:{item['transfer_station']} 等待:{item['wait_minutes']}m 原因:{item['reason']}")
        if oc["ours_only_sample"]:
            print("-" * 100)
            print(f"自建独有方案（示例，共 {oc['ours_only_count']}）:")
            for item in oc["ours_only_sample"][:8]:
                segs = " | ".join(
                    f"{s['train_code']} {s['from_station']}{s['depart_time']}->{s['to_station']}{s['arrive_time']}"
                    for s in item["segments"]
                )
                print(f"  {item['kind']} {segs}  换乘站:{item['transfer_city']} 等待:{item['wait_min']}m")
    if summary["errors"]:
        print("-" * 100)
        print("失败请求示例:")
        for err in summary["errors"][:5]:
            print(f"  {err}")


# --------------------------------------------------------------------------
# 本地 Web 界面（标准库 http.server，无第三方依赖）
# --------------------------------------------------------------------------
JOBS = {}
JOBS_LOCK = threading.Lock()
SEARCH_LOCK = threading.Lock()


def _json_response(handler, obj, status=200):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def _run_search_job(job_id, ns):
    with SEARCH_LOCK:
        with JOBS_LOCK:
            job = JOBS[job_id]
            job["status"] = "running"

        def progress(stage, label, done, total):
            with JOBS_LOCK:
                job["stage"] = stage
                job["label"] = label
                job["done"] = done
                job["total"] = total

        try:
            by_city, by_code = load_station_index(ns.cache_dir)
            result = search_transfers(by_city, by_code, ns, progress=progress)
            with JOBS_LOCK:
                job["result"] = result
                job["status"] = "done"
                job["stage"] = "完成"
                job["label"] = "查询完成"
                job["done"] = job["total"] = 1
        except SystemExit as exc:
            with JOBS_LOCK:
                job["status"] = "error"
                job["error"] = str(exc)
        except RateLimitError as exc:
            with JOBS_LOCK:
                job["status"] = "error"
                job["error"] = str(exc)
        except Exception as exc:  # noqa: BLE001
            with JOBS_LOCK:
                job["status"] = "error"
                job["error"] = f"{type(exc).__name__}: {exc}"


def serve_ui(args):
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui.html")
    if not os.path.exists(html_path):
        raise SystemExit(f"找不到界面文件: {html_path}")
    by_city, by_code = load_station_index(args.cache_dir)
    city_names = sorted(by_city.keys())
    station_places = sorted(
        ({"name": st["name"], "city": st["city"], "is_city_name": st["name"] in by_city} for st in by_code.values()),
        key=lambda item: item["name"],
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):
            pass

        def _send_html(self):
            with open(html_path, "rb") as fh:
                body = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                return self._send_html()
            if parsed.path == "/api/cities":
                return _json_response(
                    self,
                    {
                        "cities": city_names,
                        "stations": station_places,
                        "default_date": (date.today() + timedelta(days=1)).strftime("%Y-%m-%d"),
                    },
                )
            if parsed.path == "/api/progress":
                qs = urllib.parse.parse_qs(parsed.query)
                jid = (qs.get("id") or [""])[0]
                with JOBS_LOCK:
                    job = JOBS.get(jid)
                    if not job:
                        return _json_response(self, {"error": "任务不存在"}, 404)
                    payload = {k: job.get(k) for k in ("status", "stage", "label", "done", "total", "error")}
                    payload["elapsed"] = round(time.time() - job["created"], 1)
                return _json_response(self, payload)
            if parsed.path == "/api/result":
                qs = urllib.parse.parse_qs(parsed.query)
                jid = (qs.get("id") or [""])[0]
                with JOBS_LOCK:
                    job = JOBS.get(jid)
                    if not job:
                        return _json_response(self, {"error": "任务不存在"}, 404)
                    if job.get("status") != "done":
                        return _json_response(self, {"error": "任务尚未完成"}, 409)
                    result = job["result"]
                return _json_response(self, result)
            self.send_error(404)

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/api/search":
                return self.send_error(404)
            try:
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                from_city = (payload.get("from") or "").strip()
                to_city = (payload.get("to") or "").strip()
                day = (payload.get("date") or "").strip()
                place_a = resolve_place(by_city, by_code, from_city)
                place_b = resolve_place(by_city, by_code, to_city)
                if not place_a:
                    raise ValueError(f"未找到出发城市或车站: {from_city}（支持城市名或车站名，如 上海、潢川）")
                if not place_b:
                    raise ValueError(f"未找到到达城市或车站: {to_city}（支持城市名或车站名，如 上海、潢川）")
                if place_a["allowed_codes"] == place_b["allowed_codes"]:
                    raise ValueError("出发地与到达地不能相同")
                datetime.strptime(day, "%Y-%m-%d")

                def num(name, default, lo, hi, label):
                    try:
                        value = int(payload.get(name, default))
                    except Exception:  # noqa: BLE001
                        raise ValueError(f"{label} 必须是整数")
                    if not lo <= value <= hi:
                        raise ValueError(f"{label} 需在 {lo}–{hi} 分钟之间")
                    return value

                sort = payload.get("sort")
                if sort not in ("duration", "depart", "wait", "price"):
                    sort = "duration"
                ns = argparse.Namespace(
                    city_a=from_city,
                    city_b=to_city,
                    date=day,
                    min_same=num("min_same", 15, 1, 240, "同站最短换乘"),
                    min_cross=num("min_cross", 60, 1, 480, "跨站最短换乘"),
                    max_wait=num("max_wait", 720, 30, 2880, "最长等待"),
                    workers=2,
                    hubs=None,
                    sort=sort,
                    seat=(payload.get("seat") or "二等座"),
                    limit=50,
                    price_top=num("price_top", 30, 0, 300, "补票价方案数"),
                    no_price=not bool(payload.get("price", True)),
                    include_same_train=False,
                    show_direct=False,
                    compare_official=bool(payload.get("compare_official", False)),
                    json_path=None,
                    json_limit=0,
                    no_cache=False,
                    refresh=False,
                    cache_dir=args.cache_dir,
                )
            except Exception as exc:  # noqa: BLE001
                return _json_response(self, {"error": str(exc)}, 400)

            job_id = uuid.uuid4().hex[:12]
            job = {
                "id": job_id,
                "status": "queued",
                "stage": "排队",
                "label": "等待前一个查询完成",
                "done": 0,
                "total": 1,
                "created": time.time(),
            }
            with JOBS_LOCK:
                if len(JOBS) >= 20:
                    for old_id in sorted(JOBS, key=lambda k: JOBS[k]["created"])[:-20]:
                        JOBS.pop(old_id, None)
                JOBS[job_id] = job
            threading.Thread(target=_run_search_job, args=(job_id, ns), daemon=True).start()
            return _json_response(self, {"id": job_id})

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"界面已启动: http://{args.host}:{args.port}/  （Ctrl+C 退出）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="12306 城市间换乘方案全量枚举（技术验证）")
    parser.add_argument("--from", dest="city_a", help="出发城市，如 绵阳")
    parser.add_argument("--to", dest="city_b", help="到达城市，如 威海")
    parser.add_argument("--serve", action="store_true", help="启动本地 Web 界面")
    parser.add_argument("--host", default="127.0.0.1", help="界面监听地址，默认 127.0.0.1")
    parser.add_argument("--port", type=int, default=8765, help="界面监听端口，默认 8765")
    parser.add_argument(
        "--date",
        default=(date.today() + timedelta(days=1)).strftime("%Y-%m-%d"),
        help="出发日期 YYYY-MM-DD，默认明天",
    )
    parser.add_argument("--min-same", type=int, default=15, help="同站换乘最短等待分钟数，默认 15")
    parser.add_argument("--min-cross", type=int, default=60, help="同城跨站换乘最短等待分钟数，默认 60")
    parser.add_argument("--max-wait", type=int, default=720, help="最长等待分钟数，默认 720")
    parser.add_argument("--workers", type=int, default=2, help="并发请求数，默认 2（放慢节奏避免触发 12306 限流）")
    parser.add_argument("--hubs", help="仅枚举指定换乘城市（逗号分隔，调试用）")
    parser.add_argument(
        "--sort", choices=["duration", "depart", "wait", "price"], default="duration", help="排序方式"
    )
    parser.add_argument("--seat", default="二等座", help="票价/排序参考席别，默认 二等座")
    parser.add_argument("--limit", type=int, default=20, help="控制台展示方案数量，默认 20")
    parser.add_argument("--price-top", type=int, default=20, help="为前 N 个方案补票价，默认 20")
    parser.add_argument("--no-price", action="store_true", help="不查询票价")
    parser.add_argument("--include-same-train", action="store_true", help="控制台同时展示同车换乘")
    parser.add_argument("--show-direct", action="store_true", help="同时打印直达车次")
    parser.add_argument("--compare-official", action="store_true", help="与 12306 官方中转结果对比")
    parser.add_argument("--json", dest="json_path", help="导出 JSON 路径")
    parser.add_argument("--json-limit", type=int, default=500, help="JSON 中最多导出的换乘方案数，0 表示全部")
    parser.add_argument("--no-cache", action="store_true", help="不使用本地查询缓存")
    parser.add_argument("--refresh", action="store_true", help="忽略旧缓存并刷新")
    parser.add_argument(
        "--cache-dir",
        default=os.path.join(tempfile.gettempdir(), "my12306_transfer_spike"),
        help="缓存目录（默认系统临时目录）",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    os.makedirs(args.cache_dir, exist_ok=True)
    if args.serve:
        serve_ui(args)
        return
    if not args.city_a or not args.city_b:
        raise SystemExit("命令行查询需要 --from 和 --to；启动界面请使用 --serve")
    by_city, by_code = load_station_index(args.cache_dir, refresh=False)
    try:
        result = search_transfers(by_city, by_code, args)
    except RateLimitError as exc:
        raise SystemExit(str(exc))
    print_result(result, args)

    if args.json_path:
        out = {
            "summary": result["summary"],
            "direct": result["direct"],
            "plans": result["plans"][: args.json_limit] if args.json_limit else result["plans"],
            "same_train_plans": result["same_train_plans"][: args.json_limit] if args.json_limit else result["same_train_plans"],
        }
        if "official_compare" in result:
            out["official_compare"] = result["official_compare"]
        os.makedirs(os.path.dirname(os.path.abspath(args.json_path)), exist_ok=True)
        with open(args.json_path, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print(f"JSON 已导出: {args.json_path}（plans {len(out['plans'])} 条）")


if __name__ == "__main__":
    main()

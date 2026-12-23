"""12306 抓取：会话池、全局令牌桶限速、熔断、直达/票价/官方中转数据获取。"""

from __future__ import annotations

import http.cookiejar
import json
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any, Mapping, Optional

from .station import city_rep_code

logger = logging.getLogger(__name__)

BASE = "https://kyfw.12306.cn"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
INIT_URL = BASE + "/otn/leftTicket/init?linktypeid=dc"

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
# 票价接口返回的席别编码（含 12306 新旧两套编码与中文名去重）
SEAT_CODE_NAME = {
    "9": "商务座",
    "A9": "商务座",
    "P": "特等座",
    "M": "一等座",
    "O": "二等座",
    "D": "优选一等座",
    "6": "高级软卧",
    "A6": "高级软卧",
    "4": "软卧",
    "A4": "软卧",
    "3": "硬卧",
    "A3": "硬卧",
    "2": "软座",
    "A2": "软座",
    "1": "硬座",
    "A1": "硬座",
    "I": "一等卧",
    "AI": "一等卧",
    "J": "二等卧",
    "AJ": "二等卧",
    "F": "动卧",
    "WZ": "无座",
    "OT": "动卧",
}
# 票价接口中非席别的元信息字段，解析时忽略
PRICE_META_KEYS = {"MIN"}


class RateLimitError(RuntimeError):
    """12306 返回错误页 / 非 JSON 内容，通常是被临时限流。"""


def parse_sale_window(html: str) -> Optional[tuple[str, str]]:
    """从 12306 初始化页面中解析当前可售日期范围（随官方预售期动态变化）。"""
    if not html:
        return None
    pairs = (
        ("init_minPeriod", "init_maxPeriod"),
        ("otherMindate", "otherMaxdate"),
        ("studentMindate", "studentMaxdate"),
    )
    for min_key, max_key in pairs:
        min_match = re.search(
            rf"{min_key}\s*=\s*['\"](\d{{4}}-\d{{2}}-\d{{2}})['\"]", html
        )
        max_match = re.search(
            rf"{max_key}\s*=\s*['\"](\d{{4}}-\d{{2}}-\d{{2}})['\"]", html
        )
        if min_match and max_match:
            start, end = min_match.group(1), max_match.group(1)
            if start <= end:
                return start, end
    return None


def _new_session():
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [
        ("User-Agent", UA),
        ("Referer", BASE + "/otn/leftTicket/init"),
    ]
    resp = op.open(INIT_URL, timeout=25)
    html = resp.read().decode("utf-8", errors="replace")
    try:
        op.sale_window = parse_sale_window(html)
    except Exception:  # noqa: BLE001 - 页面结构变化时退回本地兜底日期范围
        op.sale_window = None
    return op


class RateLimiter:
    """全局令牌桶：所有线程共享，按速率阻塞等待。

    可选自适应模式：起始速率按档位配置，每完成一定请求数按比例降速；
    遇到限流时立即降到最低速率并清空令牌，避免并发继续冲击 12306。
    """

    def __init__(
        self,
        rate_per_sec: float = 2.0,
        burst: float = 2.0,
        clock=time.monotonic,
        sleep=time.sleep,
    ):
        self.rate = max(0.05, float(rate_per_sec))
        self.capacity = max(1.0, float(burst))
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._tokens = self.capacity
        self._last: Optional[float] = None
        self._adaptive = False
        self._min_rate = self.rate
        self._max_rate = self.rate
        self._step_interval = 0
        self._step_factor = 1.0
        self._acquired = 0
        self._successes = 0
        self._recover_interval = 0
        self._recover_step = 0.0

    def configure_adaptive(
        self,
        start_rate: float,
        min_rate: float = 1.5,
        step_interval: int = 10,
        step_factor: float = 0.75,
        capacity: Optional[float] = None,
        recover_interval: int = 0,
        recover_step: float = 0.0,
    ) -> None:
        """为一次查询配置分档起始速率、逐档降速与成功恢复参数。"""
        with self._lock:
            self._min_rate = max(0.05, float(min_rate))
            self._max_rate = max(self._min_rate, float(start_rate))
            self.rate = self._max_rate
            if capacity is not None:
                self.capacity = max(1.0, float(capacity))
            self._tokens = self.capacity
            self._last = None
            self._adaptive = True
            self._step_interval = max(0, int(step_interval))
            self._step_factor = min(1.0, max(0.1, float(step_factor)))
            self._acquired = 0
            self._successes = 0
            self._recover_interval = max(0, int(recover_interval))
            self._recover_step = max(0.0, float(recover_step))

    def on_rate_limit(self) -> None:
        """收到限流信号后立即降到最低速率并清空令牌。"""
        with self._lock:
            if not self._adaptive:
                return
            self.rate = self._min_rate
            self._tokens = 0.0
            self._last = self._clock()
            self._successes = 0

    def on_success(self) -> None:
        """请求成功时按间隔缓慢恢复速率，最高不超过起始速率。"""
        with self._lock:
            if not self._adaptive or self._recover_interval <= 0 or self._recover_step <= 0:
                return
            self._successes += 1
            if self._successes >= self._recover_interval:
                self._successes = 0
                self.rate = min(self._max_rate, self.rate + self._recover_step)

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = self._clock()
                if self._last is None:
                    self._last = now
                elapsed = max(0.0, now - self._last)
                if elapsed > 0:
                    self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
                    self._last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    if self._adaptive and self._step_interval > 0:
                        self._acquired += 1
                        if self._acquired % self._step_interval == 0:
                            self.rate = max(self._min_rate, self.rate * self._step_factor)
                    return
                wait = (1.0 - self._tokens) / self.rate
            self._sleep(wait)


class CircuitBreaker:
    """连续限流失败达到阈值后打开，冷却期内不发起网络请求。"""

    def __init__(
        self,
        failure_threshold: int = 8,
        cooldown_seconds: float = 180.0,
        clock=time.monotonic,
    ):
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._open_until > 0 and self._clock() < self._open_until

    def allow(self) -> bool:
        return not self.is_open

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0

    def record_failure(self) -> None:
        with self._lock:
            now = self._clock()
            if self._open_until > 0 and now >= self._open_until:
                # 冷却后的试探请求仍失败，立即重新进入冷却
                self._open_until = now + self.cooldown_seconds
                return
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._open_until = now + self.cooldown_seconds


class Crawler:
    """带全局限速与熔断的 12306 访问器。每个线程复用 cookie 会话，每 10 次轮换。"""

    SESSION_ROTATE = 40

    def __init__(
        self,
        by_city: dict[str, list[dict[str, Any]]],
        by_code: dict[str, dict[str, Any]],
        config: Any,
        limiter: Optional[RateLimiter] = None,
        circuit: Optional[CircuitBreaker] = None,
        sleep=time.sleep,
        session_factory=None,
    ):
        self.by_city = by_city
        self.by_code = by_code
        self.config = config
        self.rate_limiter = limiter or RateLimiter(config.rate_per_sec, config.rate_burst)
        self.circuit = circuit or CircuitBreaker(
            config.circuit_failure_threshold, config.circuit_cooldown_seconds
        )
        self._sleep = sleep
        self._session_factory = session_factory
        self._tls = threading.local()
        self._official_candidates_cache: dict[
            tuple[str, str, str], tuple[float, list[dict[str, str]]]
        ] = {}
        self._official_candidates_lock = threading.Lock()
        self._sale_window: Optional[tuple[str, str]] = None
        self._sale_window_fetched_at = 0.0
        self._sale_window_last_attempt = 0.0
        self._sale_window_lock = threading.Lock()

    # ------------------------------------------------------------------
    # HTTP 会话
    # ------------------------------------------------------------------
    def _reset_opener(self) -> None:
        self._tls.op = None
        self._tls.count = 0

    def _get_opener(self):
        op = getattr(self._tls, "op", None)
        count = getattr(self._tls, "count", 0)
        if op is None or count >= self.SESSION_ROTATE:
            factory = self._session_factory or _new_session
            op = factory()
            self._tls.op = op
            self._tls.count = 0
            win = getattr(op, "sale_window", None)
            if win:
                with self._sale_window_lock:
                    self._sale_window = win
                    self._sale_window_fetched_at = time.time()
        return op

    # ------------------------------------------------------------------
    # 当前可售日期范围（动态预售期）
    # ------------------------------------------------------------------
    @staticmethod
    def _fallback_sale_window() -> tuple[str, str]:
        today = date.today()
        return today.isoformat(), (today + timedelta(days=14)).isoformat()

    def sale_window(self, force: bool = False) -> tuple[str, str]:
        """返回 12306 当前可售日期范围 (start, end)，带缓存并支持强制刷新。"""
        ttl = max(60.0, float(getattr(self.config, "sale_window_cache_minutes", 30.0)) * 60)
        now = time.time()
        with self._sale_window_lock:
            cached = self._sale_window
            if cached is not None:
                fresh = now - self._sale_window_fetched_at < ttl
                if not force and fresh:
                    return cached
                if now - self._sale_window_last_attempt < 300.0:
                    return cached
            self._sale_window_last_attempt = now

        win: Optional[tuple[str, str]] = None
        try:
            started = time.time()
            op = self._get_opener()
            with self._sale_window_lock:
                updated = self._sale_window is not None and self._sale_window_fetched_at >= started
                cached_after_session = self._sale_window
            if updated and cached_after_session:
                return cached_after_session
            resp = op.open(INIT_URL, timeout=10)
            html = resp.read().decode("utf-8", errors="replace")
            win = parse_sale_window(html)
        except Exception as exc:  # noqa: BLE001 - 预售期获取失败时退回兜底范围
            logger.debug("获取 12306 预售期失败: %s", exc)

        if win:
            with self._sale_window_lock:
                self._sale_window = win
                self._sale_window_fetched_at = time.time()
            return win

        with self._sale_window_lock:
            if self._sale_window is not None:
                return self._sale_window
            fallback = self._fallback_sale_window()
            self._sale_window = fallback
            # 兜底范围只短时缓存，稍后重试联网获取真实预售期
            self._sale_window_fetched_at = now + ttl - 300.0
            return fallback

    def validate_sale_day(self, day: str) -> tuple[bool, tuple[str, str]]:
        """校验日期是否在当前可售范围内；不在范围内时强制刷新一次预售窗口。"""
        start, end = self.sale_window()
        if start <= day <= end:
            return True, (start, end)
        start, end = self.sale_window(force=True)
        return (start <= day <= end), (start, end)

    def http_json(self, url: str, retries: int = 4) -> Any:
        net_failures = 0
        rl_retries = 0
        while True:
            if not self.circuit.allow():
                raise RateLimitError("访问 12306 过于频繁，已暂时暂停查询，请稍后再试")
            try:
                self.rate_limiter.acquire()
                op = self._get_opener()
                resp = op.open(url, timeout=25)
                body = resp.read().decode("utf-8-sig")
                if "error.html" in resp.geturl() or body.lstrip().startswith("<"):
                    raise RateLimitError(
                        "12306 暂时无法返回数据，可能是查询过于频繁或日期超出预售期，请稍后重试"
                    )
                data = json.loads(body)
            except RateLimitError:
                self.circuit.record_failure()
                self.rate_limiter.on_rate_limit()
                self._reset_opener()
                if rl_retries >= 1 or not self.circuit.allow():
                    raise
                rl_retries += 1
                self._sleep(0.8)
                continue
            except json.JSONDecodeError:
                self.circuit.record_failure()
                self.rate_limiter.on_rate_limit()
                self._reset_opener()
                if rl_retries >= 1 or not self.circuit.allow():
                    raise RateLimitError("12306 返回的数据异常，可能查询过于频繁，请稍后重试")
                rl_retries += 1
                self._sleep(0.8)
                continue
            except Exception as exc:  # noqa: BLE001 - 网络异常指数退避重试
                net_failures += 1
                self._reset_opener()
                if net_failures >= retries:
                    logger.warning("访问 12306 网络失败: %s", exc)
                    raise RuntimeError("网络连接失败，请检查网络后重试")
                self._sleep(min(8.0, 1.5 ** (net_failures - 1)))
                continue
            self._tls.count = getattr(self._tls, "count", 0) + 1
            self.circuit.record_success()
            on_success = getattr(self.rate_limiter, "on_success", None)
            if callable(on_success):
                on_success()
            return data

    # ------------------------------------------------------------------
    # 直达车查询
    # ------------------------------------------------------------------
    def query_raw_legs(self, frm_code: str, to_code: str, day: str) -> list[dict[str, Any]]:
        """按两个电报码抓取 12306 返回的全部直达车次（未做地点过滤，不落库）。"""
        url = (
            f"{BASE}/otn/leftTicket/queryG?leftTicketDTO.train_date={urllib.parse.quote(day)}"
            f"&leftTicketDTO.from_station={frm_code}&leftTicketDTO.to_station={to_code}"
            "&purpose_codes=ADULT"
        )
        payload = self.http_json(url)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or "result" not in data:
            logger.warning("12306 leftTicket 返回结构异常: %s", str(payload)[:120])
            raise RuntimeError("12306 返回的数据格式异常，请稍后重试")
        rows = data.get("result") or []

        legs, seen = [], set()
        for row in rows:
            leg = parse_leg(row, day, self.by_code)
            if not leg:
                continue
            key = (leg["train_no"], leg["from_code"], leg["to_code"], leg["dep"], leg["arr"])
            if key in seen:
                continue
            seen.add(key)
            legs.append(leg)
        return legs

    def fetch_direct(self, from_place: dict[str, Any], to_place: dict[str, Any], day: str) -> list[dict[str, Any]]:
        """查询 from_place -> to_place 某日的直达车，并按地点允许的车站集合过滤。"""
        allowed_from = from_place["allowed_codes"]
        allowed_to = to_place["allowed_codes"]

        def _run(frm_code: str, to_code: str) -> list[dict[str, Any]]:
            legs = self.query_raw_legs(frm_code, to_code, day)
            return [
                leg
                for leg in legs
                if leg["from_code"] in allowed_from and leg["to_code"] in allowed_to
            ]

        result = _run(from_place["query_code"], to_place["query_code"])
        if not result and (from_place["kind"] == "station" or to_place["kind"] == "station"):
            # 兜底：个别车站电报码直接查询可能返回异常，改用其所属城市代表站查询后按车站过滤
            frm_code = (
                city_rep_code(self.by_city, from_place["city"])
                if from_place["kind"] == "station"
                else from_place["query_code"]
            )
            to_code = (
                city_rep_code(self.by_city, to_place["city"])
                if to_place["kind"] == "station"
                else to_place["query_code"]
            )
            if (frm_code, to_code) != (from_place["query_code"], to_place["query_code"]):
                result = _run(frm_code, to_code)
        return result

    # ------------------------------------------------------------------
    # 票价查询
    # ------------------------------------------------------------------
    def fetch_price(self, leg: dict[str, Any]) -> dict[str, float]:
        url = (
            f"{BASE}/otn/leftTicket/queryTicketPrice?train_no={leg['train_no']}"
            f"&from_station_no={leg['from_station_no']}&to_station_no={leg['to_station_no']}"
            f"&seat_types={leg['seat_types']}&train_date={leg['dep_date']}"
        )
        payload = self.http_json(url)
        return normalize_prices(payload.get("data") or {})

    # ------------------------------------------------------------------
    # 官方中转（候选枢纽与结果对比）
    # ------------------------------------------------------------------
    def fetch_official_candidates(
        self, from_code: str, to_code: str, day: str, force: bool = False
    ) -> list[dict[str, str]]:
        """获取 12306 官方中转候选车站列表（单页，带进程内 TTL 缓存；force 跳过缓存）。"""
        key = (from_code, to_code, day)
        ttl_seconds = max(
            0.0, float(getattr(self.config, "official_candidates_cache_minutes", 30.0))
        ) * 60
        now = time.time()
        if ttl_seconds > 0 and not force:
            with self._official_candidates_lock:
                cached = self._official_candidates_cache.get(key)
            if cached and now - cached[0] < ttl_seconds:
                return [dict(item) for item in cached[1]]
        url = (
            f"{BASE}/lcquery/queryG?train_date={day}&from_station_telecode={from_code}"
            f"&to_station_telecode={to_code}&middle_station=&result_index=0"
            "&can_query=Y&isShowWZ=N&purpose_corporation=0&channel=E"
        )
        payload = self.http_json(url, retries=2)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return []
        items = data.get("middleStationList") or []
        result: list[dict[str, str]] = []
        for item in items:
            if isinstance(item, dict):
                code = str(item.get("station_code") or item.get("code") or "").strip()
                name = str(item.get("station_name") or item.get("name") or "").strip()
            else:
                code, _, name = str(item or "").partition("#")
                code, name = code.strip(), name.strip()
            if code or name:
                result.append({"code": code, "name": name or code})
        if ttl_seconds > 0:
            with self._official_candidates_lock:
                self._official_candidates_cache[key] = (
                    time.time(),
                    [dict(item) for item in result],
                )
        return result

    def clear_caches(self) -> int:
        """清空官方中转候选内存缓存，返回清掉的条目数。"""
        with self._official_candidates_lock:
            count = len(self._official_candidates_cache)
            self._official_candidates_cache.clear()
        return count

    def fetch_official_plans(
        self, from_code: str, to_code: str, day: str, max_pages: int = 40
    ) -> dict[str, Any]:
        frm, to = from_code, to_code
        idx, pages, plans, seen = 0, 0, [], set()
        candidates: list[Any] = []
        while pages < max_pages:
            url = (
                f"{BASE}/lcquery/queryG?train_date={day}&from_station_telecode={frm}"
                f"&to_station_telecode={to}&middle_station=&result_index={idx}"
                "&can_query=Y&isShowWZ=N&purpose_corporation=0&channel=E"
            )
            payload = self.http_json(url)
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
# 解析函数
# --------------------------------------------------------------------------
def parse_leg(row: str, query_date: str, by_code: dict[str, dict[str, Any]]) -> Optional[dict[str, Any]]:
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


def normalize_prices(raw_prices: Mapping[str, Any]) -> dict[str, float]:
    """将票价字典中的席别编码归一为中文席别名，忽略元信息字段并合并同席别价格。"""
    prices: dict[str, float] = {}
    for code, raw in (raw_prices or {}).items():
        if code == "train_no" or code in PRICE_META_KEYS:
            continue
        value = _price_value(raw)
        if value is None:
            continue
        name = SEAT_CODE_NAME.get(code, code)
        prices[name] = min(prices[name], value) if name in prices else value
    return prices


def _price_value(raw: Any) -> Optional[float]:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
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

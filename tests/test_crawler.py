import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.crawler as crawler_module  # noqa: E402
from app.config import Config  # noqa: E402
from app.crawler import (  # noqa: E402
    CircuitBreaker,
    Crawler,
    RateLimitError,
    RateLimiter,
    parse_sale_window,
)


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.t += dt


class FakeResp:
    def __init__(self, body, url="https://kyfw.12306.cn/otn/leftTicket/queryG"):
        self._body = body
        self._url = url

    def read(self):
        return self._body.encode("utf-8")

    def geturl(self):
        return self._url


class FakeOpener:
    def __init__(self, mode):
        self.mode = mode
        self.open_calls = []

    def open(self, url, timeout=25):
        self.open_calls.append(url)
        if self.mode["mode"] == "error-page":
            return FakeResp("<html>error</html>", url="https://kyfw.12306.cn/otn/error.html")
        if self.mode["mode"] == "html":
            return FakeResp("<html>blocked</html>")
        if self.mode["mode"] == "bad-json":
            return FakeResp("not-json")
        return FakeResp('{"data": {"result": []}}')


def make_config(tmp_path, **overrides):
    params = dict(
        data_dir=tmp_path,
        db_path=tmp_path / "test.db",
        rate_per_sec=100000.0,
        rate_burst=100.0,
        circuit_failure_threshold=8,
        circuit_cooldown_seconds=180.0,
    )
    params.update(overrides)
    return Config(**params)


class TestRateLimiter(unittest.TestCase):
    def test_token_bucket_rate(self):
        clock = FakeClock()
        limiter = RateLimiter(rate_per_sec=2.0, burst=2.0, clock=clock.now, sleep=clock.sleep)
        for _ in range(5):
            limiter.acquire()
        # 2 个突发令牌立即返回，其余 3 个各等 0.5s
        self.assertAlmostEqual(clock.t, 1.5, places=6)
        self.assertEqual(len(clock.sleeps), 3)
        for dt in clock.sleeps:
            self.assertAlmostEqual(dt, 0.5, places=6)

    def test_single_burst_request_no_wait(self):
        clock = FakeClock()
        limiter = RateLimiter(rate_per_sec=2.0, burst=2.0, clock=clock.now, sleep=clock.sleep)
        limiter.acquire()
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(clock.t, 0.0)

    def test_adaptive_rate_steps_down_and_rate_limit_falls_to_min(self):
        clock = FakeClock()
        limiter = RateLimiter(rate_per_sec=2.0, burst=2.0, clock=clock.now, sleep=clock.sleep)
        limiter.configure_adaptive(
            start_rate=4.0,
            min_rate=1.0,
            step_interval=2,
            step_factor=0.5,
            capacity=1,
        )
        limiter.acquire()
        self.assertEqual(clock.sleeps, [])
        self.assertAlmostEqual(limiter.rate, 4.0, places=6)

        limiter.acquire()
        self.assertAlmostEqual(clock.t, 0.25, places=6)
        self.assertAlmostEqual(limiter.rate, 2.0, places=6)

        limiter.acquire()
        self.assertAlmostEqual(clock.t, 0.75, places=6)

        limiter.acquire()
        self.assertAlmostEqual(clock.t, 1.25, places=6)
        self.assertAlmostEqual(limiter.rate, 1.0, places=6)

        limiter.on_rate_limit()
        self.assertAlmostEqual(limiter.rate, 1.0, places=6)
        before = clock.t
        limiter.acquire()
        self.assertAlmostEqual(clock.t - before, 1.0, places=6)

    def test_adaptive_rate_recovers_on_success(self):
        clock = FakeClock()
        limiter = RateLimiter(rate_per_sec=2.0, burst=2.0, clock=clock.now, sleep=clock.sleep)
        limiter.configure_adaptive(
            start_rate=5.0,
            min_rate=1.5,
            step_interval=0,
            step_factor=1.0,
            capacity=1,
            recover_interval=2,
            recover_step=1.0,
        )
        limiter.on_rate_limit()
        self.assertAlmostEqual(limiter.rate, 1.5, places=6)

        limiter.on_success()
        self.assertAlmostEqual(limiter.rate, 1.5, places=6)
        limiter.on_success()
        self.assertAlmostEqual(limiter.rate, 2.5, places=6)

        for _ in range(10):
            limiter.on_success()
        # 恢复上限不超过起始速率
        self.assertAlmostEqual(limiter.rate, 5.0, places=6)


class TestSaleWindow(unittest.TestCase):
    def test_parse_sale_window_from_init_page(self):
        html = (
            "var otherMindate = '2026-12-23';\n"
            "var otherMaxdate = '2027-01-06';\n"
            "var init_minPeriod = '2026-12-23';\n"
            "var init_maxPeriod = '2027-01-06';\n"
        )
        self.assertEqual(parse_sale_window(html), ("2026-12-23", "2027-01-06"))

    def test_parse_sale_window_missing_returns_none(self):
        self.assertIsNone(parse_sale_window("<html>no dates</html>"))

    def test_validate_sale_day_rejects_out_of_window(self):
        config = make_config(Path(tempfile.mkdtemp()))
        crawler = Crawler({}, {}, config, sleep=lambda s: None)
        crawler._sale_window = ("2026-12-23", "2027-01-06")
        crawler._sale_window_fetched_at = 9e18
        crawler._sale_window_last_attempt = 9e18
        ok, window = crawler.validate_sale_day("2026-12-23")
        self.assertTrue(ok)
        self.assertEqual(window, ("2026-12-23", "2027-01-06"))
        ok, window = crawler.validate_sale_day("2027-01-07")
        self.assertFalse(ok)
        self.assertEqual(window, ("2026-12-23", "2027-01-06"))


class TestCrawlerHttp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_session_rotates_every_configured_requests(self):
        config = make_config(self.tmp_path)
        mode = {"mode": "ok"}
        sessions = []
        openers = []

        def fake_new_session():
            op = FakeOpener(mode)
            sessions.append(op)
            openers.append(op)
            return op

        rotate = Crawler.SESSION_ROTATE
        with mock.patch.object(crawler_module, "_new_session", side_effect=fake_new_session):
            crawler = Crawler({}, {}, config, sleep=lambda s: None)
            for _ in range(rotate):
                data = crawler.http_json("https://kyfw.12306.cn/test")
                self.assertEqual(data, {"data": {"result": []}})
            self.assertEqual(len(sessions), 1)
            self.assertEqual(len(openers[0].open_calls), rotate)

            crawler.http_json("https://kyfw.12306.cn/test")
            self.assertEqual(len(sessions), 2)
            self.assertEqual(len(openers[0].open_calls), rotate)
            self.assertEqual(len(openers[1].open_calls), 1)

    def test_error_page_raises_rate_limit(self):
        config = make_config(self.tmp_path)
        mode = {"mode": "error-page"}
        sessions = []

        def fake_new_session():
            op = FakeOpener(mode)
            sessions.append(op)
            return op

        with mock.patch.object(crawler_module, "_new_session", side_effect=fake_new_session):
            crawler = Crawler({}, {}, config, sleep=lambda s: None)
            with self.assertRaises(RateLimitError):
                crawler.http_json("https://kyfw.12306.cn/test")
            # 错误页换新会话重试 1 次
            self.assertEqual(len(sessions), 2)
            self.assertEqual(sum(len(op.open_calls) for op in sessions), 2)

    def test_html_and_non_json_raise_rate_limit(self):
        config = make_config(self.tmp_path)
        for mode_name in ("html", "bad-json"):
            mode = {"mode": mode_name}
            sessions = []

            def fake_new_session(mode=mode, sessions=sessions):
                op = FakeOpener(mode)
                sessions.append(op)
                return op

            with mock.patch.object(crawler_module, "_new_session", side_effect=fake_new_session):
                crawler = Crawler({}, {}, config, sleep=lambda s: None)
                with self.assertRaises(RateLimitError):
                    crawler.http_json("https://kyfw.12306.cn/test")

    def test_circuit_opens_and_blocks_during_cooldown(self):
        clock = FakeClock()
        config = make_config(self.tmp_path)
        breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=180, clock=clock.now)
        mode = {"mode": "error-page"}
        sessions = []

        def fake_new_session():
            op = FakeOpener(mode)
            sessions.append(op)
            return op

        with mock.patch.object(crawler_module, "_new_session", side_effect=fake_new_session):
            crawler = Crawler(
                {}, {}, config, circuit=breaker, sleep=lambda s: None
            )
            with self.assertRaises(RateLimitError):
                crawler.http_json("https://kyfw.12306.cn/test")
            # 两次限流失败触发熔断
            self.assertTrue(breaker.is_open)
            opens_before = sum(len(op.open_calls) for op in sessions)
            sessions_before = len(sessions)
            self.assertEqual(opens_before, 2)

            # 冷却期内直接抛错，不发任何网络请求
            with self.assertRaises(RateLimitError):
                crawler.http_json("https://kyfw.12306.cn/test")
            self.assertEqual(sum(len(op.open_calls) for op in sessions), opens_before)
            self.assertEqual(len(sessions), sessions_before)

            # 冷却结束，成功请求后恢复
            clock.t += 180.0
            mode["mode"] = "ok"
            data = crawler.http_json("https://kyfw.12306.cn/test")
            self.assertEqual(data, {"data": {"result": []}})
            self.assertFalse(breaker.is_open)
            self.assertEqual(sum(len(op.open_calls) for op in sessions), opens_before + 1)

    def test_fetch_official_candidates_parses_station_list(self):
        config = make_config(self.tmp_path)
        crawler = Crawler({}, {}, config, sleep=lambda s: None)
        seen_urls = []

        def fake_http_json(url, retries=4):
            seen_urls.append(url)
            return {
                "data": {
                    "middleStationList": [
                        "NKH#南京南",
                        "HZH#杭州",
                        {"station_code": "BJP", "station_name": "北京"},
                    ]
                }
            }

        crawler.http_json = fake_http_json
        result = crawler.fetch_official_candidates("SHH", "KCN", "2026-12-16")
        self.assertEqual(
            result,
            [
                {"code": "NKH", "name": "南京南"},
                {"code": "HZH", "name": "杭州"},
                {"code": "BJP", "name": "北京"},
            ],
        )
        self.assertEqual(len(seen_urls), 1)
        self.assertIn("from_station_telecode=SHH", seen_urls[0])
        self.assertIn("to_station_telecode=KCN", seen_urls[0])
        self.assertIn("result_index=0", seen_urls[0])

    def test_fetch_official_candidates_cache_and_error_not_cached(self):
        config = make_config(self.tmp_path)
        crawler = Crawler({}, {}, config, sleep=lambda s: None)
        seen_urls = []

        def fake_http_json(url, retries=4):
            seen_urls.append(url)
            return {"data": {"middleStationList": ["NKH#南京南"]}}

        crawler.http_json = fake_http_json
        first = crawler.fetch_official_candidates("SHH", "KCN", "2026-12-16")
        second = crawler.fetch_official_candidates("SHH", "KCN", "2026-12-16")
        self.assertEqual(first, second)
        self.assertEqual(len(seen_urls), 1)
        # 返回副本，修改结果不影响缓存
        first.append({"code": "X", "name": "X"})
        self.assertEqual(
            crawler.fetch_official_candidates("SHH", "KCN", "2026-12-16"),
            [{"code": "NKH", "name": "南京南"}],
        )
        # 不同日期重新请求
        crawler.fetch_official_candidates("SHH", "KCN", "2026-12-17")
        self.assertEqual(len(seen_urls), 2)

        # 异常不写缓存，下次重试仍走网络
        failing = Crawler({}, {}, config, sleep=lambda s: None)
        calls = []

        def flaky_http_json(url, retries=4):
            calls.append(url)
            if len(calls) == 1:
                raise RuntimeError("网络失败")
            return {"data": {"middleStationList": ["NKH#南京南"]}}

        failing.http_json = flaky_http_json
        with self.assertRaises(RuntimeError):
            failing.fetch_official_candidates("SHH", "KCN", "2026-12-16")
        result = failing.fetch_official_candidates("SHH", "KCN", "2026-12-16")
        self.assertEqual(result, [{"code": "NKH", "name": "南京南"}])
        self.assertEqual(len(calls), 2)

    def test_circuit_success_resets_consecutive_failures(self):
        clock = FakeClock()
        breaker = CircuitBreaker(failure_threshold=3, cooldown_seconds=60, clock=clock.now)
        breaker.record_failure()
        breaker.record_failure()
        breaker.record_success()
        breaker.record_failure()
        breaker.record_failure()
        self.assertFalse(breaker.is_open)
        breaker.record_failure()
        self.assertTrue(breaker.is_open)


if __name__ == "__main__":
    unittest.main()

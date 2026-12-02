import unittest
from unittest import mock

import requests

from tender_alert import http


class WaitForNetworkTest(unittest.TestCase):
    def test_returns_once_network_comes_up(self):
        calls = [requests.ConnectionError("还没联网"), requests.ConnectionError("还没联网"), None]
        with mock.patch.object(http.requests, "head", side_effect=calls) as head, \
                mock.patch.object(http.time, "sleep") as sleep:
            self.assertTrue(http.wait_for_network(timeout=180, interval=15))
        self.assertEqual(head.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_gives_up_after_timeout(self):
        clock = iter(range(0, 1000, 15))  # 每次取时间都过去 15 秒
        with mock.patch.object(http.requests, "head", side_effect=requests.ConnectionError("断网")), \
                mock.patch.object(http.time, "sleep"), \
                mock.patch.object(http.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertFalse(http.wait_for_network(timeout=60, interval=15))


def response(status, **headers):
    r = requests.Response()
    r.status_code = status
    r.headers.update(headers)
    return r


class PoliteSessionThrottleTest(unittest.TestCase):
    def test_429_waits_retry_after_and_slows_down(self):
        s = http.PoliteSession(interval=2)
        with mock.patch.object(requests.Session, "request", side_effect=[response(429, **{"Retry-After": "7"}), response(200)]), \
                mock.patch.object(http.time, "sleep") as sleep, \
                self.assertLogs(http.log, "WARNING"):
            self.assertEqual(s.get("https://example.com/a").status_code, 200)
        self.assertIn(mock.call(7.0), sleep.call_args_list)  # 照 Retry-After 等
        self.assertEqual(s._slow["example.com"], 4)  # 间隔从 2 秒加倍到 4 秒

    def test_429_without_retry_after_backs_off(self):
        s = http.PoliteSession(interval=2)
        with mock.patch.object(requests.Session, "request", side_effect=[response(429), response(200)]), \
                mock.patch.object(http.time, "sleep") as sleep, \
                self.assertLogs(http.log, "WARNING"):
            s.get("https://example.com/a")
        self.assertIn(mock.call(10), sleep.call_args_list)

    def test_retry_after_too_long_gives_up(self):
        s = http.PoliteSession(interval=2)
        with mock.patch.object(requests.Session, "request", return_value=response(429, **{"Retry-After": "3600"})), \
                mock.patch.object(http.time, "sleep"), \
                self.assertLogs(http.log, "WARNING"):
            with self.assertRaises(requests.HTTPError):
                s.get("https://example.com/a")

    def test_slow_down_is_capped(self):
        s = http.PoliteSession(interval=40)
        with self.assertLogs(http.log, "WARNING"):
            s._slow_down("x")
        s._slow_down("x")
        self.assertEqual(s._slow["x"], http.MAX_INTERVAL)

    def test_set_host_interval_only_affects_target_host(self):
        s = http.PoliteSession(interval=2)
        s.set_host_interval("https://slow.example/path", 6)
        self.assertEqual(s.interval, 2)
        now = 100.0
        with mock.patch.object(requests.Session, "request", return_value=response(200)), \
                mock.patch.object(http.time, "monotonic", side_effect=lambda: now), \
                mock.patch.object(http.time, "sleep") as sleep, \
                self.assertLogs(http.log, "WARNING"):
            s._last["slow.example"] = 99.0
            s._last["fast.example"] = 99.0
            s.get("https://slow.example/a")
            s.get("https://fast.example/a")
            self.assertEqual(sleep.call_args_list, [mock.call(5.0), mock.call(1.0)])
            s._slow_down("slow.example")
        self.assertEqual(s._slow["slow.example"], 12.0)

    def test_fork_shares_host_lock_across_threads(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        s = http.PoliteSession(interval=0)
        active = {"same": 0, "peak_same": 0, "diff_started": 0}
        both_diff = threading.Event()
        guard = threading.Lock()

        def fake_request(_self, method, url, **kwargs):
            if "same.example" in url:
                with guard:
                    active["same"] += 1
                    active["peak_same"] = max(active["peak_same"], active["same"])
                http.time.sleep(0.03)
                with guard:
                    active["same"] -= 1
            else:
                with guard:
                    active["diff_started"] += 1
                    if active["diff_started"] == 2:
                        both_diff.set()
                both_diff.wait(timeout=0.5)
            return response(200)

        with mock.patch.object(requests.Session, "request", fake_request), \
                ThreadPoolExecutor(max_workers=4) as pool:
            def hit(url):
                w = s.fork()
                try:
                    return w.get(url).status_code
                finally:
                    w.close()

            codes = list(pool.map(hit, [
                "https://same.example/1",
                "https://same.example/2",
                "https://diff1.example/a",
                "https://diff2.example/b",
            ]))
        self.assertEqual(codes, [200, 200, 200, 200])
        self.assertEqual(active["peak_same"], 1)  # 同域名串行互斥
        self.assertTrue(both_diff.is_set())  # 不同域名真正并发
        s.close()


if __name__ == "__main__":
    unittest.main()

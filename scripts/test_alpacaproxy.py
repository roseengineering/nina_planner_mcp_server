"""Tests for scripts/alpacaproxy.py.

Run with:  python3 -m unittest scripts.test_alpacaproxy -v
(also collectable by pytest)

No Seestar and no network: `proxy.client` is replaced with a fake upstream so
the queueing and shadow-state behaviour can be asserted directly.
"""

import json
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx
from alpacaproxy import SerializedAlpacaProxy


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self.status_code = status_code
        self._body = json.dumps(payload).encode()
        self.content = self._body
        self.text = self._body.decode()
        self.headers = {"Content-Type": "application/json"}


class FakeUpstream:
    """Stands in for httpx.Client, with a controllable delay."""

    def __init__(self, values: dict | None = None, delay: float = 0.0):
        self.values = values or {}
        self.delay = delay
        self.calls: list[tuple[str, str, bytes | None]] = []
        self.fail = False
        self.error_endpoints: dict[str, int] = {}
        self.not_implemented: set[str] = set()
        self._lock = threading.Lock()

    def request(self, method, url, headers=None, content=None):
        time.sleep(self.delay)
        with self._lock:
            self.calls.append((method, url, content))
        if self.fail:
            raise httpx.ConnectError("upstream down")
        endpoint = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        if method in ("PUT", "POST"):
            return FakeResponse(
                {"ClientTransactionID": 0, "ErrorNumber": 0, "ErrorMessage": ""}
            )
        if endpoint in self.not_implemented:
            return FakeResponse(
                {
                    "Value": 0,
                    "ClientTransactionID": 0,
                    "ErrorNumber": 1024,
                    "ErrorMessage": f"Property {endpoint} is not implemented",
                }
            )
        if endpoint in self.error_endpoints:
            code = self.error_endpoints[endpoint]
            return FakeResponse(
                {
                    "Value": 0,
                    "ClientTransactionID": 0,
                    "ErrorNumber": code,
                    "ErrorMessage": "live failure",
                }
            )
        value = self.values.get(endpoint, 0)
        return FakeResponse(
            {"Value": value, "ClientTransactionID": 0, "ErrorNumber": 0}
        )

    def count(self, endpoint: str) -> int:
        return sum(1 for _m, u, _c in self.calls if u.split("?")[0].endswith(endpoint))

    def close(self):
        pass


class ProxyTestCase(unittest.TestCase):
    def make_proxy(self, upstream, status_ttl_ms=60000, cache_ttl_ms=60000):
        proxy = SerializedAlpacaProxy(
            target_host="seestar.invalid",
            target_port=32323,
            cooldown_ms=0,
            timeout_s=1.0,
            cache_ttl_ms=cache_ttl_ms,
            status_ttl_ms=status_ttl_ms,
        )
        proxy.client = upstream
        self.addCleanup(proxy.shutdown)
        return proxy


class TestCacheHitsNeverBlock(ProxyTestCase):
    def test_cached_get_is_not_blocked_by_a_slow_upstream_call(self):
        """The regression this change exists for.

        A cache hit must not queue behind another thread's hardware call --
        that is how `connected` reached 5.6 s while the mount was healthy.
        """
        upstream = FakeUpstream(values={"connected": True})
        proxy = self.make_proxy(upstream)

        # Warm the cache for `connected`.
        proxy.forward("GET", "/api/v1/telescope/0/connected?ClientID=1", {}, None)
        self.assertEqual(upstream.count("connected"), 1)

        # One thread starts a cache-miss GET that holds the hardware for 1 s.
        upstream.delay = 1.0
        slow = threading.Thread(
            target=proxy.forward,
            args=("GET", "/api/v1/telescope/0/declinationrate?ClientID=1", {}, None),
        )
        slow.start()
        time.sleep(0.05)  # let it take the upstream lock

        started = time.monotonic()
        status, _headers, body = proxy.forward(
            "GET", "/api/v1/telescope/0/connected?ClientID=1", {}, None
        )
        elapsed = time.monotonic() - started
        slow.join(timeout=5)

        self.assertEqual(status, 200)
        self.assertLess(elapsed, 0.1, f"cache hit waited {elapsed:.3f}s")
        self.assertEqual(json.loads(body)["Value"], True)
        self.assertEqual(upstream.count("connected"), 1, "cache hit went upstream")

    def test_stale_value_is_served_immediately_and_refreshed(self):
        upstream = FakeUpstream(values={"siderealtime": 1.0})
        proxy = self.make_proxy(upstream, status_ttl_ms=1)

        proxy.forward("GET", "/api/v1/telescope/0/siderealtime?ClientID=1", {}, None)
        time.sleep(0.01)  # let it expire

        upstream.delay = 0.5  # a refresh would block for half a second
        started = time.monotonic()
        status, _h, body = proxy.forward(
            "GET", "/api/v1/telescope/0/siderealtime?ClientID=1", {}, None
        )
        elapsed = time.monotonic() - started

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["Value"], 1.0)
        self.assertLess(elapsed, 0.1, "stale read blocked on the refresh")

        # The queued refresh does reach the device, and replaces the value.
        upstream.values["siderealtime"] = 2.0
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if upstream.count("siderealtime") >= 2 and not proxy.queued:
                break
            time.sleep(0.02)
        self.assertGreaterEqual(upstream.count("siderealtime"), 2)

    def test_not_implemented_property_is_cached_like_a_capability(self):
        """`devicestate` answers 1024 on this driver and N.I.N.A. polls it every cycle."""
        upstream = FakeUpstream()
        upstream.not_implemented = {"devicestate"}
        proxy = self.make_proxy(upstream, status_ttl_ms=1)
        path = "/api/v1/telescope/0/devicestate?ClientID=1"

        proxy.forward("GET", path, {}, None)
        time.sleep(0.01)  # well past the status TTL
        status, _h, body = proxy.forward("GET", path, {}, None)

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["ErrorNumber"], 1024)
        self.assertEqual(
            upstream.count("devicestate"), 1, "an unimplemented property was re-asked"
        )

    def test_live_errors_are_never_cached(self):
        upstream = FakeUpstream()
        upstream.error_endpoints = {"siderealtime": 1039}
        proxy = self.make_proxy(upstream)
        path = "/api/v1/telescope/0/siderealtime?ClientID=1"

        proxy.forward("GET", path, {}, None)
        proxy.forward("GET", path, {}, None)

        self.assertEqual(
            upstream.count("siderealtime"), 2, "a live error was shadowed in the cache"
        )


class TestWrites(ProxyTestCase):
    def test_put_shadows_its_own_property(self):
        upstream = FakeUpstream(values={"connected": False})
        proxy = self.make_proxy(upstream)
        path = "/api/v1/telescope/0/connected"

        proxy.forward("GET", f"{path}?ClientID=1", {}, None)

        status, _h, _b = proxy.forward(
            "PUT",
            f"{path}?ClientID=1",
            {},
            b"Connected=True&ClientID=1&ClientTransactionID=7",
        )
        self.assertEqual(status, 200)

        status, _h, body = proxy.forward("GET", f"{path}?ClientID=1", {}, None)
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body)["Value"], True, "read-back did not follow the write"
        )
        self.assertEqual(
            upstream.count("connected"), 2, "read-back went upstream instead of shadow"
        )

    def test_put_keeps_static_capabilities(self):
        upstream = FakeUpstream(values={"name": "Seestar"})
        proxy = self.make_proxy(upstream)

        proxy.forward("GET", "/api/v1/telescope/0/name?ClientID=1", {}, None)
        proxy.forward(
            "PUT",
            "/api/v1/telescope/0/tracking?ClientID=1",
            {},
            b"Tracking=True&ClientID=1",
        )
        status, _h, body = proxy.forward(
            "GET", "/api/v1/telescope/0/name?ClientID=1", {}, None
        )

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["Value"], "Seestar")
        self.assertEqual(upstream.count("name"), 1, "static entry was wiped by a write")

    def test_upstream_failure_marks_device_disconnected(self):
        upstream = FakeUpstream(values={"connected": True})
        proxy = self.make_proxy(upstream)
        path = "/api/v1/telescope/0/connected"
        proxy.forward("GET", f"{path}?ClientID=1", {}, None)

        upstream.fail = True
        status, _h, _b = proxy.forward(
            "PUT", "/api/v1/telescope/0/tracking?ClientID=1", {}, b"Tracking=True"
        )
        self.assertEqual(status, 502)

        status, _h, body = proxy.forward("GET", f"{path}?ClientID=1", {}, None)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["Value"], False)


class TestPathHandling(unittest.TestCase):
    def test_transaction_id_is_stripped_but_other_params_kept(self):
        proxy = SerializedAlpacaProxy.__new__(SerializedAlpacaProxy)
        stripped = proxy._strip_transaction_id(
            "/api/v1/switch/0/getswitchvalue?ClientID=61309&ClientTransactionID=5&Id=0"
        )
        self.assertNotIn("ClientTransactionID", stripped)
        self.assertIn("Id=0", stripped)
        self.assertIn("ClientID=61309", stripped)

    def test_split_identifies_device_and_endpoint(self):
        proxy = SerializedAlpacaProxy.__new__(SerializedAlpacaProxy)
        clean, device, endpoint = proxy._split(
            "/api/v1/telescope/0/RightAscension?ClientID=1"
        )
        self.assertEqual(clean, "/api/v1/telescope/0/rightascension")
        self.assertEqual(device, "/api/v1/telescope/0")
        self.assertEqual(endpoint, "rightascension")


if __name__ == "__main__":
    unittest.main()

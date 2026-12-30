#!/usr/bin/env -S uv run --no-project --isolated --with httpx python
"exec" "/usr/bin/env" "-S" "uv run --no-project --isolated --with httpx python $0 $@"

"""
alpaca proxy to stop NINA from hammering the Seestar

Serving model
-------------
N.I.N.A. fires a burst of Alpaca GETs every device-poll cycle (Options ->
Device Polling Interval, raised to 10 s here) and holds each HTTP socket open
until the proxy answers. The Seestar can only be driven serially and at a safe
pace, so the two are decoupled:

* **Every cacheable GET is answered from memory, immediately.** A value that
  is known but expired is answered *stale* while a refresh is queued
  (stale-while-revalidate), so an HTTP socket is never held while the hardware
  queue drains. Only a cold path, with nothing known yet, goes upstream inline.
* **One background worker owns the hardware.** Refreshes run strictly one at a
  time, in order, with the cooldown between them: the only place the cooldown
  is ever paid.
* **PUT/POST stay synchronous** but never block a GET (separate locks). They
  cost <= 1.5 s in practice, and N.I.N.A. treats the 200 as the handshake —
  acknowledging `connected=True` before the hardware link is up would make the
  next `connected` read lie. A successful write shadows its own property from
  the request body and expires only the *other* dynamic entries for that
  device, which then refresh in the background. The whole cache is never wiped
  (that wipe made every poll after every PUT miss and stampede the Seestar).

Why this shape, measured on 34,232 requests over ~18 h before the change: no
single request hit N.I.N.A.'s 10 s StandardResponseTimeout, but the tail
reached 6.9 s and `GET .../connected` — 24 % of all traffic, and the probe
N.I.N.A. uses to decide a device is dead — was seen at 5.6 s (switch) and
4.5 s (focuser). All of that tail was cache *hits* waiting behind another
thread's upstream call while one global lock was held for the whole request.
"""

import argparse
import json
import logging
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s.%(msecs)03d [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("alpaca-proxy")

# Endpoints whose values never change while connected
STATIC_ENDPOINTS = {
    "name",
    "description",
    "driverinfo",
    "driverversion",
    "interfaceversion",
    "pixelsizex",
    "pixelsizey",
    "electronsperadu",
    "exposuremin",
    "exposuremax",
    "exposureresolution",
    "maxbinx",
    "maxbiny",
    "cameraxsize",
    "cameraysize",
    "maxadu",
    "fullwellcapacity",
    "sensorname",
    "sensortype",
    "bayeroffsetx",
    "bayeroffsety",
    "cangetcoolerpower",
    "cansetccdtemperature",
    "canabortexposure",
    "canstopexposure",
    "canpulseguide",
    "canfastreadout",
    "canasymmetricbin",
    "gainmin",
    "gainmax",
    "gains",
    "offsetmin",
    "offsetmax",
    "offsets",
    "readoutmodes",
    "supportedactions",
    # Capabilities and labels that are fixed for the life of the device: they
    # are read on every connect handshake, so caching them across a reconnect
    # is what keeps a handshake inside N.I.N.A.'s 10s device-poll budget.
    "cansetguiderates",
    "tempcompavailable",
    "getswitchname",
    "hasshutter",
}

# Status/telemetry endpoints safe to serve from the shadow state. Everything
# here is re-read on N.I.N.A.'s device-poll cycle, and every one of these
# otherwise reaches the Seestar on each cycle.
TTL_ENDPOINTS = {
    "connected",
    "camerastate",
    "ccdtemperature",
    "heatsinktemperature",
    "cooleron",
    "coolerpower",
    "setccdtemperature",
    "gain",
    "offset",
    "readoutmode",
    "binx",
    "biny",
    "startx",
    "starty",
    "numx",
    "numy",
    "fastreadout",
    "subexposureduration",
    "lastexposureduration",
    "lastexposurestarttime",
    # Mount/focuser/switch state N.I.N.A. polls on the same cycle.
    "rightascension",
    "declination",
    "altitude",
    "azimuth",
    "siderealtime",
    "utcdate",
    "tracking",
    "athome",
    "atpark",
    "ispulseguiding",
    "guideraterightascension",
    "guideratedeclination",
    "devicestate",
    "getswitchvalue",
    # Mount poll properties that were never cached before, which is why they
    # were among the slowest reads in the log (`athome` p50 0.40 s).
    "slewing",
    "trackingrate",
    "trackingrates",
    "alignmentmode",
    "cansettracking",
    "equatorialsystem",
    "canslew",
    "canslewasync",
    "canpark",
    "canunpark",
}

# The handful whose freshness N.I.N.A. actually depends on: exposure
# bookkeeping is read straight after a frame, `connected`/`camerastate` decide
# whether the rig is alive, and `slewing` decides whether the mount has stopped
# moving. These keep the short TTL.
FAST_TTL_ENDPOINTS = {
    "lastexposureduration",
    "lastexposurestarttime",
    "connected",
    "camerastate",
    "slewing",
}

# Writes whose response settles the property: never refreshed optimistically
# past the value the client just set.
BOOL_ENDPOINTS = {
    "connected",
    "tracking",
    "atpark",
    "slewing",
    "ispulseguiding",
    "cooleron",
    "fastreadout",
}

# Alpaca's `PropertyNotImplemented` error number. N.I.N.A. polls a few
# properties every cycle that this driver simply does not implement (the
# mount's `devicestate` is the costly one), and the answer cannot change while
# the driver is loaded, so it is cached like a capability instead of being
# re-asked forever.
NOT_IMPLEMENTED_ERROR = 1024


class _Entry:
    """One cached Alpaca response."""

    __slots__ = ("expires_at", "payload")

    def __init__(self, payload: dict, expires_at: float):
        self.payload = payload
        self.expires_at = expires_at


class SerializedAlpacaProxy:
    def __init__(
        self,
        target_host: str,
        target_port: int,
        cooldown_ms: int,
        timeout_s: float,
        cache_ttl_ms: int,
        status_ttl_ms: int,
    ):
        self.target_base = f"http://{target_host}:{target_port}"
        self.cooldown_s = cooldown_ms / 1000.0
        self.cache_ttl_s = cache_ttl_ms / 1000.0
        # Longer than N.I.N.A.'s ~10s device-poll cycle, so a status read is
        # served from cache instead of reaching the scope once per cycle.
        self.status_ttl_s = status_ttl_ms / 1000.0
        self.client = httpx.Client(base_url=self.target_base, timeout=timeout_s)

        # Two locks, deliberately:
        #   state_lock    — guards `cache`/`queued`/`last_path`, held for
        #                   microseconds and never across I/O.
        #   upstream_lock — held for the whole of one hardware transaction.
        # Keeping them apart is the point of this revision: formerly one lock
        # wrapped both, so a cache HIT waited behind another thread's 6.9 s
        # upstream call. That is how `connected` reached 5.6 s while the
        # hardware was perfectly healthy.
        self.state_lock = threading.Lock()
        self.upstream_lock = threading.Lock()

        self.last_request_end = 0.0
        self.request_counter = 0
        self.cache: dict[str, _Entry] = {}
        # Full request path (query included) last used for each clean path, so
        # the worker can replay the GET exactly as N.I.N.A. asked it.
        self.last_path: dict[str, str] = {}
        self.queued: set[str] = set()

        self._refresh_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._stop = threading.Event()
        self._worker = threading.Thread(
            target=self._refresh_worker, name="upstream-refresh", daemon=True
        )
        self._worker.start()

    # ------------------------------------------------------------------ paths

    @staticmethod
    def _split(path: str) -> tuple[str, str, str]:
        """(clean_path, device_path, endpoint) for an Alpaca request path."""
        parsed = urlsplit(path)
        clean_path = parsed.path.rstrip("/").lower()
        parts = clean_path.split("/")
        endpoint = parts[-1] if parts else ""
        device_path = "/".join(parts[:-1])
        return clean_path, device_path, endpoint

    @staticmethod
    def _strip_transaction_id(path: str) -> str:
        """Replay path without the client's transaction id.

        The device may deduplicate on ClientTransactionID, and replaying a
        value N.I.N.A. generated for one request would be wrong anyway. Every
        other query pair (e.g. the switch's `Id=0`) is preserved.
        """
        parsed = urlsplit(path)
        if not parsed.query:
            return path
        pairs = [
            chunk
            for chunk in parsed.query.split("&")
            if chunk and chunk.split("=", 1)[0].lower() != "clienttransactionid"
        ]
        query = "&".join(pairs)
        return f"{parsed.path}?{query}" if query else parsed.path

    @staticmethod
    def _extract_client_tx_id(query: str) -> int:
        params = parse_qs(query)
        for key, vals in params.items():
            if key.lower() == "clienttransactionid" and vals:
                try:
                    return int(vals[0])
                except ValueError:
                    return 0
        return 0

    def _is_cacheable(self, endpoint: str) -> bool:
        return endpoint in STATIC_ENDPOINTS or endpoint in TTL_ENDPOINTS

    def _ttl_for(self, endpoint: str) -> float:
        if endpoint in STATIC_ENDPOINTS:
            return float("inf")
        if endpoint in FAST_TTL_ENDPOINTS:
            return self.cache_ttl_s
        return self.status_ttl_s

    # ------------------------------------------------------------------ cache

    def _lookup(self, clean_path: str) -> _Entry | None:
        with self.state_lock:
            return self.cache.get(clean_path)

    def _store(self, clean_path: str, endpoint: str, payload: dict) -> None:
        error_number = payload.get("ErrorNumber", 0)
        if error_number == NOT_IMPLEMENTED_ERROR:
            # `PropertyNotImplemented` is permanent for the life of the loaded
            # driver, and N.I.N.A. polls some of these every cycle (the mount's
            # `devicestate` is the expensive one at 0.2-1.4 s per call). Cache
            # it like a capability rather than paying upstream for it forever.
            ttl = float("inf")
        elif error_number != 0:
            # Any other error is a live failure: never shadow it. N.I.N.A. must
            # see the failure, and a good reading must not be overwritten by a
            # failed one.
            return
        else:
            ttl = self._ttl_for(endpoint)
        with self.state_lock:
            self.cache[clean_path] = _Entry(payload, time.monotonic() + ttl)

    def _reply(self, payload: dict, path: str) -> tuple[int, dict, bytes]:
        tx_id = self._extract_client_tx_id(urlsplit(path).query)
        reply = dict(payload)
        reply["ClientTransactionID"] = tx_id
        body = json.dumps(reply, separators=(",", ":")).encode("utf-8")
        return 200, {"Content-Type": "application/json"}, body

    def _schedule_refresh(self, clean_path: str, path: str) -> None:
        """Queue one background refresh of `clean_path` (deduplicated)."""
        with self.state_lock:
            self.last_path[clean_path] = path
            if clean_path in self.queued:
                return
            self.queued.add(clean_path)
        self._refresh_queue.put((clean_path, path))

    def _expire_device(self, device_path: str, keep: str | None) -> None:
        """Expire one device's dynamic entries after a successful write.

        STATIC entries are kept — capabilities cannot change, and wiping them
        is what made every reconnect handshake re-read ~15 endpoints through
        the cooldown and blow the device-poll budget. `keep` names the property
        the write itself settled, which is shadowed instead of expired.
        """
        expired: list[str] = []
        with self.state_lock:
            for clean, entry in self.cache.items():
                if not clean.startswith(device_path + "/"):
                    continue
                endpoint = clean.rsplit("/", 1)[-1]
                if endpoint in STATIC_ENDPOINTS or endpoint == keep:
                    continue
                entry.expires_at = 0.0
                expired.append(clean)
            replay = {clean: self.last_path.get(clean) for clean in expired}
        for clean in expired:
            path = replay.get(clean)
            if path:
                self._schedule_refresh(clean, path)

    def _shadow_write(
        self, device_path: str, endpoint: str, body: bytes | None
    ) -> bool:
        """Fold a just-accepted write into the shadow state.

        Alpaca PUT bodies are form-encoded (`Connected=True&ClientID=...`).
        Shadowing the written property means N.I.N.A.'s immediate read-back
        sees what it set, instead of a pre-write value a stale entry still
        holds. Returns True when the property was shadowed.
        """
        if not body or endpoint not in TTL_ENDPOINTS:
            return False
        try:
            form = parse_qs(body.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError):
            return False
        # The first non-transaction parameter is the value being written.
        value = None
        for key, vals in form.items():
            if key.lower() in ("clientid", "clienttransactionid"):
                continue
            if vals:
                value = vals[0]
                break
        if value is None:
            return False

        clean_path = f"{device_path}/{endpoint}"
        with self.state_lock:
            entry = self.cache.get(clean_path)
            if entry is None:
                return False
            shadow = dict(entry.payload)
            if endpoint in BOOL_ENDPOINTS:
                shadow["Value"] = value.strip().lower() in ("true", "1")
            else:
                try:
                    shadow["Value"] = int(value)
                except ValueError:
                    try:
                        shadow["Value"] = float(value)
                    except ValueError:
                        shadow["Value"] = value
            entry.payload = shadow
            entry.expires_at = time.monotonic() + self._ttl_for(endpoint)
        return True

    def _absorb(
        self, method: str, path: str, body: bytes | None, content: bytes
    ) -> None:
        """Fold a successful response into the shadow state."""
        clean_path, device_path, endpoint = self._split(path)

        if method in ("PUT", "POST"):
            settled = self._shadow_write(device_path, endpoint, body)
            self._expire_device(device_path, keep=endpoint if settled else None)
            return

        if method != "GET" or not self._is_cacheable(endpoint):
            return
        try:
            payload = json.loads(content.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        self._store(clean_path, endpoint, payload)

    def _mark_disconnected(self, path: str) -> None:
        _clean, device_path, _endpoint = self._split(path)
        disconnected = {
            "Value": False,
            "ClientTransactionID": 0,
            "ServerTransactionID": 0,
            "ErrorNumber": 0,
            "ErrorMessage": "",
        }
        with self.state_lock:
            for clean, entry in self.cache.items():
                if clean.startswith(device_path + "/") and clean.endswith("/connected"):
                    entry.payload = dict(disconnected)
                    entry.expires_at = time.monotonic() + self.cache_ttl_s

    # --------------------------------------------------------------- upstream

    def _upstream(
        self, method: str, path: str, headers: dict, body: bytes | None
    ) -> tuple[int, dict, bytes]:
        """One serialised hardware transaction. Caller holds upstream_lock."""
        self.request_counter += 1
        req_id = self.request_counter

        # Cooldown since the previous upstream request finished. Paid only
        # here — never on the response path of a cache hit.
        now = time.monotonic()
        elapsed = now - self.last_request_end
        if self.last_request_end > 0 and elapsed < self.cooldown_s:
            time.sleep(self.cooldown_s - elapsed)

        fwd_headers = {
            k: v
            for k, v in headers.items()
            if k.lower()
            not in ("host", "connection", "content-length", "transfer-encoding")
        }

        body_preview = body.decode("utf-8", errors="replace").strip() if body else ""
        logger.info(
            f"#{req_id} -> {method} {path} {f'| Body: {body_preview}' if body_preview else ''}"
        )

        start_t = time.monotonic()
        try:
            resp = self.client.request(
                method=method, url=path, headers=fwd_headers, content=body
            )
            duration_ms = (time.monotonic() - start_t) * 1000.0
            self.last_request_end = time.monotonic()

            resp_preview = resp.text[:200].replace("\n", " ")
            logger.info(
                f"#{req_id} <- {resp.status_code} ({duration_ms:.1f}ms) | {resp_preview}"
            )

            if resp.status_code == 200:
                self._absorb(method, path, body, resp.content)

            resp_headers = {
                k: v
                for k, v in resp.headers.items()
                if k.lower()
                not in ("transfer-encoding", "content-encoding", "content-length")
            }
            return resp.status_code, resp_headers, resp.content

        except httpx.RequestError as exc:
            duration_ms = (time.monotonic() - start_t) * 1000.0
            self.last_request_end = time.monotonic()
            logger.error(
                f"#{req_id} !! SEESTAR CONNECTION FAILED ({duration_ms:.1f}ms) on {method} {path}: {exc}"
            )
            # The link is gone: stop claiming the device is connected, or
            # N.I.N.A. keeps polling a device that will never answer.
            self._mark_disconnected(path)
            error_payload = json.dumps(
                {
                    "ErrorNumber": 1024,
                    "ErrorMessage": f"Proxy upstream failure: {exc}",
                }
            ).encode()
            return 502, {"Content-Type": "application/json"}, error_payload

    def _refresh_worker(self) -> None:
        """Owns the hardware: one refresh at a time, in order, with cooldown."""
        while not self._stop.is_set():
            try:
                clean_path, path = self._refresh_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                # Re-read `last_path` so a queued entry refreshes against the
                # most recent request path (query params can differ).
                with self.state_lock:
                    latest = self.last_path.get(clean_path, path)
                with self.upstream_lock:
                    self._upstream("GET", self._strip_transaction_id(latest), {}, None)
            except Exception as exc:  # noqa: BLE001 - never let the worker die
                logger.error(f"refresh of {clean_path} failed: {exc}")
            finally:
                with self.state_lock:
                    self.queued.discard(clean_path)
                self._refresh_queue.task_done()

    def shutdown(self) -> None:
        self._stop.set()
        self._worker.join(timeout=2.0)
        self.client.close()

    # ---------------------------------------------------------------- forward

    def forward(
        self, method: str, path: str, headers: dict, body: bytes | None
    ) -> tuple[int, dict, bytes]:
        clean_path, _device_path, endpoint = self._split(path)
        cacheable = method == "GET" and self._is_cacheable(endpoint)

        if cacheable:
            entry = self._lookup(clean_path)
            if entry is not None:
                if time.monotonic() >= entry.expires_at:
                    # Stale-while-revalidate: answer NOW, refresh behind the
                    # client's back. This keeps the socket open for
                    # microseconds instead of queueing behind the hardware.
                    self._schedule_refresh(clean_path, path)
                return self._reply(entry.payload, path)

        # Cold path (nothing known yet) or a write: this one must go upstream.
        with self.upstream_lock:
            if cacheable:
                # Double-check: a refresh may have landed while we waited.
                entry = self._lookup(clean_path)
                if entry is not None:
                    return self._reply(entry.payload, path)
            return self._upstream(method, path, headers, body)


def make_handler(proxy: SerializedAlpacaProxy):
    class ProxyHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self._handle()

        def do_PUT(self):
            self._handle()

        def do_POST(self):
            self._handle()

        def _handle(self):
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length) if content_length > 0 else None

            status, resp_headers, resp_body = proxy.forward(
                method=self.command,
                path=self.path,
                headers=dict(self.headers),
                body=body,
            )

            self.send_response(status)
            for k, v in resp_headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def log_message(self, format, *args):
            pass

    return ProxyHandler


def main():
    parser = argparse.ArgumentParser(
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        description="Serializing ASCOM Alpaca Proxy for ZWO Seestar",
    )
    parser.add_argument(
        "--seestar-ip", default="10.0.0.1", help="IP address of the Seestar"
    )
    parser.add_argument(
        "--seestar-port", type=int, default=32323, help="Seestar Alpaca port"
    )
    parser.add_argument("--listen-host", default="0.0.0.0", help="Local bind IP")
    parser.add_argument(
        "--listen-port", type=int, default=32323, help="Local listen port for N.I.N.A."
    )
    parser.add_argument(
        "--cooldown-ms",
        type=int,
        default=300,  # 200 caused a crash
        help="Minimum delay in ms between upstream requests. Paid only by the "
        "background worker, never by a cache hit",
    )
    parser.add_argument(
        "--cache-ttl-ms",
        type=int,
        default=2000,
        help="TTL in ms for cached exposure-bookkeeping GET responses",
    )
    parser.add_argument(
        "--status-ttl-ms",
        type=int,
        default=11000,
        help="TTL in ms for cached status/position GET responses; keep it above "
        "N.I.N.A.'s ~10s device-poll cycle so polls are served from cache "
        "instead of reaching the Seestar once per cycle",
    )
    parser.add_argument(
        "--timeout", type=float, default=10.0, help="Upstream HTTP timeout in seconds"
    )
    args = parser.parse_args()

    proxy = SerializedAlpacaProxy(
        target_host=args.seestar_ip,
        target_port=args.seestar_port,
        cooldown_ms=args.cooldown_ms,
        timeout_s=args.timeout,
        cache_ttl_ms=args.cache_ttl_ms,
        status_ttl_ms=args.status_ttl_ms,
    )

    server = ThreadingHTTPServer(
        (args.listen_host, args.listen_port), make_handler(proxy)
    )
    logger.info(
        f"Listening on http://{args.listen_host}:{args.listen_port} -> "
        f"http://{args.seestar_ip}:{args.seestar_port} "
        f"(cooldown: {args.cooldown_ms}ms, cache TTL: {args.cache_ttl_ms}ms, "
        f"status TTL: {args.status_ttl_ms}ms)"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down proxy.")
        server.server_close()
        proxy.shutdown()


if __name__ == "__main__":
    main()

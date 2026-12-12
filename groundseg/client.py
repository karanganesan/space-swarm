"""Typed REST transport for the Space Race company plane.

Retry policy (from /docs/protocol §2):
  * SAFE to retry on 429/502/503/504/connection reset with 0.35 -> 0.8 -> 1.6 s backoff:
      every GET, POST /v1/company/ws-ticket, POST /v1/company/actions WITH idempotency_key.
  * NEVER retried: actions without idempotency_key, /v1/register, metered test stands.

Transport uses a thread-safe per-host HTTP/1.1 Keep-Alive connection pool
(`http.client.HTTPSConnection` / `HTTPConnection`) with automatic reconnect on
closed/stale connections, and falls back to `urllib.request` when `HTTP_PROXY` /
`HTTPS_PROXY` is active for the target host.

Metered endpoints (/v1/company/telemetry, /v1/company/state, test stands) go through
explicit methods that require the caller to acknowledge the cost.
"""
from __future__ import annotations

import gzip
import http.client
import json
import logging
import random
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from .config import Config

log = logging.getLogger("groundseg.client")

SAFE_RETRY_STATUS = {429, 502, 503, 504}
BACKOFF_S = (0.35, 0.8, 1.6)

_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


class ApiError(Exception):
    def __init__(self, status: int, body: Any, method: str, path: str):
        self.status = status
        self.body = body
        self.method = method
        self.path = path
        super().__init__(f"{method} {path} -> HTTP {status}: {str(body)[:400]}")

    @property
    def code(self) -> str | None:
        return self.body.get("error") if isinstance(self.body, dict) else None


class AmbiguousTransportError(Exception):
    """Raised when a non-retryable POST lost its connection after send: outcome unknown."""


@dataclass
class Response:
    status: int
    body: Any
    headers: dict


class _ConnectionPool:
    """Thread-safe per-(scheme, host, port) HTTP/1.1 Keep-Alive connection pool."""

    def __init__(self, timeout_s: float, max_per_host: int = 8):
        self.timeout_s = timeout_s
        self.max_per_host = max_per_host
        self._lock = threading.Lock()
        self._pool: dict[tuple[str, str, int], list[http.client.HTTPConnection]] = {}
        self._ssl_context: ssl.SSLContext | None = None

    def _get_ssl_context(self) -> ssl.SSLContext:
        if self._ssl_context is None:
            self._ssl_context = ssl.create_default_context()
        return self._ssl_context

    def _make(self, scheme: str, host: str, port: int) -> http.client.HTTPConnection:
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=self.timeout_s, context=self._get_ssl_context())
        return http.client.HTTPConnection(host, port, timeout=self.timeout_s)

    def acquire(self, scheme: str, host: str, port: int) -> tuple[http.client.HTTPConnection, bool]:
        key = (scheme, host, port)
        with self._lock:
            bucket = self._pool.get(key)
            while bucket:
                conn = bucket.pop()
                if conn.sock is not None:
                    return conn, True
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        return self._make(scheme, host, port), False

    def release(self, scheme: str, host: str, port: int, conn: http.client.HTTPConnection, *, keep_alive: bool) -> None:
        if not keep_alive or conn.sock is None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            return
        key = (scheme, host, port)
        with self._lock:
            bucket = self._pool.setdefault(key, [])
            if len(bucket) < self.max_per_host:
                bucket.append(conn)
                return
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

    def close_all(self) -> None:
        with self._lock:
            buckets = list(self._pool.values())
            self._pool.clear()
        for bucket in buckets:
            for conn in bucket:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass


class SpaceRaceClient:
    def __init__(
        self,
        cfg: Config,
        timeout_s: float = 20.0,
        user_agent: str = "albion-groundseg/0.1",
        require_human_approval: bool = True,
    ):
        self.cfg = cfg
        self.timeout_s = timeout_s
        self.user_agent = user_agent
        self.require_human_approval = bool(require_human_approval)
        self._opener = urllib.request.build_opener()  # fallback when HTTP_PROXY / HTTPS_PROXY is set
        self._pool = _ConnectionPool(timeout_s=timeout_s)

    def close(self) -> None:
        """Close all pooled HTTP/1.1 Keep-Alive connections."""
        self._pool.close_all()

    def __enter__(self) -> "SpaceRaceClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # ------------------------------------------------------------------ transport
    @staticmethod
    def _use_proxy(scheme: str, host: str) -> bool:
        proxies = urllib.request.getproxies()
        if not proxies:
            return False
        if scheme not in proxies and "all" not in proxies:
            return False
        return not urllib.request.proxy_bypass(host)

    def _send_pooled(self, method: str, parts: urllib.parse.SplitResult, target: str,
                     headers: dict[str, str], data: bytes | None, *, retry_safe: bool
                     ) -> tuple[int, bytes, http.client.HTTPMessage]:
        scheme = (parts.scheme or "http").lower()
        host = parts.hostname or ""
        port = parts.port or (443 if scheme == "https" else 80)
        req_headers = dict(headers)
        req_headers.setdefault("Connection", "keep-alive")

        # Allow one immediate reconnect if a pooled (reused) connection turns out stale.
        for reconnect_try in range(2):
            conn, reused = self._pool.acquire(scheme, host, port)
            request_sent = False
            try:
                conn.request(method, target, body=data, headers=req_headers)
                request_sent = True
                r = conn.getresponse()
                raw = r.read()
                resp_headers = r.headers
                status = r.status
                conn_hdr = (resp_headers.get("Connection") or "").lower()
                keep_alive = (not r.will_close) and ("close" not in conn_hdr)
                self._pool.release(scheme, host, port, conn, keep_alive=keep_alive)
                return status, raw, resp_headers
            except _STALE_CONN_ERRORS:
                self._pool.release(scheme, host, port, conn, keep_alive=False)
                # Safe to immediately reconnect on a fresh socket if the connection was pooled
                # and either the request is retry-safe or it failed before sending.
                if reused and reconnect_try == 0 and (retry_safe or not request_sent):
                    log.debug("reconnecting stale %s://%s:%s connection", scheme, host, port)
                    continue
                raise
            except Exception:
                self._pool.release(scheme, host, port, conn, keep_alive=False)
                raise
        raise RuntimeError("unreachable pooled reconnect state")

    def _send_via_opener(self, method: str, url: str, headers: dict[str, str], data: bytes | None
                         ) -> tuple[int, bytes, Any]:
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout_s) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def _request(self, method: str, path: str, *, params: dict | None = None, body: Any = None,
                 retry_safe: bool, auth: bool = True) -> Response:
        url = self.cfg.base_url + path
        if params:
            q = {k: v for k, v in params.items() if v is not None}
            if q:
                url += ("&" if "?" in url else "?") + urllib.parse.urlencode(q)
        data = None
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": self.user_agent,
            "X-Spacerace-Source": self.cfg.source_tag,
        }
        if auth:
            headers["Authorization"] = f"Bearer {self.cfg.token}"
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"

        parts = urllib.parse.urlsplit(url)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        use_proxy = self._use_proxy((parts.scheme or "http").lower(), parts.hostname or "")

        attempts = len(BACKOFF_S) + 1 if retry_safe else 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                if use_proxy:
                    status, raw, resp_headers = self._send_via_opener(method, url, headers, data)
                else:
                    status, raw, resp_headers = self._send_pooled(method, parts, target, headers, data,
                                                                  retry_safe=retry_safe)
            except (urllib.error.URLError, http.client.HTTPException, ConnectionError, OSError,
                    socket.timeout, TimeoutError) as e:
                last_exc = e
                if retry_safe and attempt < attempts - 1:
                    wait = BACKOFF_S[attempt] * (1 + 0.2 * random.random())
                    log.warning("%s %s transport error %r, retrying in %.2fs", method, path, e, wait)
                    time.sleep(wait)
                    continue
                if method != "GET" and not retry_safe:
                    raise AmbiguousTransportError(f"{method} {path}: {e!r} (outcome unknown, not retried)") from e
                raise

            parsed = self._decode(raw, resp_headers)
            if status >= 400:
                if retry_safe and status in SAFE_RETRY_STATUS and attempt < attempts - 1:
                    wait = self._retry_after(resp_headers, attempt)
                    log.warning("%s %s -> %s, retrying in %.2fs", method, path, status, wait)
                    time.sleep(wait)
                    continue
                raise ApiError(status, parsed, method, path)
            return Response(status, parsed, dict(resp_headers))
        raise RuntimeError(f"unreachable: {last_exc!r}")

    @staticmethod
    def _decode(raw: bytes, headers) -> Any:
        if headers and (headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
        if not raw:
            return None
        ctype = (headers.get("Content-Type") or "") if headers else ""
        text = raw.decode("utf-8", "replace")
        if "json" in ctype or text[:1] in "{[":
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text
        return text

    @staticmethod
    def _retry_after(headers, attempt: int) -> float:
        try:
            ra = float(headers.get("Retry-After"))
        except (TypeError, ValueError):
            ra = 0.0
        return max(ra, BACKOFF_S[attempt]) * (1 + 0.2 * random.random())

    def get(self, path: str, **params) -> Any:
        return self._request("GET", path, params=params, retry_safe=True).body

    # ------------------------------------------------------------------ $0 endpoints
    def health(self) -> dict: return self.get("/v1/health")
    def event(self) -> dict: return self.get("/v1/event")
    def whoami(self) -> dict: return self.get("/v1/company/whoami")
    def catalog(self) -> dict: return self.get("/v1/catalog")
    def market_macro(self) -> dict: return self.get("/v1/market/macro")
    def orderbook(self, node_id: str | None = None, commodity: str | None = None) -> dict:
        return self.get("/v1/market/orderbook", node_id=node_id, commodity=commodity)
    def rfps(self) -> dict: return self.get("/v1/rfps")
    def p2p_listings(self) -> dict: return self.get("/v1/p2p/listings")
    def p2p_contracts(self) -> dict: return self.get("/v1/p2p/contracts")
    def comms(self, since_tick: int | None = None) -> dict: return self.get("/v1/comms", since_tick=since_tick)
    def leaderboard(self) -> dict: return self.get("/v1/leaderboard")
    def events(self, since_tick: int | None = None) -> dict:
        return self.get("/v1/company/events", since_tick=since_tick)

    def stream_page(self, after_seq: int, limit: int = 1000) -> dict:
        return self.get("/v1/company/stream", after_seq=after_seq, limit=max(1, min(1000, limit)))

    def mint_ws_ticket(self) -> dict:
        return self._request("POST", "/v1/company/ws-ticket", body={}, retry_safe=True).body

    # ------------------------------------------------------------------ actions
    def post_actions(self, actions: list[dict], idempotency_key: str | None, *,
                     approval: Any = None, estimated_usd: float = 0.0) -> dict:
        """Enqueue 1..64 actions. 200 means *queued*; confirm via action_receipt packets.

        Only retried when an idempotency_key is supplied (server dedups by key).
        Any batch containing a launch or money-spending action requires a verified
        human ApprovalGrant from Navasini or Karan when `require_human_approval=True`.
        """
        if not 1 <= len(actions) <= 64:
            raise ValueError("1..64 actions per batch")
        if self.require_human_approval:
            from .approval import HumanApprovalRequired, classify_batch, verify_grant
            req_scopes, est_usd = classify_batch(actions, extra_estimated_usd=estimated_usd)
            if req_scopes:
                if approval is None:
                    raise HumanApprovalRequired(
                        f"Human approval from Navasini or Karan is required before executing "
                        f"{list(req_scopes)} actions (est. ${est_usd:,.2f}). "
                        f"Run 'gs approve --by navasini|karan --scope {','.join(req_scopes)}'.",
                        scopes=req_scopes,
                        estimated_usd=est_usd,
                    )
                verify_grant(approval, required_scopes=req_scopes, estimated_usd=est_usd,
                             idempotency_key=idempotency_key)
        body: dict[str, Any] = {"actions": actions}
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        return self._request("POST", "/v1/company/actions", body=body,
                             retry_safe=bool(idempotency_key)).body

    # ------------------------------------------------------------------ metered
    def telemetry_snapshot(self, *, compact: bool = True, i_accept_dsn_metering: bool = False,
                           approval: Any = None, require_approval: bool | None = None) -> dict:
        """Cold-recovery resync only (2 compact / 16 ticks, 1 full / 32 ticks free; then $150-$25,000)."""
        if not i_accept_dsn_metering:
            raise PermissionError("telemetry snapshots are DSN-metered; pass i_accept_dsn_metering=True")
        need_gate = (not compact) if require_approval is None else bool(require_approval)
        if self.require_human_approval and need_gate:
            from .approval import HumanApprovalRequired, verify_grant
            if approval is None:
                raise HumanApprovalRequired(
                    "Human approval from Navasini or Karan is required for paid/full cold-recovery resyncs.",
                    scopes=("resync",),
                )
            verify_grant(approval, required_scopes=("resync",))
        return self.get("/v1/company/telemetry", compact=None if compact else 0)

    def test_stand_flight(self, request: dict, *, i_accept_fee_usd: float = 0.0, approval: Any = None) -> dict:
        """$2,000/run HITL flight stand. Never retried (double-charge risk). Requires Navasini/Karan approval."""
        if i_accept_fee_usd < 2000.0:
            raise PermissionError("flight stand costs $2,000/run; pass i_accept_fee_usd=2000")
        if self.require_human_approval:
            from .approval import HumanApprovalRequired, verify_grant
            if approval is None:
                raise HumanApprovalRequired(
                    "Human approval from Navasini or Karan is required for the $2,000/run HITL flight stand.",
                    scopes=("hitl",),
                    estimated_usd=2000.0,
                )
            verify_grant(approval, required_scopes=("hitl",), estimated_usd=2000.0)
        return self._request("POST", "/v1/company/test-stand/flight", body=request, retry_safe=False).body

    def test_stand_autonomy(self, request: dict, *, i_accept_fee_usd: float = 0.0, approval: Any = None) -> dict:
        """$750/run HITL autonomy stand. Never retried. Requires Navasini/Karan approval."""
        if i_accept_fee_usd < 750.0:
            raise PermissionError("autonomy stand costs $750/run; pass i_accept_fee_usd=750")
        if self.require_human_approval:
            from .approval import HumanApprovalRequired, verify_grant
            if approval is None:
                raise HumanApprovalRequired(
                    "Human approval from Navasini or Karan is required for the $750/run HITL autonomy stand.",
                    scopes=("hitl",),
                    estimated_usd=750.0,
                )
            verify_grant(approval, required_scopes=("hitl",), estimated_usd=750.0)
        return self._request("POST", "/v1/company/test-stand/autonomy", body=request, retry_safe=False).body

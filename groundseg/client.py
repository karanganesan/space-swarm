"""Typed REST transport for the Space Race company plane.

Retry policy (from /docs/protocol §2):
  * SAFE to retry on 429/502/503/504/connection reset with 0.35 -> 0.8 -> 1.6 s backoff:
      every GET, POST /v1/company/ws-ticket, POST /v1/company/actions WITH idempotency_key.
  * NEVER retried: actions without idempotency_key, /v1/register, metered test stands.

Metered endpoints (/v1/company/telemetry, /v1/company/state, test stands) go through
explicit methods that require the caller to acknowledge the cost.
"""
from __future__ import annotations

import gzip
import json
import logging
import random
import socket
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


class SpaceRaceClient:
    def __init__(self, cfg: Config, timeout_s: float = 20.0, user_agent: str = "albion-groundseg/0.1"):
        self.cfg = cfg
        self.timeout_s = timeout_s
        self.user_agent = user_agent
        self._opener = urllib.request.build_opener()  # honours HTTPS_PROXY / SSL_CERT_FILE

    # ------------------------------------------------------------------ transport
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

        attempts = len(BACKOFF_S) + 1 if retry_safe else 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with self._opener.open(req, timeout=self.timeout_s) as r:
                    return Response(r.status, self._decode(r.read(), r.headers), dict(r.headers))
            except urllib.error.HTTPError as e:
                raw = e.read()
                parsed = self._decode(raw, e.headers)
                if retry_safe and e.code in SAFE_RETRY_STATUS and attempt < attempts - 1:
                    wait = self._retry_after(e.headers, attempt)
                    log.warning("%s %s -> %s, retrying in %.2fs", method, path, e.code, wait)
                    time.sleep(wait)
                    continue
                raise ApiError(e.code, parsed, method, path) from None
            except (urllib.error.URLError, ConnectionError, socket.timeout, TimeoutError) as e:
                last_exc = e
                if retry_safe and attempt < attempts - 1:
                    wait = BACKOFF_S[attempt] * (1 + 0.2 * random.random())
                    log.warning("%s %s transport error %r, retrying in %.2fs", method, path, e, wait)
                    time.sleep(wait)
                    continue
                if method != "GET" and not retry_safe:
                    raise AmbiguousTransportError(f"{method} {path}: {e!r} (outcome unknown, not retried)") from e
                raise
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
    def post_actions(self, actions: list[dict], idempotency_key: str | None) -> dict:
        """Enqueue 1..64 actions. 200 means *queued*; confirm via action_receipt packets.

        Only retried when an idempotency_key is supplied (server dedups by key).
        """
        if not 1 <= len(actions) <= 64:
            raise ValueError("1..64 actions per batch")
        body: dict[str, Any] = {"actions": actions}
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        return self._request("POST", "/v1/company/actions", body=body,
                             retry_safe=bool(idempotency_key)).body

    # ------------------------------------------------------------------ metered
    def telemetry_snapshot(self, *, compact: bool = True, i_accept_dsn_metering: bool = False) -> dict:
        """Cold-recovery resync only (2 compact / 16 ticks, 1 full / 32 ticks free; then $150-$25,000)."""
        if not i_accept_dsn_metering:
            raise PermissionError("telemetry snapshots are DSN-metered; pass i_accept_dsn_metering=True")
        return self.get("/v1/company/telemetry", compact=None if compact else 0)

    def test_stand_flight(self, request: dict, *, i_accept_fee_usd: float = 0.0) -> dict:
        """$2,000/run HITL flight stand. Never retried (double-charge risk)."""
        if i_accept_fee_usd < 2000.0:
            raise PermissionError("flight stand costs $2,000/run; pass i_accept_fee_usd=2000")
        return self._request("POST", "/v1/company/test-stand/flight", body=request, retry_safe=False).body

    def test_stand_autonomy(self, request: dict, *, i_accept_fee_usd: float = 0.0) -> dict:
        """$750/run HITL autonomy stand. Never retried."""
        if i_accept_fee_usd < 750.0:
            raise PermissionError("autonomy stand costs $750/run; pass i_accept_fee_usd=750")
        return self._request("POST", "/v1/company/test-stand/autonomy", body=request, retry_safe=False).body

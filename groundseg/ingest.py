"""Persistent WebSocket stream ingestor (/docs/protocol §4).

State machine:
  1. mint single-use wst- ticket (POST /v1/company/ws-ticket)
  2. connect WS /ws/company/stream?ticket=..&after_seq=<persisted last_seq> (0 on first boot)
  3. `hello` -> epoch check:
       * epoch changed or hello.latest_seq < stored seq -> record epoch reset, cursor=0,
         HTTP backfill from 0, request one cold-recovery resync
       * buffer_evicted_before_seq past our cursor -> record gap, request resync
  4. data frames -> persist idempotently by (stream_epoch, seq); a seq jump triggers HTTP backfill
  5. `stream_lagged` -> HTTP backfill loop (limit=1000 while has_more)
  6. disconnect -> capped backoff 0.5 -> 1 -> 2 -> 5 s with a fresh ticket each time

All DB writes happen on the event-loop thread; blocking HTTP runs in worker threads.
A side task records public market data (macro, orderbook, RFPs, listings) for the strategic layer.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable

import websockets

from .client import ApiError, SpaceRaceClient
from .config import Config
from .db import GroundDB

log = logging.getLogger("groundseg.ingest")

RECONNECT_BACKOFF_S = (0.5, 1.0, 2.0, 5.0)
RESYNC_MIN_TICKS = 16          # automatic cold-recovery at most once per 16 ticks (2 compact are free)


class StreamIngestor:
    def __init__(self, cfg: Config, db: GroundDB, client: SpaceRaceClient, *,
                 auto_resync: bool = True, record_markets_every_s: float = 10.0,
                 on_packet: Callable[[dict], None] | None = None):
        self.cfg, self.db, self.client = cfg, db, client
        self.auto_resync = auto_resync
        self.record_markets_every_s = record_markets_every_s
        self.on_packet = on_packet
        self.epoch: int | None = None
        self.server_tick: int | None = None
        self._stop = asyncio.Event()
        self.stats = {"ws_frames": 0, "inserted": 0, "duplicates": 0, "backfills": 0, "reconnects": 0,
                      "epoch_resets": 0, "gaps": 0}

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------ main loop
    async def run_forever(self) -> None:
        tasks = [asyncio.create_task(self._stream_loop(), name="stream")]
        if self.record_markets_every_s > 0:
            tasks.append(asyncio.create_task(self._market_loop(), name="markets"))
        await self._stop.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _stream_loop(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                await self._session()
                attempt = 0
                # server closed cleanly: brief pause, then reconnect with a fresh ticket
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=RECONNECT_BACKOFF_S[0])
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - any failure -> reconnect with backoff
                wait = RECONNECT_BACKOFF_S[min(attempt, len(RECONNECT_BACKOFF_S) - 1)]
                attempt += 1
                self.stats["reconnects"] += 1
                log.warning("stream session ended: %r; reconnecting in %.1fs", e, wait)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass

    async def _session(self) -> None:
        ticket = (await asyncio.to_thread(self.client.mint_ws_ticket))["ticket"]
        stored_epoch, stored_seq = self.db.cursor()
        after = stored_seq if stored_epoch is not None else 0
        url = f"{self.cfg.ws_base}/ws/company/stream?ticket={ticket}&after_seq={after}"
        log.info("connecting stream after_seq=%s (stored epoch=%s)", after, stored_epoch)
        async with websockets.connect(url, open_timeout=20, ping_interval=20, ping_timeout=20,
                                      max_size=None, compression="deflate") as ws:
            hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
            if hello.get("kind") != "hello":
                raise RuntimeError(f"expected hello, got {str(hello)[:200]}")
            await self._on_hello(hello)
            async for raw in ws:
                if self._stop.is_set():
                    return
                frame = json.loads(raw)
                self.stats["ws_frames"] += 1
                await self._on_frame(frame)

    # ------------------------------------------------------------------ handlers
    async def _on_hello(self, h: dict) -> None:
        stored_epoch, stored_seq = self.db.cursor()
        epoch = int(h.get("stream_epoch", 0))
        latest = int(h.get("latest_seq", 0))
        self.server_tick = h.get("current_tick")
        self.db.set_meta("company_id", h.get("company_id"))
        self.db.set_meta("home_spaceport_id", h.get("home_spaceport_id"))
        self.db.set_meta("last_hello", h)
        log.info("hello: epoch=%s latest_seq=%s min_avail=%s tick=%s (stored epoch=%s seq=%s)",
                 epoch, latest, h.get("min_available_seq"), self.server_tick, stored_epoch, stored_seq)

        need_resync = False
        if stored_epoch is None:
            self.db.record_epoch_reset(epoch, None, 0, self.server_tick, "first_boot")
            need_resync = True
        elif epoch != stored_epoch or latest < stored_seq:
            log.error("EPOCH RESET: stored (%s,%s) -> server (%s, latest %s)", stored_epoch, stored_seq, epoch, latest)
            self.db.record_epoch_reset(epoch, stored_epoch, stored_seq, self.server_tick,
                                       "epoch_changed" if epoch != stored_epoch else "latest_seq_regressed")
            self.stats["epoch_resets"] += 1
            need_resync = True
        self.epoch = epoch

        _, cur = self.db.cursor()
        evicted = h.get("buffer_evicted_before_seq")
        if evicted is not None and int(evicted) > cur + 1:
            reason = "evicted_before_first_boot" if stored_epoch is None else "evicted_while_offline"
            self.db.record_gap(epoch, cur + 1, int(evicted) - 1, self.server_tick, reason)
            self.stats["gaps"] += 1
            need_resync = need_resync or stored_epoch is not None
            log.warning("gap: packets %s..%s evicted (%s)", cur + 1, int(evicted) - 1, reason)

        # After a reset the socket replays only seq > old cursor: backfill from 0 over HTTP.
        if cur < latest:
            await self._backfill("hello")
        if need_resync:
            await self._maybe_resync("hello")

    async def _on_frame(self, f: dict) -> None:
        kind = f.get("kind")
        if "seq" in f:
            _, cur = self.db.cursor()
            seq = int(f["seq"])
            if seq > cur + 1 and cur > 0:
                log.warning("seq jump %s -> %s; backfilling", cur, seq)
                await self._backfill("seq_jump")
            self._persist([f], "ws")
            if f.get("tick") is not None:
                self.server_tick = int(f["tick"])
            if self.on_packet:
                self.on_packet(f)
        elif kind == "stream_lagged":
            log.warning("stream_lagged skipped=%s latest=%s", f.get("skipped"), f.get("latest_seq"))
            await self._backfill("stream_lagged")
        elif kind == "hello":
            await self._on_hello(f)
        else:
            log.info("control frame %s: %s", kind, str(f)[:300])
            self.db.set_meta(f"last_control_{kind}", f)

    def _persist(self, packets: list[dict], source: str) -> None:
        assert self.epoch is not None
        ins, dup = self.db.ingest_packets(self.epoch, packets, source)
        self.stats["inserted"] += ins
        self.stats["duplicates"] += dup

    async def _backfill(self, reason: str) -> None:
        """HTTP cursor recovery over the 16-tick ring until has_more is false."""
        self.stats["backfills"] += 1
        for _ in range(200):
            _, cur = self.db.cursor()
            page = await asyncio.to_thread(self.client.stream_page, cur, 1000)
            pe = page.get("stream_epoch")
            if pe is not None and self.epoch is not None and int(pe) != self.epoch:
                log.error("epoch changed during backfill (%s -> %s)", self.epoch, pe)
                self.db.record_epoch_reset(int(pe), self.epoch, cur, page.get("current_tick"), "epoch_changed_backfill")
                self.epoch = int(pe)
                self.stats["epoch_resets"] += 1
                await self._maybe_resync("backfill_epoch")
                continue
            ev = page.get("buffer_evicted_before_seq")
            if ev is not None and int(ev) > cur + 1 and cur > 0:
                self.db.record_gap(self.epoch, cur + 1, int(ev) - 1, page.get("current_tick"), f"evicted:{reason}")
                self.stats["gaps"] += 1
                await self._maybe_resync("backfill_gap")
            pkts = page.get("packets") or []
            if pkts:
                self._persist(pkts, "http")
            if not page.get("has_more"):
                return
        log.error("backfill did not converge")

    async def _maybe_resync(self, reason: str) -> None:
        """One compact cold-recovery snapshot, budgeted to stay inside the free DSN quota."""
        if not self.auto_resync:
            self.db.set_meta("resync_requested", {"reason": reason, "at": time.time()})
            return
        last = self.db.get_meta("last_auto_resync_tick")
        tick = self.server_tick or 0
        if last is not None and tick - int(last) < RESYNC_MIN_TICKS:
            log.info("resync (%s) skipped: last auto resync at tick %s", reason, last)
            self.db.set_meta("resync_requested", {"reason": reason, "at": time.time()})
            return
        try:
            snap = await asyncio.to_thread(self.client.telemetry_snapshot, compact=True, i_accept_dsn_metering=True)
        except ApiError as e:
            log.error("cold resync failed: %s", e)
            return
        snap.pop("team", None)  # carries the bearer token as team_hash; never persist it
        if isinstance(snap.get("company"), dict):
            snap["company"].pop("team_hash", None)
        self.db.save_state_snapshot(int(snap.get("tick", tick)), True, snap)
        self.db.set_meta("last_auto_resync_tick", int(snap.get("tick", tick)))
        self.db.set_meta("resync_requested", None)
        fee = snap.get("dsn_downlink_fee_charged")
        log.info("cold resync saved (reason=%s, tick=%s, dsn_fee=%s)", reason, snap.get("tick"), fee)

    # ------------------------------------------------------------------ public market recorder
    async def _market_loop(self) -> None:
        last_tick = None
        while not self._stop.is_set():
            try:
                tick = self.server_tick
                if tick is not None and tick != last_tick:
                    endpoints = (
                        ("macro", self.client.market_macro),
                        ("orderbook", self.client.orderbook),
                        ("rfps", self.client.rfps),
                        ("p2p_listings", self.client.p2p_listings),
                        ("leaderboard", self.client.leaderboard),
                        ("comms", self.client.comms),
                        ("p2p_contracts", self.client.p2p_contracts),
                    )
                    for kind, fn in endpoints:
                        try:
                            data = await asyncio.to_thread(fn)
                            self.db.save_market_snapshot(int(tick), kind, data)
                            if kind == "comms":
                                self.db.save_comms(data)
                            elif kind == "p2p_contracts":
                                self.db.save_p2p_contracts(data, int(tick))
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:  # noqa: BLE001
                            log.warning("market recorder (%s): %r", kind, e)
                    last_tick = tick
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("market recorder: %r", e)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.record_markets_every_s)
            except asyncio.TimeoutError:
                pass

"""Tick hub: provider threads push ticks in, websocket clients get batched updates out."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Callable, Optional

from fastapi import WebSocket

log = logging.getLogger("hub")

FLUSH_SECONDS = 0.25


def normalize_tick(token: int, ltp: float, close: Optional[float] = None, **kw) -> dict:
    t = {"token": int(token), "ltp": float(ltp), "ts": time.time()}
    if close:
        t["close"] = float(close)
        t["change"] = t["ltp"] - t["close"]
        t["change_pct"] = (t["change"] / t["close"] * 100.0) if t["close"] else 0.0
    for k, v in kw.items():
        if v is not None:
            t[k] = v
    return t


class Client:
    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.tokens: set[int] = set()


class TickHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.latest: dict[int, dict] = {}
        self.more: dict[int, dict] = {}   # the rest of a quote, for formulas only; never sent to the page (see push)
        self._pending: dict[int, dict] = {}
        self._events: list[dict] = []
        self.clients: set[Client] = set()
        self.on_flush: list[Callable[[dict[int, dict]], None]] = []

    # -- called from any thread -----------------------------------------
    def push(self, tick: dict) -> None:
        """tick["more"]: buy_qty, sell_qty, ltq, atp, ltt (epoch), oi_high, oi_low, bids / asks ([(price, qty, orders)],
        best first), circuit_low, circuit_high, circuit_at (epoch: when they were read)."""
        tok = tick["token"]
        more = tick.get("more")
        if more is not None:
            tick = {k: v for k, v in tick.items() if k != "more"}
        with self._lock:
            if more:
                self.more[tok] = {**self.more.get(tok, {}), **more}
            prev = self.latest.get(tok)
            if prev:
                merged = {**prev, **tick}
                if "close" not in tick and prev.get("close"):
                    c = prev["close"]
                    merged["change"] = merged["ltp"] - c
                    merged["change_pct"] = merged["change"] / c * 100.0 if c else 0.0
                tick = merged
            self.latest[tok] = tick
            self._pending[tok] = tick

    def push_many(self, ticks: list[dict]) -> None:
        for t in ticks:
            self.push(t)

    def event(self, ev: dict) -> None:
        with self._lock:
            self._events.append(ev)

    def ltp(self, token: int) -> Optional[float]:
        t = self.latest.get(int(token))
        return t["ltp"] if t else None

    # -- asyncio side ---------------------------------------------------
    async def run(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_SECONDS)
            with self._lock:
                pending, self._pending = self._pending, {}
                events, self._events = self._events, []
            if pending:
                for cb in self.on_flush:
                    try:
                        cb(pending)
                    except Exception:  # a bad callback must not kill the feed
                        log.exception("flush callback failed")
            if not self.clients or (not pending and not events):
                continue
            dead = []
            for c in list(self.clients):
                try:
                    data = [t for tok, t in pending.items() if tok in c.tokens]
                    if data:
                        await c.ws.send_text(json.dumps({"type": "ticks", "data": data}))
                    for ev in events:
                        await c.ws.send_text(json.dumps(ev))
                except Exception:
                    dead.append(c)
            for c in dead:
                self.clients.discard(c)

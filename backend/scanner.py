"""Movers scanner: samples prices every few seconds and finds instruments that moved X% within the last N minutes.

History is kept in fixed-size ring buffers (one float32 array per instrument), so an hour of samples for a few
thousand stocks costs a few MB. Sampling runs from server start, so results are available as soon as enough
history has built up, whether or not the tab is open.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from array import array
from typing import Callable

from . import watchlists

log = logging.getLogger("scanner")

UNIVERSES = {
    "fno": "F&O stocks (NSE)",
    "nse": "All NSE stocks (EQ series + ETFs)",
    "mcx": "MCX commodities (near-month futures)",
    "watchlists": "My watchlists",
}
NAN = float("nan")
ALWAYS = ("fno", "mcx", "watchlists")   # sampled from server start
ON_DEMAND_TTL = 30 * 60                   # "nse" (~2,500 stocks on Kite) is sampled only while someone uses it


class Scanner:
    def __init__(self, get_data: Callable, hub, interval: float, max_minutes: int) -> None:
        self._get_data = get_data
        self.hub = hub
        self.interval = max(float(interval), 2.0)
        self.max_minutes = int(max_minutes)
        self.size = int(self.max_minutes * 60 / self.interval) + 3
        self.lock = threading.Lock()
        self.ts = [0.0] * self.size
        self.head = -1
        self.count = 0
        self.px: dict[int, array] = {}
        self.prev_close: dict[int, float] = {}
        self._tokens: list[int] = []
        self._tokens_at = 0.0
        self._sampled: tuple = ()
        self._on_demand: dict[str, float] = {}   # universe -> last time it was asked for
        self.last_error: str | None = None

    @property
    def data(self):
        return self._get_data()

    # -- universes ------------------------------------------------------------
    def universe(self, name: str) -> list:
        store = self.data.instruments
        if name == "fno":
            return store.fno_stocks()
        if name == "nse":
            # Kite's NSE list also carries bonds, G-secs, SME and BE-series lines; their symbols have a "-" suffix
            return [i for i in store.equities("NSE") if "-" not in i.symbol]
        if name == "mcx":
            return store.mcx_near_futures()
        if name == "watchlists":
            seen, out = set(), []
            for w in watchlists.all_lists():
                for key in w["keys"]:
                    inst = store.by_key.get(key)
                    if inst and inst.token not in seen:
                        seen.add(inst.token)
                        out.append(inst)
            return out
        raise ValueError(f"universe must be one of {list(UNIVERSES)}")

    def _sample_tokens(self) -> list[int]:
        now = time.time()
        names = ALWAYS + tuple(sorted(u for u, t in self._on_demand.items() if now - t < ON_DEMAND_TTL))
        # re-resolve every minute (watchlist edits) or when an on-demand list starts / stops being used
        if now - self._tokens_at > 60 or not self._tokens or names != self._sampled:
            toks: set[int] = set()
            for name in names:
                toks.update(i.token for i in self.universe(name))
            self._tokens, self._tokens_at, self._sampled = sorted(toks), now, names
        return self._tokens

    # -- sampling -------------------------------------------------------------
    def start_loop(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="scanner").start()

    def _loop(self) -> None:
        while True:
            t0 = time.time()
            if self.data.ready:
                try:
                    self.sample()
                    self.last_error = None
                except Exception as e:  # keep sampling; a missed sample only widens the gap
                    self.last_error = str(e)
                    log.warning("scanner sample failed: %s", e)
            time.sleep(max(self.interval - (time.time() - t0), 0.5))

    def sample(self) -> None:
        toks = self._sample_tokens()
        if not toks:
            return
        snap = self.data.snapshot(toks)
        now = time.time()
        with self.lock:
            self.head = (self.head + 1) % self.size
            self.ts[self.head] = now
            self.count = min(self.count + 1, self.size)
            for tok in toks:
                arr = self.px.get(tok)
                if arr is None:
                    arr = self.px[tok] = array("f", [NAN]) * self.size
                s = snap.get(tok)
                arr[self.head] = s["ltp"] if s and s.get("ltp") else NAN
                if s and s.get("close"):
                    self.prev_close[tok] = s["close"]
            if len(self.px) > len(toks):  # instruments no longer sampled: mark the gap
                live = set(toks)
                for tok, arr in self.px.items():
                    if tok not in live:
                        arr[self.head] = NAN

    # -- queries ----------------------------------------------------------------
    def _now_price(self, tok: int, arr: array) -> float:
        t = self.hub.latest.get(tok)
        if t and t.get("ltp") and t.get("ts", 0) >= self.ts[self.head]:
            return float(t["ltp"])  # a streamed tick fresher than the last sample
        return arr[self.head]

    def scan(self, universe: str, minutes: float, pct: float, direction: str = "up", limit: int = 200) -> dict:
        minutes = min(max(float(minutes), 0.5), self.max_minutes)
        pct = max(float(pct), 0.0)
        if direction not in ("up", "down", "both"):
            raise ValueError("direction must be up, down or both")
        insts = self.universe(universe)
        if universe not in ALWAYS:
            self._on_demand[universe] = time.time()
        meta = {"universe": universe, "universe_size": len(insts), "minutes": minutes, "pct": pct,
                "direction": direction, "interval": self.interval, "max_minutes": self.max_minutes,
                "error": self.last_error}
        with self.lock:
            if self.count < 2:
                return {**meta, "rows": [], "history_seconds": 0, "partial": True, "priced": 0, "as_of": None}
            head, size = self.head, self.size
            oldest = (head - self.count + 1) % size
            target = self.ts[head] - minutes * 60
            ref = None
            for k in range(self.count):
                idx = (head - k) % size
                if self.ts[idx] <= target:
                    ref = idx
                    break
            partial = ref is None
            if partial:
                ref = oldest
            rows, priced = [], 0
            for inst in insts:
                arr = self.px.get(inst.token)
                if arr is None:
                    continue
                p1, p0 = self._now_price(inst.token, arr), arr[ref]
                if math.isnan(p0):  # sampled only recently: use its first sample in the window
                    idx = ref
                    while idx != head and math.isnan(arr[idx]):
                        idx = (idx + 1) % size
                    p0 = arr[idx]
                if math.isnan(p1) or math.isnan(p0) or p0 <= 0:
                    continue
                priced += 1
                chg_pct = (p1 - p0) / p0 * 100
                if direction == "up" and chg_pct < pct:
                    continue
                if direction == "down" and chg_pct > -pct:
                    continue
                if direction == "both" and abs(chg_pct) < pct:
                    continue
                close = self.prev_close.get(inst.token)
                rows.append({
                    "instrument": inst.to_dict(), "ltp": round(p1, 2), "ref_price": round(p0, 2),
                    "change": round(p1 - p0, 2), "change_pct": round(chg_pct, 2),
                    "day_change_pct": round((p1 - close) / close * 100, 2) if close else None,
                })
            history = self.ts[head] - self.ts[oldest]
            as_of = self.ts[head]
        if direction == "down":
            rows.sort(key=lambda r: r["change_pct"])
        elif direction == "up":
            rows.sort(key=lambda r: -r["change_pct"])
        else:
            rows.sort(key=lambda r: -abs(r["change_pct"]))
        return {**meta, "rows": rows[:limit], "matches": len(rows), "history_seconds": round(history),
                "partial": partial, "priced": priced, "as_of": as_of}

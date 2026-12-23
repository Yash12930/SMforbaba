"""Two instruments' candles on the same bars (the Pairs tab).

A bar is kept only where both traded, so the ratio and the correlation always compare like with like: intraday bars
are matched by their time, daily ones by their IST day. The ratio and the correlation themselves are worked out in the
browser (js/pairs.js), which also follows the live ticks.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta

from .greeks import IST

DAILY_DAYS = 1990   # calendar days of daily candles (Kite gives at most 2000 at once)
TTL = {"1D": 300}   # seconds a series is reused; the browser's last bar follows the ticks meanwhile
INTRADAY_TTL = 60
MAX_CACHED = 60


class Pairs:
    def __init__(self, data) -> None:
        self.data = data
        self._cache: OrderedDict[tuple[int, str], tuple[float, list[dict]]] = OrderedDict()
        self._lock = threading.Lock()

    def _rows(self, inst, interval: str, days: int) -> list[dict]:
        key = (inst.token, interval)
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.time() - hit[0] < TTL.get(interval, INTRADAY_TTL):
                return hit[1]
        self.data.hist_wait()
        end = datetime.now(IST)
        rows = self.data.candles(inst, interval, end - timedelta(days=days), end)
        with self._lock:
            self._cache.pop(key, None)
            self._cache[key] = (time.time(), rows)
            while len(self._cache) > MAX_CACHED:
                self._cache.popitem(last=False)
        return rows

    def _joined(self, a, b, interval: str, days: int) -> tuple[list[dict], list[dict]]:
        """Both series cut down to the bars they share; b's bars take a's stamps."""
        def slot(ts: int):
            return datetime.fromtimestamp(ts, IST).date() if interval == "1D" else ts
        ra, rb = self._rows(a, interval, days), self._rows(b, interval, days)
        other = {slot(r["time"]): r for r in rb if r["close"] > 0}
        both = [(r, other[s]) for r in ra if r["close"] > 0 and (s := slot(r["time"])) in other]
        return [x for x, _ in both], [{**y, "time": x["time"]} for x, y in both]

    def series(self, a, b, interval: str, days: int, weekly) -> dict:
        """rows: [time, a's [open, high, low, close], b's] per shared bar of the interval; daily: [time, a's close,
        b's close] per shared day. weekly joins daily candles into weeks."""
        da, db = self._joined(a, b, "1D", DAILY_DAYS)
        if interval == "1D":
            ia, ib = da, db
        elif interval == "1W":
            ia, ib = weekly(da), weekly(db)  # the same days on both sides, so the same weeks
        else:
            ia, ib = self._joined(a, b, interval, days)

        def ohlc(r: dict) -> list[float]:
            return [r["open"], r["high"], r["low"], r["close"]]
        return {"rows": [[x["time"], ohlc(x), ohlc(y)] for x, y in zip(ia, ib)],
                "daily": [[x["time"], x["close"], y["close"]] for x, y in zip(da, db)]}

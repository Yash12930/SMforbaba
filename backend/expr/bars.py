"""Candle intervals of any length: 1m, 7m, 45m, 2h, 3D, 2W, 1mo. Ones the broker doesn't serve are joined from ones it
does. Intraday bars start at the session's open (09:15, MCX 09:00), like the broker's own; days are counted in
weekdays, weeks from Monday, months by the calendar."""
from __future__ import annotations

import math
import re
from datetime import date, datetime, time as clock, timedelta
from typing import NamedTuple

from ..greeks import IST, expiry_close

UNITS = {"": "m", "M": "m", "MIN": "m", "MINS": "m", "MINUTE": "m", "MINUTES": "m",
         "H": "h", "HR": "h", "HRS": "h", "HOUR": "h", "HOURS": "h",
         "D": "D", "DAY": "D", "DAYS": "D", "W": "W", "WK": "W", "WEEK": "W", "WEEKS": "W",
         "MO": "mo", "MON": "mo", "MONTH": "mo", "MONTHS": "mo"}
MAX_N = {"m": 1440, "h": 24, "D": 250, "W": 52, "mo": 24}
BASES = (60, 30, 15, 10, 5, 3, 1)  # minutes, as the broker serves them
BASE_NAME = {60: "1h", 30: "30m", 15: "15m", 10: "10m", 5: "5m", 3: "3m", 1: "1m"}
MAX_DAYS = {"1m": 30, "3m": 90, "5m": 90, "10m": 90, "15m": 180, "30m": 180, "1h": 365, "1D": 1990}  # one request
MAX_REQUESTS = 6
MIN_BARS = 600


class Interval(NamedTuple):
    n: int
    unit: str       # m | D | W | mo
    base: str       # what is asked of the broker
    text: str       # as shown


def parse(text: str) -> Interval:
    """Raises ValueError when it isn't an interval. A bare number is minutes."""
    m = re.fullmatch(r"(\d*)\s*([A-Za-z]*)", str(text).strip())
    unit = UNITS.get(m.group(2).upper()) if m else None
    if not m or unit is None or not (m.group(1) or m.group(2)):
        raise ValueError("interval must be a number and m, h, D, W or mo (minutes, hours, days, weeks, months)")
    n = int(m.group(1) or 1)
    if not 1 <= n <= MAX_N[unit]:
        raise ValueError(f"interval in {unit} must be 1 to {MAX_N[unit]}")
    shown = f"{n}{unit}"
    if unit == "h":
        n, unit = n * 60, "m"
    base = BASE_NAME[next(b for b in BASES if n % b == 0)] if unit == "m" else "1D"
    return Interval(n, unit, base, shown)


def session(exchange: str, day: date) -> tuple[int, int]:
    """(open, close) in minutes of the day."""
    end = expiry_close(day, "MCX" if exchange == "MCX" else "NFO")
    return (540 if exchange == "MCX" else 555), end.hour * 60 + end.minute


def start_of(iv: Interval, ts: float, exchange: str) -> float:
    """When the bar holding this moment starts: the same for every moment in it."""
    t = datetime.fromtimestamp(ts, IST)
    d = t.date()
    if iv.unit == "m":
        first = session(exchange, d)[0]
        k = first + (t.hour * 60 + t.minute - first) // iv.n * iv.n
        return (datetime.combine(d, clock(), IST) + timedelta(minutes=k)).timestamp()
    if iv.unit == "D":
        monday = d - timedelta(days=d.weekday())
        k = (monday.toordinal() // 7 * 5 + min(d.weekday(), 4)) // iv.n * iv.n  # weekdays since day one
        d = date.fromordinal(k // 5 * 7 + 1 + k % 5) if iv.n > 1 else d
    elif iv.unit == "W":
        w = d.toordinal() - d.weekday()
        d = date.fromordinal(w - w // 7 % iv.n * 7)
    else:
        k = (d.year * 12 + d.month - 1) // iv.n * iv.n
        d = date(k // 12, k % 12 + 1, 1)
    return datetime.combine(d, clock(), IST).timestamp()


def join(rows: list[dict], iv: Interval, exchange: str) -> list[dict]:
    """The broker's candles (oldest first) as bars of this interval."""
    if iv.text == iv.base:
        return rows
    out: list[dict] = []
    for r in rows:
        at = start_of(iv, r["time"], exchange)
        if out and out[-1]["time"] == at:
            b = out[-1]
            b.update(high=max(b["high"], r["high"]), low=min(b["low"], r["low"]), close=r["close"],
                     volume=(b.get("volume") or 0) + (r.get("volume") or 0))
        else:
            out.append({k: r.get(k) for k in ("open", "high", "low", "close", "volume")} | {"time": at})
    return out


def lookback_days(iv: Interval, bars: int, exchange: str) -> int:
    """Calendar days that hold this many bars, within what a few requests can fetch."""
    bars = max(bars, MIN_BARS if iv.unit in ("m", "D") else 200)
    if iv.unit == "m":
        a, b = session(exchange, date.today())
        days = bars / math.ceil((b - a) / iv.n) * 7 / 5 * 1.06 + 5
    else:
        days = bars * iv.n * {"D": 7 / 5 * 1.06, "W": 7, "mo": 31}[iv.unit] + 5
    return min(math.ceil(days), MAX_DAYS[iv.base] * MAX_REQUESTS)

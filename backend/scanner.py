"""Movers scanner: samples prices every few seconds and finds instruments that moved X% within the last N minutes
(up to a day), or (from daily candles) since the close N sessions ago.

History is kept in fixed-size ring buffers (one float32 array per instrument), so an hour of samples for a few
thousand stocks costs a few MB. Sampling runs from server start, so results are available as soon as enough
history has built up, whether or not the tab is open.

Minutes further back than the samples go (they're kept for SCAN_MAX_MINUTES, from server start): the price then
is the close of the provider's 1-minute candle ending at or before that time, fetched in the background like this:

Days: each instrument's daily closes come from the provider's daily candles, fetched in the background when a list
is first scanned in days (paced with the other history fetchers: Kite allows about 3 calls a second) and saved to
disk. They are refetched only once a session has closed since they were fetched.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from array import array
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from . import watchlists
from .config import DATA_DIR
from .greeks import IST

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
MAX_DAYS = 30                             # sessions back a days scan can look
MAX_MINUTES = 24 * 60                     # how far back a minutes scan can look (beyond the samples: 1-minute candles)
REFETCH_MARGIN = 15 * 60                  # 1-minute candles are refetched this long before they stop reaching back far enough
FETCH_WEIGHT = 2                          # Movers' history calls take two turns of the shared pace: half Analytics' rate
DAILY_FILE = DATA_DIR / "daily_closes.json"
DAILY_KEEP = 7 * 86400                    # daily closes not refetched this long (no longer scanned, expired) are dropped


def last_close(exchange: str, now: datetime) -> float:
    """When the latest weekday session before today closed (NSE / BSE 15:30, MCX 23:30), plus a margin for the
    day's candle to be final. Daily closes fetched after it hold every session a days scan needs."""
    d = now.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    h, m = (23, 45) if exchange == "MCX" else (15, 45)
    return datetime(d.year, d.month, d.day, h, m, tzinfo=IST).timestamp()


class DailyCloses:
    """Each instrument's recent daily closes [(ISO date, close)], fetched in the background and saved to disk.
    Usable while no session has closed since they were fetched (see last_close)."""

    def __init__(self, get_data: Callable, path=DAILY_FILE) -> None:
        self._get_data = get_data
        self.path = path
        self._cv = threading.Condition()
        self._want: dict[int, None] = {}          # tokens to fetch, in order asked
        self.closes: dict[int, dict] = {}         # token -> {"on": ISO date fetched, "bars": [[date, close], ...]}
        self.error: Optional[str] = None
        self._unsaved = 0
        try:
            self.closes = {int(k): v for k, v in json.loads(self.path.read_text()).items()}
        except FileNotFoundError:
            pass
        except Exception:
            log.exception("could not read %s", self.path)
        threading.Thread(target=self._run, daemon=True, name="daily-closes").start()

    def get(self, tokens: list[int]) -> dict[int, list]:
        """Usable bars of each token that has them; the rest are queued for a fetch."""
        now, store = datetime.now(IST), self._get_data().instruments
        out, missing = {}, []
        with self._cv:
            for t in tokens:
                c = self.closes.get(t)
                inst = store.get(t)
                if c and inst and c.get("at", 0) >= last_close(inst.exchange, now):
                    out[t] = c["bars"]
                elif t not in self._want:
                    missing.append(t)
            if missing:
                self._want.update(dict.fromkeys(missing))
                self._cv.notify()
        return out

    def _save(self) -> None:
        with self._cv:
            cut = time.time() - DAILY_KEEP
            self.closes = {k: v for k, v in self.closes.items() if v.get("at", 0) >= cut}
            body = json.dumps({str(k): v for k, v in self.closes.items()})
            self._unsaved = 0
        self.path.write_text(body)

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._want:
                    if self._unsaved:
                        break
                    self._cv.wait()
                tok = next(iter(self._want), None)
                if tok is not None:
                    del self._want[tok]
            if tok is None:  # the queue ran dry: keep what was fetched
                self._save()
                continue
            data = self._get_data()
            inst = data.instruments.get(tok)
            if not inst:
                continue
            data.hist_wait(FETCH_WEIGHT)
            end = datetime.now(IST)
            try:
                rows = data.candles(inst, "1D", end - timedelta(days=MAX_DAYS * 7 // 5 + 20), end)
            except Exception as e:  # not logged in, rate limited, ...: try again on the next scan
                self.error = f"daily history unavailable from {data.name}: {e}"
                log.warning("daily closes for %s failed: %s", inst.symbol, e)
                with self._cv:
                    self._want.clear()
                time.sleep(3)
                continue
            self.error = None
            bars = [[datetime.fromtimestamp(r["time"], IST).date().isoformat(), r["close"]] for r in rows if r.get("close")]
            with self._cv:
                self.closes[tok] = {"at": end.timestamp(), "bars": bars}
                self._unsaved += 1
                save = self._unsaved >= 100
            if save:
                self._save()

    def pending(self) -> int:
        with self._cv:
            return len(self._want)


class MinuteCloses:
    """Each instrument's 1-minute closes (bar start times, closes) reaching back to the time a scan asked for,
    fetched in the background. Usable for a time T while they were fetched at or after T."""

    def __init__(self, get_data: Callable) -> None:
        self._get_data = get_data
        self._cv = threading.Condition()
        self._want: dict[int, float] = {}         # token -> earliest time needed
        self.bars: dict[int, tuple] = {}          # token -> (fetched at, array of start times, array of closes)
        self.error: Optional[str] = None
        threading.Thread(target=self._run, daemon=True, name="minute-closes").start()

    def price_at(self, tokens: list[int], when: float, early: bool) -> dict[int, Optional[float]]:
        """Each token's close at `when` (None: no candle that early). Tokens without usable candles are left out
        and queued. early: ones that will soon stop reaching back far enough are refetched before then (only
        for lookbacks the samples never cover; otherwise the samples take over once the candles are too old)."""
        out = {}
        with self._cv:
            for tok in tokens:
                b = self.bars.get(tok)
                ok = b is not None and b[3] <= when <= b[0]  # reaches back to `when`, and was fetched after it
                if ok:
                    times, closes = b[1], b[2]
                    i = _last_le(times, when - 60)  # the bar that ended at or before `when`
                    out[tok] = float(closes[i]) if i >= 0 else None
                if (not ok or (early and b[0] < when + REFETCH_MARGIN)) and tok not in self._want:
                    self._want[tok] = when
                    self._cv.notify()
        return out

    def pending(self) -> int:
        with self._cv:
            return len(self._want)

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._want:
                    self._cv.wait()
                tok = next(iter(self._want))
                need = self._want.pop(tok)
            data = self._get_data()
            inst = data.instruments.get(tok)
            if not inst:
                continue
            data.hist_wait(FETCH_WEIGHT)
            end = datetime.now(IST)
            start = datetime.fromtimestamp(need, IST) - timedelta(days=4)  # across a weekend and a holiday
            try:
                rows = data.candles(inst, "1m", start, end)
            except Exception as e:
                self.error = f"minute history unavailable from {data.name}: {e}"
                log.warning("minute closes for %s failed: %s", inst.symbol, e)
                with self._cv:
                    self._want.clear()
                time.sleep(3)
                continue
            self.error = None
            times = array("q", (int(r["time"]) for r in rows if r.get("close")))
            closes = array("f", (r["close"] for r in rows if r.get("close")))
            k = max(_last_le(times, need - 60), 0)  # keep from the bar that was the price at `need`
            with self._cv:
                # (fetched at, start times, closes, earliest time asked: a listing younger than that has no earlier bar)
                self.bars[tok] = (end.timestamp(), times[k:], closes[k:], need)


def _last_le(arr, x) -> int:
    """Index of the last value <= x in a sorted array, -1 if none."""
    lo, hi = 0, len(arr)
    while lo < hi:
        mid = (lo + hi) // 2
        if arr[mid] <= x:
            lo = mid + 1
        else:
            hi = mid
    return lo - 1


def prior_closes(bars: list, exchange: str, now: datetime) -> list:
    """The closes of the sessions before the one the last price belongs to. That's today's once today's session
    has begun (a weekday from 09:15, MCX 09:00); before that, and on weekends, the last session in the bars."""
    today = now.date().isoformat()
    begun = now.weekday() < 5 and (now.hour, now.minute) >= ((9, 0) if exchange == "MCX" else (9, 15))
    if begun:
        return [b for b in bars if b[0] < today]
    last = max((b[0] for b in bars if b[0] <= today), default=None)
    return [b for b in bars if last and b[0] < last]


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
        self.daily = DailyCloses(get_data)
        self.minutes = MinuteCloses(get_data)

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

    def _price_now(self, tok: int) -> float:
        """The latest price: a streamed tick, else the last sample."""
        t = self.hub.latest.get(tok)
        if t and t.get("ltp"):
            return float(t["ltp"])
        arr = self.px.get(tok)
        return arr[self.head] if arr is not None and self.head >= 0 else NAN

    def scan_days(self, universe: str, days: int, pct: float, direction: str = "up", limit: int = 200) -> dict:
        """Moved X% since the close N sessions ago."""
        days = min(max(int(days), 1), MAX_DAYS)
        pct = max(float(pct), 0.0)
        if direction not in ("up", "down", "both"):
            raise ValueError("direction must be up, down or both")
        insts = self.universe(universe)
        if universe not in ALWAYS:
            self._on_demand[universe] = time.time()  # sampled, for its latest prices
        bars = self.daily.get([i.token for i in insts])
        now = datetime.now(IST)
        rows, priced, short = [], 0, 0
        with self.lock:
            for inst in insts:
                b = bars.get(inst.token)
                if b is None:
                    continue
                prior = prior_closes(b, inst.exchange, now)
                if len(prior) < days:
                    short += 1  # listed too recently for that many sessions
                    continue
                ref_date, p0 = prior[-days]
                p1 = self._price_now(inst.token)
                if math.isnan(p1) or not p0 or p0 <= 0:
                    continue
                priced += 1
                chg_pct = (p1 - p0) / p0 * 100
                if (direction == "up" and chg_pct < pct) or (direction == "down" and chg_pct > -pct) \
                        or (direction == "both" and abs(chg_pct) < pct):
                    continue
                close = self.prev_close.get(inst.token) or (prior[-1][1] if prior else None)
                rows.append({
                    "instrument": inst.to_dict(), "ltp": round(p1, 2), "ref_price": round(p0, 2), "ref_date": ref_date,
                    "change": round(p1 - p0, 2), "change_pct": round(chg_pct, 2),
                    "day_change": round(p1 - close, 2) if close else None,
                    "day_change_pct": round((p1 - close) / close * 100, 2) if close else None,
                })
            as_of = self.ts[self.head] if self.head >= 0 else None
        rows.sort(key=lambda r: r["change_pct"] if direction == "down" else -r["change_pct"] if direction == "up" else -abs(r["change_pct"]))
        return {"universe": universe, "universe_size": len(insts), "days": days, "pct": pct, "direction": direction,
                "max_days": MAX_DAYS, "rows": rows[:limit], "matches": len(rows), "priced": priced, "as_of": as_of,
                "loading": len(insts) - len(bars), "too_new": short, "error": self.daily.error or self.last_error}

    def scan(self, universe: str, minutes: float, pct: float, direction: str = "up", limit: int = 200) -> dict:
        minutes = min(max(float(minutes), 0.5), MAX_MINUTES)
        pct = max(float(pct), 0.0)
        if direction not in ("up", "down", "both"):
            raise ValueError("direction must be up, down or both")
        insts = self.universe(universe)
        if universe not in ALWAYS:
            self._on_demand[universe] = time.time()
        meta = {"universe": universe, "universe_size": len(insts), "minutes": minutes, "pct": pct,
                "direction": direction, "interval": self.interval, "max_minutes": MAX_MINUTES,
                "error": self.last_error, "loading": 0, "source": "samples"}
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
            # further back than the samples go: the 1-minute candles' close then
            then = None if ref is not None else self.minutes.price_at([i.token for i in insts], target, minutes > self.max_minutes)
            partial = False
            rows, priced = [], 0
            for inst in insts:
                arr = self.px.get(inst.token)
                if arr is None:
                    continue
                p1 = self._now_price(inst.token, arr)
                if then is not None:
                    p0 = then.get(inst.token)
                    if p0 is None:  # still loading, or listed after that time
                        continue
                else:
                    p0 = arr[ref]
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
                    "day_change": round(p1 - close, 2) if close else None,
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
        if then is not None:
            meta.update(source="1-minute candles", loading=sum(1 for i in insts if i.token in self.px and i.token not in then),
                        error=self.minutes.error or self.last_error)
        return {**meta, "rows": rows[:limit], "matches": len(rows), "history_seconds": round(history),
                "partial": partial, "priced": priced, "as_of": as_of}

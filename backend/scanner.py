"""Movers scanner: finds instruments that moved X% within the last N minutes (up to a day), since today's open, or
since the close N sessions ago.

The price now comes from a live stream of every scanned instrument (Provider.stream_prices), with a REST sample of
them all every SCAN_INTERVAL seconds behind it: whichever is newer. An instrument with neither is left out, never
shown at an old price.

The price then is used only if it is from the time asked:
- minutes: the server's own samples, one every SCAN_INTERVAL seconds for SCAN_MAX_MINUTES and one a minute for a day
  (saved to disk, so a restart keeps them). Where they have a gap (server off, asleep), the close of the provider's
  1-minute candle ending at that time, fetched in the background.
- days: NSE's daily price files (dayfiles.py) where they can be trusted, else the provider's daily candles, fetched
  in the background (paced with the other history fetchers: Kite allows about 3 calls a second) and saved to disk.
  They are refetched once a session has closed since, or when they disagree with the live previous close.
"""
from __future__ import annotations

import json
import logging
import math
import struct
import threading
import time
from array import array
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from . import watchlists
from .config import DATA_DIR
from .dayfiles import GAP, DayFiles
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
ASKED_TTL = 20                            # 1-minute history nobody has asked for this many seconds isn't fetched
SLOTS = MAX_MINUTES + 60                  # one-a-minute samples kept
SLOT_AGE = 90                             # a one-a-minute sample stands for a time at most this many seconds after it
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

    def get(self, tokens: list[int], after: Optional[dict[int, float]] = None) -> dict[int, list]:
        """Usable bars of each token that has them; the rest are queued for a fetch.
        after: tokens whose bars must also have been fetched after a time."""
        after = after or {}
        now, store = datetime.now(IST), self._get_data().instruments
        out, missing = {}, []
        with self._cv:
            for t in tokens:
                c = self.closes.get(t)
                inst = store.get(t)
                if c and inst and c.get("at", 0) >= max(last_close(inst.exchange, now), after.get(t, 0)):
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
        self._want: dict[int, tuple] = {}         # token -> (earliest time needed, when last asked for)
        self.bars: dict[int, tuple] = {}          # token -> (fetched at, array of start times, array of closes)
        self.error: Optional[str] = None
        threading.Thread(target=self._run, daemon=True, name="minute-closes").start()

    def price_at(self, tokens: list[int], when: float) -> dict[int, Optional[float]]:
        """Each token's close at `when` (None: no candle that early). Tokens without usable candles are left out
        and queued, for as long as they keep being asked for."""
        out = {}
        now = time.time()
        with self._cv:
            for tok in tokens:
                b = self.bars.get(tok)
                if b is not None and b[3] <= when <= b[0]:  # reaches back to `when`, and was fetched after it
                    i = _last_le(b[1], when - 60)  # the bar that ended at or before `when`
                    out[tok] = float(b[2][i]) if i >= 0 else None
                else:
                    w = self._want.get(tok)
                    self._want[tok] = (min(w[0], when) if w else when, now)
            if self._want:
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
                need, asked = self._want.pop(tok)
            if time.time() - asked > ASKED_TTL:
                continue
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


def begun(exchange: str, now: datetime) -> bool:
    """Today's session has started, by the clock (a holiday looks like a session)."""
    return now.weekday() < 5 and (now.hour, now.minute) >= ((9, 0) if exchange == "MCX" else (9, 15))


def prior_closes(bars: list, now: datetime, in_today: bool) -> list:
    """The closes of the sessions before the one the last price belongs to: today's (in_today), else (before the
    open, a weekend, a holiday) the last session in the bars."""
    today = now.date().isoformat()
    if in_today:
        return [b for b in bars if b[0] < today]
    last = max((b[0] for b in bars if b[0] <= today), default=None)
    return [b for b in bars if last and b[0] < last]


class MinuteLog:
    """One price a minute per instrument for the last day, in memory and on disk (12 bytes a price, one file a day)."""

    HEAD = struct.Struct("<4sdI")             # marker, time, count; then the tokens (int64) and prices (float32)
    MARK, TAIL = b"MVR1", b"END1"

    def __init__(self, folder=DATA_DIR / "movers") -> None:
        self.folder = folder
        self.ts = [0.0] * SLOTS
        self.px: dict[int, array] = {}
        self._last = -1
        self._name: Optional[str] = None      # the provider whose prices these are

    def _file(self, name: str, day: date):
        return self.folder / f"{name}-{day:%Y%m%d}.bin"

    def _put(self, ts: float, toks, prices) -> None:
        slot = int(ts // 60) % SLOTS
        self.ts[slot] = ts
        for arr in self.px.values():          # what this slot held a day ago
            arr[slot] = NAN
        for t, p in zip(toks, prices):
            arr = self.px.get(t)
            if arr is None:
                arr = self.px[t] = array("f", [NAN]) * SLOTS
            arr[slot] = p

    def load(self, name: str) -> None:
        self._name = name
        now = time.time()
        for back in (1, 0):
            try:
                raw = self._file(name, date.fromtimestamp(now - back * 86400)).read_bytes()
            except OSError:
                continue
            at = 0
            while at + self.HEAD.size <= len(raw):
                mark, ts, n = self.HEAD.unpack_from(raw, at)
                end = at + self.HEAD.size + n * 12
                if mark != self.MARK or raw[end:end + 4] != self.TAIL:   # cut short by a crash: find the next record
                    at = raw.find(self.MARK, at + 1)
                    if at < 0:
                        break
                    continue
                if now - MAX_MINUTES * 60 - SLOT_AGE <= ts <= now:
                    toks, prices = array("q"), array("f")
                    toks.frombytes(raw[at + self.HEAD.size:at + self.HEAD.size + n * 8])
                    prices.frombytes(raw[at + self.HEAD.size + n * 8:end])
                    self._put(ts, toks, prices)
                at = end + 4

    def add(self, name: str, ts: float, prices: dict[int, float], lock) -> None:
        """Keep this sample if it is the first of its minute."""
        if name != self._name:
            with lock:
                self.load(name)
        if int(ts // 60) == self._last:
            return
        self._last = int(ts // 60)
        with lock:
            self._put(ts, prices.keys(), prices.values())
        path = self._file(name, date.fromtimestamp(ts))
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            fresh = not path.exists()
            with path.open("ab") as f:
                f.write(self.HEAD.pack(self.MARK, ts, len(prices)) + array("q", prices.keys()).tobytes()
                        + array("f", prices.values()).tobytes() + self.TAIL)
            if fresh:
                keep = {self._file(name, date.fromtimestamp(ts - b * 86400)).name for b in (0, 1)}
                for old in self.folder.glob(f"{name}-*.bin"):
                    if old.name not in keep:
                        old.unlink(missing_ok=True)
        except OSError as e:
            log.warning("could not save the minute samples: %s", e)

    def slot_at(self, when: float) -> Optional[int]:
        for m in (int(when // 60), int(when // 60) - 1):
            if 0 <= when - self.ts[m % SLOTS] <= SLOT_AGE:
                return m % SLOTS
        return None


class Scanner:
    def __init__(self, get_data: Callable, interval: float, max_minutes: int) -> None:
        self._get_data = get_data
        self.interval = max(float(interval), 2.0)
        self.max_minutes = int(max_minutes)
        self.max_age = max(4 * self.interval, 45.0)   # a price without a live stream older than this isn't used
        self.size = int(self.max_minutes * 60 / self.interval) + 3
        self.lock = threading.Lock()
        self.ts = [0.0] * self.size
        self.head = -1
        self.count = 0
        self.px: dict[int, array] = {}
        self.now: dict[int, tuple] = {}          # token -> newest (ltp, time, today's open, previous close)
        self._tokens: list[int] = []
        self._tokens_at = 0.0
        self._sampled: tuple = ()
        self._on_demand: dict[str, float] = {}   # universe -> last time it was asked for
        self._wake = threading.Event()           # sample now: a list was just picked
        self.last_error: str | None = None
        self.log = MinuteLog()
        self.daily = DailyCloses(get_data)
        self.files = DayFiles(get_data)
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
            # Kite's NSE list also carries bonds, G-secs, SME and BE-series lines: "XYZ-BE", "XYZ-SM", "XYZ-N1".
            # A series is always two characters; BAJAJ-AUTO, NAM-INDIA and KLBRENG-B are plain stocks
            return [i for i in store.equities("NSE") if len(i.symbol.rpartition("-")[2]) != 2 or "-" not in i.symbol]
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
            toks: dict[int, None] = {}   # in this order: the stream has a limit
            for name in names:
                toks.update(dict.fromkeys(i.token for i in self.universe(name)))
            self._tokens, self._tokens_at, self._sampled = list(toks), now, names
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
            self._wake.wait(max(self.interval - (time.time() - t0), 0.5))
            self._wake.clear()

    def _on_price(self, tok: int, ltp: float, open_: Optional[float], close: Optional[float]) -> None:
        self.now[tok] = (float(ltp), time.time(), open_, close)

    def sample(self) -> None:
        toks = self._sample_tokens()
        if not toks:
            return
        data = self.data
        data.stream_prices(toks, self._on_price)
        self.files.table()                    # ready before a days scan asks
        asked, error = time.time(), None
        try:
            snap = data.snapshot(toks)
        except Exception as e:
            if not data.streaming():
                raise
            snap, error = {}, e               # the stream carries on without it
        for tok, q in snap.items():
            old = self.now.get(tok)
            if q.get("ltp") and (old is None or old[1] < asked):   # a tick since we asked is newer
                self.now[tok] = (float(q["ltp"]), asked, q.get("open"), q.get("close"))
        now, live = time.time(), data.streaming()
        prices = {}
        for tok in toks:
            q = self._fresh(tok, now, live)
            if q:
                prices[tok] = q[0]
        if not prices:
            raise RuntimeError(str(error or "no prices"))
        with self.lock:
            self.head = (self.head + 1) % self.size
            self.ts[self.head] = now
            self.count = min(self.count + 1, self.size)
            for tok in prices:
                if tok not in self.px:
                    self.px[tok] = array("f", [NAN]) * self.size
            for tok, arr in self.px.items():   # not sampled now: a gap
                arr[self.head] = prices.get(tok, NAN)
        self.log.add(data.name, now, prices, self.lock)
        if error:
            log.warning("scanner REST sample failed, using the stream: %s", error)

    # -- queries ----------------------------------------------------------------
    def _fresh(self, tok: int, now: float, live: set) -> Optional[tuple]:
        """The newest (ltp, time, open, previous close), None when there is no up-to-date one. A streamed token's
        last tick is its price however long ago it traded."""
        q = self.now.get(tok)
        return q if q and (tok in live or now - q[1] <= self.max_age) else None

    def _refs_at(self, when: float) -> list[tuple]:
        """Where the samples taken at `when` are: [(arrays by token, index)], the finer ones first."""
        out = []
        for k in range(self.count):
            i = (self.head - k) % self.size
            if self.ts[i] <= when:
                if when - self.ts[i] <= self.max_age:
                    out.append((self.px, i))
                break
        slot = self.log.slot_at(when)
        if slot is not None:
            out.append((self.log.px, slot))
        return out

    def _then(self, insts: list, when: float) -> tuple[dict, int]:
        """({token: price at `when`}, how many are still loading)."""
        out, missing = {}, []
        with self.lock:
            refs = self._refs_at(when)
            for inst in insts:
                for px, i in refs:
                    arr = px.get(inst.token)
                    if arr is not None and not math.isnan(arr[i]):
                        out[inst.token] = float(arr[i])
                        break
                else:
                    missing.append(inst.token)
        got = self.minutes.price_at(missing, when) if missing else {}
        out.update({t: p for t, p in got.items() if p})
        return out, len(missing) - len(got)

    def _day_refs(self, insts: list, days: int, quotes: dict) -> tuple[dict, int, int]:
        """({token: (close `days` sessions back, its date)}, still loading, listed too recently)."""
        now = datetime.now(IST)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        nse = begun("NSE", now)
        same = lambda a, b: bool(a and b) and abs(a / b - 1) < 0.001
        out: dict[int, tuple] = {}
        f = self.files.table()
        if f and nse:
            # a holiday: prices still compare with the session before the last one
            old = new = 0
            for i in insts:
                c, q = f.closes.get(i.symbol), quotes.get(i.token)
                if i.exchange == "NSE" and i.kind == "EQ" and c and q:
                    new += same(q[3], c[-1])
                    old += not same(q[3], c[-1]) and same(q[3], c[-2])
            nse = old <= new
        rest, after = [], {}
        for i in insts:
            q = quotes.get(i.token)
            in_today = nse if i.exchange != "MCX" else begun("MCX", now)
            if days == 1 and in_today and q and q[3]:
                out[i.token] = (q[3], None)    # the exchange's own previous close, live
                continue
            c = f.closes.get(i.symbol) if f and i.exchange == "NSE" and i.kind == "EQ" else None
            if c and q:
                last = len(c) - (1 if in_today else 2)   # the session before the one the price is from
                ref = last - days + 1
                fits = same(q[3], c[last]) or (not in_today and same(q[3], c[-1]))
                if fits and in_today and q[2] and q[2] < c[last] * GAP:
                    fits = False               # maybe a bonus or split today
                if fits and ref >= f.clean_from.get(i.symbol, len(c)) and c[ref]:
                    out[i.token] = (c[ref], f.sessions[ref])
                    continue
            rest.append((i, in_today))
        if rest and self.files.loading:
            return out, len(rest), 0           # seconds away: don't queue thousands of history calls
        bars = self.daily.get([i.token for i, _ in rest])
        prior = {}
        for i, in_today in rest:
            b = bars.get(i.token)
            if b is None:
                continue
            p = prior[i.token] = prior_closes(b, now, in_today)
            q = quotes.get(i.token)
            # fetched before today, and at odds with today: adjusted since for a split or bonus?
            if in_today and p and q and (not same(q[3], p[-1][1]) or (q[2] and q[2] < p[-1][1] * GAP)) and now.timestamp() > midnight + 8 * 3600:
                after[i.token] = midnight + 8 * 3600
        if after:
            ok = self.daily.get(list(after), after)
            for t in after:
                if t not in ok:
                    del prior[t]
        short = 0
        for t, p in prior.items():
            if len(p) < days:
                short += 1
            elif p[-days][1] > 0:
                out[t] = (p[-days][1], p[-days][0])
        return out, len(rest) - len(prior), short

    def scan(self, universe: str, minutes: float, pct: float, direction: str = "up", days: int = 0,
             since_open: bool = False, limit: int = 200) -> dict:
        """Moved pct% in the last `minutes`, since today's open, or (days > 0) since the close `days` sessions ago."""
        pct = max(float(pct), 0.0)
        if direction not in ("up", "down", "both"):
            raise ValueError("direction must be up, down or both")
        insts = self.universe(universe)
        if universe not in ALWAYS:
            if time.time() - self._on_demand.get(universe, 0) > ON_DEMAND_TTL:
                self._wake.set()
            self._on_demand[universe] = time.time()
        now, live = time.time(), self.data.streaming()
        quotes = {}
        for i in insts:
            q = self._fresh(i.token, now, live)
            if q:
                quotes[i.token] = q
        meta = {"universe": universe, "universe_size": len(insts), "pct": pct, "direction": direction, "loading": 0,
                "too_new": 0, "error": None, "live": bool(live) and sum(t in live for t in quotes) >= 0.9 * len(quotes),
                "as_of": max((q[1] for q in quotes.values()), default=None)}
        known = [i for i in insts if i.token in quotes]
        then: dict[int, tuple] = {}
        if not quotes:
            newest = max((q[1] for q in (self.now.get(i.token) for i in insts) if q), default=None)
            meta["error"] = (f"no live prices{' since ' + datetime.fromtimestamp(newest, IST).strftime('%H:%M:%S') if newest else ' yet'}"
                             + (f": {self.last_error}" if self.last_error else "")) if insts else None
        elif since_open:
            then = {t: (q[2], None) for t, q in quotes.items() if q[2]}
        elif days > 0:
            days = min(max(int(days), 1), MAX_DAYS)
            then, meta["loading"], meta["too_new"] = self._day_refs(known, days, quotes)
            if meta["loading"]:
                meta["error"] = self.daily.error
        else:
            minutes = min(max(float(minutes), 0.5), MAX_MINUTES)
            got, meta["loading"] = self._then(known, now - minutes * 60)
            then = {t: (p, None) for t, p in got.items()}
            if meta["loading"]:
                meta["error"] = self.minutes.error
        if since_open:
            meta["since_open"] = True
        elif days > 0:
            meta["days"] = days
        else:
            meta["minutes"] = minutes
        hits, priced = [], 0
        for inst in known:
            ref = then.get(inst.token)
            if not ref or not ref[0] or ref[0] <= 0:
                continue
            p0, day = ref
            p1, _, _, close = quotes[inst.token]
            priced += 1
            chg_pct = (p1 - p0) / p0 * 100
            if (direction == "up" and chg_pct < pct) or (direction == "down" and chg_pct > -pct) \
                    or (direction == "both" and abs(chg_pct) < pct):
                continue
            hits.append((chg_pct, inst, p0, day, p1, close))
        hits.sort(key=lambda h: h[0] if direction == "down" else -h[0] if direction == "up" else -abs(h[0]))
        rows = [{
            "instrument": inst.to_dict(), "ltp": round(p1, 2), "ref_price": round(p0, 2), "ref_date": day,
            "change": round(p1 - p0, 2), "change_pct": round(chg_pct, 2),
            "day_change": round(p1 - close, 2) if close else None,
            "day_change_pct": round((p1 - close) / close * 100, 2) if close else None,
        } for chg_pct, inst, p0, day, p1, close in hits[:limit]]   # only the rows shown: all of NSE can match
        return {**meta, "rows": rows, "matches": len(hits), "priced": priced}

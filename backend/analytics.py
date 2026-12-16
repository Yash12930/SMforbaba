"""OI and volatility analytics (the Analytics tab).

- OI by strike and its change since the previous session
- OI of chosen contracts, PCR and max pain through the session
- futures long / short buildup (price change against OI change since the previous session)
- the IV smile of chosen expiries and the ATM IV term structure

Session history comes from the provider's candles with OI (Kite: the historical API, about 3 calls a second). It is
fetched in the background, newest request first, paced to that limit, cached, and refetched once a new candle is due.
IVs are priced off each expiry's forward (see forward.py).
"""
from __future__ import annotations

import logging
import math
import threading
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from .forward import current_rate, forward, mid
from .greeks import IST, implied_vol, now_ist, years_to_expiry

log = logging.getLogger("analytics")

INTRADAY = "5m"
INTRADAY_TTL = 300        # an intraday series is refetched once a new 5-minute candle is due
INTRADAY_DAYS = 6         # calendar days of 5-minute candles: the last session and the one before, over a weekend
DAILY_TTL = 6 * 3600
DAILY_DAYS = 12
QUOTE_TTL = 8
MAX_CACHED = 4000         # series kept
MAX_WANTED = 800          # fetches waiting; the oldest requests are dropped first
TERM_STRIKES = 3          # strikes each side of the forward quoted for the term structure

BUILDUP = {(1, 1): "Long buildup", (-1, 1): "Short buildup", (1, -1): "Short covering", (-1, -1): "Long unwinding"}


def _day(ts: int) -> date:
    return datetime.fromtimestamp(ts, IST).date()


def _sign(x: Optional[float]) -> int:
    return 0 if not x else (1 if x > 0 else -1)


class History:
    """Candles with OI for many contracts, fetched by one background thread, newest request first."""

    def __init__(self, data):
        self.data = data
        self._cache: "OrderedDict[tuple[int, str], tuple[float, list[tuple]]]" = OrderedDict()
        self._want: "OrderedDict[tuple[int, str], None]" = OrderedDict()
        self._cv = threading.Condition()
        self.error: Optional[str] = None
        threading.Thread(target=self._run, daemon=True, name="analytics-history").start()

    def get(self, token: int, interval: str, ttl: float) -> Optional[list[tuple]]:
        """Cached rows (time, close, oi), None until fetched once. Asks for a fetch when missing or older than ttl."""
        key = (token, interval)
        with self._cv:
            hit = self._cache.get(key)
            if hit is None or time.time() - hit[0] > ttl:
                self._want.pop(key, None)
                self._want[key] = None
                while len(self._want) > MAX_WANTED:
                    self._want.popitem(last=False)
                self._cv.notify()
            return hit[1] if hit else None

    def pending(self) -> int:
        with self._cv:
            return len(self._want)

    def _run(self) -> None:
        last = 0.0
        while True:
            with self._cv:
                while not self._want:
                    self._cv.wait()
                key, _ = self._want.popitem(last=True)
            rate = getattr(self.data, "hist_rate", None)
            if rate:
                wait = last + 1 / rate - time.time()
                if wait > 0:
                    time.sleep(wait)
            last = time.time()
            token, interval = key
            inst = self.data.instruments.get(token)
            if not inst:
                continue
            end = datetime.now(IST)
            start = end - timedelta(days=DAILY_DAYS if interval == "1D" else INTRADAY_DAYS)
            try:
                rows = self.data.candles(inst, interval, start, end)
            except Exception as e:  # not logged in, rate limited, ...: drop what's queued, the next poll asks again
                self.error = f"history unavailable from {self.data.name}: {e}"
                log.warning("analytics history for %s failed: %s", inst.symbol, e)
                with self._cv:
                    self._want.clear()
                time.sleep(3)
                continue
            self.error = None
            keep = INTRADAY_DAYS if interval != "1D" else DAILY_DAYS
            cut = (end - timedelta(days=keep)).timestamp()
            slim = [(r["time"], r["close"], r.get("oi")) for r in rows if r["time"] >= cut]
            with self._cv:
                self._cache.pop(key, None)
                self._cache[key] = (time.time(), slim)
                while len(self._cache) > MAX_CACHED:
                    self._cache.popitem(last=False)


class Analytics:
    def __init__(self, data, hub, ensure_quotes: Callable[[list[int]], None]):
        self.data, self.hub, self.ensure = data, hub, ensure_quotes
        self.hist = History(data)
        self._quotes: dict[int, tuple[float, dict]] = {}
        self._qlock = threading.Lock()

    # -- helpers ------------------------------------------------------------
    def _rest_quotes(self, tokens: list[int]) -> dict[int, dict]:
        """REST snapshots (no streaming subscription), cached for a few seconds."""
        now = time.time()
        with self._qlock:
            stale = [t for t in dict.fromkeys(tokens) if t not in self._quotes or now - self._quotes[t][0] > QUOTE_TTL]
        if stale:
            got = self.data.quotes(stale)
            with self._qlock:
                for t, q in got.items():
                    self._quotes[int(t)] = (now, q)
                if len(self._quotes) > 20000:
                    self._quotes.clear()
        with self._qlock:
            return {t: self._quotes[t][1] for t in tokens if t in self._quotes}

    def _underlying(self, underlying: str, expiry: date):
        store = self.data.instruments
        chain = store.chain(underlying, expiry)
        if not chain:
            raise LookupError(f"no {underlying} options for {expiry}")
        any_leg = next(iter(next(iter(chain.values())).values()))
        und, und_is_fut = store.option_underlying(any_leg)
        if not und:
            raise LookupError(f"no underlying price for {underlying}")
        return chain, any_leg, und, und_is_fut

    # -- OI -----------------------------------------------------------------
    def oi(self, underlying: str, expiry: date, strikes: int, track: list[int]) -> dict:
        chain, any_leg, und, _ = self._underlying(underlying, expiry)
        self.ensure([und.token])
        spot = self.hub.ltp(und.token)
        if not spot:
            raise LookupError(f"no live price for {underlying} yet")
        ks = sorted(chain)
        atm = min(ks, key=lambda k: abs(k - spot))
        i = ks.index(atm)
        window = ks[max(0, i - strikes): i + strikes + 1]
        insts = [chain[k][s] for k in window for s in ("CE", "PE") if s in chain[k]]
        by_token = {x.token: x for x in insts}
        extra = [self.data.instruments.get(t) for t in track if t not in by_token]
        extra = [x for x in extra if x and x.kind in ("CE", "PE", "FUT")]
        self.ensure([x.token for x in insts + extra])
        series = {x.token: self.hist.get(x.token, INTRADAY, INTRADAY_TTL) for x in insts + extra}
        spot_rows = self.hist.get(und.token, INTRADAY, INTRADAY_TTL)
        have = [rows for rows in series.values() if rows]
        session = max((_day(rows[-1][0]) for rows in have), default=None)

        def prev_oi(rows):
            before = [r[2] for r in rows or [] if r[2] is not None and _day(r[0]) < session] if session else []
            return before[-1] if before else None

        def live_oi(x):
            q = self.hub.latest.get(x.token) or {}
            if q.get("oi") is not None:
                return q["oi"]
            rows = series.get(x.token) or []
            return rows[-1][2] if rows else None

        out_rows = []
        for k in window:
            row = {"strike": k}
            for s in ("CE", "PE"):
                x = chain[k].get(s)
                if x:
                    row[s.lower()] = {"token": x.token, "symbol": x.symbol, "oi": live_oi(x), "prev_oi": prev_oi(series[x.token])}
            out_rows.append(row)

        missing = sum(1 for v in series.values() if v is None) + (spot_rows is None)
        res = {
            "underlying": underlying, "expiry": expiry.isoformat(), "spot": spot, "atm": atm, "strikes": strikes,
            "lot_size": any_leg.lot_size, "session": session.isoformat() if session else None,
            "rows": out_rows, "loading": missing, "total": len(series) + 1, "error": self.hist.error,
            "intraday": None, "track": {},
        }
        for x in extra + [by_token[t] for t in track if t in by_token]:
            rows = series.get(x.token)
            res["track"][x.token] = {
                "symbol": x.symbol, "kind": x.kind, "strike": x.strike, "prev_oi": prev_oi(rows),
                "points": [[r[0], r[2]] for r in rows or [] if session and _day(r[0]) == session and r[2] is not None],
            }
        if session and not missing:
            res["intraday"] = self._intraday(window, chain, series, spot_rows, session, prev_oi, live_oi)
        return res

    def _intraday(self, window, chain, series, spot_rows, session, prev_oi, live_oi) -> dict:
        """PCR and max pain at every 5-minute candle of the session (+ now, from live OI, while it is today)."""
        today = [{r[0]: r[2] for r in rows if _day(r[0]) == session and r[2] is not None} for rows in series.values()]
        times = sorted({t for d in today for t in d})
        contracts = [(k, s, chain[k][s]) for k in window for s in ("CE", "PE") if s in chain[k]]
        cur = {x.token: prev_oi(series[x.token]) for _, _, x in contracts}
        pcr, pain, stamps = [], [], []

        def point(values):
            ce = sum(values[x.token] or 0 for k, s, x in contracts if s == "CE")
            pe = sum(values[x.token] or 0 for k, s, x in contracts if s == "PE")
            if not ce and not pe:
                return None, None
            loss = {}
            for at in window:
                loss[at] = sum((values[x.token] or 0) * (max(at - k, 0) if s == "CE" else max(k - at, 0)) for k, s, x in contracts)
            return (round(pe / ce, 3) if ce else None), min(loss, key=loss.get)

        for t in times:
            for _, _, x in contracts:
                v = series[x.token] and next((r[2] for r in series[x.token] if r[0] == t and r[2] is not None), None)
                if v is not None:
                    cur[x.token] = v
            p, m = point(cur)
            stamps.append(t), pcr.append(p), pain.append(m)
        now = now_ist()
        if session == now.date() and times and now.timestamp() > times[-1]:
            p, m = point({x.token: live_oi(x) for _, _, x in contracts})
            stamps.append(int(now.timestamp())), pcr.append(p), pain.append(m)
        spot = [[r[0], r[1]] for r in spot_rows or [] if _day(r[0]) == session]
        return {"times": stamps, "pcr": pcr, "max_pain": pain, "spot": spot}

    # -- futures buildup ----------------------------------------------------
    def buildup(self, segment: str) -> dict:
        store = self.data.instruments
        futs = []
        for u in store.fno_underlyings():
            if not u["future"] or (segment == "stocks" and u["is_index"]) or (segment == "indices" and not u["is_index"]):
                continue
            f = store.get(u["future"]["token"])
            if f and f.exchange in ("NFO", "BFO"):
                futs.append(f)
        quotes = self._rest_quotes([f.token for f in futs])
        rows, loading = [], 0
        for f in futs:
            q = quotes.get(f.token) or {}
            daily = self.hist.get(f.token, "1D", DAILY_TTL)
            if daily is None:
                loading += 1
            ois = [r[2] for r in daily or [] if r[2] is not None]
            prev = ois[-2] if len(ois) >= 2 else None
            oi = q.get("oi")
            oi_chg = (oi - prev) / prev * 100 if oi is not None and prev else None
            chg = q.get("change_pct")
            rows.append({
                "name": f.name, "symbol": f.symbol, "token": f.token, "expiry": f.expiry.isoformat() if f.expiry else None,
                "ltp": q.get("ltp"), "change_pct": chg, "oi": oi, "prev_oi": prev,
                "oi_change_pct": round(oi_chg, 2) if oi_chg is not None else None,
                "buildup": BUILDUP.get((_sign(chg), _sign(oi_chg))) if oi_chg is not None else None,
            })
        return {"rows": rows, "loading": loading, "total": len(futs), "error": self.hist.error}

    # -- volatility -----------------------------------------------------------
    def vol(self, underlying: str, smile: list[date], strikes: int) -> dict:
        """ATM-forward IV of every expiry, and the IV smile (out-of-the-money side) of the chosen ones."""
        store = self.data.instruments
        r = current_rate()
        plan = []
        for exp in store.expiries(underlying):
            chain, any_leg, und, und_is_fut = self._underlying(underlying, exp)
            t = years_to_expiry(exp, exchange=any_leg.exchange)
            if t <= 0:
                continue
            plan.append((exp, chain, any_leg, und, und_is_fut, t))
        if not plan:
            raise LookupError(f"no {underlying} options to price")
        unds = {p[3].token for p in plan}
        und_q = self._rest_quotes(list(unds))
        # one quote call: strikes around a first guess of each forward (spot grown at the rate)
        want = []
        for exp, chain, _, und, und_is_fut, t in plan:
            s = (und_q.get(und.token) or {}).get("ltp")
            if not s:
                continue
            guess = s if und_is_fut else s * math.exp(r * t)
            n = strikes if exp in smile else TERM_STRIKES
            ks = sorted(chain, key=lambda k: abs(k - guess))[:2 * n + 1]
            want += [chain[k][side].token for k in ks for side in ("CE", "PE") if side in chain[k]]
        q = self._rest_quotes(want)
        quote = lambda x: q.get(x.token) or und_q.get(x.token)
        term, smiles = [], []
        for exp, chain, any_leg, und, und_is_fut, t in plan:
            s = (und_q.get(und.token) or {}).get("ltp")
            if not s:
                continue
            fwd, src = (s, "future") if und_is_fut else forward(store, quote, underlying, exp, s, t, r, chain)
            s_eff = fwd * math.exp(-r * t)

            def iv(x):
                p = mid(quote(x))
                v = implied_vol(p, s_eff, x.strike, t, r, x.kind == "CE") if p else None
                return round(v * 100, 2) if v else None

            quoted = sorted(k for k in chain if any(side in chain[k] and chain[k][side].token in q for side in ("CE", "PE")))
            if not quoted:
                continue
            atm = min(quoted, key=lambda k: abs(k - fwd))
            ivs = [v for v in (iv(chain[atm][side]) for side in ("CE", "PE") if side in chain[atm]) if v]
            term.append({"expiry": exp.isoformat(), "dte": round(t * 365, 2), "forward": round(fwd, 2),
                         "forward_source": src, "atm": atm, "iv": round(sum(ivs) / len(ivs), 2) if ivs else None})
            if exp in smile:
                pts = []
                for k in quoted:
                    side = "PE" if k < fwd else "CE"
                    x = chain[k].get(side)
                    v = iv(x) if x else None
                    if v:
                        pts.append({"strike": k, "iv": v, "side": side})
                smiles.append({"expiry": exp.isoformat(), "forward": round(fwd, 2), "points": pts})
        return {"underlying": underlying, "spot": (und_q.get(plan[0][3].token) or {}).get("ltp"), "term": term, "smile": smiles}

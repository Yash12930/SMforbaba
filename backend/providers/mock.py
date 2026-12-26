"""Simulated market so the terminal runs without broker keys. All prices are synthetic."""
from __future__ import annotations

import math
import random
import threading
import time
from datetime import date, datetime, timedelta, timezone

from ..config import RISK_FREE_RATE
from ..greeks import IST, bs_price, now_ist, years_to_expiry
from ..hub import normalize_tick
from ..instruments import mcx_multiplier
from ..models import Instrument
from .base import Provider

# name, price, lot size, annual vol
INDICES = [("NIFTY", 26150.0, 65, 0.13), ("BANKNIFTY", 59200.0, 30, 0.16), ("FINNIFTY", 27650.0, 60, 0.15),
           ("INDIAVIX", 12.8, 1, 0.9)]
STOCKS = [
    ("RELIANCE", 1540.0, 500), ("HDFCBANK", 1985.0, 550), ("ICICIBANK", 1420.0, 700),
    ("INFY", 1630.0, 400), ("TCS", 3420.0, 175), ("SBIN", 905.0, 750), ("BHARTIARTL", 2090.0, 475),
    ("ITC", 418.0, 1600), ("LT", 3980.0, 175), ("KOTAKBANK", 2180.0, 400), ("AXISBANK", 1215.0, 625),
    ("HINDUNILVR", 2470.0, 300), ("BAJFINANCE", 1010.0, 750), ("MARUTI", 15900.0, 50),
    ("SUNPHARMA", 1770.0, 350), ("TATAMOTORS", 715.0, 800), ("M&M", 3560.0, 200), ("TITAN", 3890.0, 175),
    ("ULTRACEMCO", 12100.0, 50), ("ASIANPAINT", 2620.0, 250), ("WIPRO", 262.0, 3000), ("HCLTECH", 1720.0, 350),
    ("NTPC", 352.0, 1500), ("POWERGRID", 298.0, 1900), ("ONGC", 251.0, 2250), ("TATASTEEL", 172.0, 5500),
    ("ADANIENT", 2480.0, 300), ("COALINDIA", 395.0, 1350), ("JSWSTEEL", 1150.0, 675), ("DRREDDY", 1310.0, 625),
]
# BSE indices with BFO derivatives: name, spot symbol, price, lot size, annual vol, weekly options?
BSE_INDEX_SPECS = [("SENSEX", "SENSEX", 85600.0, 20, 0.13, True), ("BANKEX", "BANKEX", 66400.0, 30, 0.16, False)]
BSE_STEP = 100
# MCX commodities: name, price (per quoted unit), annual vol, option strike step (None = futures only)
MCX_SPECS = [("CRUDEOIL", 5450.0, 0.35, 50), ("NATURALGAS", 330.0, 0.60, 5), ("GOLD", 132000.0, 0.15, 500),
             ("SILVER", 165000.0, 0.25, 1000), ("COPPER", 1010.0, 0.22, None)]
MCX_STRIKES_EACH_SIDE = 30
NIFTY_STEP = 50
NIFTY_STRIKES_EACH_SIDE = 60
SPEEDUP = 6.0  # exaggerate movement so the demo visibly ticks


def _tuesdays_from(d: date, n: int, weekday: int = 1) -> list[date]:
    d = d + timedelta(days=(weekday - d.weekday()) % 7)
    return [d + timedelta(weeks=i) for i in range(n)]


def _last_tuesday(year: int, month: int, weekday: int = 1) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    d = nxt - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _monthlies(today: date, n: int, weekday: int = 1) -> list[date]:
    """NSE expiries fall on Tuesdays (weekday=1), BSE ones on Thursdays (weekday=3)."""
    out, y, m = [], today.year, today.month
    while len(out) < n:
        d = _last_tuesday(y, m, weekday)
        if d >= today:
            out.append(d)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _mcx_expiries(today: date, n: int) -> list[tuple[date, date]]:
    """(option expiry, future expiry) per month: futures around the 19th, options two business days earlier."""
    def biz_back(d: date, k: int) -> date:
        while d.weekday() > 4:
            d -= timedelta(days=1)
        for _ in range(k):
            d -= timedelta(days=1)
            while d.weekday() > 4:
                d -= timedelta(days=1)
        return d
    out, y, m = [], today.year, today.month
    while len(out) < n:
        fut = biz_back(date(y, m, 19), 0)
        opt = biz_back(fut, 2)
        if opt >= today:
            out.append((opt, fut))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _bar_times(start: datetime, end: datetime, step: timedelta, daily: bool) -> list[datetime]:
    """Bar open times over weekday market sessions (09:15-15:30 IST) between start and end."""
    out: list[datetime] = []
    d = start.date()
    while d <= end.date():
        if d.weekday() < 5:
            t = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST)
            if daily:
                out.append(t)
            else:
                close_t = t.replace(hour=15, minute=30)
                while t < close_t and t <= end:
                    out.append(t)
                    t += step
        d += timedelta(days=1)
    return out


class MockProvider(Provider):
    name = "mock"

    def __init__(self, hub) -> None:
        super().__init__(hub)
        self._state: dict[int, dict] = {}   # underlying token -> {price, close, open, high, low, vol, volume}
        self._name_token: dict[str, int] = {}
        self._rng = random.Random()
        self._mv: tuple | None = None       # the Movers stream: (tokens, on_price)

    def load_instruments(self) -> list[Instrument]:
        items: list[Instrument] = []
        tok = 1
        today = date.today()
        stock_exp = _monthlies(today, 3)
        for name, px, lot, vol in INDICES:
            sym = {"NIFTY": "NIFTY 50", "BANKNIFTY": "NIFTY BANK", "FINNIFTY": "NIFTY FIN SERVICE", "INDIAVIX": "INDIA VIX"}[name]
            items.append(Instrument(tok, sym, "INDEX", name, "IDX", lot_size=1))
            self._register(tok, name, px, vol)
            tok += 1
            if name != "INDIAVIX":
                for e in stock_exp:
                    items.append(Instrument(tok, f"{name}{e:%y%b}FUT".upper(), "NFO", name, "FUT", expiry=e, lot_size=lot))
                    tok += 1
        for name, px, lot in STOCKS:
            items.append(Instrument(tok, name, "NSE", name, "EQ"))
            self._register(tok, name, px, 0.25)
            tok += 1
            for e in stock_exp:
                items.append(Instrument(tok, f"{name}{e:%y%b}FUT".upper(), "NFO", name, "FUT", expiry=e, lot_size=lot))
                tok += 1
        # NIFTY options: 4 weeklies + 2 further monthlies
        expiries = sorted(set(_tuesdays_from(today, 4) + _monthlies(today, 3)))
        atm = round(INDICES[0][1] / NIFTY_STEP) * NIFTY_STEP
        for e in expiries:
            for i in range(-NIFTY_STRIKES_EACH_SIDE, NIFTY_STRIKES_EACH_SIDE + 1):
                k = float(atm + i * NIFTY_STEP)
                for kind in ("CE", "PE"):
                    items.append(Instrument(tok, f"NIFTY{e:%y%m%d}{int(k)}{kind}", "NFO", "NIFTY", kind,
                                            expiry=e, strike=k, lot_size=65))
                    tok += 1
        # BSE, added after the NSE set so existing tokens (paper positions) keep their meaning
        bse_months = _monthlies(today, 3, weekday=3)
        for name, sym, px, lot, vol, weekly in BSE_INDEX_SPECS:
            items.append(Instrument(tok, sym, "INDEX", name, "IDX", lot_size=1))
            self._register(tok, name, px, vol)
            tok += 1
            for e in bse_months:
                items.append(Instrument(tok, f"{name}{e:%y%b}FUT".upper(), "BFO", name, "FUT", expiry=e, lot_size=lot))
                tok += 1
            exps = sorted(set((_tuesdays_from(today, 4, weekday=3) if weekly else []) + bse_months))
            atm = round(px / BSE_STEP) * BSE_STEP
            for e in exps:
                for i in range(-NIFTY_STRIKES_EACH_SIDE, NIFTY_STRIKES_EACH_SIDE + 1):
                    k = float(atm + i * BSE_STEP)
                    for kind in ("CE", "PE"):
                        items.append(Instrument(tok, f"{name}{e:%y%m%d}{int(k)}{kind}", "BFO", name, kind,
                                                expiry=e, strike=k, lot_size=lot))
                        tok += 1
        for name, px, lot in STOCKS:  # BSE listing of the same companies; price follows the NSE one
            items.append(Instrument(tok, name, "BSE", name, "EQ"))
            tok += 1
        # MCX: futures (+ options on most), lot_size 1 and a per-lot multiplier like Kite
        mcx_months = _mcx_expiries(today, 3)
        for name, px, vol, step in MCX_SPECS:
            self._register(tok, name, px, vol)   # hidden underlying the futures and options follow
            tok += 1
            mult = mcx_multiplier(name, 1)
            for _, fe in mcx_months:
                items.append(Instrument(tok, f"{name}{fe:%y%b}FUT".upper(), "MCX", name, "FUT", expiry=fe, lot_size=1,
                                        tick_size=1.0 if px > 1000 else 0.1, multiplier=mult))
                tok += 1
            if step is None:
                continue
            atm = round(px / step) * step
            for oe, _ in mcx_months[:2]:
                for i in range(-MCX_STRIKES_EACH_SIDE, MCX_STRIKES_EACH_SIDE + 1):
                    k = float(atm + i * step)
                    for kind in ("CE", "PE"):
                        items.append(Instrument(tok, f"{name}{oe:%y%b}{int(k)}{kind}".upper(), "MCX", name, kind,
                                                expiry=oe, strike=k, lot_size=1, tick_size=0.1, multiplier=mult))
                        tok += 1
        return items

    def _register(self, tok: int, name: str, px: float, vol: float) -> None:
        drift = self._rng.uniform(-0.006, 0.006)
        close = px / (1 + drift)
        self._state[tok] = {"price": px, "close": close, "open": close * (1 + drift / 3), "high": max(px, close),
                            "low": min(px, close), "vol": vol, "volume": 0}
        self._name_token[name] = tok

    def snapshot(self, tokens: list[int]) -> dict[int, dict]:
        out = {}
        for t in tokens:
            inst = self.instruments.get(t)
            if inst:
                out[t] = {"ltp": round(self._price(inst), 2), "open": round(self._price(inst, "open"), 2),
                          "close": round(self._price(inst, "close"), 2)}
        return out

    def stream_prices(self, tokens, on_price) -> None:
        self._mv = (list(tokens), on_price)

    def streaming(self) -> set[int]:
        return set(self._mv[0]) if self._mv else set()

    def holdings(self) -> list[dict]:
        """A fixed, simulated demat portfolio so the Holdings tab can be tried without keys."""
        rng = random.Random(7)
        out = []
        for name, qty in (("RELIANCE", 40), ("HDFCBANK", 25), ("INFY", 30), ("TCS", 10), ("ITC", 200), ("SBIN", 60)):
            tok = self._name_token[name]
            st = self._state[tok]
            out.append({"symbol": name, "exchange": "NSE", "token": tok, "qty": qty, "t1_qty": 0,
                        "avg_price": round(st["close"] * rng.uniform(0.85, 1.12), 2),
                        "ltp": round(st["price"], 2), "close": round(st["close"], 2)})
        return out

    def start_feed(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="mock-feed").start()

    def _do_subscribe(self, tokens: list[int]) -> None:
        self.hub.push_many([self._tick(t) for t in tokens if self.instruments.get(t)])

    # -- simulation -------------------------------------------------------
    def _loop(self) -> None:
        dt_years = 0.5 / (252 * 6.25 * 3600) * SPEEDUP ** 2
        while True:
            time.sleep(0.5)
            for st in self._state.values():
                z = self._rng.gauss(0, 1)
                st["price"] *= math.exp(st["vol"] * math.sqrt(dt_years) * z)
                st["high"] = max(st["high"], st["price"])
                st["low"] = min(st["low"], st["price"])
                st["volume"] += self._rng.randint(1, 50) * 100
            with self._sub_lock:
                subs = list(self._subscribed)
            self.hub.push_many([self._tick(t) for t in subs if self.instruments.get(t)])
            if self._mv:
                toks, on_price = self._mv
                for t, q in self.snapshot(toks).items():
                    on_price(t, q["ltp"], q["open"], q["close"])

    def _underlying(self, inst: Instrument) -> dict:
        return self._state[self._name_token[inst.name]]

    def _option_iv(self, strike: float, spot: float, t: float, inst: Instrument | None = None) -> float:
        if inst is not None and inst.exchange == "MCX":
            atm = self._underlying(inst)["vol"]
        else:
            atm = self._state[self._name_token["INDIAVIX"]]["price"] / 100.0
        x = math.log(strike / spot) / math.sqrt(max(t, 1 / 365))
        return min(max(atm * (1 - 0.6 * x + 2.5 * x * x), atm * 0.6), atm * 3)

    def _price(self, inst: Instrument, which: str = "price") -> float:
        u = self._underlying(inst)
        s = u[which]
        if inst.kind in ("IDX", "EQ"):
            return s
        t = years_to_expiry(inst.expiry, exchange=inst.exchange)
        if inst.kind == "FUT":
            return s * math.exp(RISK_FREE_RATE * t)
        t_close = t + 1 / 365 if which == "close" else t
        iv = self._option_iv(inst.strike, s, t_close, inst)
        return max(bs_price(s, inst.strike, t_close, RISK_FREE_RATE, iv, inst.kind == "CE"), 0.05)

    def _oi(self, inst: Instrument, spot: float) -> int:
        if inst.kind not in ("CE", "PE", "FUT"):
            return 0
        if inst.kind == "FUT":
            return 12_000_000 if inst.name == "NIFTY" else int(3_000_000 * (0.5 + (inst.token * 2654435761) % 1000 / 1000))
        d = (inst.strike - spot) / (spot * 0.02)
        bias = math.exp(-((d - 0.6) ** 2)) if inst.kind == "CE" else math.exp(-((d + 0.6) ** 2))
        roundness = 1.6 if inst.strike % 500 == 0 else (1.25 if inst.strike % 100 == 0 else 1.0)
        seed = (inst.token * 2654435761) % 1000 / 1000.0
        lots = int(bias * roundness * (60_000 + 40_000 * seed))
        return lots * inst.lot_size

    def _tick(self, token: int) -> dict:
        inst = self.instruments.get(token)
        u = self._underlying(inst)
        ltp = round(self._price(inst) / inst.tick_size) * inst.tick_size
        close = self._price(inst, "close")
        spread = max(inst.tick_size, round(ltp * 0.0004 / inst.tick_size) * inst.tick_size)
        oi = self._oi(inst, u["price"])
        volume = None if inst.kind == "IDX" else (int(u["volume"] * oi / 2_000_000) if inst.kind in ("CE", "PE") else u["volume"])
        more = None
        if inst.kind != "IDX":
            tick, lot, r = inst.tick_size, inst.lot_size, random.Random(f"{token}:{int(time.time())}")
            side = lambda sign: [(round(ltp + sign * (spread + i * tick), 2), r.randint(1, 40) * lot, r.randint(1, 12)) for i in range(5)]
            more = {"buy_qty": r.randint(2000, 9000) * lot, "sell_qty": r.randint(2000, 9000) * lot, "ltq": r.randint(1, 9) * lot,
                    "atp": round((ltp + self._price(inst, "open")) / 2, 2), "ltt": int(time.time()), "bids": side(-1), "asks": side(1),
                    "oi_high": int(oi * 1.05), "oi_low": int(oi * 0.92)}
        return normalize_tick(
            token, round(ltp, 2), round(close, 2),
            open=round(self._price(inst, "open"), 2), high=round(max(self._price(inst, "high"), ltp), 2),
            low=round(min(self._price(inst, "low"), ltp), 2), volume=volume,
            oi=oi or None, bid=round(ltp - spread, 2), ask=round(ltp + spread, 2), more=more,
        )

    def quotes(self, tokens: list[int]) -> dict[int, dict]:
        out = {int(t): self._tick(int(t)) for t in tokens if self.instruments.get(int(t))}
        for q in out.values():  # circuit limits: in quotes only, as Kite has them
            if q.get("more"):
                q["more"].update(circuit_low=round(q["close"] * 0.8, 2), circuit_high=round(q["close"] * 1.2, 2), circuit_at=time.time())
        self.hub.push_many(list(out.values()))
        return out

    def candles(self, inst: Instrument, interval: str, start: datetime, end: datetime) -> list[dict]:
        step = {"1m": timedelta(minutes=1), "3m": timedelta(minutes=3), "5m": timedelta(minutes=5),
                "10m": timedelta(minutes=10), "15m": timedelta(minutes=15), "30m": timedelta(minutes=30),
                "1h": timedelta(hours=1), "1D": timedelta(days=1)}[interval]
        daily = interval == "1D"
        times = _bar_times(start.astimezone(IST), end.astimezone(IST), step, daily)[-3000:]
        rng = random.Random(inst.token * 31 + len(interval))
        vol = self._underlying(inst)["vol"] if inst.kind in ("IDX", "EQ", "FUT") else 0.6
        bar_vol = vol * math.sqrt(step.total_seconds() / (6.25 * 3600) / 252) if not daily else vol / math.sqrt(252)
        px = self._price(inst)
        # F&O: open interest too, walked back from today's (changes a few % a day)
        oi = self._oi(inst, self._underlying(inst)["price"]) or None
        oi_vol = 0.05 if daily else 0.05 * math.sqrt(step.total_seconds() / (6.25 * 3600))
        rows = []
        for t in reversed(times):
            c = px
            o = c * math.exp(-bar_vol * rng.gauss(0, 1))
            hi = max(o, c) * (1 + abs(rng.gauss(0, bar_vol / 2)))
            lo = min(o, c) * (1 - abs(rng.gauss(0, bar_vol / 2)))
            row = {"time": int(t.timestamp()), "open": round(o, 2), "high": round(hi, 2),
                   "low": round(lo, 2), "close": round(c, 2), "volume": rng.randint(1000, 90000)}
            if oi:
                row["oi"] = int(round(oi / inst.lot_size)) * inst.lot_size
                oi /= math.exp(rng.gauss(0.002, oi_vol))
            rows.append(row)
            px = o
        rows.reverse()
        return rows

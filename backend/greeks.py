"""Black-Scholes pricing, Greeks and implied volatility (no scipy needed).

NIFTY options are European and cash settled, so plain Black-Scholes fits.
Conventions: theta is per calendar day, vega is per 1 vol point (1%).
"""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
EXPIRY_TIME = time(15, 30)
YEAR_SECONDS = 365.0 * 24 * 3600


def _cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def now_ist() -> datetime:
    return datetime.now(IST)


def _us_dst(d: date) -> bool:
    """US daylight saving: second Sunday of March to first Sunday of November (MCX's evening close follows it)."""
    mar = date(d.year, 3, 8) + timedelta(days=(6 - date(d.year, 3, 8).weekday()) % 7)
    nov = date(d.year, 11, 1) + timedelta(days=(6 - date(d.year, 11, 1).weekday()) % 7)
    return mar <= d < nov


def expiry_close(expiry: date, exchange: str = "NFO") -> time:
    """When a contract stops trading on its expiry day: 15:30 for NSE/BSE, MCX's evening close otherwise."""
    if exchange == "MCX":
        return time(23, 30) if _us_dst(expiry) else time(23, 55)
    return EXPIRY_TIME


# The market's clock. While the session is shut (nights, weekends, holidays) prices are frozen at the last close, so
# time stands there too: otherwise frozen premiums would decay in the model and IVs worked out from them would creep up.
_exchange_time: dict[str, float] = {}  # "NSE" | "MCX" -> exchange timestamp (epoch s) of the latest tick seen
SILENT_SECONDS = 600                   # session hours but no tick from the exchange for this long: shut (a holiday)


def _group(exchange: str) -> str:
    return "MCX" if exchange == "MCX" else "NSE"


def note_exchange_time(exchange: str, ts: float) -> None:
    """The exchange's own timestamp of a tick (Kite sends one), so a holiday shows as silence."""
    g = _group(exchange)
    if ts > _exchange_time.get(g, 0.0):
        _exchange_time[g] = ts


def _session(group: str, d: date) -> tuple[datetime, datetime]:
    if group == "MCX":
        return datetime.combine(d, time(9, 0), tzinfo=IST), datetime.combine(d, expiry_close(d, "MCX"), tzinfo=IST)
    return datetime.combine(d, time(9, 15), tzinfo=IST), datetime.combine(d, EXPIRY_TIME, tzinfo=IST)


def market_now(exchange: str = "NFO") -> datetime:
    """Now while the session is open; else when it last closed (the last weekday's close, or the exchange's last tick
    if that was earlier: a holiday)."""
    now = now_ist()
    g = _group(exchange)
    ex = _exchange_time.get(g)
    if now.weekday() < 5:
        o, c = _session(g, now.date())
        if o <= now < c:
            if ex is None or now.timestamp() - ex < SILENT_SECONDS:
                return now
            return datetime.fromtimestamp(ex, IST)  # session hours, but the exchange is silent
    d = now.date()
    while True:
        if d.weekday() < 5:
            c = _session(g, d)[1]
            if c <= now:
                break
        d -= timedelta(days=1)
    if ex is not None and ex < c.timestamp():
        return datetime.fromtimestamp(ex, IST)
    return c


def years_to_expiry(expiry: date, now: datetime | None = None, exchange: str = "NFO") -> float:
    now = now or market_now(exchange)
    exp = datetime.combine(expiry, expiry_close(expiry, exchange), tzinfo=IST)
    return max((exp - now).total_seconds(), 0.0) / YEAR_SECONDS


def bs_price(spot: float, strike: float, t: float, r: float, sigma: float, is_call: bool) -> float:
    if t <= 0 or sigma <= 0:
        return max(spot - strike, 0.0) if is_call else max(strike - spot, 0.0)
    sq = sigma * math.sqrt(t)
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t) / sq
    d2 = d1 - sq
    if is_call:
        return spot * _cdf(d1) - strike * math.exp(-r * t) * _cdf(d2)
    return strike * math.exp(-r * t) * _cdf(-d2) - spot * _cdf(-d1)


def greeks(spot: float, strike: float, t: float, r: float, sigma: float, is_call: bool) -> dict:
    if t <= 0 or sigma <= 0 or spot <= 0:
        itm = (spot > strike) if is_call else (spot < strike)
        return {"delta": (1.0 if is_call else -1.0) if itm else 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    sq = sigma * math.sqrt(t)
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t) / sq
    d2 = d1 - sq
    disc = math.exp(-r * t)
    gamma = _pdf(d1) / (spot * sq)
    vega = spot * _pdf(d1) * math.sqrt(t) / 100.0
    common = -spot * _pdf(d1) * sigma / (2.0 * math.sqrt(t))
    if is_call:
        delta = _cdf(d1)
        theta = (common - r * strike * disc * _cdf(d2)) / 365.0
    else:
        delta = _cdf(d1) - 1.0
        theta = (common + r * strike * disc * _cdf(-d2)) / 365.0
    return {"delta": delta, "gamma": gamma, "theta": theta, "vega": vega}


def implied_vol(price: float, spot: float, strike: float, t: float, r: float, is_call: bool) -> float | None:
    """Bisection on sigma; returns None when the price is below intrinsic or inputs are unusable."""
    if price is None or price <= 0 or spot <= 0 or t <= 0:
        return None
    intrinsic = max(spot - strike * math.exp(-r * t), 0.0) if is_call else max(strike * math.exp(-r * t) - spot, 0.0)
    if price < intrinsic - 1e-6:
        return None
    lo, hi = 1e-4, 5.0
    if bs_price(spot, strike, t, r, hi, is_call) < price:
        return None
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if bs_price(spot, strike, t, r, mid, is_call) > price:
            hi = mid
        else:
            lo = mid
        if hi - lo < 1e-6:
            break
    return 0.5 * (lo + hi)

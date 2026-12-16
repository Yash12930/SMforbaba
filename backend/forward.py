"""The forward price an option expiry is priced off, taken from the market.

Index and stock options are priced off the forward, not the spot: the forward carries the interest rate and the
dividends expected before expiry. Using spot with a fixed rate gets IV and Greeks wrong (puts and calls of one
strike disagree), so this is what the option chain, the Strategy Builder and the IV / Greek formulas use:
1. put-call parity at the strikes nearest the forward (first guessed as spot grown at the rate): C - P = (F - K) e^(-rt), so F = K + (C - P) e^(rt)
2. else the future of the same expiry
3. else spot grown at the rate (the old way)
Options on a future (MCX) are priced off that future itself.

The rate (it only discounts the premium) is also read from the market: across the strikes of one expiry,
C - P = DF * (F - K), so C - P against K is a line of slope -DF = -e^(-rt) (a box spread). That needs an expiry far
enough out for the discount to show above the bid-ask noise; RISK_FREE_RATE is the fallback.
"""
from __future__ import annotations

import logging
import math
import statistics
import threading
import time
from datetime import date
from typing import Callable, Optional

from . import config
from .greeks import years_to_expiry

log = logging.getLogger("forward")

PARITY_STRIKES = 3  # strikes nearest the spot used for put-call parity


def mid(q: Optional[dict]) -> Optional[float]:
    """Mid of a two-sided book, else the last price."""
    if not q:
        return None
    bid, ask = q.get("bid"), q.get("ask")
    return (bid + ask) / 2 if bid and ask and ask >= bid else q.get("ltp")


def _parity_strikes(chain: dict, spot: float, t: float, r: float) -> list[float]:
    """The strikes nearest a first guess of the forward (spot grown at the rate)."""
    guess = spot * math.exp(r * t)
    return sorted((k for k in chain if "CE" in chain[k] and "PE" in chain[k]), key=lambda k: abs(k - guess))[:PARITY_STRIKES]


def parity_tokens(chain: dict, spot: float, t: float, r: float) -> list[int]:
    """The option tokens put-call parity needs (to subscribe / quote them first)."""
    return [chain[k][s].token for k in _parity_strikes(chain, spot, t, r) for s in ("CE", "PE")]


def implied_rate(chain: dict, quote: Callable, spot: float, t: float, n: int = 10) -> Optional[float]:
    """The rate implied by put-call parity across the n strikes nearest spot (two-sided books only), or None."""
    near = sorted((k for k in chain if "CE" in chain[k] and "PE" in chain[k]), key=lambda k: abs(k - spot))[:n]
    pts = []
    for k in near:
        c, p = quote(chain[k]["CE"]) or {}, quote(chain[k]["PE"]) or {}
        if all(q.get("bid") and q.get("ask") and q["ask"] >= q["bid"] for q in (c, p)):
            pts.append((k, mid(c) - mid(p)))
    if len(pts) < 5 or t <= 0:
        return None
    mk = sum(k for k, _ in pts) / len(pts)
    my = sum(y for _, y in pts) / len(pts)
    sxx = sum((k - mk) ** 2 for k, _ in pts)
    df = -sum((k - mk) * (y - my) for k, y in pts) / sxx if sxx else 0
    if not 0 < df <= 1:
        return None
    r = -math.log(df) / t
    return r if MIN_RATE <= r <= MAX_RATE else None


MIN_RATE, MAX_RATE = 0.01, 0.15        # outside this the estimate is noise
RATE_DAYS = (25, 120)                  # expiries this far out are used for the rate
RATE_TTL = 900


class MarketRate:
    """The rate implied by the market (box spread on config.UNDERLYING), refreshed in the background every
    RATE_TTL seconds; RISK_FREE_RATE until there is one (market closed, no two-sided books, no long expiry)."""

    def __init__(self, data):
        self.data = data
        self.value: Optional[float] = None
        self.expiry: Optional[date] = None
        self._at = 0.0
        self._busy = threading.Lock()

    def get(self) -> float:
        if time.time() - self._at > RATE_TTL and self._busy.acquire(blocking=False):
            self._at = time.time()
            threading.Thread(target=self._refresh, daemon=True, name="market-rate").start()
        return self.value if self.value is not None else config.RISK_FREE_RATE

    def source(self) -> str:
        return f"market: box spread, {config.UNDERLYING} {self.expiry:%d %b %Y}" if self.value is not None else "default (RISK_FREE_RATE)"

    def _refresh(self) -> None:
        try:
            data = self.data()
            if not data.ready:
                self._at = 0.0
                return
            store, name = data.instruments, config.UNDERLYING
            spot_inst = store.spot(name)
            if not spot_inst:
                return
            found = []
            for exp in store.expiries(name):
                chain = store.chain(name, exp)
                any_leg = next(iter(next(iter(chain.values())).values()))
                t = years_to_expiry(exp, exchange=any_leg.exchange)
                if RATE_DAYS[0] <= t * 365 <= RATE_DAYS[1]:
                    found.append((exp, chain, t))
            if not found:
                return
            spot = (data.quotes([spot_inst.token]).get(spot_inst.token) or {}).get("ltp")
            if not spot:
                return
            for exp, chain, t in sorted(found, key=lambda f: -f[2]):   # the furthest one first: least noise
                near = sorted((k for k in chain if "CE" in chain[k] and "PE" in chain[k]), key=lambda k: abs(k - spot))[:10]
                q = data.quotes([chain[k][s].token for k in near for s in ("CE", "PE")])
                r = implied_rate(chain, lambda x: q.get(x.token), spot, t)
                if r is not None:
                    self.value, self.expiry = r, exp
                    log.info("market rate %.4f from %s %s", r, name, exp)
                    return
                time.sleep(1.1)   # Kite: one quote call a second
        except Exception as e:
            log.warning("market rate failed: %s", e)
        finally:
            self._busy.release()


RATE: Optional[MarketRate] = None


def current_rate() -> float:
    """The rate to discount with: market-implied when known, else RISK_FREE_RATE."""
    return RATE.get() if RATE else config.RISK_FREE_RATE


def forward(store, quote: Callable, underlying: str, expiry: date, spot: float, t: float, r: float,
            chain: Optional[dict] = None) -> tuple[float, str]:
    """(forward, source): source is "synthetic" (put-call parity), "future" or "spot" (spot grown at r).
    quote(inst) -> the latest tick dict or None."""
    chain = chain if chain is not None else store.chain(underlying, expiry)
    grow = math.exp(r * t)
    est = []
    for k in _parity_strikes(chain, spot, t, r):
        c, p = mid(quote(chain[k]["CE"])), mid(quote(chain[k]["PE"]))
        if c and p:
            est.append(k + (c - p) * grow)
    if est:
        return statistics.median(est), "synthetic"
    fut = next((f for f in store.futures(underlying) if f.expiry == expiry), None)
    q = quote(fut) if fut else None
    if q and q.get("ltp"):
        return float(q["ltp"]), "future"
    return spot * grow, "spot"

"""Provider-neutral instrument model."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Optional

from .config import FREEZE_QTY


@dataclass
class Instrument:
    token: int                 # provider's instrument token (unique within a provider)
    symbol: str                # provider's trading symbol
    exchange: str              # NSE | BSE (cash) | NFO | BFO (derivatives) | MCX (commodities) | INDEX
    name: str                  # underlying / company short name, e.g. NIFTY, RELIANCE
    kind: str                  # IDX | EQ | FUT | CE | PE
    expiry: Optional[date] = None
    strike: Optional[float] = None
    lot_size: int = 1
    tick_size: float = 0.05
    multiplier: float = 1.0    # P&L per 1 point per 1 unit of quantity (MCX: units in one lot, e.g. 100 for CRUDEOIL)
    extra: dict = field(default_factory=dict)  # provider-specific bits (e.g. kite quote key)

    @property
    def key(self) -> str:
        """Canonical key, identical across providers: used to map an instrument
        from the data feed onto the broker's own instrument list."""
        if self.kind in ("CE", "PE"):
            return f"{self.name}|{self.kind}|{self.expiry.isoformat()}|{self.strike:g}"
        if self.kind == "FUT":
            return f"{self.name}|FUT|{self.expiry.isoformat()}"
        if self.kind == "EQ" and self.exchange == "BSE":
            return f"{self.name}|EQ|BSE"
        return f"{self.name}|{self.kind}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("extra", None)
        d["expiry"] = self.expiry.isoformat() if self.expiry else None
        d["key"] = self.key
        d["tradable"] = self.kind != "IDX"
        return d


def price_error(inst: Instrument, order_type: str, price, trigger_price) -> Optional[str]:
    """Why an order's price / trigger can't go out as typed, or None. Typed prices are never rounded: a price
    off the instrument's tick is refused rather than changed."""
    vals = {}
    for what, v in (("price", price), ("trigger price", trigger_price)):
        try:
            f = float(v or 0)
        except (TypeError, ValueError):
            return f"{what} must be a number"
        if not math.isfinite(f):  # NaN / inf would be stored and sent as is
            return f"{what} must be a finite number"
        vals[what] = f
    need = (["price"] if order_type in ("LIMIT", "SL") else []) + (["trigger price"] if order_type in ("SL", "SL-M") else [])
    tick = inst.tick_size or 0.05
    for what in need:
        f = vals[what]
        if f <= 0:
            return f"{what} required for {order_type}"
        if abs(f - round(f / tick) * tick) > 1e-6:
            return f"{what} must be a multiple of {tick:g}"
    return None


def order_product(exchange: str, product: str) -> str:
    """The product an order really goes in: CNC is for stocks, NRML for F&O / MCX; the other one is switched to the
    right one."""
    product, stock = str(product).upper(), exchange in ("NSE", "BSE")
    return "NRML" if product == "CNC" and not stock else "CNC" if product == "NRML" and stock else product


def max_order_qty(inst: Instrument) -> Optional[int]:
    """The most units one order on this contract may carry (its underlying's freeze quantity, down to whole
    lots), or None when there is no known limit."""
    limit = FREEZE_QTY.get(str(getattr(inst, "name", "")).upper()) if inst.kind in ("FUT", "CE", "PE") else None
    if not limit:
        return None
    lot = max(int(inst.lot_size or 1), 1)
    return max(limit // lot, 1) * lot


def order_slices(inst: Instrument, qty: int) -> list[int]:
    """qty as the orders it goes out in: one, or slices of max_order_qty each and the rest last (so a quantity
    off a lot multiple, allowed only to reduce a position, is off by the same in its last slice only)."""
    cap = max_order_qty(inst)
    if not cap or qty <= cap:
        return [qty]
    out = [cap] * (qty // cap)
    return out + [qty % cap] if qty % cap else out

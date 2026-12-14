"""Provider-neutral instrument model."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Optional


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

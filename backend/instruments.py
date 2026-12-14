"""In-memory instrument master with the lookups the terminal needs."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from typing import Iterable, Optional

from .models import Instrument

# Canonical names for the indices we care about. Providers spell them differently
# ("NIFTY 50", "Nifty 50", "NIFTY BANK" ...); compact uppercase forms map here.
INDEX_ALIASES = {
    "NIFTY": "NIFTY", "NIFTY50": "NIFTY",
    "BANKNIFTY": "BANKNIFTY", "NIFTYBANK": "BANKNIFTY",
    "FINNIFTY": "FINNIFTY", "NIFTYFINSERVICE": "FINNIFTY", "NIFTYFINANCIALSERVICES": "FINNIFTY",
    "MIDCPNIFTY": "MIDCPNIFTY", "NIFTYMIDSELECT": "MIDCPNIFTY", "NIFTYMIDCAPSELECT": "MIDCPNIFTY",
    "NIFTYNXT50": "NIFTYNXT50", "NIFTYNEXT50": "NIFTYNXT50",
    "INDIAVIX": "INDIAVIX", "VIX": "INDIAVIX",
    "SENSEX": "SENSEX", "BSESENSEX": "SENSEX",
    "BANKEX": "BANKEX", "BSEBANKEX": "BANKEX",
    "SENSEX50": "SENSEX50", "SNSX50": "SENSEX50", "BSESENSEX50": "SENSEX50",
}

# BSE indices with listed derivatives on BFO
BSE_INDICES = ("SENSEX", "BANKEX", "SENSEX50")

# Index underlyings listed first (in this order) in pickers; everything else follows alphabetically.
INDEX_ORDER = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX", "SENSEX50"]


def underlying_rank(name: str) -> tuple:
    return (INDEX_ORDER.index(name) if name in INDEX_ORDER else len(INDEX_ORDER), name)


def _spot_rank(inst: Instrument) -> int:
    # an index wins over an equity of the same name; the NSE listing wins over the BSE one
    return 0 if inst.kind == "IDX" else 1 if inst.exchange == "NSE" else 2


def canonical_index_name(raw: str) -> str:
    compact = re.sub(r"[^A-Z0-9]", "", raw.upper())
    return INDEX_ALIASES.get(compact, compact)


class InstrumentStore:
    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        self.by_token: dict[int, Instrument] = {}
        self.by_key: dict[str, Instrument] = {}
        self.by_symbol: dict[tuple[str, str], Instrument] = {}
        self._options: dict[str, dict[date, dict[float, dict[str, Instrument]]]] = defaultdict(lambda: defaultdict(dict))
        self._futures: dict[str, list[Instrument]] = defaultdict(list)
        self._spot: dict[str, Instrument] = {}

    def load(self, items: Iterable[Instrument]) -> None:
        self.clear()
        today = date.today()
        for inst in items:
            if inst.expiry and inst.expiry < today:
                continue
            self.by_token[inst.token] = inst
            self.by_key.setdefault(inst.key, inst)
            self.by_symbol[(inst.exchange, inst.symbol.upper())] = inst
            if inst.kind in ("CE", "PE"):
                self._options[inst.name][inst.expiry].setdefault(inst.strike, {})[inst.kind] = inst
            elif inst.kind == "FUT":
                self._futures[inst.name].append(inst)
            elif inst.kind in ("IDX", "EQ"):
                cur = self._spot.get(inst.name)
                if cur is None or _spot_rank(inst) < _spot_rank(cur):
                    self._spot[inst.name] = inst
        for futs in self._futures.values():
            futs.sort(key=lambda i: i.expiry)

    def __len__(self) -> int:
        return len(self.by_token)

    # -- lookups ---------------------------------------------------------
    def get(self, token: int) -> Optional[Instrument]:
        return self.by_token.get(int(token))

    def spot(self, name: str) -> Optional[Instrument]:
        return self._spot.get(name)

    def futures(self, name: str) -> list[Instrument]:
        return self._futures.get(name, [])

    def option_underlyings(self) -> list[str]:
        return sorted(self._options.keys(), key=underlying_rank)

    def expiries(self, name: str) -> list[date]:
        return sorted(self._options.get(name, {}).keys())

    def chain(self, name: str, expiry: date) -> dict[float, dict[str, Instrument]]:
        return self._options.get(name, {}).get(expiry, {})

    def fno_underlyings(self) -> list[dict]:
        """Every underlying with listed futures, paired with its spot and near-month future."""
        out = []
        for name, futs in self._futures.items():
            spot = self._spot.get(name)
            out.append({
                "name": name,
                "spot": spot.to_dict() if spot else None,
                "future": futs[0].to_dict() if futs else None,
                "lot_size": futs[0].lot_size if futs else None,
                "is_index": bool(spot and spot.kind == "IDX"),
            })
        out.sort(key=lambda r: (not r["is_index"], underlying_rank(r["name"])))
        return out

    def resolve(self, text: str) -> Optional[Instrument]:
        """Turn what a person types into one instrument. Accepts:
        NSE:RELIANCE / BSE:RELIANCE / NFO: or BFO:<tradingsymbol> / BSE:SENSEX / any exact trading symbol / NIFTY (index spot) /
        RELIANCE (equity) / NIFTY FUT [n] (n-th future) / NIFTY 26000 CE [n | YYYY-MM-DD] (nearest expiry by default)."""
        t = " ".join(str(text).strip().upper().split())
        if not t:
            return None
        if ":" in t:
            exch, sym = t.split(":", 1)
            for ex in [exch] + (["INDEX"] if exch in ("NSE", "BSE") else []):
                hit = self.by_symbol.get((ex, sym))
                if hit:
                    return hit
            return None
        for ex in ("INDEX", "NSE", "NFO", "BSE", "BFO"):
            hit = self.by_symbol.get((ex, t))
            if hit:
                return hit
        hit = self._spot.get(t) or self._spot.get(canonical_index_name(t))
        if hit:
            return hit
        parts = t.split()
        name = parts[0]
        if len(parts) >= 2 and parts[1] == "FUT":
            n = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            futs = self.futures(name)
            return futs[n] if n < len(futs) else None
        if len(parts) >= 3 and parts[2] in ("CE", "PE"):
            try:
                strike = float(parts[1])
            except ValueError:
                return None
            exps = self.expiries(name)
            if len(parts) >= 4:
                sel = parts[3]
                if sel.isdigit():
                    exps = exps[int(sel):int(sel) + 1]
                else:
                    try:
                        exps = [date.fromisoformat(sel)]
                    except ValueError:
                        return None
            for e in exps:
                leg = self.chain(name, e).get(strike, {}).get(parts[2])
                if leg:
                    return leg
        return None

    def search(self, q: str, limit: int = 30) -> list[Instrument]:
        q = q.strip().upper()
        if not q:
            return []
        terms = q.split()
        head = terms[0]
        nums = [float(t) for t in terms[1:] if re.fullmatch(r"\d+(\.\d+)?", t)]
        kinds = {t for t in terms[1:] if t in ("CE", "PE", "FUT", "EQ", "IDX")}
        rank_kind = {"IDX": 0, "EQ": 1, "FUT": 2, "CE": 3, "PE": 3}
        rank_exch = {"INDEX": 0, "NSE": 0, "NFO": 0, "BSE": 1, "BFO": 1}
        hits: list[tuple] = []
        for inst in self.by_token.values():
            name, sym = inst.name.upper(), inst.symbol.upper()
            if name == head:
                score = 0
            elif name.startswith(head) or sym.startswith(head):
                score = 1
            elif len(head) >= 3 and head in sym:
                score = 2
            else:
                continue
            if kinds and inst.kind not in kinds:
                continue
            if nums and (inst.strike is None or inst.strike not in nums):
                continue
            if inst.kind in ("CE", "PE") and not (nums or kinds):
                continue  # options only show up when a strike or CE/PE is typed
            exp = inst.expiry.toordinal() if inst.expiry else 0
            hits.append((score, rank_kind.get(inst.kind, 9), rank_exch.get(inst.exchange, 2), exp, inst.strike or 0, sym, inst))
        hits.sort(key=lambda h: h[:6])
        return [h[-1] for h in hits[:limit]]

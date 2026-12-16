"""In-memory instrument master with the lookups the terminal needs."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from typing import Callable, Iterable, Optional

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


# MCX quotes a price per unit (barrel, 10 g, kg ...) while one lot holds many units. Kite's instrument list gives
# lot_size 1 for MCX and reports this multiplier only on positions, so P&L needs the table.
MCX_MULTIPLIERS = {
    "CRUDEOIL": 100, "CRUDEOILM": 10, "NATURALGAS": 1250, "NATGASMINI": 250, "NATURALGASM": 250,
    "GOLD": 100, "GOLDM": 10, "GOLDGUINEA": 1, "GOLDPETAL": 1, "GOLDTEN": 1,
    "SILVER": 30, "SILVERM": 5, "SILVERMIC": 1,
    "COPPER": 2500, "ZINC": 5000, "ZINCMINI": 1000, "LEAD": 5000, "LEADMINI": 1000,
    "ALUMINIUM": 5000, "ALUMINI": 1000, "NICKEL": 1500, "MENTHAOIL": 360, "COTTONCNDY": 48, "COTTON": 48,
}


def mcx_multiplier(name: str, lot_size: int) -> float:
    # if the list ever quotes MCX quantity in units (lot_size > 1), quantity already carries the size
    return float(MCX_MULTIPLIERS.get(name, 1)) if lot_size <= 1 else 1.0


def underlying_rank(name: str) -> tuple:
    return (INDEX_ORDER.index(name) if name in INDEX_ORDER else len(INDEX_ORDER), name)


def _spot_rank(inst: Instrument) -> int:
    # an index wins over an equity of the same name; the NSE listing wins over the BSE one
    return 0 if inst.kind == "IDX" else 1 if inst.exchange == "NSE" else 2


def canonical_index_name(raw: str) -> str:
    compact = re.sub(r"[^A-Z0-9]", "", raw.upper())
    return INDEX_ALIASES.get(compact, compact)



MONTHS = {m: n for n, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def _expiry_terms(terms: list[str]) -> tuple[list[str], Optional[int], Optional[int]]:
    """Pick a typed expiry out of the search terms: JAN, 5 JAN, JAN 5, 05JAN, JAN05. Returns the other terms,
    the month and the day (None when not typed). A number is a day only next to a month name."""
    used, month, day = set(), None, None
    for i, t in enumerate(terms):
        m = re.fullmatch(r"(\d{1,2})?([A-Z]{3})(\d{1,2})?", t)
        if not m or m.group(2) not in MONTHS or (m.group(1) and m.group(3)) or month:
            continue
        month, used = MONTHS[m.group(2)], used | {i}
        d = m.group(1) or m.group(3)
        if not d:
            for j in (i - 1, i + 1):
                if 0 <= j < len(terms) and j not in used and re.fullmatch(r"\d{1,2}", terms[j]):
                    d = terms[j]
                    used.add(j)
                    break
        if d and 1 <= int(d) <= 31:
            day = int(d)
    return [t for i, t in enumerate(terms) if i not in used], month, day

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
        self._deriv_exchange: dict[str, str] = {}   # underlying name -> NFO / BFO / MCX

    def load(self, items: Iterable[Instrument]) -> None:
        self.clear()
        today = date.today()
        for inst in items:
            if inst.expiry and inst.expiry < today:
                continue
            self.by_token[inst.token] = inst
            self.by_key.setdefault(inst.key, inst)
            self.by_symbol[(inst.exchange, inst.symbol.upper())] = inst
            if inst.kind in ("CE", "PE", "FUT"):
                self._deriv_exchange.setdefault(inst.name, inst.exchange)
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

    def _group(self, name: str) -> int:
        # indices first, then commodities, then stocks
        if name in INDEX_ORDER or (self._spot.get(name) and self._spot[name].kind == "IDX"):
            return 0
        return 1 if self._deriv_exchange.get(name) == "MCX" else 2

    def sort_key(self, name: str) -> tuple:
        return (self._group(name), underlying_rank(name))

    def option_underlyings(self) -> list[str]:
        return sorted(self._options.keys(), key=self.sort_key)

    def option_underlying(self, opt: Instrument) -> tuple[Optional[Instrument], bool]:
        """What an option is priced against: the spot (index / stock) when there is one, else the future that
        expires with or right after it (MCX options are options on futures). Returns (instrument, is_future)."""
        spot = self._spot.get(opt.name)
        if spot:
            return spot, False
        futs = self._futures.get(opt.name, [])
        if not futs:
            return None, False
        after = [f for f in futs if opt.expiry is None or f.expiry >= opt.expiry]
        return (after[0] if after else futs[-1]), True

    def equities(self, exchange: str = "NSE") -> list[Instrument]:
        return [i for i in self.by_token.values() if i.kind == "EQ" and i.exchange == exchange]

    def fno_stocks(self) -> list[Instrument]:
        """NSE equities that have futures on NFO."""
        return [i for i in self.equities("NSE") if self._deriv_exchange.get(i.name) == "NFO" and self._futures.get(i.name)]

    def mcx_near_futures(self) -> list[Instrument]:
        return [futs[0] for name, futs in self._futures.items() if futs and futs[0].exchange == "MCX"]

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
                "exchange": futs[0].exchange if futs else None,
            })
        out.sort(key=lambda r: self.sort_key(r["name"]))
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
        for ex in ("INDEX", "NSE", "NFO", "BSE", "BFO", "MCX"):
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

    def search(self, q: str, limit: int = 30, options: bool = False,
               ref: Optional[Callable[[str], Optional[float]]] = None, expiry: Optional[date] = None) -> list[Instrument]:
        """Instruments matching q ("NIFTY", "NIFTY 26000 CE", "RELIANCE FUT", "NIFTY26D16...", "SENSEX 5 JAN").

        Options normally show up only once a strike, CE/PE or an expiry is typed. With options=True they also show
        for a bare name, after everything else. ref(name) gives the underlying's price, so options closest to the
        money come first; nearest expiry first either way. An expiry (the argument, or typed: JAN, 5 JAN, 05JAN,
        JAN5, 2026-01-05) keeps only contracts expiring then.
        """
        q = q.strip().upper()
        if not q:
            return []
        terms = q.split()
        head = terms[0]
        rest, exp_m, exp_d = _expiry_terms(terms[1:])
        nums = [float(t) for t in rest if re.fullmatch(r"\d+(\.\d+)?", t)]
        kinds = {t for t in rest if t in ("CE", "PE", "FUT", "EQ", "IDX")}
        for t in rest:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
                expiry = date.fromisoformat(t)
        dated = bool(expiry or exp_m)
        rank_kind = {"IDX": 0, "EQ": 1, "FUT": 2, "CE": 3, "PE": 3}
        rank_exch = {"INDEX": 0, "NSE": 0, "NFO": 0, "MCX": 0, "BSE": 1, "BFO": 1}
        refs: dict[str, Optional[float]] = {}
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
            if dated and (not inst.expiry or (expiry and inst.expiry != expiry) or (exp_m and inst.expiry.month != exp_m)
                          or (exp_d and inst.expiry.day != exp_d)):
                continue
            is_opt = inst.kind in ("CE", "PE")
            # thousands of options per name: shown when asked for (strike, CE/PE, expiry, trading symbol, options=True)
            implicit = is_opt and not (nums or kinds or dated) and len(head) <= len(name)
            if implicit and not options:
                continue
            order = inst.strike or 0
            if is_opt and ref and score == 0:  # only the name typed, so a short query doesn't price dozens
                if inst.name not in refs:
                    refs[inst.name] = ref(inst.name)
                if refs[inst.name]:
                    order = abs(inst.strike - refs[inst.name])
            exp = inst.expiry.toordinal() if inst.expiry else 0
            hits.append((implicit, score, rank_kind.get(inst.kind, 9), rank_exch.get(inst.exchange, 2), exp, order, sym, inst))
        hits.sort(key=lambda h: h[:7])
        return [h[-1] for h in hits[:limit]]

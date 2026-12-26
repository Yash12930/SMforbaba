"""Evaluates condition expressions such as  RSI("NIFTY","5m") > 70  or  CROSSUP(EMA("NIFTY","5m",9), EMA("NIFTY","5m",21))
against live data. Used by algo entry/exit conditions. There are no cells: every value comes from functions.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from ..greeks import IST
from ..models import Instrument
from .formula import SheetError, compare, literal, parse_formula, to_bool, to_num, to_str
from .functions import FUNCS, LAZY

log = logging.getLogger("expr")

CANDLE_LOOKBACK_DAYS = {"1m": 4, "5m": 20, "15m": 50, "1h": 150, "1D": 900}
CANDLE_REFRESH_S = {"1m": 30, "5m": 90, "15m": 180, "1h": 600, "1D": 1800}
STEP_S = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "1D": 86400}
LOADING = "#LOADING"

ExprError = SheetError


class Ctx:
    """What a function sees: data access plus a scratch dict tied to its call site."""

    __slots__ = ("ev", "store", "state", "owner")

    def __init__(self, ev: "Evaluator", state: dict, owner: str = "") -> None:
        self.ev = ev
        self.store = ev.data.instruments
        self.state = state
        self.owner = owner

    def algo(self, key: str) -> float:
        """A value of the algo whose rule this is (ALGOPNL / ALGOPEAK); the algo engine fills them in."""
        v = self.ev.algo_vars.get(self.owner.split(":")[0])
        if v is None:
            raise SheetError("#N/A", "only in an algo's rules")
        if v.get(key) is None:
            raise SheetError(LOADING, "waiting for prices")
        return float(v[key])

    def leg(self, n: int) -> str:
        """The contract the n-th leg (from 1) of the algo whose rule this is has now."""
        legs = (self.ev.algo_vars.get(self.owner.split(":")[0]) or {}).get("legs")
        if legs is None:
            raise SheetError("#N/A", "only in an algo's rules")
        if not 1 <= n <= len(legs) or not legs[n - 1]:
            raise SheetError("#N/A", f"there is no leg {n}")
        return legs[n - 1]

    def inst(self, v: Any) -> Instrument:
        return self.ev.resolve(v)

    def tick(self, inst: Instrument) -> dict:
        return self.ev.tick(inst)

    def candles(self, inst: Instrument, interval: str) -> list[dict]:
        return self.ev.candles(inst, interval)

    def position(self, inst: Instrument) -> Optional[dict]:
        return self.ev.position(inst)

    def positions(self) -> list[dict]:
        return self.ev.positions()


class Evaluator:
    def __init__(self, get_data: Callable, get_broker: Callable, hub) -> None:
        self._get_data = get_data
        self._get_broker = get_broker
        self.hub = hub
        self.lock = threading.RLock()
        self._ast_cache: dict[str, Any] = {}
        self.state: dict[tuple, dict] = {}   # (owner, site) -> scratch for CROSSUP / LATCH / HOLD / PREV
        self._candles: dict[tuple, dict] = {}
        self._fetching: set[tuple] = set()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="expr-io")
        self._missing: set[int] = set()
        self._last_rest = 0.0
        self._positions: list[dict] = []
        self._positions_at = 0.0
        self.algo_vars: dict[str, dict] = {}  # algo id -> {"pnl", "peak", "legs"} for ALGOPNL() / ALGOPEAK() / LEG()

    @property
    def data(self):
        return self._get_data()

    # -- public ------------------------------------------------------------
    def evaluate(self, text: str, owner: str = "preview") -> Any:
        """Evaluate an expression (leading '=' optional). Raises ExprError."""
        src = text.strip()
        if src.startswith("="):
            src = src[1:]
        if not src:
            raise SheetError("#VALUE!", "empty expression")
        ast = self._ast_cache.get(src)
        if ast is None:
            ast = parse_formula(src)
            self._ast_cache[src] = ast
        with self.lock:
            v = self._eval(ast, owner)
        if isinstance(v, list):
            raise SheetError("#VALUE!", "a list can only be used inside a function like SUM")
        self.refill_missing()
        return v

    def test(self, text: str, owner: str = "preview") -> dict:
        try:
            v = self.evaluate(text, owner)
            return {"ok": True, "value": v}
        except SheetError as e:
            return {"ok": False, "error": e.code, "message": e.message}

    def reset(self, owner: str) -> None:
        """Forget stateful-function memory (e.g. when a condition is edited)."""
        with self.lock:
            for k in [k for k in self.state if k[0] == owner]:
                del self.state[k]

    # -- data access ------------------------------------------------------------
    def resolve(self, v: Any) -> Instrument:
        if not self.data.ready:
            raise SheetError(LOADING, "data feed not ready")
        text = to_str(v)
        inst = self.data.instruments.resolve(text)
        if not inst:
            raise SheetError("#N/A", f"unknown instrument '{text}'")
        return inst

    def tick(self, inst: Instrument) -> dict:
        self.data.subscribe([inst.token])
        t = self.hub.latest.get(inst.token)
        if not t:
            self._missing.add(inst.token)
            raise SheetError(LOADING, f"waiting for {inst.symbol} price")
        return t

    def candles(self, inst: Instrument, interval: str) -> list[dict]:
        key = (inst.token, interval)
        entry = self._candles.get(key)
        now = time.time()
        if (not entry or now - entry["at"] > CANDLE_REFRESH_S[interval]) and key not in self._fetching:
            self._fetching.add(key)
            self._pool.submit(self._fetch_candles, inst, interval)
        if not entry:
            raise SheetError(LOADING, f"loading {interval} candles for {inst.symbol}")
        if entry.get("error"):
            raise SheetError("#N/A", entry["error"])
        rows = entry["rows"]
        t = self.hub.latest.get(inst.token)
        if not t or not rows:
            return rows
        rows = list(rows)
        last = dict(rows[-1])
        ts, px, step = t.get("ts", now), t["ltp"], STEP_S[interval]
        if ts < last["time"] + step:
            last.update(close=px, high=max(last["high"], px), low=min(last["low"], px))
            rows[-1] = last
        else:
            start = last["time"] + step * int((ts - last["time"]) // step)
            rows.append({"time": start, "open": px, "high": px, "low": px, "close": px, "volume": 0})
        return rows

    def _fetch_candles(self, inst: Instrument, interval: str) -> None:
        key = (inst.token, interval)
        try:
            end = datetime.now(IST)
            rows = self.data.candles(inst, interval, end - timedelta(days=CANDLE_LOOKBACK_DAYS[interval]), end)
            self._candles[key] = {"rows": rows, "at": time.time()}
        except Exception as e:
            log.warning("candles %s %s: %s", inst.symbol, interval, e)
            self._candles[key] = {"rows": [], "at": time.time(), "error": f"candles unavailable: {e}"}
        finally:
            self._fetching.discard(key)
            time.sleep(0.35)  # stay under Kite's 3 requests/second historical limit

    def positions(self, max_age: float = 3.0, strict: bool = False) -> list[dict]:
        """Positions, re-read when older than max_age. A failed read keeps the last list, unless strict: then it
        raises (exits and adoption must never act on a stale list)."""
        if time.time() - self._positions_at > max_age:
            try:
                self._positions = self._get_broker().positions()
            except Exception as e:
                log.warning("positions: %s", e)
                if strict:
                    raise
            self._positions_at = time.time()
        return self._positions

    def position(self, inst: Instrument) -> Optional[dict]:
        hits = [p for p in self.positions()
                if (p.get("token") and int(p["token"]) == inst.token) or p.get("symbol") == inst.symbol]
        if not hits:
            return None
        qty = sum(int(p.get("qty") or 0) for p in hits)
        pnl = sum(float(p.get("pnl") or 0) for p in hits)
        avg = next((float(p["avg_price"]) for p in hits if p.get("qty")), 0.0)
        return {"qty": qty, "pnl": pnl, "avg_price": avg}

    def refill_missing(self) -> None:
        """REST-fill instruments the stream hasn't ticked yet (at most every 2 s)."""
        if not self._missing or time.time() - self._last_rest < 2:
            return
        toks, self._missing = list(self._missing)[:200], set()
        self._last_rest = time.time()
        data = self.data

        def go():
            try:
                data.quotes(toks)
            except Exception as e:
                log.warning("quote refill: %s", e)
        self._pool.submit(go)

    # -- evaluation ---------------------------------------------------------
    def _eval(self, node, owner: str):
        kind = node[0]
        if kind in ("num", "str", "bool"):
            return node[1]
        if kind in ("cell", "range"):
            raise SheetError("#REF!", f"'{node[1]}' looks like a cell reference; there are no cells here")
        if kind == "neg":
            return -to_num(self._eval(node[1], owner))
        if kind == "pct":
            return to_num(self._eval(node[1], owner)) / 100
        if kind == "bin":
            op = node[1]
            a = self._eval(node[2], owner)
            b = self._eval(node[3], owner)
            if op == "&":
                return to_str(a) + to_str(b)
            if op in ("=", "<>", "<", ">", "<=", ">="):
                return compare(op, a, b)
            x, y = to_num(a), to_num(b)
            if op == "+":
                return x + y
            if op == "-":
                return x - y
            if op == "*":
                return x * y
            if op == "/":
                if y == 0:
                    raise SheetError("#DIV/0!", "division by zero")
                return x / y
            if op == "^":
                try:
                    return float(x ** y)
                except (OverflowError, ZeroDivisionError, TypeError):
                    raise SheetError("#NUM!", "invalid power")
        if kind == "call":
            name, args, site = node[1], node[2], node[3]
            spec = FUNCS.get(name)
            if not spec:
                raise SheetError("#NAME?", f"unknown function {name}")
            if not spec["min"] <= len(args) <= spec["max"]:
                raise SheetError("#VALUE!", f"{spec['sig']}: wrong number of arguments")
            if name in LAZY:
                if name == "IF":
                    if to_bool(self._eval(args[0], owner)):
                        return self._eval(args[1], owner)
                    return self._eval(args[2], owner) if len(args) > 2 else False
                try:
                    v = self._eval(args[0], owner)
                    return False if name == "ISERROR" else v
                except SheetError:
                    return True if name == "ISERROR" else self._eval(args[1], owner)
            vals = [self._eval(a, owner) for a in args]
            state = self.state.setdefault((owner, site), {})
            try:
                return spec["f"](Ctx(self, state, owner), vals)
            except SheetError:
                raise
            except (ValueError, TypeError, ZeroDivisionError, OverflowError) as e:
                raise SheetError("#VALUE!", str(e))
        raise SheetError("#VALUE!", "bad expression")


def as_display(v: Any) -> Any:
    if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
        return None
    return v


__all__ = ["Evaluator", "ExprError", "LOADING", "as_display", "literal"]

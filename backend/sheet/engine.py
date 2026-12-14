"""Algo sheet engine: recalculates the grid on a timer from live data and fires order rules.

Safety model
- Recalculation always runs, so the sheet stays live.
- Rules only place orders while the master switch (auto-trading) is ON. The switch starts
  OFF every time the server starts.
- A rule fires on the rising edge of its condition (FALSE -> TRUE), never because it was
  already TRUE when armed or when auto-trading was switched on.
- Each rule has a fire limit (default 1) and a cooldown; when it hits the limit it disarms.
- Orders go through the same path as manual orders: paper by default, live only with
  BROKER=kite and ALLOW_LIVE_ORDERS=true.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from ..config import DATA_DIR
from ..greeks import IST
from ..models import Instrument
from .formula import (COLS, ROWS, SheetError, compare, expand_range, literal, parse_formula, to_bool, to_num,
                      to_str, valid_addr)
from .functions import FUNCS, LAZY, reference

log = logging.getLogger("sheet")
STATE_FILE = DATA_DIR / "sheet.json"

CANDLE_LOOKBACK_DAYS = {"1m": 4, "5m": 20, "15m": 50, "1h": 150, "1D": 900}
CANDLE_REFRESH_S = {"1m": 30, "5m": 90, "15m": 180, "1h": 600, "1D": 1800}
STEP_S = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "1D": 86400}
LOADING = "#LOADING"

STARTER_CELLS = {
    "A1": "Underlying", "B1": "NIFTY",
    "A2": "Spot", "B2": "=LTP(B1)",
    "A3": "Change %", "B3": "=CHGPCT(B1)",
    "A4": "EMA 9 (5m)", "B4": '=EMA(B1,"5m",9)',
    "A5": "EMA 21 (5m)", "B5": '=EMA(B1,"5m",21)',
    "A6": "RSI 14 (5m)", "B6": '=RSI(B1,"5m",14)',
    "A7": "ATM strike", "B7": "=ATM(B1)",
    "A8": "ATM CE", "B8": '=OPT(B1,B7,"CE")',
    "A9": "ATM CE LTP", "B9": "=LTP(B8)",
    "A10": "ATM PE", "B10": '=OPT(B1,B7,"PE")',
    "A11": "ATM PE LTP", "B11": "=LTP(B10)",
    "A12": "Straddle premium", "B12": "=B9+B11",
    "A13": "Bullish cross", "B13": "=CROSSUP(B4,B5)",
    "A14": "Bearish cross", "B14": "=CROSSDOWN(B4,B5)",
    "A15": "Trading window", "B15": '=AND(TIME()>="09:20",TIME()<="15:10")',
    "A16": "Position in ATM CE", "B16": "=POS(B8)",
    "A17": "Entry signal", "B17": "=AND(B13,B15,B16=0,B6<70)",
    "D1": "How this works", "D2": "Type a value or a formula starting with =",
    "D3": "Rules on the right place orders when their condition turns TRUE",
    "D4": "Rules only fire while Auto-trading is ON (it starts OFF)",
}
STARTER_RULES = [{
    "name": "Buy ATM CE on EMA cross", "condition": "=B17", "side": "BUY", "symbol": "=B8", "lots": "1",
    "order_type": "MARKET", "price": "", "product": "NRML", "max_fires": 1, "cooldown": 60,
}]


class Cell:
    __slots__ = ("raw", "ast", "lit", "error")

    def __init__(self, raw: str) -> None:
        self.raw = raw
        self.ast = None
        self.lit = None
        self.error: Optional[SheetError] = None
        if raw.startswith("="):
            try:
                self.ast = parse_formula(raw[1:])
            except SheetError as e:
                self.error = e
        else:
            self.lit = literal(raw)


class Ctx:
    """What a function sees: data access plus a scratch dict tied to its call site."""

    __slots__ = ("eng", "store", "state")

    def __init__(self, eng: "SheetEngine", state: dict) -> None:
        self.eng = eng
        self.store = eng.data.instruments
        self.state = state

    def inst(self, v: Any) -> Instrument:
        return self.eng.resolve(v)

    def tick(self, inst: Instrument) -> dict:
        return self.eng.tick(inst)

    def candles(self, inst: Instrument, interval: str) -> list[dict]:
        return self.eng.candles(inst, interval)

    def position(self, inst: Instrument) -> Optional[dict]:
        return self.eng.position(inst)

    def positions(self) -> list[dict]:
        return self.eng.positions()


class SheetEngine:
    def __init__(self, get_data: Callable, get_broker: Callable, place: Callable, hub, interval: float = 1.0) -> None:
        self._get_data = get_data
        self._get_broker = get_broker
        self._place = place       # (token, side, qty, order_type, price, product) -> order id
        self.hub = hub
        self.interval = max(0.5, interval)
        self.lock = threading.RLock()
        self.cells: dict[str, Cell] = {}
        self.rules: list[dict] = []
        self.state: dict[tuple, dict] = {}      # (owner, site) -> scratch for stateful functions
        self.values: dict[str, Any] = {}
        self.enabled = False
        self.fire_log: deque = deque(maxlen=200)
        self.last_eval = 0.0
        self.eval_ms = 0.0
        self._candles: dict[tuple, dict] = {}
        self._fetching: set[tuple] = set()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sheet-io")
        self._missing: set[int] = set()
        self._last_rest = 0.0
        self._positions: list[dict] = []
        self._positions_at = 0.0
        self._load()

    @property
    def data(self):
        return self._get_data()

    # -- persistence ------------------------------------------------------
    def _load(self) -> None:
        cells, rules = STARTER_CELLS, [dict(r, id=uuid.uuid4().hex[:8], armed=False) for r in STARTER_RULES]
        if STATE_FILE.exists():
            try:
                d = json.loads(STATE_FILE.read_text())
                cells, rules = d.get("cells", {}), d.get("rules", [])
            except Exception:
                log.exception("could not read %s; starting fresh", STATE_FILE)
        self.cells = {a: Cell(v) for a, v in cells.items() if valid_addr(a) and v != ""}
        self.rules = [self._clean_rule(r) for r in rules]

    def _save(self) -> None:
        STATE_FILE.write_text(json.dumps({
            "cells": {a: c.raw for a, c in self.cells.items()},
            "rules": [{k: v for k, v in r.items() if not k.startswith("_")} for r in self.rules],
        }, indent=1))

    @staticmethod
    def _clean_rule(r: dict) -> dict:
        side = str(r.get("side", "BUY")).upper()
        otype = str(r.get("order_type", "MARKET")).upper()
        product = str(r.get("product", "NRML")).upper()
        cond = str(r.get("condition", "")).strip()
        if cond and not cond.startswith("="):
            cond = "=" + cond
        return {
            "id": r.get("id") or uuid.uuid4().hex[:8],
            "name": str(r.get("name") or "Rule")[:60],
            "condition": cond,
            "side": side if side in ("BUY", "SELL") else "BUY",
            "symbol": str(r.get("symbol", "")).strip(),
            "lots": str(r.get("lots", "1")).strip() or "1",
            "order_type": otype if otype in ("MARKET", "LIMIT") else "MARKET",
            "price": str(r.get("price", "")).strip(),
            "product": product if product in ("NRML", "MIS", "CNC") else "NRML",
            "max_fires": max(1, min(int(r.get("max_fires") or 1), 100)),
            "cooldown": max(0, min(int(r.get("cooldown") or 0), 86400)),
            "armed": bool(r.get("armed", False)),
            "fired": int(r.get("fired") or 0),
            "last_fired": r.get("last_fired"),
            "_reset": True,
        }

    # -- data access (used by functions) -----------------------------------------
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
        # fold the live price into the forming candle (or open a new one)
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

    def positions(self) -> list[dict]:
        if time.time() - self._positions_at > 3:
            try:
                self._positions = self._get_broker().positions()
            except Exception as e:
                log.warning("positions: %s", e)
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

    # -- evaluation ---------------------------------------------------------
    def _eval(self, node, owner: str, memo: dict, visiting: set):
        kind = node[0]
        if kind == "num" or kind == "str" or kind == "bool":
            return node[1]
        if kind == "cell":
            return self._cell_value(node[1], memo, visiting)
        if kind == "range":
            return [self._cell_value(a, memo, visiting) for a in expand_range(node[1], node[2])]
        if kind == "neg":
            return -to_num(self._eval(node[1], owner, memo, visiting))
        if kind == "pct":
            return to_num(self._eval(node[1], owner, memo, visiting)) / 100
        if kind == "bin":
            op = node[1]
            a = self._eval(node[2], owner, memo, visiting)
            b = self._eval(node[3], owner, memo, visiting)
            if isinstance(a, list) or isinstance(b, list):
                raise SheetError("#VALUE!", "a range can only be used inside a function like SUM")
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
                    cond = to_bool(self._eval(args[0], owner, memo, visiting))
                    if cond:
                        return self._eval(args[1], owner, memo, visiting)
                    return self._eval(args[2], owner, memo, visiting) if len(args) > 2 else False
                try:
                    v = self._eval(args[0], owner, memo, visiting)
                    return False if name == "ISERROR" else v
                except SheetError:
                    return True if name == "ISERROR" else self._eval(args[1], owner, memo, visiting)
            vals = [self._eval(a, owner, memo, visiting) for a in args]
            state = self.state.setdefault((owner, site), {})
            try:
                out = spec["f"](Ctx(self, state), vals)
            except SheetError:
                raise
            except (ValueError, TypeError, ZeroDivisionError, OverflowError) as e:
                raise SheetError("#VALUE!", str(e))
            return out
        raise SheetError("#VALUE!", "bad expression")

    def _cell_value(self, addr: str, memo: dict, visiting: set):
        if not valid_addr(addr):
            raise SheetError("#REF!", f"{addr} is outside the sheet")
        if addr in memo:
            v = memo[addr]
            if isinstance(v, SheetError):
                raise v
            return v
        cell = self.cells.get(addr)
        if cell is None:
            return None
        if cell.error:
            memo[addr] = cell.error
            raise cell.error
        if cell.ast is None:
            memo[addr] = cell.lit
            return cell.lit
        if addr in visiting:
            raise SheetError("#CYCLE!", f"circular reference through {addr}")
        visiting.add(addr)
        try:
            v = self._eval(cell.ast, addr, memo, visiting)
            if isinstance(v, list):
                raise SheetError("#VALUE!", "a range can only be used inside a function like SUM")
        except SheetError as e:
            v = e
        except RecursionError:
            v = SheetError("#CYCLE!", "formula chain too deep")
        finally:
            visiting.discard(addr)
        memo[addr] = v
        if isinstance(v, SheetError):
            raise v
        return v

    def _field(self, text: str, owner: str, memo: dict):
        """Evaluate a rule field: formulas start with '=', anything else is a literal."""
        if text.startswith("="):
            return self._eval(parse_formula(text[1:]), owner, memo, set())
        return literal(text)

    def recalc(self) -> None:
        t0 = time.perf_counter()
        with self.lock:
            memo: dict = {}
            for addr in list(self.cells):
                try:
                    self._cell_value(addr, memo, set())
                except SheetError:
                    pass
            self.values = memo
            for r in self.rules:
                self._check_rule(r, memo)
            self.last_eval = time.time()
            self.eval_ms = (time.perf_counter() - t0) * 1000
        self._refill_missing()
        self.hub.event(self.snapshot(full=False))

    def _refill_missing(self) -> None:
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

    # -- rules -------------------------------------------------------------
    def _check_rule(self, r: dict, memo: dict) -> None:
        owner = f"rule:{r['id']}"
        try:
            if not r["condition"]:
                raise SheetError("#VALUE!", "no condition")
            cond = to_bool(self._field(r["condition"], owner, memo))
            r["_value"], r["_error"] = cond, None
        except SheetError as e:
            r["_value"], r["_error"] = None, f"{e.code} {e.message}"
            return
        if r.get("_reset"):
            r["_prev"], r["_reset"] = cond, False
            return
        rising = cond and not r.get("_prev", False)
        r["_prev"] = cond
        if not (rising and self.enabled and r["armed"]):
            return
        if r["fired"] >= r["max_fires"]:
            return
        if r.get("last_fired") and time.time() - r["last_fired"] < r["cooldown"]:
            self._log(r, "skipped", f"cooldown ({r['cooldown']}s)")
            return
        self._fire(r, owner, memo)

    def _fire(self, r: dict, owner: str, memo: dict) -> None:
        r["fired"] += 1
        r["last_fired"] = time.time()
        detail = ""
        try:
            inst = self.resolve(self._field(r["symbol"], owner, memo))
            lots = int(to_num(self._field(r["lots"], owner, memo)))
            if lots < 1:
                raise SheetError("#VALUE!", "lots must be at least 1")
            qty = lots * inst.lot_size
            price = 0.0
            if r["order_type"] == "LIMIT":
                price = to_num(self._field(r["price"], owner, memo))
                if price <= 0:
                    raise SheetError("#VALUE!", "limit price must be positive")
            detail = f"{r['side']} {lots} lot(s) {inst.symbol} ({qty}) {r['order_type']}{f' @ {price:g}' if price else ''}"
            oid = self._place(inst.token, r["side"], qty, r["order_type"], price, r["product"])
            self._log(r, "placed", f"{detail} · order {oid}")
        except SheetError as e:
            self._log(r, "error", f"{detail or 'could not build order'}: {e.code} {e.message}")
        except Exception as e:  # broker rejections arrive as HTTPException(detail=...)
            self._log(r, "error", f"{detail}: {getattr(e, 'detail', None) or e}")
        if r["fired"] >= r["max_fires"]:
            r["armed"] = False
            self._log(r, "disarmed", f"reached {r['max_fires']} fire(s)")
        self._save()

    def _log(self, r: dict, status: str, msg: str) -> None:
        entry = {"time": datetime.now(IST).strftime("%H:%M:%S"), "rule": r["name"], "status": status, "msg": msg}
        self.fire_log.appendleft(entry)
        log.info("rule %s %s: %s", r["name"], status, msg)
        self.hub.event({"type": "sheet_log", "entry": entry})

    # -- public API (called from FastAPI) ----------------------------------------
    def set_cells(self, updates: dict[str, str]) -> None:
        with self.lock:
            for addr, raw in updates.items():
                addr = addr.upper()
                if not valid_addr(addr):
                    raise SheetError("#REF!", f"{addr} is outside the sheet (A1:{COLS[-1]}{ROWS})")
                raw = "" if raw is None else str(raw)
                for k in [k for k in self.state if k[0] == addr]:
                    del self.state[k]
                if raw.strip() == "":
                    self.cells.pop(addr, None)
                else:
                    self.cells[addr] = Cell(raw)
            self._save()
        self.recalc()

    def set_enabled(self, on: bool) -> None:
        with self.lock:
            self.enabled = bool(on)
            for r in self.rules:
                r["_reset"] = True  # only transitions after this moment count
        log.info("auto-trading %s", "ON" if on else "OFF")
        self.hub.event({"type": "sheet_log", "entry": {"time": datetime.now(IST).strftime("%H:%M:%S"), "rule": "-",
                                                         "status": "on" if on else "off",
                                                         "msg": f"Auto-trading switched {'ON' if on else 'OFF'}"}})
        self.recalc()

    def upsert_rule(self, data: dict, rule_id: Optional[str] = None) -> dict:
        with self.lock:
            if rule_id:
                old = next((r for r in self.rules if r["id"] == rule_id), None)
                if not old:
                    raise KeyError(rule_id)
                keep = {"id": old["id"], "armed": False, "fired": 0, "last_fired": None}  # editing disarms
                new = self._clean_rule({**old, **data, **keep})
                self.rules[self.rules.index(old)] = new
            else:
                new = self._clean_rule({**data, "armed": False, "fired": 0, "id": None})
                self.rules.append(new)
            for k in [k for k in self.state if k[0] == f"rule:{new['id']}"]:
                del self.state[k]
            self._save()
        self.recalc()
        return self._rule_view(new)

    def delete_rule(self, rule_id: str) -> None:
        with self.lock:
            before = len(self.rules)
            self.rules = [r for r in self.rules if r["id"] != rule_id]
            if len(self.rules) == before:
                raise KeyError(rule_id)
            self._save()
        self.recalc()

    def arm_rule(self, rule_id: str, armed: bool, reset_count: bool = False) -> dict:
        with self.lock:
            r = next((r for r in self.rules if r["id"] == rule_id), None)
            if not r:
                raise KeyError(rule_id)
            r["armed"] = bool(armed)
            if reset_count or (armed and r["fired"] >= r["max_fires"]):
                r["fired"], r["last_fired"] = 0, None
            r["_reset"] = True
            self._save()
        self.recalc()
        return self._rule_view(r)

    @staticmethod
    def _display(v: Any) -> Any:
        if isinstance(v, SheetError):
            return {"err": v.code, "msg": v.message}
        if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
            return {"err": "#NUM!", "msg": "not a finite number"}
        return v

    def _rule_view(self, r: dict) -> dict:
        v = {k: val for k, val in r.items() if not k.startswith("_")}
        v["value"] = r.get("_value")
        v["error"] = r.get("_error")
        return v

    def snapshot(self, full: bool = True) -> dict:
        with self.lock:
            out = {
                "type": "sheet",
                "values": {a: self._display(v) for a, v in self.values.items()},
                "rules": [self._rule_view(r) for r in self.rules],
                "engine": {"enabled": self.enabled, "last_eval": self.last_eval, "eval_ms": round(self.eval_ms, 1),
                           "interval": self.interval},
            }
            if full:
                out.update(cells={a: c.raw for a, c in self.cells.items()}, cols=COLS, rows=ROWS,
                           log=list(self.fire_log), functions=reference())
            return out

    # -- loop ------------------------------------------------------------------
    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="sheet-engine").start()

    def _loop(self) -> None:
        while True:
            t0 = time.time()
            try:
                if self.data.ready:
                    self.recalc()
            except Exception:
                log.exception("sheet recalculation failed")
            time.sleep(max(0.1, self.interval - (time.time() - t0)))

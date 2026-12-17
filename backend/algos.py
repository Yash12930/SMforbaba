"""Algo engine: legs plus custom entry and exit rules, checked every second against live prices.

An algo is either
- enter:  it places orders. Legs are optional: new trades (ordered at entry) and positions you already hold
          ("held": adopted at Start at your average price; left unchanged they get no order, changed they get
          that order at entry, as typed). Or
- watch:  no orders at all: an alert. Legs (optional) are any instruments, priced from Start. Its rules only
          alert: an exit rule marks the legs closed at the last price; an order / basket rule names what it
          would send (and may fire up to N times). The same rules send for real if the algo is switched to enter.

Rules are "when this formula is TRUE, then ...". Each list (entry rules, exit rules) is joined by OR (each rule
acts on its own) or AND (every rule acts once all of them are TRUE at the same time).
- Entry rules (checked from Start): enter (place the legs' orders), send orders, or execute a basket.
  No entry rules: it enters at Start. No rule that enters: it enters once every entry rule has fired.
- Exit rules (checked after entry): exit (square off every leg), send orders, or execute a basket.
  No exit rules: it is done once the entry orders fill, and your positions are left as they are.
So: entry + exit, entry only, exit only, or neither (direct: the legs' orders go out at Start).

An order rule fires up to N times; after firing it waits for its condition to go FALSE before it can fire
again. Orders go to the broker as they are and the broker nets them into your positions; an order on one of
the algo's legs also updates that leg once it fills. Formulas can use ALGOPNL() (this algo's P&L) and
ALGOPEAK() (its highest since it started), e.g. a target, a stop loss or a trailing stop.

Safety
- Orders go through the same path as manual orders (paper by default; live needs BROKER=kite and
  ALLOW_LIVE_ORDERS=true).
- A leg's own order type (MARKET, LIMIT, SL, SL-M) is used for its entry order; exits are always at market.
- Square off (one algo): cancels its unfilled orders, then exits its open legs at market (and legs a finished
  algo left open).
- Before exiting, open positions are re-read and each leg is only squared off up to the quantity still
  held, so a leg you closed by hand is never reversed. Short legs are bought back before long legs are sold.
- Start is refused if a formula has a mistake, or (with no entry rules) if a rule that exits is already TRUE.
- Orders are sent without holding the engine lock, so a slow broker call doesn't block edits.
"""
from __future__ import annotations

import copy
import json
import logging
import threading
import time
import uuid
from datetime import datetime
from typing import Callable, Optional

from . import baskets
from .config import DATA_DIR
from .expr.evaluator import Evaluator, ExprError, LOADING
from .expr.formula import to_bool
from .greeks import IST

log = logging.getLogger("algos")
STATE_FILE = DATA_DIR / "algos.json"

ACTIVE = ("waiting", "entering", "running", "exiting")
FILLED = ("COMPLETE",)
FAILED = ("REJECTED", "CANCELLED")
MAX_EXIT_RETRIES = 3
MAX_RULE_TIMES = 100
# rule lists: key -> (evaluator owner prefix, label, what "then" can be besides orders / basket, join key)
RULE_SETS = {"entry_rules": ("erule", "Entry rule", "enter", "entry_join"),
             "rules": ("rule", "Exit rule", "exit", "exit_join")}
SENDS = ("orders", "basket")
ORDER_TYPES = ("MARKET", "LIMIT", "SL", "SL-M")


class AlgoError(Exception):
    pass


def _now() -> float:
    return time.time()


def _rule(when: str, then: str) -> dict:
    return {"name": "", "when": when, "then": then, "times": 1, "actions": [], "basket": "", "stop": False,
            "fired": 0, "armed": True, "now": None, "error": None}


def _order_type(x: dict, what: str) -> tuple[str, float, float]:
    """An order's type, price and trigger, checked (price for LIMIT / SL, trigger for SL / SL-M)."""
    otype = str(x.get("order_type") or "MARKET").upper()
    if otype not in ORDER_TYPES:
        raise AlgoError(f"{what}: order type must be MARKET, LIMIT, SL or SL-M")
    price, trig = float(x.get("price") or 0), float(x.get("trigger_price") or 0)
    if otype in ("LIMIT", "SL") and price <= 0:
        raise AlgoError(f"{what}: enter the price for a {otype} order")
    if otype in ("SL", "SL-M") and trig <= 0:
        raise AlgoError(f"{what}: enter the trigger price for a {otype} order")
    return otype, price if otype in ("LIMIT", "SL") else 0.0, trig if otype in ("SL", "SL-M") else 0.0


def _type_text(x: dict) -> str:
    t = x.get("order_type") or "MARKET"
    return ("" if t == "MARKET" else f" LIMIT @ {x['price']:g}" if t == "LIMIT"
            else f" SL @ {x['price']:g} trg {x['trigger_price']:g}" if t == "SL" else f" SL-M trg {x['trigger_price']:g}")


def _num(v) -> str:
    return f"{float(v):g}"


def migrate(a: dict) -> list[str]:
    """Old algos: the built-in entry types and exit rules become custom rules (joined by OR, as before).
    Returns what couldn't be carried over, for the log."""
    lost = []
    a.setdefault("rules", [])
    a.setdefault("entry_rules", [])
    a.setdefault("orders", [])
    a.setdefault("entry_join", "or")
    a.setdefault("exit_join", "or")
    en, ex = a.pop("entry", None) or {}, a.pop("exits", None) or {}
    t = en.get("type")
    if t == "time" and en.get("time"):
        a["entry_rules"].append(_rule(f'TIME() >= "{en["time"]}"', "enter"))
    elif t in ("cross_above", "cross_below") and en.get("level") not in (None, ""):
        fn = "CROSSUP" if t == "cross_above" else "CROSSDOWN"
        a["entry_rules"].append(_rule(f'{fn}(LTP("{en.get("symbol") or "NIFTY"}"), {_num(en["level"])})', "enter"))
    elif t == "expr" and str(en.get("expr") or "").strip():
        a["entry_rules"].append(_rule(en["expr"].strip(), "enter"))
    elif t in ("pnl_above", "pnl_below") and en.get("pnl") not in (None, ""):
        a["entry_rules"].append(_rule(f'ALGOPNL() {">" if t == "pnl_above" else "<"} {_num(en["pnl"])}', "enter"))
        if en.get("scope") in ("A", "B"):
            lost.append(f"the P&L entry used group {en['scope']} only; it now uses every leg")
    on = lambda k: (ex.get(k) or {}).get("on")
    if on("target"):
        a["rules"].append(_rule(f'ALGOPNL() >= {_num(abs(float(ex["target"]["value"] or 0)))}', "exit"))
    if on("stoploss"):
        a["rules"].append(_rule(f'ALGOPNL() <= -{_num(abs(float(ex["stoploss"]["value"] or 0)))}', "exit"))
    if on("floor"):
        a["rules"].append(_rule(f'ALGOPNL() < {_num(ex["floor"]["value"] or 0)}', "exit"))
    if on("trail"):
        act, tr = _num(ex["trail"]["activate"] or 0), _num(abs(float(ex["trail"]["trail"] or 0)))
        a["rules"].append(_rule(f"AND(ALGOPEAK() >= {act}, ALGOPNL() <= ALGOPEAK() - {tr})", "exit"))
    if on("time") and ex["time"].get("at"):
        a["rules"].append(_rule(f'TIME() >= "{ex["time"]["at"]}"', "exit"))
    if on("spot"):
        sym = ex["spot"].get("symbol") or "NIFTY"
        if ex["spot"].get("above") not in (None, ""):
            a["rules"].append(_rule(f'LTP("{sym}") >= {_num(ex["spot"]["above"])}', "exit"))
        if ex["spot"].get("below") not in (None, ""):
            a["rules"].append(_rule(f'LTP("{sym}") <= {_num(ex["spot"]["below"])}', "exit"))
    if on("expr") and str(ex["expr"].get("expr") or "").strip():
        a["rules"].append(_rule(ex["expr"]["expr"].strip(), "exit"))
    if on("leg_sl"):
        lost.append("the per-leg stop loss was removed")
    if on("compare"):
        lost.append("the group A vs B rule was removed")
    for l in a.get("legs") or []:
        l.pop("group", None)
    return lost


class AlgoEngine:
    def __init__(self, get_data: Callable, get_broker: Callable, place: Callable, hub, evaluator: Evaluator,
                 interval: float = 1.0, state_file=STATE_FILE, desk: str = "main") -> None:
        self._get_data = get_data
        self._get_broker = get_broker
        self._place = place   # (token, side, qty, order_type, price, product, trigger_price=0) -> order id; raises on rejection
        self.hub = hub
        self.ev = evaluator
        self.interval = max(0.5, interval)
        self.state_file = state_file
        self.desk = desk  # "main" or "paper": tags websocket events so each page only shows its own algos
        self.lock = threading.RLock()
        self.algos: list[dict] = []
        self._orders_at = 0.0
        self._orders: dict[str, dict] = {}
        self._dirty_at = 0.0
        self._load()

    @property
    def data(self):
        return self._get_data()

    # ---------------------------------------------------------------- persistence
    def _load(self) -> None:
        if self.state_file.exists():
            try:
                self.algos = json.loads(self.state_file.read_text())
            except Exception:
                log.exception("could not read %s", self.state_file)
        for a in self.algos:
            a.setdefault("log", [])
            if a.get("mode") == "monitor":  # the old mode: an enter algo of held legs, entering at Start
                a["mode"] = "enter"
                for l in a["legs"]:
                    l["held"] = True
                self._log(a, "Converted from Monitor positions I hold", save=False)
            if "entry" in a or "exits" in a:
                lost = migrate(a)
                self._log(a, "Converted to custom rules (the built-in entry and exit rules were removed)", save=False)
                for x in lost:
                    self._log(a, f"Not carried over: {x}", "warn", save=False)
            migrate(a)  # fills in any missing fields
            a["_prev"] = {}
            if a["state"] in ACTIVE:
                self._log(a, "Server restarted; algo resumed", "warn", save=False)

    def _save(self) -> None:
        with self.lock:
            out = [{k: v for k, v in a.items() if not k.startswith("_")} for a in self.algos]
        self.state_file.write_text(json.dumps(out, indent=1))

    def _log(self, a: dict, msg: str, level: str = "info", save: bool = True, notify: Optional[str] = None) -> None:
        """notify tags what the page should make noise about: condition (a rule was met), order (an order was
        sent), fill (an order filled) or error. Errors are always notified."""
        entry = {"time": datetime.now(IST).strftime("%H:%M:%S"), "msg": msg, "level": level}
        a["log"] = ([entry] + a.get("log", []))[:200]
        log.info("algo %s%s: %s", "[paper] " if self.desk == "paper" else "", a.get("name"), msg)
        self.hub.event({"type": "algo_log", "desk": self.desk, "id": a["id"], "name": a.get("name"), "entry": entry,
                        "notify": notify or ("error" if level == "error" else None)})
        if save:
            self._save()

    # ---------------------------------------------------------------- building
    def _clean_legs(self, legs: list[dict], mode: str) -> list[dict]:
        store = self.data.instruments
        out = []
        for l in legs or []:
            inst = store.get(int(l["token"]))
            if not inst:
                raise AlgoError(f"unknown instrument {l.get('symbol') or l['token']}")
            if inst.kind == "IDX" and mode != "watch":
                raise AlgoError(f"{inst.symbol} is an index and can't be traded")
            side = str(l.get("side", "BUY")).upper()
            if side not in ("BUY", "SELL"):
                raise AlgoError("leg side must be BUY or SELL")
            lots = int(l.get("lots") or 0)
            if lots < 1:
                raise AlgoError(f"{inst.symbol}: lots must be at least 1")
            units = lots * inst.lot_size
            otype, price, trig = _order_type(l, inst.symbol) if mode == "enter" else ("MARKET", 0.0, 0.0)
            out.append({
                "token": inst.token, "symbol": inst.symbol, "exchange": inst.exchange, "kind": inst.kind,
                "lot_size": inst.lot_size, "multiplier": inst.multiplier, "side": side, "lots": lots,
                # the entry order's type (exits are always at market)
                "order_type": otype, "price": price, "trigger_price": trig,
                "qty": units if side == "BUY" else -units,
                "entry_price": None, "exit_price": None, "status": "pending",
                "entry_order": None, "exit_order": None, "exit_tries": 0, "note": "",
                # an existing position (picked from your positions): adopted at Start, not ordered unless changed
                "held": bool(l.get("held")) and mode == "enter",
                # a held leg: True = its side / quantity is sent at entry, False = kept as it is (no order);
                # None (saved before this choice existed) = sent only if it differs from what you hold
                "order": (bool(l["order"]) if l.get("order") is not None else None) if l.get("held") else None,
            })
        return out

    def _clean_rules(self, rules: list[dict], mode: str, key: str) -> list[dict]:
        store, out = self.data.instruments, []
        _, label, act, _ = RULE_SETS[key]
        for n, r in enumerate(rules or [], 1):
            what = f"{label.lower()} {n}"
            when = str(r.get("when") or "").strip()
            if not when:
                raise AlgoError(f"{what}: write its condition")
            then = r.get("then") or act
            if then not in (act, *SENDS):
                raise AlgoError(f"{what}: then must be {act}, orders or basket")
            basket = str(r.get("basket") or "") if then == "basket" else ""
            if then == "basket" and not baskets.get(basket):
                raise AlgoError(f"{what}: pick the basket to execute")
            times = int(r.get("times") or 1)
            if not 1 <= times <= MAX_RULE_TIMES:
                raise AlgoError(f"{what}: it can fire 1 to {MAX_RULE_TIMES} times")
            actions = []
            for x in (r.get("actions") or []) if then == "orders" else []:
                inst = store.get(int(x.get("token") or 0))
                if not inst:
                    raise AlgoError(f"{what}: pick the instrument for each order")
                if inst.kind == "IDX":
                    raise AlgoError(f"{what}: {inst.symbol} is an index and can't be traded")
                side = str(x.get("side") or "").upper()
                if side not in ("BUY", "SELL", "CLOSE"):
                    raise AlgoError(f"{what}: an order must be BUY, SELL or CLOSE")
                qty = 0
                if side != "CLOSE":
                    qty = int(x.get("qty") or 0)
                    if qty <= 0:
                        raise AlgoError(f"{what}: enter the quantity for {side} {inst.symbol}")
                    if qty % inst.lot_size:
                        raise AlgoError(f"{what}: {inst.symbol} trades in lots of {inst.lot_size}; "
                                        f"{qty} isn't a whole number of lots")
                otype, price, trig = _order_type(x, f"{what}: {inst.symbol}")
                actions.append({"token": inst.token, "symbol": inst.symbol, "exchange": inst.exchange,
                                "lot_size": inst.lot_size, "side": side, "qty": qty,
                                "order_type": otype, "price": price, "trigger_price": trig})
            if then == "orders" and not actions:
                raise AlgoError(f"{what}: add at least one order")
            out.append({**_rule(when, then), "name": str(r.get("name") or "")[:60], "times": times,
                        "actions": actions, "basket": basket, "stop": bool(r.get("stop")) and then in SENDS})
        return out

    def _clean(self, body: dict, old: Optional[dict] = None) -> dict:
        a = dict(old) if old else {
            "id": uuid.uuid4().hex[:8], "state": "draft", "created": _now(), "legs": [], "log": [],
            "pnl": 0.0, "peak": None, "realised": 0.0, "exit_reason": None, "started": None, "ended": None,
            "_prev": {},
        }
        migrate(a)
        a["name"] = str(body.get("name") or a.get("name") or "Algo")[:60]
        mode = str(body.get("mode") or a.get("mode") or "enter")
        if mode == "monitor":  # the old mode: held legs of an enter algo
            mode = "enter"
            for l in body.get("legs") or []:
                l["held"] = True
        if mode not in ("enter", "watch"):
            raise AlgoError("mode must be enter or watch")
        product = str(body.get("product") or a.get("product") or "NRML").upper()
        if product not in ("NRML", "MIS", "CNC"):
            raise AlgoError("product must be NRML, MIS or CNC")
        if "legs" in body and body["legs"] is not None:
            editable = a["state"] in ("draft", "done", "stopped") and not any(l["status"] == "open" for l in a["legs"])
            if old and not editable:
                raise AlgoError("legs can't be changed while the algo holds open legs")
            a["legs"] = self._clean_legs(body["legs"], mode)
        a["mode"], a["product"] = mode, product
        for key, (prefix, _, _, join) in RULE_SETS.items():
            if join in body and body[join] is not None:
                if body[join] not in ("or", "and"):
                    raise AlgoError("rules are joined by and / or")
                if body[join] != a.get(join) and a["state"] in ACTIVE:
                    raise AlgoError("stop the algo before changing its rules")
                a[join] = body[join]
            if key in body and body[key] is not None:
                if a["state"] in ACTIVE:
                    raise AlgoError("stop the algo before changing its rules")
                a[key] = self._clean_rules(body[key], mode, key)
                for n in range(MAX_RULE_TIMES):
                    self.ev.reset(f"{a['id']}:{prefix}{n}")
        if mode == "watch":
            a["entry_rules"] = []
        return a

    # ---------------------------------------------------------------- API
    def list(self) -> list[dict]:
        with self.lock:
            return [self.view(a) for a in self.algos]

    def get(self, algo_id: str) -> dict:
        a = next((x for x in self.algos if x["id"] == algo_id), None)
        if not a:
            raise KeyError(algo_id)
        return a

    def create(self, body: dict) -> dict:
        with self.lock:
            a = self._clean(body)
            self.algos.append(a)
            self._log(a, "Created")
            return self.view(a)

    def update(self, algo_id: str, body: dict) -> dict:
        with self.lock:
            old = self.get(algo_id)
            if old["state"] in ("entering", "exiting"):
                raise AlgoError("wait for the pending orders to finish before editing")
            new = self._clean(body, old)
            self.algos[self.algos.index(old)] = new
            self._log(new, "Settings updated")
            return self.view(new)

    def delete(self, algo_id: str) -> None:
        with self.lock:
            a = self.get(algo_id)
            if a["state"] in ACTIVE:
                raise AlgoError("stop the algo before deleting it")
            self.algos.remove(a)
            self._save()

    def test(self, algo_id: Optional[str], expr: str, mode: Optional[str] = None, legs: Optional[list] = None) -> dict:
        """The Test button: a formula's value now. In an algo's rule, ALGOPNL() / ALGOPEAK() are the algo's own
        while it holds legs; before that (a draft, even unsaved) what they would be if it started now."""
        with self.lock:
            a = next((x for x in self.algos if x["id"] == algo_id), None) if algo_id else None
            key = a["id"] if a else "preview"
            if a and (a["state"] in ACTIVE or any(l["status"] == "open" for l in a["legs"])):
                self._set_vars(a)
            elif a or legs is not None:
                pnl = self._preview_pnl(legs if legs is not None else a["legs"], mode or (a["mode"] if a else "enter"))
                self.ev.algo_vars[key] = {"pnl": pnl, "peak": pnl}
            return self.ev.test(expr, f"{key}:test")

    def _preview_pnl(self, legs: list, mode: str) -> Optional[float]:
        """ALGOPNL() if the algo started now: held legs count the broker's P&L column for their contracts (as
        adopted at Start); new trades and watch-only legs start at 0."""
        if mode != "enter":
            return 0.0
        held = [l for l in legs if l.get("held") and l.get("token")]
        if not held:
            return 0.0
        pos = self.ev.positions(max_age=0)
        self.data.subscribe([int(l["token"]) for l in held])
        toks = {int(l["token"]) for l in held}
        toks = {t for t in toks if any(p.get("token") and int(p["token"]) == t and int(p.get("qty") or 0) for p in pos)}
        return round(sum(self._broker_pnl(toks, max_age=0).values()), 2)

    def start(self, algo_id: str) -> dict:
        with self.lock:
            a = self.get(algo_id)
            saved = copy.deepcopy({k: a.get(k) for k in ("legs", "pnl", "peak", "realised", "state", "orders")})
            try:
                return self._start(a)
            except AlgoError:
                a.update(saved)  # a refused start leaves the algo exactly as it was
                raise

    def _start(self, a: dict) -> dict:
        if a["state"] in ACTIVE:
            raise AlgoError("already running")
        if not self.data.ready:
            raise AlgoError("data feed is not ready")
        ers, xrs = a["entry_rules"], a["rules"]
        if a["mode"] == "watch":
            if not xrs:
                raise AlgoError("add a rule to watch for")
            if not a["legs"] and not any(r["then"] in SENDS for r in xrs):
                raise AlgoError("add the instruments to watch, or a rule with orders or a basket")
        elif not a["legs"] and not any(r["then"] in SENDS for r in ers + xrs):
            raise AlgoError("add legs, or a rule that sends orders or executes a basket")
        self._set_vars(a)
        for key, (_, label, _, _) in RULE_SETS.items():  # a mistake in a formula is refused now, not found later
            for n, r in enumerate(a[key]):
                if r["then"] == "basket" and not baskets.get(r["basket"]):
                    raise AlgoError(f"{label.lower()} {n + 1}: its basket was deleted; pick another")
                try:
                    self.ev.evaluate(r["when"], f"{a['id']}:check")
                except ExprError as e:
                    if e.code != LOADING:
                        raise AlgoError(f"{label.lower()} {n + 1}: {e.code} {e.message}")
        open_legs = [l for l in a["legs"] if l["status"] == "open"]
        # resume only if it had entered; an algo stopped while waiting starts over
        entered = a["mode"] != "enter" or any(l.get("entry_order") or l.get("adjust_order") for l in a["legs"])
        resuming = a["state"] == "stopped" and open_legs and entered
        if not resuming:  # a fresh run: every rule may fire again
            for key, (prefix, _, _, _) in RULE_SETS.items():
                for n, r in enumerate(a[key]):
                    r.update(fired=0, armed=True, now=None, error=None)
                    self.ev.reset(f"{a['id']}:{prefix}{n}")
            a["orders"] = []
        if a["mode"] == "watch" and not resuming:
            self._watch_legs(a)
        if a["mode"] == "watch" or resuming:
            self._refuse_if_exit_met(a)
            a["state"] = "running"
            if a["peak"] is None:
                a["peak"] = a["pnl"]
        else:
            held = [l for l in a["legs"] if l.get("held")]
            for l in a["legs"]:
                # back to the leg as defined (an earlier run may have changed it with an order)
                l["qty"] = (1 if l["side"] == "BUY" else -1) * l["lots"] * l["lot_size"]
                l.update(status="pending", entry_price=None, exit_price=None, entry_order=None,
                         exit_order=None, exit_tries=0, note="", adjust=0, adjust_order=None,
                         adjusting=False, adjusted=False, adjust_failed=False, booked=0.0, adopted=False)
                l.pop("exit_qty", None)
            a.update(state="waiting", pnl=0.0, peak=None, realised=0.0, exit_reason=None)
            if held:
                self._adopt_positions(a, held)
            legs_send = any(l["status"] == "pending" or l.get("adjust") for l in a["legs"])
            if not legs_send and not ers and not xrs:
                raise AlgoError("nothing to do: no orders to send and no rules")
            if not ers:
                self._refuse_if_exit_met(a)
        a["_prev"] = {}
        a["started"], a["ended"] = _now(), None
        self.data.subscribe([l["token"] for l in a["legs"]])
        if a["mode"] == "watch":
            how = "watching; no orders will be sent"
        elif a["state"] == "running":
            how = "monitoring"
        else:
            how = "waiting for the entry rules" if ers else "entering now"
        n_held = sum(1 for l in a["legs"] if l.get("held") and l["status"] == "open")
        if n_held and a["state"] == "waiting":
            n_adj = sum(1 for l in a["legs"] if l.get("adjust"))
            how += f"; {n_held} held position(s) adopted" + (f", {n_adj} of them get an order at entry" if n_adj else "")
        self._log(a, f"Started ({how})")
        return self.view(a)

    def _refuse_if_exit_met(self, a: dict) -> None:
        vals = self._rule_values(a, "rules", dry=True)
        for r, v in zip(a["rules"], vals):
            if v and r["then"] == "exit":
                raise AlgoError(f"an exit rule is already TRUE: {r['when']}")

    def stop(self, algo_id: str) -> dict:
        with self.lock:
            a = self.get(algo_id)
            if a["state"] in ("entering", "exiting"):
                raise AlgoError("orders are in flight; wait a moment")
            if a["state"] not in ("waiting", "running"):
                raise AlgoError("not running")
            a["state"] = "stopped"
            self._log(a, "Stopped. Open legs are left as they are")
            return self.view(a)

    @staticmethod
    def force_options(a: dict) -> list[str]:
        """Which rule lists Square off can set TRUE now: "entry" while waiting for entry, "exit" while waiting
        or running. None (a watch algo, no rules, or not checking them): Square off exits at market instead."""
        if a["mode"] != "enter" or a["state"] not in ("waiting", "running"):
            return []
        out = ["entry"] if a["state"] == "waiting" and a["entry_rules"] else []
        return out + (["exit"] if a["rules"] else [])

    def exit_now(self, algo_id: str, which: Optional[str] = None) -> dict:
        """Square off this algo. While it checks its rules, its entry or exit rules are set TRUE (which: "entry" /
        "exit"; needed when both can be). Otherwise at market: its unfilled orders are cancelled, then its open
        legs (and any a finished algo left open) are exited; while entering, whatever fills before the cancel."""
        with self.lock:
            a = self.get(algo_id)
            opts = self.force_options(a)
            if not opts:
                self._square_off(a, "square off", include_left=True)
            else:
                if which is None and len(opts) == 1:
                    which = opts[0]
                if which not in opts:
                    raise AlgoError("choose which rules to set TRUE: " + " or ".join(opts))
                self._force(a, which)
            return self.view(a)

    def _force(self, a: dict, which: str) -> None:
        """Square off by the rules: every entry (or exit) rule is TRUE now, once: they act as they would."""
        if which == "entry":
            self._log(a, "Square off: entry rules set TRUE", "warn")
            res = self._fire(a, "entry_rules", [True] * len(a["entry_rules"]), force=True)
            if res and res.startswith("stop: "):
                a["state"] = "stopped"
                self._log(a, f"{res[6:]}. Open legs are left as they are")
                return
            self._log(a, "Entry: square off" + ("; placing the legs' orders" if a["legs"] else ""))
            a["state"] = "entering"
            self._do_entry(a)
            self._orders_at = 0
            return
        self._log(a, "Square off: exit rules set TRUE", "warn")
        if a["state"] == "waiting":  # no longer waits for entry: what it holds now is what the exit rules act on
            pnl = self._pnl(a)
            a.update(state="running", pnl=pnl, peak=pnl)
        res = self._fire(a, "rules", [True] * len(a["rules"]), force=True)
        if res and res.startswith("stop: "):
            a["state"] = "stopped"
            self._log(a, f"{res[6:]}. Open legs are left as they are")
        elif res and res.startswith("exit: "):
            a["exit_reason"] = res[6:]
            if any(l["status"] == "open" for l in a["legs"]):
                a.update(state="exiting", _exit_pending=True)
                self._log(a, f"Exit: {res[6:]}", "warn")
            else:
                self._finish(a, res[6:])

    def _square_off(self, a: dict, why: str, include_left: bool = False) -> None:
        if a["state"] == "exiting":
            raise AlgoError("already squaring off")
        entering = a["state"] == "entering"
        left = [l for l in a["legs"] if l["status"] == "left"] if include_left and a["mode"] == "enter" else []
        if not entering and not left and not any(l["status"] == "open" for l in a["legs"]):
            raise AlgoError("no open legs to square off")
        n = self._cancel_pending(a)
        a["exit_reason"] = why
        if entering:  # the step loop exits what filled once the cancels land (see "entering")
            a["_square_off"] = True
            self._log(a, f"Square off requested: {n} unfilled order(s) cancelled; exiting whatever filled", "warn")
            return
        for l in left:
            l.update(status="open", note="")
        a["state"] = "exiting"
        a["_exit_pending"] = True
        self._log(a, "Square off requested" + (f"; {n} unfilled order(s) cancelled" if n else ""), "warn")

    def _cancel_pending(self, a: dict) -> int:
        """Cancel this algo's orders that haven't filled: entry orders and rule orders. Returns how many."""
        ids = [l.get("adjust_order") if l.get("adjusting") else l.get("entry_order")
               for l in a["legs"] if l["status"] == "entering"]
        rule = [o for o in a.get("orders") or [] if o["status"] == "sent"]
        n = 0
        for oid in [*ids, *(o["id"] for o in rule)]:
            if not oid:
                continue
            try:
                self._get_broker().cancel_order(str(oid))
                n += 1
                for o in rule:
                    if o["id"] == oid:
                        o["status"] = "cancelled"
            except Exception as e:  # filled meanwhile (or the broker refused): the fill is tracked as usual
                self._log(a, f"Could not cancel order {oid}: {getattr(e, 'detail', None) or e}", "warn")
        self._orders_at = 0
        return n

    # ---------------------------------------------------------------- positions and P&L
    def _adopt_positions(self, a: dict, legs: list[dict]) -> None:
        """Held legs: whatever you hold is adopted. A leg set to Keep gets no order; one set to BUY / SELL sends
        that side and quantity at entry, as typed (adjust, signed units), even if it equals what you hold.
        Not held at all -> ordered like a new trade."""
        pos = self.ev.positions(max_age=0)
        for l in legs:
            p = next((p for p in pos if (p.get("token") and int(p["token"]) == l["token"]) or p.get("symbol") == l["symbol"]), None)
            held = int(p["qty"]) if p else 0
            want = l["qty"]
            if held == 0:
                l["note"] = "not held at Start: ordered at entry like a new trade"
                continue  # stays pending
            # adopted: its P&L is the broker's P&L column for the contract (_broker_pnl), live
            send = l.get("order") if l.get("order") is not None else want != held
            if not send:  # kept as your position: tracked only
                l.update(entry_price=float(p["avg_price"]), status="open", adopted=True)
                continue
            l.update(qty=held, entry_price=float(p["avg_price"]), status="open", adjust=want, adopted=True)
        a["realised"] = 0.0
        a["pnl"] = self._pnl(a)
        a["peak"] = None

    def _watch_legs(self, a: dict) -> None:
        """Watch mode: every leg is 'open' from now, priced at its last price (filled in once a price arrives)."""
        self.data.subscribe([l["token"] for l in a["legs"]])
        for l in a["legs"]:
            l.update(status="open", entry_price=self._ltp(l["token"]), exit_price=None, entry_order=None,
                     exit_order=None, exit_tries=0, note="")
            l.pop("exit_qty", None)
        a.update(realised=0.0, exit_reason=None, peak=None)
        a["pnl"] = self._pnl(a)

    def _ltp(self, token: int) -> Optional[float]:
        t = self.hub.latest.get(token)
        return t["ltp"] if t else None

    def _broker_pnl(self, tokens, max_age: float = 3.0) -> dict[int, float]:
        """The broker's P&L column for these contracts (as on Kite's Positions page: today's closed trades in them
        plus what is open), moved on with the live price between position fetches."""
        out = {t: 0.0 for t in tokens}
        for p in self.ev.positions(max_age=max_age):
            t = int(p.get("token") or 0)
            if t not in out:
                continue
            pnl = float(p.get("pnl") or 0)
            ltp, then = self._ltp(t), p.get("ltp")
            if ltp is not None and then:
                pnl += (ltp - float(then)) * int(p.get("qty") or 0) * float(p.get("multiplier") or 1)
            out[t] += pnl
        return out

    def _pnl(self, a: dict, max_age: float = 3.0) -> float:
        """Legs adopted from your positions: the broker's P&L column for those contracts. Legs this algo opened:
        from their own fills, at the live price while open."""
        total = a.get("realised", 0.0)
        adopted = {l["token"] for l in a["legs"] if l.get("adopted")}
        for l in a["legs"]:
            if l["status"] in ("open", "exiting") and l["entry_price"] is not None and not l.get("adopted"):
                ltp = self._ltp(l["token"])
                if ltp is not None:
                    total += (ltp - l["entry_price"]) * l["qty"] * l.get("multiplier", 1)
        if adopted:
            total += sum(self._broker_pnl(adopted, max_age).values())
        return round(total, 2)

    def _final_pnl(self, a: dict) -> float:
        """The algo's P&L as it ends, from fresh positions; each adopted leg keeps its broker figure."""
        broker = self._broker_pnl({l["token"] for l in a["legs"] if l.get("adopted")}, max_age=0)
        for l in a["legs"]:
            if l.get("adopted"):
                l["final_pnl"] = round(broker.pop(l["token"], 0.0), 2)
        return self._pnl(a, max_age=0)

    def _book(self, a: dict, l: dict, amount: float) -> None:
        """P&L booked on a leg this algo opened (an adopted leg's is in the broker's P&L column already)."""
        if not l.get("adopted"):
            a["realised"] += amount

    def _pnl_complete(self, a: dict) -> Optional[float]:
        """Combined P&L, or None while any open leg has no price yet (a partial sum could trip a rule)."""
        for l in a["legs"]:
            if (l["status"] in ("open", "exiting") and l["entry_price"] is not None and not l.get("adopted")
                    and self._ltp(l["token"]) is None):
                return None
        return self._pnl(a)

    def _set_vars(self, a: dict) -> None:
        """What ALGOPNL() / ALGOPEAK() see in this algo's formulas (None while a price is missing)."""
        pnl = self._pnl_complete(a)
        peak = a.get("peak")
        self.ev.algo_vars[a["id"]] = {"pnl": pnl, "peak": None if pnl is None else max(pnl, peak) if peak is not None else pnl}

    # ---------------------------------------------------------------- rules
    def _rule_value(self, a: dict, key: str, n: int, r: dict, dry: bool = False) -> Optional[bool]:
        """A rule's own condition now: True / False, or None while it can't be worked out (reason in r['error'])."""
        prefix, label, _, _ = RULE_SETS[key]
        try:
            v = to_bool(self.ev.evaluate(r["when"], f"{a['id']}:{'check' if dry else ''}{prefix}{n}"))
            r.update(now=v, error=None)
            return v
        except ExprError as e:
            err = "waiting for prices" if e.code == LOADING else f"{e.code} {e.message}"
            if err != r.get("error") and e.code != LOADING and not dry:
                self._log(a, f"{label} {n + 1}: {err}", "warn")
            r.update(now=None, error=err)
            return None

    def _rule_values(self, a: dict, key: str, dry: bool = False) -> list[Optional[bool]]:
        """Every rule of a list, each evaluated once. Joined by AND, each rule's value is the AND of all of them
        (None while any can't be worked out); by OR, each is its own."""
        self._set_vars(a)
        vals = [self._rule_value(a, key, n, r, dry) for n, r in enumerate(a[key])]
        if a.get(RULE_SETS[key][3]) == "and" and vals:
            v = None if any(x is None for x in vals) else all(vals)
            vals = [v] * len(vals)
        return vals

    def _fire(self, a: dict, key: str, vals: list[Optional[bool]], force: bool = False) -> Optional[str]:
        """Act on the rules that are TRUE: send their orders / baskets (armed ones, up to N times). Returns
        "stop: <why>" to stop the algo, or "<enter|exit>: <why>" when a rule that enters / exits is TRUE.
        force (Square off): every rule is TRUE now and fires once more, armed or not, even past N times."""
        _, rule_label, act, join = RULE_SETS[key]
        if a["mode"] == "watch":
            rule_label = "Rule"
        every = a.get(join) == "and" and len(a[key]) > 1
        hit = None
        for n, (r, v) in enumerate(zip(a[key], vals)):
            label = f"{rule_label} {n + 1}" + (f" ({r['name']})" if r.get("name") else "")
            if r["then"] == act:
                if v and not hit:
                    hit = (f"{act}: {rule_label.lower()}s set TRUE by square off" if force else
                           f"{act}: all {len(a[key])} {rule_label.lower()}s are TRUE" if every else f"{act}: {label} is TRUE: {r['when']}")
                continue
            if not force:
                if r["fired"] >= r["times"] or v is None:
                    continue
                if not v:
                    r["armed"] = True  # FALSE again: it may fire again, if it has times left
                    continue
                if not r["armed"]:
                    continue
            r["armed"] = False
            r["fired"] += 1
            times = f" (time {r['fired']} of {r['times']})" if r["times"] > 1 else ""
            if a["mode"] == "watch":  # alert only: say what it would send
                self._log(a, f"ALERT: {label} is TRUE: {r['when']}{times}. Watch only, nothing sent. "
                             f"It would {self._would_send(r)}", "alert", notify="condition")
                if r.get("stop"):
                    return f"stop: {label} stops the algo"
                continue
            self._log(a, f"{label} set TRUE by square off{times}" if force else f"{label} is TRUE: {r['when']}{times}",
                      "warn", notify="condition")
            pos = None
            actions = r["actions"] if r["then"] == "orders" else self._basket_actions(a, r, label)
            for x in actions:
                side, qty = x["side"], x["qty"]
                if side == "CLOSE":
                    if pos is None:
                        pos = self.ev.positions(max_age=0)
                    held = sum(int(p.get("qty") or 0) for p in pos if p.get("token") and int(p["token"]) == x["token"])
                    if not held:
                        self._log(a, f"{label}: no open position in {x['symbol']} to close; skipped", "warn")
                        continue
                    side, qty = ("SELL" if held > 0 else "BUY"), abs(held)
                oid = self._send(a, x, side, qty, label)
                if oid:
                    # an order on one of the algo's open legs changes that leg when it fills
                    leg = next((k for k, l in enumerate(a["legs"]) if l["token"] == x["token"] and l["status"] == "open"), None)
                    a["orders"] = (a.get("orders") or [])[-199:] + [{"id": oid, "rule": label, "side": side, "qty": qty,
                                                                     "symbol": x["symbol"], "leg": leg, "status": "sent"}]
            if r.get("stop"):
                return f"stop: {label} stops the algo"
        return hit

    def _would_send(self, r: dict) -> str:
        """What a rule's orders / basket are, in words, for a watch-only alert."""
        if r["then"] == "orders":
            return "send: " + ", ".join((f"close {x['symbol']}" if x["side"] == "CLOSE" else f"{x['side']} {x['qty']} {x['symbol']}")
                                        + _type_text(x) for x in r["actions"])
        b = baskets.get(r.get("basket") or "")
        if not b:
            return "execute a basket that was deleted"
        name = lambda k: getattr(self.data.instruments.by_key.get(k), "symbol", None) or k
        items = [f"{it['side']} {it['qty']} {name(it['key'])}" for it in sorted(b["items"], key=lambda x: x["side"] != "BUY")]
        return f"execute basket {b['name']}: " + (", ".join(items) or "no orders")

    @staticmethod
    def _sends_left(rules: list[dict]) -> bool:
        return any(r["then"] in SENDS and r["fired"] < r["times"] for r in rules)

    @staticmethod
    def _orders_pending(a: dict) -> bool:
        return any(o["status"] == "sent" for o in a.get("orders") or [])

    def _basket_actions(self, a: dict, r: dict, label: str) -> list[dict]:
        """The orders of a rule's basket as it is now (buys first), as rule actions with their own order details."""
        b = baskets.get(r.get("basket") or "")
        if not b:
            self._log(a, f"{label}: its basket was deleted; nothing sent", "error")
            return []
        self._log(a, f"{label}: executing basket {b['name']} ({len(b['items'])} order(s))")
        out = []
        for it in sorted(b["items"], key=lambda x: x["side"] != "BUY"):
            inst = self.data.instruments.by_key.get(it["key"])
            if not inst:
                self._log(a, f"{label}: {it['key']} is not listed any more; skipped", "error")
                continue
            out.append({"token": inst.token, "symbol": inst.symbol, "exchange": inst.exchange, "lot_size": inst.lot_size,
                        "side": it["side"], "qty": it["qty"], "order_type": it["order_type"], "price": it["price"],
                        "trigger_price": it["trigger_price"], "product": it["product"]})
        return out

    def _track_rule_orders(self, a: dict) -> None:
        if not self._orders_pending(a):
            return
        self._refresh_orders()
        for o in a["orders"]:
            if o["status"] != "sent":
                continue
            b = self._orders.get(str(o["id"]))
            st = str(b.get("status", "")).upper() if b else ""
            if st in FILLED:
                o.update(status="filled", price=float(b.get("avg_price") or 0))
                l = a["legs"][o["leg"]] if o.get("leg") is not None and o["leg"] < len(a["legs"]) else None
                if l is not None and l["status"] == "open" and l["entry_price"] is not None:
                    self._apply_delta(a, l, o["price"], o["qty"] if o["side"] == "BUY" else -o["qty"])
                else:
                    self._log(a, f"Filled: {o['side']} {o['qty']} {o['symbol']} @ {o['price']:.2f} ({o['rule']})", notify="fill")
            elif st in FAILED:
                o["status"] = st.lower()
                self._log(a, f"Order {st} for {o['side']} {o['qty']} {o['symbol']} ({o['rule']}): {b.get('message', '')}", "error")

    # ---------------------------------------------------------------- orders
    def _refresh_orders(self) -> None:
        if _now() - self._orders_at < 1.5:
            return
        try:
            self._orders = {str(o["id"]): o for o in self._get_broker().orders()}
        except Exception as e:
            log.warning("order refresh: %s", e)
        self._orders_at = _now()

    def _send(self, a: dict, l: dict, side: str, qty: int, what: str) -> Optional[str]:
        msg = ""
        self.lock.release()  # don't block the API while the broker call is in flight
        try:
            # a leg's entry and a basket's order keep their own type and price; everything else is a market order
            oid = str(self._place(l["token"], side, qty, l.get("order_type") or "MARKET", float(l.get("price") or 0),
                                  l.get("product") or a["product"], float(l.get("trigger_price") or 0)))
        except Exception as e:
            msg = getattr(e, "detail", None) or str(e)
            oid = None
        finally:
            self.lock.acquire()
        if oid:
            self._log(a, f"{what}: {side} {qty} {l['symbol']}{_type_text(l)} · order {oid}", notify="order")
        else:
            self._log(a, f"{what} FAILED for {l['symbol']}: {msg}", "error")
        return oid

    def _do_entry(self, a: dict) -> None:
        # buys first, so hedges are in place before short legs; held positions are already in place
        todo = [x for x in a["legs"] if x["status"] == "pending" or (x["status"] == "open" and x.get("adjust"))]
        side_of = lambda x: ("BUY" if x["adjust"] > 0 else "SELL") if x["status"] == "open" else x["side"]
        for l in sorted(todo, key=lambda x: side_of(x) != "BUY"):
            if l["status"] == "open":  # held position: the order as typed
                oid = self._send(a, l, side_of(l), abs(l["adjust"]), "Order on held position")
                if oid:
                    l.update(adjust_order=oid, adjusting=True, status="entering")
                else:
                    l.update(adjust_failed=True, note="order on held position failed")
                continue
            oid = self._send(a, l, l["side"], abs(l["qty"]), "Entry")
            if oid:
                l.update(entry_order=oid, status="entering")
            else:
                l.update(status="error", note="entry order failed")

    def _apply_delta(self, a: dict, l: dict, fill: float, d: int) -> None:
        """An order of d units (signed) filled on an open leg: work out the new position, its price, and any P&L booked."""
        q0, p0, m = l["qty"], l["entry_price"], l.get("multiplier", 1)
        q1 = q0 + d
        if (d > 0) != (q0 > 0):  # reduces, closes or reverses the position: the closed part is booked
            closed = min(abs(d), abs(q0))
            booked = (fill - p0) * closed * (1 if q0 > 0 else -1) * m
            self._book(a, l, booked)
            if q1:  # a leg left open shows what was booked in its own P&L (a closed one shows it via exit_price)
                l["booked"] = l.get("booked", 0.0) + booked
            p1 = p0 if q1 and (q1 > 0) == (q0 > 0) else fill
        else:  # adds to it: average price
            p1 = (p0 * abs(q0) + fill * abs(d)) / abs(q1)
        if q1 == 0:
            l.update(status="closed", exit_price=fill, exit_qty=q0)
        else:
            l.update(qty=q1, entry_price=round(p1, 4), status="open")
        self._log(a, f"Order filled: {'BUY' if d > 0 else 'SELL'} {abs(d)} {l['symbol']} @ {fill:.2f}. "
                     f"Position now {q1:+d}" + (f" @ {p1:.2f}" if q1 else " (closed)"), notify="fill")

    def _do_exit(self, a: dict, legs: list[dict], why: Optional[str] = None) -> None:
        if a.get("mode") == "watch":
            self._watch_close(a, legs, why or a.get("exit_reason"))
            return
        held = {}
        for p in self.ev.positions(max_age=0):
            if p.get("token"):
                held[int(p["token"])] = held.get(int(p["token"]), 0) + int(p.get("qty") or 0)
        # what ALGOPNL() stood at, leg by leg, so the fills can be checked against it
        parts = [f"{l['symbol']} {l['qty']:+d} @ {l['entry_price']:.2f}, LTP {self._ltp(l['token']) or 0:.2f}"
                 for l in legs if l["entry_price"] is not None]
        self._log(a, f"Exit sent at ALGOPNL ₹{self._pnl(a):,.2f} (booked ₹{a.get('realised', 0.0):,.2f}"
                     + (f"; {'; '.join(parts)}" if parts else "") + ")")
        # buy back shorts before selling longs
        for l in sorted(legs, key=lambda x: x["qty"] > 0):
            h = held.get(l["token"], 0)
            if h == 0 or (h > 0) != (l["qty"] > 0):
                ltp = self._ltp(l["token"])
                l.update(status="closed", exit_price=ltp, note="already flat at the broker; nothing sent")
                if ltp is not None and l["entry_price"] is not None:
                    self._book(a, l, (ltp - l["entry_price"]) * l["qty"] * l.get("multiplier", 1))
                self._log(a, f"{l['symbol']} is already flat at the broker; skipped", "warn")
                continue
            qty = min(abs(l["qty"]), abs(h))
            side = "SELL" if l["qty"] > 0 else "BUY"
            mkt = {**l, "order_type": "MARKET", "price": 0, "trigger_price": 0}  # exits are always at market
            oid = self._send(a, mkt, side, qty, "Exit")
            l["exit_tries"] += 1
            if oid:
                l.update(exit_order=oid, status="exiting", exit_qty=qty if l["qty"] > 0 else -qty)
            else:
                l["note"] = "exit order failed"

    def _watch_close(self, a: dict, legs: list[dict], why: Optional[str]) -> None:
        """Watch mode: no orders. Alert, and mark the legs closed at their last price."""
        names = []
        for l in legs:
            ltp = self._ltp(l["token"])
            l.update(status="closed", exit_price=ltp, note="closed at last price (watch only, no order)")
            if ltp is not None and l["entry_price"] is not None:
                a["realised"] += (ltp - l["entry_price"]) * l["qty"] * l.get("multiplier", 1)
            names.append(f"{'SELL' if l['qty'] > 0 else 'BUY'} {l['symbol']}" + (f" @ {ltp:.2f}" if ltp is not None else ""))
        self._log(a, f"ALERT: {why or 'rule met'}. Watch only, nothing sent."
                     + (f" You would now: {', '.join(names)}" if names else ""), "alert", notify="condition")

    def _track(self, a: dict) -> None:
        """Move legs along as their orders fill or fail."""
        self._refresh_orders()
        for l in a["legs"]:
            if l["status"] == "entering" and l.get("adjusting"):
                o = self._orders.get(str(l["adjust_order"]))
                st = str(o.get("status", "")).upper() if o else ""
                if st in FILLED:
                    l.update(adjusting=False, adjusted=True)
                    self._apply_delta(a, l, float(o.get("avg_price") or self._ltp(l["token"]) or 0), l["adjust"])
                elif st in FAILED:
                    l.update(status="open", adjusting=False, adjust_failed=True, note=f"order {st.lower()}: {o.get('message', '')}")
                    self._log(a, f"Order on held position {st} for {l['symbol']}: {o.get('message', '')}", "error")
            elif l["status"] == "entering":
                o = self._orders.get(str(l["entry_order"]))
                st = str(o.get("status", "")).upper() if o else ""
                if st in FILLED:
                    l["entry_price"] = float(o.get("avg_price") or self._ltp(l["token"]) or 0)
                    l["status"] = "open"
                    self._log(a, f"Entry filled: {l['symbol']} @ {l['entry_price']:.2f}", notify="fill")
                elif st in FAILED:
                    l.update(status="error", note=f"entry {st.lower()}: {o.get('message', '')}")
                    self._log(a, f"Entry {st} for {l['symbol']}: {o.get('message', '')}", "error")
            elif l["status"] == "exiting":
                o = self._orders.get(str(l["exit_order"]))
                st = str(o.get("status", "")).upper() if o else ""
                if st in FILLED:
                    px = float(o.get("avg_price") or self._ltp(l["token"]) or 0)
                    l.update(exit_price=px, status="closed")
                    got = (px - l["entry_price"]) * l.get("exit_qty", l["qty"]) * l.get("multiplier", 1)
                    self._book(a, l, got)
                    self._log(a, f"Exit filled: {l['symbol']} {l.get('exit_qty', l['qty']):+d} @ {px:.2f}"
                                 + ("" if l.get("adopted") else f" (entry {l['entry_price']:.2f}): ₹{got + l.get('booked', 0.0):,.2f}"),
                              notify="fill")
                elif st in FAILED:
                    l["status"] = "open"
                    l["note"] = f"exit {st.lower()}: {o.get('message', '')}"
                    self._log(a, f"Exit {st} for {l['symbol']}: {o.get('message', '')}", "error")

    def _finish(self, a: dict, why: str) -> None:
        """Done; any open legs are still your positions, just no longer managed (and the algo can be edited)."""
        for l in a["legs"]:
            if l["status"] == "open" and a["mode"] == "watch":
                ltp = self._ltp(l["token"])
                l.update(status="closed", exit_price=ltp, note="closed at last price (watch only, no order)")
                if ltp is not None and l["entry_price"] is not None:
                    a["realised"] += (ltp - l["entry_price"]) * l["qty"] * l.get("multiplier", 1)
            elif l["status"] == "open":
                l["status"] = "left"
        a.update(state="done", ended=_now(), pnl=self._final_pnl(a), exit_reason=a.get("exit_reason") or why)
        self._log(a, f"Done: {why}")

    # ---------------------------------------------------------------- loop
    def step(self) -> None:
        with self.lock:
            work = [a for a in self.algos if a["state"] in ACTIVE]
        for a in work:
            with self.lock:  # API actions (stop / exit / edit) wait for this algo's step
                try:
                    self._step_algo(a)
                except Exception:
                    log.exception("algo %s step failed", a.get("name"))
        self.hub.event({"type": "algos", "desk": self.desk, "algos": self.list()})
        if work and _now() - self._dirty_at > 5:
            self._dirty_at = _now()
            self._save()

    def _step_algo(self, a: dict) -> None:
        self.data.subscribe([l["token"] for l in a["legs"]])
        st = a["state"]

        if st == "waiting":
            self._track_rule_orders(a)
            ers = a["entry_rules"]
            res = self._fire(a, "entry_rules", self._rule_values(a, "entry_rules")) if ers else None
            if res and res.startswith("stop: "):
                a["state"] = "stopped"
                self._log(a, f"{res[6:]}. Open legs are left as they are")
                return
            why = res[7:] if res and res.startswith("enter: ") else None
            if not why and not any(r["then"] == "enter" for r in ers) and not self._sends_left(ers) and not self._orders_pending(a):
                why = "every entry rule has fired" if ers else "no entry rules"
            if why:
                self._log(a, f"Entry: {why}" + ("; placing the legs' orders" if a["legs"] else ""), notify="condition" if ers else None)
                a["state"] = "entering"
                self._do_entry(a)
                self._orders_at = 0
            return

        if st == "entering":
            self._track(a)
            legs = a["legs"]
            if any(l["status"] == "entering" for l in legs):
                return
            if a.pop("_square_off", False):  # square off while entering: the unfilled orders are cancelled
                if any(l["status"] == "open" for l in legs):
                    a.update(state="exiting", _exit_pending=True)
                    self._log(a, "Square off: exiting the legs that filled", "warn")
                else:
                    a.update(state="done", ended=_now(), pnl=self._final_pnl(a))
                    self._log(a, "Square off: no entry filled; nothing to exit")
                return
            bad = [l for l in legs if l["status"] == "error" or l.get("adjust_failed")]
            if bad:
                a["state"] = "stopped"
                self._log(a, f"{len(bad)} leg(s) failed to enter. Algo stopped; filled legs are still open. "
                             "Exit them or restart the algo to monitor them.", "error")
            elif not a["rules"]:
                if self._orders_pending(a):  # an entry rule's orders: their fills are logged first
                    return
                self._finish(a, "entered; no exit rules, so positions are left as they are" if legs else "every rule has fired")
            else:
                pnl = self._pnl(a)
                a.update(state="running", pnl=pnl, peak=pnl)
                self._log(a, "Entered; checking the exit rules" if legs else "Checking the exit rules")
            return

        if st == "running":
            self._track_rule_orders(a)
            if a["mode"] == "watch":  # a leg with no price at Start is priced from its first tick
                for l in a["legs"]:
                    if l["status"] == "open" and l["entry_price"] is None:
                        l["entry_price"] = self._ltp(l["token"])
            pnl = a["pnl"] = self._pnl(a)
            if self._pnl_complete(a) is not None:
                a["peak"] = pnl if a.get("peak") is None else max(a["peak"], pnl)
            res = self._fire(a, "rules", self._rule_values(a, "rules"))
            if res and res.startswith("stop: "):
                a["state"] = "stopped"
                self._log(a, f"{res[6:]}. Open legs are left as they are")
                return
            if res and res.startswith("exit: "):
                a["exit_reason"] = res[6:]
                if any(l["status"] == "open" for l in a["legs"]):
                    a["state"] = "exiting"
                    a["_exit_pending"] = True
                    self._log(a, f"Exit: {res[6:]}", "warn", notify=None if a["mode"] == "watch" else "condition")
                else:
                    if a["mode"] == "watch":
                        self._watch_close(a, [], res[6:])
                    self._finish(a, res[6:])
                    return
            else:
                self._track(a)
                if self._orders_pending(a) or any(l["status"] == "exiting" for l in a["legs"]):
                    return
                has_open = any(l["status"] == "open" for l in a["legs"])
                can_exit = has_open and any(r["then"] == "exit" for r in a["rules"])
                if not self._sends_left(a["rules"]) and not can_exit:
                    self._finish(a, "all legs closed" if a["legs"] and not has_open else
                                 "every rule has fired" if a["mode"] == "watch" else "every exit rule has fired")
                return

        if a["state"] == "exiting":
            if a.pop("_exit_pending", False):
                self._do_exit(a, [l for l in a["legs"] if l["status"] == "open"])
                self._orders_at = 0
                return
            self._track(a)
            open_legs = [l for l in a["legs"] if l["status"] == "open"]
            retry = [l for l in open_legs if l["exit_tries"] < MAX_EXIT_RETRIES]
            if retry:
                self._log(a, f"Retrying exit for {len(retry)} leg(s)", "warn")
                self._do_exit(a, retry)
                self._orders_at = 0
                return
            if any(l["status"] == "exiting" for l in a["legs"]):
                return
            a["pnl"] = self._pnl(a)
            if open_legs:
                a["state"] = "stopped"
                self._log(a, f"EXIT FAILED for {len(open_legs)} leg(s) after {MAX_EXIT_RETRIES} tries. "
                             "Close them manually.", "error")
            else:
                a.update(state="done", ended=_now(), pnl=self._final_pnl(a))
                self._log(a, f"Exited ({a['exit_reason']}). Realised ₹{a['pnl']:,.2f}")

    def view(self, a: dict) -> dict:
        v = {k: val for k, val in a.items() if not k.startswith("_")}
        legs = []
        live = a["state"] in ACTIVE or a["state"] == "stopped"
        broker = self._broker_pnl({l["token"] for l in a["legs"] if l.get("adopted")}) if live else {}
        for l in a["legs"]:
            ltp = self._ltp(l["token"])
            pnl = None
            if l.get("adopted"):
                pnl = broker.pop(l["token"], None) if live else l.get("final_pnl")
            elif l["entry_price"] is not None:
                if l["status"] == "closed" and l["exit_price"] is not None:
                    pnl = (l["exit_price"] - l["entry_price"]) * l.get("exit_qty", l["qty"]) * l.get("multiplier", 1)
                elif ltp is not None:
                    pnl = (ltp - l["entry_price"]) * l["qty"] * l.get("multiplier", 1)
                if pnl is not None:
                    pnl += l.get("booked", 0.0)  # booked earlier, when an order cut this leg's size
            legs.append({**l, "ltp": ltp, "pnl": round(pnl, 2) if pnl is not None else None})
        v["legs"] = legs
        if a["state"] in ("running", "stopped", "exiting") or (a["state"] == "waiting" and any(l["status"] == "open" for l in a["legs"])):
            v["pnl"] = self._pnl(a)
        return v

    def start_loop(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name=f"algo-engine-{self.desk}").start()

    def _loop(self) -> None:
        while True:
            t0 = _now()
            try:
                if self.data.ready:
                    self.step()
            except Exception:
                log.exception("algo loop failed")
            time.sleep(max(0.1, self.interval - (_now() - t0)))

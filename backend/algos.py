"""Algo engine: groups of legs with entry and exit rules, monitored every second against live prices.

An algo is either
- enter:   the algo places the entry orders itself when its entry condition is met. Legs marked "held" are
           positions you already have: they are adopted at Start (entry = your average price); left unchanged
           they get no order, so an algo of only unchanged held legs just monitors them. (The old "monitor"
           mode is converted to this.) Or
- watch:   no orders at all. Legs are any instruments, priced from the moment you press Start; when a rule is
           met you get an alert and the legs are marked closed at the last price.

While running it tracks combined P&L and exits all open legs when an exit rule triggers:
target, stop loss, trailing stop, time, underlying level, per-leg stop loss, or a custom rule.

Custom rules are "when this formula is TRUE, then ...". Exit rules (checked while running): exit (square off
every leg) or send the orders you list. Entry rules of an Enter algo (checked while waiting for entry): enter
(place the legs' orders) or send the orders you list. An order is BUY / SELL a quantity, or close a position,
of any instrument. Orders go to the broker as they are, and the broker nets them into your positions (short 200, SELL 40 -> short 240). An
order on one of the algo's legs also updates that leg once it fills, so later exits close the right amount.
An order rule fires up to N times; after firing it waits for its condition to go FALSE before it can fire again.

Safety
- Orders go through the same path as manual orders (paper by default; live needs BROKER=kite and
  ALLOW_LIVE_ORDERS=true).
- Before exiting, open positions are re-read and each leg is only squared off up to the quantity still
  held, so a leg you closed by hand is never reversed.
- Short legs are bought back before long legs are sold.
- Starting an algo is refused if an exit rule would trigger immediately.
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
from typing import Any, Callable, Optional

from . import baskets

from .config import DATA_DIR
from .expr.evaluator import Evaluator, ExprError, LOADING
from .expr.formula import to_bool
from .greeks import IST, now_ist

log = logging.getLogger("algos")
STATE_FILE = DATA_DIR / "algos.json"

ACTIVE = ("waiting", "entering", "running", "exiting")
FILLED = ("COMPLETE",)
FAILED = ("REJECTED", "CANCELLED")
MAX_EXIT_RETRIES = 3
MAX_RULE_TIMES = 100
# custom rule lists: key -> (evaluator owner prefix, label, what "then" can be besides sending orders)
RULE_SETS = {"rules": ("rule", "Custom rule", "exit"), "entry_rules": ("erule", "Entry rule", "enter")}


class AlgoError(Exception):
    pass


def _now() -> float:
    return time.time()


def _hhmm_now() -> str:
    return now_ist().strftime("%H:%M")


def _default_exits() -> dict:
    return {
        "target": {"on": False, "value": 1000.0},
        "stoploss": {"on": False, "value": 1000.0},
        # exit when the combined P&L falls below a level (a profit to protect, e.g. 1500, or a loss like -500)
        "floor": {"on": False, "value": 1500.0},
        "trail": {"on": False, "activate": 1000.0, "trail": 300.0},
        "time": {"on": False, "at": "15:15"},
        "spot": {"on": False, "symbol": "NIFTY", "above": None, "below": None},
        "leg_sl": {"on": False, "pct": 50.0},
        "expr": {"on": False, "expr": ""},
        # group A's combined premium vs group B's: sell one group (or everything) when it crosses
        "compare": {"on": False, "op": "above", "margin": 0.0, "action": "A"},
    }


def _default_entry() -> dict:
    # pnl / scope: for pnl_above / pnl_below, the level and whose P&L ("all" held legs, or group "A" / "B")
    return {"type": "now", "time": "09:20", "symbol": "NIFTY", "level": None, "expr": "", "pnl": None, "scope": "all"}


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
            self._migrate_custom(a)
            if a.get("mode") == "monitor":  # the old mode: an enter algo of held legs, entering immediately
                a["mode"] = "enter"
                for l in a["legs"]:
                    l["held"] = True
                a.setdefault("entry", {})["type"] = "now"
                self._log(a, "Converted from Monitor positions I hold", save=False)
            a["_prev"] = {}
            if a["state"] in ACTIVE:
                self._log(a, "Server restarted; algo resumed", "warn", save=False)

    def _save(self) -> None:
        with self.lock:
            out = [{k: v for k, v in a.items() if not k.startswith("_")} for a in self.algos]
        self.state_file.write_text(json.dumps(out, indent=1))

    def _log(self, a: dict, msg: str, level: str = "info", save: bool = True, notify: Optional[str] = None) -> None:
        """notify tags what the page should make noise about: condition (a rule or entry condition was met),
        order (an order was sent), fill (an order filled) or error. Errors are always notified."""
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
            group = str(l.get("group") or "A").upper()
            if group not in ("A", "B"):
                raise AlgoError(f"{inst.symbol}: group must be A or B")
            leg = {
                "token": inst.token, "symbol": inst.symbol, "exchange": inst.exchange, "kind": inst.kind,
                "lot_size": inst.lot_size, "multiplier": inst.multiplier, "side": side, "lots": lots, "group": group,
                "qty": units if side == "BUY" else -units,
                "entry_price": None, "exit_price": None, "status": "pending",
                "entry_order": None, "exit_order": None, "exit_tries": 0, "note": "",
                # an existing position (picked from your positions): never gets an entry order
                "held": bool(l.get("held")),
            }
            if mode == "watch":
                leg["entry_price"] = float(l["entry_price"]) if l.get("entry_price") not in (None, "") else None
            out.append(leg)
        return out

    def _clean_rules(self, rules: list[dict], mode: str, key: str = "rules") -> list[dict]:
        store, out = self.data.instruments, []
        _, label, act = RULE_SETS[key]
        for n, r in enumerate(rules or [], 1):
            when = str(r.get("when") or "").strip()
            if not when:
                raise AlgoError(f"{label.lower()} {n}: write its condition")
            then = r.get("then") or act
            if then not in (act, "orders", "basket"):
                raise AlgoError(f"{label.lower()} {n}: then must be {act}, orders or basket")
            basket = str(r.get("basket") or "") if then == "basket" else ""
            if then == "basket" and not baskets.get(basket):
                raise AlgoError(f"{label.lower()} {n}: pick the basket to execute")
            if then in ("orders", "basket") and mode == "watch":
                raise AlgoError(f"{label.lower()} {n}: a watch-only algo never sends orders; choose exit (alert)")
            times = int(r.get("times") or 1)
            if not 1 <= times <= MAX_RULE_TIMES:
                raise AlgoError(f"{label.lower()} {n}: it can fire 1 to {MAX_RULE_TIMES} times")
            actions = []
            for x in (r.get("actions") or []) if then == "orders" else []:
                inst = store.get(int(x.get("token") or 0))
                if not inst:
                    raise AlgoError(f"{label.lower()} {n}: pick the instrument for each order")
                if inst.kind == "IDX":
                    raise AlgoError(f"{label.lower()} {n}: {inst.symbol} is an index and can't be traded")
                side = str(x.get("side") or "").upper()
                if side not in ("BUY", "SELL", "CLOSE"):
                    raise AlgoError(f"{label.lower()} {n}: an order must be BUY, SELL or CLOSE")
                qty = 0
                if side != "CLOSE":
                    qty = int(x.get("qty") or 0)
                    if qty <= 0:
                        raise AlgoError(f"{label.lower()} {n}: enter the quantity for {side} {inst.symbol}")
                    if qty % inst.lot_size:
                        raise AlgoError(f"{label.lower()} {n}: {inst.symbol} trades in lots of {inst.lot_size}; "
                                        f"{qty} isn't a whole number of lots")
                actions.append({"token": inst.token, "symbol": inst.symbol, "exchange": inst.exchange,
                                "lot_size": inst.lot_size, "side": side, "qty": qty})
            if then == "orders" and not actions:
                raise AlgoError(f"{label.lower()} {n}: add at least one order, or choose exit")
            out.append({"name": str(r.get("name") or "")[:60], "when": when, "then": then, "times": times,
                        "actions": actions, "basket": basket, "stop": bool(r.get("stop")) and then in ("orders", "basket"),
                        "fired": 0, "armed": True, "now": None, "error": None})
        return out

    @staticmethod
    def _migrate_custom(a: dict) -> None:
        """The old single custom conditions become rule 1: exit -> custom rule (then exit), entry -> entry rule (then enter)."""
        rule = lambda when, then: {"name": "", "when": when, "then": then, "times": 1, "actions": [], "stop": False,
                                   "fired": 0, "armed": True, "now": None, "error": None}
        ex = (a.get("exits") or {}).get("expr") or {}
        if ex.get("on") and str(ex.get("expr") or "").strip() and not a.get("rules"):
            a["rules"] = [rule(ex["expr"].strip(), "exit")]
            ex["on"] = False
        en = a.get("entry") or {}
        if en.get("type") == "expr":
            if str(en.get("expr") or "").strip() and not a.get("entry_rules"):
                a["entry_rules"] = [rule(en["expr"].strip(), "enter")]
            en["type"] = "custom"
        a.setdefault("rules", [])
        a.setdefault("entry_rules", [])
        a.setdefault("orders", [])

    def _clean(self, body: dict, old: Optional[dict] = None) -> dict:
        a = dict(old) if old else {
            "id": uuid.uuid4().hex[:8], "state": "draft", "created": _now(), "legs": [], "log": [],
            "pnl": 0.0, "peak": None, "realised": 0.0, "exit_reason": None, "started": None, "ended": None,
            "_prev": {},
        }
        a["name"] = str(body.get("name") or a.get("name") or "Algo")[:60]
        mode = str(body.get("mode") or a.get("mode") or "enter")
        from_monitor = mode == "monitor"  # the old monitor mode: held legs of an enter algo
        if from_monitor:
            mode = "enter"
        if mode not in ("enter", "watch"):
            raise AlgoError("mode must be enter or watch")
        product = str(body.get("product") or a.get("product") or "NRML").upper()
        if product not in ("NRML", "MIS", "CNC"):
            raise AlgoError("product must be NRML, MIS or CNC")
        editable_legs = a["state"] in ("draft", "done", "stopped") and not any(
            l["status"] == "open" for l in a.get("legs", []))
        if "legs" in body and body["legs"] is not None:
            if not editable_legs and old:
                raise AlgoError("legs can't be changed while the algo holds open legs")
            a["legs"] = self._clean_legs(body["legs"], mode)
            if from_monitor:
                for l in a["legs"]:
                    l["held"] = True
        a["mode"], a["product"] = mode, product

        entry = {**_default_entry(), **(a.get("entry") or {}), **(body.get("entry") or {})}
        if entry["type"] not in ("now", "time", "cross_above", "cross_below", "expr", "custom", "pnl_above", "pnl_below"):
            raise AlgoError("unknown entry type")
        if entry["type"] in ("pnl_above", "pnl_below"):
            if entry.get("pnl") in (None, ""):
                raise AlgoError("entry: enter the P&L level")
            entry["pnl"] = float(entry["pnl"])
            if entry.get("scope") not in ("all", "A", "B"):
                entry["scope"] = "all"
        a["entry"] = entry

        exits = _default_exits()
        for k, v in (a.get("exits") or {}).items():
            exits[k] = {**exits.get(k, {}), **v}
        for k, v in (body.get("exits") or {}).items():
            if k in exits:
                exits[k] = {**exits[k], **v}
        for k in ("target", "stoploss"):
            exits[k]["value"] = abs(float(exits[k]["value"] or 0))
        exits["floor"]["value"] = float(exits["floor"]["value"] or 0)
        exits["trail"]["activate"] = float(exits["trail"]["activate"] or 0)
        exits["trail"]["trail"] = abs(float(exits["trail"]["trail"] or 0))
        exits["leg_sl"]["pct"] = abs(float(exits["leg_sl"]["pct"] or 0))
        for k in ("above", "below"):
            v = exits["spot"].get(k)
            exits["spot"][k] = float(v) if v not in (None, "") else None
        cmp = exits["compare"]
        if cmp["op"] not in ("above", "below"):
            raise AlgoError("group rule: choose above or below")
        if cmp["action"] not in ("A", "B", "all"):
            raise AlgoError("group rule: sell group A, group B or all legs")
        cmp["margin"] = abs(float(cmp.get("margin") or 0))
        a["exits"] = exits
        for key, (prefix, _, _) in RULE_SETS.items():
            if key in body and body[key] is not None:
                if a["state"] in ACTIVE:
                    raise AlgoError("stop the algo before changing its custom rules")
                a[key] = self._clean_rules(body[key], mode, key)
                for n in range(MAX_RULE_TIMES):
                    self.ev.reset(f"{a['id']}:{prefix}{n}")
        self._migrate_custom(a)
        if old:
            for owner in (f"{a['id']}:entry", f"{a['id']}:exit"):
                self.ev.reset(owner)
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

    def start(self, algo_id: str) -> dict:
        with self.lock:
            a = self.get(algo_id)
            saved = copy.deepcopy({k: a.get(k) for k in ("legs", "pnl", "peak", "realised", "state")})
            try:
                return self._start(a)
            except AlgoError:
                a.update(saved)  # a refused start leaves the algo exactly as it was
                raise

    def _start(self, a: dict) -> dict:
        if True:
            if a["state"] in ACTIVE:
                raise AlgoError("already running")
            if not self.data.ready:
                raise AlgoError("data feed is not ready")
            sends = lambda rs: any(r["then"] in ("orders", "basket") for r in rs or [])
            # no legs is fine when a rule sends orders / executes a basket: the algo is just "when X, do Y"
            if not a["legs"] and (a["mode"] == "watch" or not (sends(a.get("entry_rules")) or sends(a.get("rules")))):
                raise AlgoError("add at least one leg, or a rule that sends orders or executes a basket")
            ex = a["exits"]
            if not any(ex[k]["on"] for k in ex) and not a.get("rules") and a["mode"] != "enter":
                raise AlgoError("turn on at least one exit rule")
            for key, (_, label, _) in RULE_SETS.items():  # a mistake in a formula is refused now, not found later
                if key == "entry_rules" and a["mode"] != "enter":
                    continue
                for n, r in enumerate(a.get(key) or []):
                    if r.get("then") == "basket" and not baskets.get(r.get("basket") or ""):
                        raise AlgoError(f"{label.lower()} {n + 1}: its basket was deleted; pick another")
                    try:
                        self.ev.evaluate(r["when"], f"{a['id']}:check")
                    except ExprError as e:
                        if e.code != LOADING:
                            raise AlgoError(f"{label.lower()} {n + 1}: {e.code} {e.message}")
            if ex["time"]["on"] and _hhmm_now() >= ex["time"]["at"]:
                raise AlgoError(f"exit time {ex['time']['at']} has already passed today")
            if ex["compare"]["on"]:
                groups = {l.get("group", "A") for l in a["legs"]}
                if groups != {"A", "B"}:
                    raise AlgoError("the group rule needs at least one leg in group A and one in group B")
            open_legs = [l for l in a["legs"] if l["status"] == "open"]
            # resume monitoring only if it had entered; an enter algo stopped while waiting (its open legs are just
            # adopted held positions) starts over and waits for its entry condition again
            entered = a["mode"] != "enter" or any(l.get("entry_order") or l.get("adjust_order") for l in a["legs"])
            resuming = a["state"] == "stopped" and open_legs and entered
            if not resuming:  # a fresh run: every custom rule may fire again
                for key, (prefix, _, _) in RULE_SETS.items():
                    for n, r in enumerate(a.get(key) or []):
                        r.update(fired=0, armed=True, now=None, error=None)
                        self.ev.reset(f"{a['id']}:{prefix}{n}")
                a["orders"] = []
            if a["mode"] == "watch" and not resuming:
                self._watch_legs(a)
            if a["mode"] == "watch" or resuming:
                why = self._exit_reason(a, dry=True)
                if why:
                    raise AlgoError(f"an exit rule is already met: {why}")
                a["state"] = "running"
                if a["peak"] is None:
                    a["peak"] = a["pnl"]
            else:
                if a["entry"]["type"] == "time" and _hhmm_now() >= a["entry"]["time"]:
                    raise AlgoError(f"entry time {a['entry']['time']} has already passed today")
                held = [l for l in a["legs"] if l.get("held")]
                for l in a["legs"]:
                    # back to the leg as defined (an earlier run may have changed it with an order at entry)
                    l["qty"] = (1 if l["side"] == "BUY" else -1) * l["lots"] * l["lot_size"]
                    l.update(status="pending", entry_price=None, exit_price=None, entry_order=None,
                             exit_order=None, exit_tries=0, note="", adjust=0, adjust_order=None,
                             adjusting=False, adjusted=False, adjust_failed=False)
                    l.pop("exit_qty", None)
                a.update(state="waiting", pnl=0.0, peak=None, realised=0.0, exit_reason=None)
                if held:
                    # adopted at your average price; a leg bigger than (or opposite to) what you hold gets the
                    # difference ordered at entry, a leg you don't hold at all is ordered like a new trade
                    self._adopt_positions(a, held)
                if a["entry"]["type"] == "custom" and not (a.get("entry_rules") or []):
                    raise AlgoError("entry is by custom rule: add an entry rule")
                no_orders = not any(l["status"] == "pending" or l.get("adjust") for l in a["legs"]) and not any(
                    r["then"] in ("orders", "basket") for r in (a.get("entry_rules") or []) + (a.get("rules") or []))
                if no_orders and not any(ex[k]["on"] for k in ex) and not a.get("rules"):
                    raise AlgoError("nothing to do: no orders to send and no exit rules")
                en = a["entry"]
                if no_orders and en["type"] == "now" and not a.get("entry_rules"):
                    # only positions you hold, nothing to send: it monitors them from now
                    why = self._exit_reason(a, dry=True)
                    if why:
                        raise AlgoError(f"an exit rule is already met: {why}")
                    a.update(state="running", peak=self._pnl(a))
                if en["type"] in ("pnl_above", "pnl_below"):
                    pnl = self._scope_pnl(a, en["scope"])
                    scope = "held legs" if en["scope"] == "all" else f"group {en['scope']}'s held legs"
                    if pnl is None:
                        raise AlgoError(f"the P&L entry needs {scope} with prices: add them with + From my positions"
                                        + ("" if en["scope"] == "all" else f" and put them in group {en['scope']}"))
                    if (pnl > en["pnl"]) if en["type"] == "pnl_above" else (pnl < en["pnl"]):
                        raise AlgoError(f"the entry condition is already met: P&L of {scope} is ₹{pnl:,.0f}, "
                                        f"{'above' if en['type'] == 'pnl_above' else 'below'} ₹{en['pnl']:,.0f}. "
                                        "Use Immediately, or change the level")
            a["_prev"] = {}
            a["started"], a["ended"] = _now(), None
            for owner in (f"{a['id']}:entry", f"{a['id']}:exit"):
                self.ev.reset(owner)
            self.data.subscribe([l["token"] for l in a["legs"]])
            how = "watching; no orders will be sent" if a["mode"] == "watch" else "monitoring" if a["state"] == "running" else "waiting for entry"
            n_held = sum(1 for l in a["legs"] if l.get("held") and l["status"] == "open") if a["mode"] == "enter" else 0
            if n_held and a["state"] == "waiting":
                n_adj = sum(1 for l in a["legs"] if l.get("adjust"))
                how += f"; {n_held} held position(s) adopted" + (f", {n_adj} of them get an order at entry" if n_adj else "")
            self._log(a, f"Started ({how})")
            return self.view(a)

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

    def exit_now(self, algo_id: str) -> dict:
        with self.lock:
            a = self.get(algo_id)
            if not any(l["status"] == "open" for l in a["legs"]):
                raise AlgoError("no open legs to exit")
            if a["state"] in ("entering", "exiting"):
                raise AlgoError("orders are in flight; wait a moment")
            a["state"] = "exiting"
            a["exit_reason"] = "manual exit"
            a["_exit_pending"] = True
            self._log(a, "Manual exit requested", "warn")
            return self.view(a)

    def panic(self) -> int:
        n = 0
        with self.lock:
            for a in self.algos:
                if a["state"] == "waiting":
                    a["state"] = "stopped"
                    self._log(a, "Stopped by square-off-all", "warn")
                elif any(l["status"] == "open" for l in a["legs"]) and a["state"] not in ("exiting",):
                    a["state"] = "exiting"
                    a["exit_reason"] = "square off all"
                    a["_exit_pending"] = True
                    self._log(a, "Square off all requested", "warn")
                    n += 1
        return n

    # ---------------------------------------------------------------- monitoring
    def _adopt_positions(self, a: dict, legs: list[dict]) -> None:
        """Held legs of an enter algo: whatever you hold is adopted at your average price. A leg left exactly as
        your position (side and quantity) gets no order; any other side / quantity is the order sent at entry,
        as typed (adjust, signed units). Not held at all -> ordered like a new trade."""
        pos = self.ev.positions(max_age=0)
        for l in legs:
            p = next((p for p in pos if (p.get("token") and int(p["token"]) == l["token"]) or p.get("symbol") == l["symbol"]), None)
            held = int(p["qty"]) if p else 0
            want = l["qty"]
            if held == 0:
                l["note"] = "not held at Start: ordered at entry like a new trade"
                continue  # stays pending
            if want == held:  # left as your position: tracked only
                l.update(entry_price=float(p["avg_price"]), status="open")
                continue
            l.update(qty=held, entry_price=float(p["avg_price"]), status="open", adjust=want)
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

    def _pnl(self, a: dict) -> float:
        total = a.get("realised", 0.0)
        for l in a["legs"]:
            if l["status"] in ("open", "exiting") and l["entry_price"] is not None:
                ltp = self._ltp(l["token"])
                if ltp is not None:
                    total += (ltp - l["entry_price"]) * l["qty"] * l.get("multiplier", 1)
        return round(total, 2)

    def _pnl_complete(self, a: dict) -> Optional[float]:
        """Combined P&L, or None while any open leg has no price yet (a partial sum could trip a rule)."""
        for l in a["legs"]:
            if l["status"] in ("open", "exiting") and l["entry_price"] is not None and self._ltp(l["token"]) is None:
                return None
        return self._pnl(a)

    def _scope_pnl(self, a: dict, scope: str) -> Optional[float]:
        """P&L of the open legs (before entry: the held positions), all or one group's. None if none or a price is missing."""
        legs = [l for l in a["legs"] if l["status"] == "open" and l["entry_price"] is not None
                and (scope == "all" or l.get("group", "A") == scope)]
        if not legs:
            return None
        total = 0.0
        for l in legs:
            ltp = self._ltp(l["token"])
            if ltp is None:
                return None
            total += (ltp - l["entry_price"]) * l["qty"] * l.get("multiplier", 1)
        return round(total, 2)

    def _leg_loss_pct(self, l: dict) -> Optional[float]:
        ltp = self._ltp(l["token"])
        if ltp is None or not l["entry_price"]:
            return None
        move = (ltp - l["entry_price"]) / l["entry_price"] * 100
        return -move if l["qty"] > 0 else move

    def _group_value(self, a: dict, group: str) -> Optional[float]:
        """Combined premium of a group's open legs: sum of price × lots. None if it has none or a price is missing."""
        legs = [l for l in a["legs"] if l.get("group", "A") == group and l["status"] == "open"]
        if not legs:
            return None
        total = 0.0
        for l in legs:
            ltp = self._ltp(l["token"])
            if ltp is None:
                return None
            total += ltp * l["lots"]
        return total

    def _compare_met(self, a: dict) -> Optional[str]:
        c = a["exits"]["compare"]
        va, vb = self._group_value(a, "A"), self._group_value(a, "B")
        a["_compare"] = {"A": va, "B": vb}
        if not c["on"] or va is None or vb is None:
            return None
        m = c["margin"]
        if c["op"] == "above" and va > vb + m:
            return f"group A premium {va:,.2f} went above group B {vb:,.2f}" + (f" by more than {m:g}" if m else "")
        if c["op"] == "below" and va < vb - m:
            return f"group A premium {va:,.2f} went below group B {vb:,.2f}" + (f" by more than {m:g}" if m else "")
        return None

    def _exit_reason(self, a: dict, dry: bool = False) -> Optional[str]:
        """The first exit rule that is met, as text; None if none. Per-leg SL is handled separately."""
        ex, full = a["exits"], self._pnl_complete(a)
        pnl = a["pnl"] = self._pnl(a)
        if full is None:  # a leg has no price yet: skip the P&L rules this second rather than act on a partial sum
            pnl = None
        if pnl is not None and ex["target"]["on"] and pnl >= ex["target"]["value"]:
            return f"target hit (P&L ₹{pnl:,.0f} ≥ ₹{ex['target']['value']:,.0f})"
        if pnl is not None and ex["stoploss"]["on"] and pnl <= -ex["stoploss"]["value"]:
            return f"stop loss hit (P&L ₹{pnl:,.0f} ≤ -₹{ex['stoploss']['value']:,.0f})"
        if pnl is not None and ex["floor"]["on"] and pnl < ex["floor"]["value"]:
            return f"P&L fell below ₹{ex['floor']['value']:,.0f} (now ₹{pnl:,.0f})"
        if pnl is not None and ex["trail"]["on"] and a.get("peak") is not None and a["peak"] >= ex["trail"]["activate"]:
            stop = a["peak"] - ex["trail"]["trail"]
            if pnl <= stop:
                return f"trailing stop hit (P&L ₹{pnl:,.0f} fell to ₹{stop:,.0f}, peak ₹{a['peak']:,.0f})"
        if ex["time"]["on"] and _hhmm_now() >= ex["time"]["at"]:
            return f"exit time {ex['time']['at']}"
        if ex["compare"]["on"] and (dry or ex["compare"]["action"] == "all"):
            why = self._compare_met(a)  # selling just one group is handled in the step, like the per-leg stop
            if why:
                return why
        if ex["spot"]["on"]:
            try:
                inst = self.ev.resolve(ex["spot"]["symbol"])
                ltp = self.ev.tick(inst)["ltp"]
                if ex["spot"]["above"] is not None and ltp >= ex["spot"]["above"]:
                    return f"{inst.symbol} at {ltp:,.2f} ≥ {ex['spot']['above']:,.2f}"
                if ex["spot"]["below"] is not None and ltp <= ex["spot"]["below"]:
                    return f"{inst.symbol} at {ltp:,.2f} ≤ {ex['spot']['below']:,.2f}"
            except ExprError as e:
                a["_cond_error"] = f"underlying: {e.message}"
        if ex["expr"]["on"] and ex["expr"]["expr"].strip():
            try:
                hit = to_bool(self.ev.evaluate(ex["expr"]["expr"], f"{a['id']}:exit"))
                a["_exit_value"] = hit
                if hit and not dry:
                    return f"custom condition: {ex['expr']['expr']}"
                if hit and dry:
                    return f"custom condition is TRUE: {ex['expr']['expr']}"
            except ExprError as e:
                a["_exit_value"] = None
                a["_cond_error"] = f"exit condition: {e.code} {e.message}"
        for n, r in enumerate(a.get("rules") or []):
            if r.get("then") != "exit":
                continue
            v = self._rule_value(a, "rules", n, r)
            if v:
                return f"custom rule {n + 1}{' (' + r['name'] + ')' if r.get('name') else ''}{' is TRUE' if dry else ''}: {r['when']}"
        return None

    def _rule_value(self, a: dict, key: str, n: int, r: dict) -> Optional[bool]:
        """A custom rule's condition now: True / False, or None while it can't be worked out (reason in r['error'])."""
        prefix, label, _ = RULE_SETS[key]
        try:
            v = to_bool(self.ev.evaluate(r["when"], f"{a['id']}:{prefix}{n}"))
            r.update(now=v, error=None)
            return v
        except ExprError as e:
            err = "waiting for prices" if e.code == LOADING else f"{e.code} {e.message}"
            if err != r.get("error") and e.code != LOADING:
                self._log(a, f"{label} {n + 1}: {err}", "warn")
            r.update(now=None, error=err)
            return None

    def _run_order_rules(self, a: dict, key: str = "rules") -> Optional[str]:
        """Fire the custom rules of a list that are TRUE (and armed): send their orders. Returns "stop: <why>" to stop
        the algo, or "enter: <why>" when an entry rule that enters is TRUE."""
        _, rule_label, _ = RULE_SETS[key]
        for n, r in enumerate(a.get(key) or []):
            if r.get("then") == "enter":
                if self._rule_value(a, key, n, r):
                    return f"enter: {rule_label} {n + 1}{' (' + r['name'] + ')' if r.get('name') else ''} is TRUE: {r['when']}"
                continue
            if r.get("then") not in ("orders", "basket") or r["fired"] >= r["times"]:
                continue
            v = self._rule_value(a, key, n, r)
            if v is None:
                continue
            if not v:
                r["armed"] = True  # FALSE again: it may fire again, if it has times left
                continue
            if not r["armed"]:
                continue
            r["armed"] = False
            r["fired"] += 1
            label = f"{rule_label} {n + 1}" + (f" ({r['name']})" if r.get("name") else "")
            self._log(a, f"{label} is TRUE: {r['when']}" + (f" (time {r['fired']} of {r['times']})" if r["times"] > 1 else ""),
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
        return None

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
        if not any(o["status"] == "sent" for o in a.get("orders") or []):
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

    def _entry_met(self, a: dict) -> bool:
        en, prev = a["entry"], a["_prev"]
        t = en["type"]
        if t == "now":
            return True
        if t == "custom":
            return False  # only an entry rule that enters
        if t == "time":
            return _hhmm_now() >= en["time"]
        if t in ("pnl_above", "pnl_below"):
            pnl = self._scope_pnl(a, en.get("scope", "all"))
            if pnl is None:
                return False  # never act on a P&L with a price missing
            return pnl > en["pnl"] if t == "pnl_above" else pnl < en["pnl"]
        if t in ("cross_above", "cross_below"):
            try:
                ltp = self.ev.tick(self.ev.resolve(en["symbol"]))["ltp"]
            except ExprError as e:
                a["_cond_error"] = f"entry: {e.message}"
                return False
            lvl = float(en["level"] or 0)
            side = ltp > lvl
            last = prev.get("side")
            prev["side"] = side
            if last is None:
                return False
            return (not last and side) if t == "cross_above" else (last and not side)
        try:
            v = to_bool(self.ev.evaluate(en["expr"], f"{a['id']}:entry"))
        except ExprError as e:
            a["_cond_error"] = f"entry condition: {e.code} {e.message}"
            return False
        last = prev.get("expr")
        prev["expr"] = v
        a["_entry_value"] = v
        return last is False and v  # only on a FALSE -> TRUE change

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
            # a basket's order keeps its own type, price and product; everything else is a market order
            oid = str(self._place(l["token"], side, qty, l.get("order_type") or "MARKET", float(l.get("price") or 0),
                                  l.get("product") or a["product"], float(l.get("trigger_price") or 0)))
        except Exception as e:
            msg = getattr(e, "detail", None) or str(e)
            oid = None
        finally:
            self.lock.acquire()
        if oid:
            self._log(a, f"{what}: {side} {qty} {l['symbol']} · order {oid}", notify="order")
        else:
            self._log(a, f"{what} FAILED for {l['symbol']}: {msg}", "error")
        return oid

    def _do_entry(self, a: dict) -> None:
        # buys first, so hedges are in place before short legs; held positions are already in place
        todo = [x for x in a["legs"] if x["status"] == "pending" or (x["status"] == "open" and x.get("adjust"))]
        side_of = lambda x: ("BUY" if x["adjust"] > 0 else "SELL") if x["status"] == "open" else x["side"]
        for l in sorted(todo, key=lambda x: side_of(x) != "BUY"):
            if l["status"] == "open":  # held position: one order for the difference, e.g. hold 200, leg 400 -> BUY 200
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

    def _apply_adjust(self, a: dict, l: dict, fill: float) -> None:
        """A held position's order at entry filled."""
        l.update(adjusting=False, adjusted=True)
        self._apply_delta(a, l, fill, l["adjust"])

    def _apply_delta(self, a: dict, l: dict, fill: float, d: int) -> None:
        """An order of d units (signed) filled on an open leg: work out the new position, its price, and any P&L booked."""
        q0, p0, m = l["qty"], l["entry_price"], l.get("multiplier", 1)
        q1 = q0 + d
        if (d > 0) != (q0 > 0):  # reduces, closes or reverses the position: the closed part is booked
            closed = min(abs(d), abs(q0))
            a["realised"] += (fill - p0) * closed * (1 if q0 > 0 else -1) * m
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
        # buy back shorts before selling longs
        for l in sorted(legs, key=lambda x: x["qty"] > 0):
            h = held.get(l["token"], 0)
            if h == 0 or (h > 0) != (l["qty"] > 0):
                ltp = self._ltp(l["token"])
                l.update(status="closed", exit_price=ltp, note="already flat at the broker; nothing sent")
                if ltp is not None and l["entry_price"] is not None:
                    a["realised"] += (ltp - l["entry_price"]) * l["qty"] * l.get("multiplier", 1)
                self._log(a, f"{l['symbol']} is already flat at the broker; skipped", "warn")
                continue
            qty = min(abs(l["qty"]), abs(h))
            side = "SELL" if l["qty"] > 0 else "BUY"
            oid = self._send(a, l, side, qty, "Exit")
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
        self._log(a, f"ALERT: {why or 'rule met'}. Watch only, nothing sent. "
                     f"You would now: {', '.join(names)}", "alert", notify="condition")

    def _partial_exit(self, a: dict, legs: list[dict], why: Optional[str] = None) -> None:
        """Exit some legs while the algo keeps running (per-leg stop, group rule). Gives up after MAX_EXIT_RETRIES."""
        ok = [l for l in legs if l["exit_tries"] < MAX_EXIT_RETRIES]
        for l in legs:
            if l["exit_tries"] >= MAX_EXIT_RETRIES and "EXIT FAILED" not in l.get("note", ""):
                l["note"] = "EXIT FAILED; close it manually"
                self._log(a, f"EXIT FAILED for {l['symbol']} after {MAX_EXIT_RETRIES} tries. Close it manually.", "error")
        if ok:
            self._do_exit(a, ok, why)
            self._orders_at = 0

    def _track(self, a: dict) -> None:
        """Move legs along as their orders fill or fail."""
        self._refresh_orders()
        for l in a["legs"]:
            if l["status"] == "entering" and l.get("adjusting"):
                o = self._orders.get(str(l["adjust_order"]))
                st = str(o.get("status", "")).upper() if o else ""
                if st in FILLED:
                    self._apply_adjust(a, l, float(o.get("avg_price") or self._ltp(l["token"]) or 0))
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
                    a["realised"] += (px - l["entry_price"]) * l.get("exit_qty", l["qty"]) * l.get("multiplier", 1)
                    self._log(a, f"Exit filled: {l['symbol']} @ {px:.2f}", notify="fill")
                elif st in FAILED:
                    l["status"] = "open"
                    l["note"] = f"exit {st.lower()}: {o.get('message', '')}"
                    self._log(a, f"Exit {st} for {l['symbol']}: {o.get('message', '')}", "error")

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
        a.pop("_cond_error", None)
        self.data.subscribe([l["token"] for l in a["legs"]])
        st = a["state"]

        if st == "waiting":
            self._track_rule_orders(a)
            res = self._run_order_rules(a, "entry_rules")
            if res and res.startswith("stop: "):
                a["state"] = "stopped"
                self._log(a, f"{res[6:]}. Open legs are left as they are")
                return
            entered_by = res[7:] if res and res.startswith("enter: ") else None
            ers = a.get("entry_rules") or []
            if not entered_by and ers and all(r["then"] != "enter" and r["fired"] >= r["times"] for r in ers) \
                    and (a["entry"]["type"] == "custom" or not a["legs"]) \
                    and not any(o["status"] == "sent" for o in a.get("orders") or []):  # its orders' fills are logged first
                # nothing left that can enter or fire: done, rather than waiting forever
                a.update(state="done", ended=_now())
                self._log(a, "Every entry rule has fired; nothing left to do")
                return
            if entered_by or self._entry_met(a):
                self._log(a, f"{entered_by or 'Entry condition met'}; placing entry orders", notify="condition")
                a["state"] = "entering"
                self._do_entry(a)
                self._orders_at = 0
            return

        if st == "entering":
            self._track(a)
            legs = a["legs"]
            if any(l["status"] == "entering" for l in legs):
                return
            bad = [l for l in legs if l["status"] == "error" or l.get("adjust_failed")]
            if bad:
                a["state"] = "stopped"
                self._log(a, f"{len(bad)} leg(s) failed to enter. Algo stopped; filled legs are still open. "
                             "Exit them or restart the algo to monitor them.", "error")
            elif not any(r["on"] for r in a["exits"].values()) and not a.get("rules"):
                a.update(state="done", ended=_now(), pnl=self._pnl(a), exit_reason="orders filled; no exit rules")
                for l in legs:  # still your positions, just no longer managed (and the algo can be edited again)
                    if l["status"] == "open":
                        l["status"] = "left"
                self._log(a, "All orders filled. No exit rules are ticked, so the algo is done; "
                             "your positions are left as they are")
            else:
                a.update(state="running", peak=self._pnl(a))  # held legs may already carry P&L  # held legs may already carry P&L
                self._log(a, "All legs filled; monitoring")
            return

        if st == "running":
            self._track_rule_orders(a)
            stop = self._run_order_rules(a)
            if stop:
                a["state"] = "stopped"
                self._log(a, f"{stop[6:]}. Open legs are left as they are")
                return
            ex = a["exits"]
            cond = None if a["mode"] == "watch" else "condition"  # watch mode notifies on its ALERT line instead
            if a["mode"] == "watch":  # a leg with no price at Start is priced from its first tick
                for l in a["legs"]:
                    if l["status"] == "open" and l["entry_price"] is None:
                        l["entry_price"] = self._ltp(l["token"])
            if ex["leg_sl"]["on"] and ex["leg_sl"]["pct"] > 0:
                hit = [l for l in a["legs"] if l["status"] == "open"
                       and (self._leg_loss_pct(l) or 0) >= ex["leg_sl"]["pct"]]
                if hit:
                    for l in hit:
                        self._log(a, f"Leg stop loss: {l['symbol']} lost ≥{ex['leg_sl']['pct']:g}% of entry premium", "warn", notify=cond)
                    self._partial_exit(a, hit, f"per-leg stop ({ex['leg_sl']['pct']:g}% of entry premium)")
            if ex["compare"]["on"] and ex["compare"]["action"] in ("A", "B"):
                why = self._compare_met(a)
                if why:
                    g = ex["compare"]["action"]
                    legs = [l for l in a["legs"] if l.get("group", "A") == g and l["status"] == "open"]
                    if legs:
                        self._log(a, f"Group rule: {why}. Selling group {g} ({len(legs)} leg(s))", "warn", notify=cond)
                        self._partial_exit(a, legs, f"{why}; group {g}")
                        if not a.get("exit_reason"):
                            a["exit_reason"] = f'group {g} sold: {why}'
            reason = self._exit_reason(a)
            a["peak"] = a["pnl"] if a.get("peak") is None else max(a["peak"], a["pnl"])
            if reason:
                a["exit_reason"] = reason
                a["state"] = "exiting"
                a["_exit_pending"] = True
                self._log(a, f"Exit: {reason}", "warn", notify=cond)
            else:
                self._track(a)
                if not any(l["status"] in ("open", "exiting") for l in a["legs"]):
                    a.update(state="done", ended=_now(), exit_reason=a.get("exit_reason") or "all legs closed")
                    self._log(a, f"All legs closed. Realised ₹{a['realised']:,.2f}")
                    return
            if a["state"] != "exiting":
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
                a.update(state="done", ended=_now(), pnl=round(a["realised"], 2))
                self._log(a, f"Exited ({a['exit_reason']}). Realised ₹{a['realised']:,.2f}")

    def view(self, a: dict) -> dict:
        v = {k: val for k, val in a.items() if not k.startswith("_")}
        legs = []
        for l in a["legs"]:
            ltp = self._ltp(l["token"])
            pnl = None
            if l["entry_price"] is not None:
                if l["status"] == "closed" and l["exit_price"] is not None:
                    pnl = (l["exit_price"] - l["entry_price"]) * l.get("exit_qty", l["qty"]) * l.get("multiplier", 1)
                elif ltp is not None:
                    pnl = (ltp - l["entry_price"]) * l["qty"] * l.get("multiplier", 1)
            legs.append({**l, "ltp": ltp, "pnl": round(pnl, 2) if pnl is not None else None,
                         "loss_pct": self._leg_loss_pct(l) if l["status"] == "open" else None})
        v["legs"] = legs
        if a["state"] in ("running", "stopped", "exiting") or (a["state"] == "waiting" and any(l["status"] == "open" for l in a["legs"])):
            v["pnl"] = self._pnl(a)
        if a["state"] == "waiting" and a["entry"]["type"] in ("pnl_above", "pnl_below"):
            v["entry_pnl"] = self._scope_pnl(a, a["entry"].get("scope", "all"))
        tr = a["exits"]["trail"]
        v["trail_stop"] = (a["peak"] - tr["trail"]) if tr["on"] and a.get("peak") is not None and a["peak"] >= tr["activate"] else None
        v["cond_error"] = a.get("_cond_error")
        v["compare_values"] = a.get("_compare")
        v["entry_value"] = a.get("_entry_value")
        v["exit_value"] = a.get("_exit_value")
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

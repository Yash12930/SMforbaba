"""Algo engine: legs plus custom entry and exit rules, checked every second against live prices.

An algo is either
- enter:  it places orders. Legs are optional: new trades (ordered at entry) and positions you already hold
          ("held": what you hold is adopted at Start for P&L). Every leg's order is sent at entry exactly as
          typed. Or
- watch:  an alert (the Alerts tab): no orders at all, ever; it can't be turned into an enter algo. A TRUE rule
          only notifies, up to N times (an order / basket rule names its orders). Legs are optional, for
          ALGOPNL(): a held position's P&L, or any instrument's from its price at Start.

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

A new leg is either one contract, or an ATM leg ("atm": underlying, CE / PE, strike steps from ATM, an expiry or the
nearest): its contract follows the underlying until entry and is worked out once more right before the orders go
out, then stays. Its LIMIT order is at that contract's LTP at that moment. LEG(n) in a formula, and a rule's order on
the leg, go by the contract it has then.

Safety
- The legs' orders at entry, and each rule's orders or basket, go out as one batch (batch.py): hedges first, a SELL
  only once the BUYs before it have filled, a refused order tried 3 times; if one still fails, the unfilled ones are
  cancelled and the filled ones reversed at market. At entry the algo then stops. Meanwhile the exit rules are still
  checked: one that exits ends the batch.
- If an ATM leg's contract or price can't be worked out at entry, or two new legs come out as the same contract, no
  leg's order is sent and the algo stops.
- Orders go through the same path as manual orders (paper by default; live needs BROKER=kite and
  ALLOW_LIVE_ORDERS=true).
- A leg's own order type (MARKET, LIMIT, SL, SL-M) is used for its entry order; exits are always at market.
- Each leg has its own product: an adopted leg the product of the position it adopted, a new leg the algo's.
  Its orders (entry, exit, a rule's order on it) go in that product.
- Square off (one algo): cancels its unfilled orders, then exits its open legs at market (and legs a finished
  algo left open). Going to exit, done or stopped also cancels its resting rule orders.
- Before exiting, open positions are re-read (no exit while they can't be) and each leg is only squared off up
  to the quantity still held in its product, less what other exits on that contract already take, so a leg
  you closed by hand is never reversed. A long leg is sold only once the short legs on its underlying are bought
  back; if one can't be, the long legs are kept as its hedge. An exit not filled in EXIT_WAIT seconds is cancelled
  and sent again, MAX_EXIT_RETRIES in all.
- Start is refused if a formula has a mistake (a rule must be TRUE or FALSE, not a number), or (with no entry
  rules) if a rule that exits is already TRUE.
- Orders are sent without holding the engine lock, so a slow broker call doesn't block Stop or Square off, nor (a
  batch) the other algos.
  Those bump the algo's generation: a step already sending sends nothing more. Edit / Delete wait for it.
- An order missing from the broker's order book for 5 reads in a row counts as failed.
- What a cancelled order had filled counts.
- An order above the exchange freeze quantity goes out as several orders (slices): a leg's or a rule's order is
  then a list of ids. It is filled once every slice is; if one fails, the others still open are cancelled and
  the slices that filled count (the leg keeps that part open, so an exit closes it).
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import shutil
import threading
import time
import uuid
from datetime import date, datetime
from typing import Callable, Optional

from . import baskets
from .batch import NothingSent
from .config import DATA_DIR
from .expr.evaluator import Evaluator, ExprError, LOADING
from .expr.formula import rule_bool
from .greeks import IST, expiry_close
from .models import max_order_qty, order_product

log = logging.getLogger("algos")
STATE_FILE = DATA_DIR / "algos.json"

ACTIVE = ("waiting", "entering", "running", "exiting")
FILLED = ("COMPLETE",)
FAILED = ("REJECTED", "CANCELLED")
MISSING = "MISSING"  # not in the broker's order book for MISS_READS reads in a row: treated as failed
MISS_READS = 5
LATE_WAIT = 10.0  # seconds an exit waits for a rule's order that could not be cancelled
MAX_EXIT_RETRIES = 3
EXIT_WAIT = 10.0     # seconds an exit order may stay unfilled before it is cancelled and sent again
MAX_RULE_TIMES = 100
MAX_STEPS = 200     # an ATM leg's strikes away from ATM
FRESH_SECONDS = 5.0  # an entry goes by a tick this recent, else by a quote asked for then
BUSY = "orders for this algo are going out right now; try again in a moment"
# rule lists: key -> (evaluator owner prefix, label, what "then" can be besides orders / basket, join key)
RULE_SETS = {"entry_rules": ("erule", "Entry rule", "enter", "entry_join"),
             "rules": ("rule", "Exit rule", "exit", "exit_join")}
SENDS = ("orders", "basket")
FIRES = SENDS + ("alert",)   # fire up to N times; "alert": an alert's plain notification
ORDER_TYPES = ("MARKET", "LIMIT", "SL", "SL-M")


class AlgoError(Exception):
    pass


class _Abandon(Exception):
    """Stop / Square off came in while this step was sending: it sends nothing more."""


def _now() -> float:
    return time.time()


def _whole(v, what: str) -> int:
    """A whole number as typed: 1.9 is refused, never cut to 1."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise AlgoError(f"{what} must be a whole number")
    if isinstance(v, bool) or not math.isfinite(f) or f != int(f):
        raise AlgoError(f"{what} must be a whole number")
    return int(f)


def _price(v, what: str) -> float:
    try:
        f = float(v or 0)
    except (TypeError, ValueError):
        raise AlgoError(f"{what} must be a number")
    if not math.isfinite(f):
        raise AlgoError(f"{what} must be a number")
    return f


def _ids(ref) -> list[str]:
    """An order reference as its ids: one order, or the slices of one above the freeze quantity (state saved
    before slicing holds a single id)."""
    if not ref:
        return []
    return [str(x) for x in ref] if isinstance(ref, (list, tuple)) else [str(ref)]


def _ids_text(ref) -> str:
    ids = _ids(ref)
    return f"order {ids[0]}" if len(ids) == 1 else f"{len(ids)} orders (freeze quantity slices) {', '.join(ids)}"


def _pick_row(rows: list[dict], product: str) -> dict:
    """Of the position rows of one contract (one per product): the one in this product, else the largest."""
    return (next((p for p in rows if str(p.get("product") or "").upper() == product), None)
            or max(rows, key=lambda p: abs(int(p.get("qty") or 0))))


def _rule(when: str, then: str) -> dict:
    return {"name": "", "when": when, "then": then, "times": 1, "actions": [], "basket": "", "stop": False,
            "fired": 0, "armed": True, "now": None, "error": None}


def _order_type(x: dict, what: str, tick: float = 0) -> tuple[str, float, float]:
    """An order's type, price and trigger, checked (price for LIMIT / SL, trigger for SL / SL-M; on the
    instrument's tick when tick is given, as the order path refuses one off it)."""
    otype = str(x.get("order_type") or "MARKET").upper()
    if otype not in ORDER_TYPES:
        raise AlgoError(f"{what}: order type must be MARKET, LIMIT, SL or SL-M")
    price, trig = _price(x.get("price"), f"{what}: price"), _price(x.get("trigger_price"), f"{what}: trigger price")
    if otype in ("LIMIT", "SL") and price <= 0:
        raise AlgoError(f"{what}: enter the price for a {otype} order")
    if otype in ("SL", "SL-M") and trig <= 0:
        raise AlgoError(f"{what}: enter the trigger price for a {otype} order")
    for name, v, used in (("price", price, otype in ("LIMIT", "SL")), ("trigger price", trig, otype in ("SL", "SL-M"))):
        if tick and used and abs(v - round(v / tick) * tick) > 1e-6:
            raise AlgoError(f"{what}: {name} must be a multiple of {tick:g}")
    return otype, price if otype in ("LIMIT", "SL") else 0.0, trig if otype in ("SL", "SL-M") else 0.0


def _type_text(x: dict) -> str:
    t = x.get("order_type") or "MARKET"
    if t == "LIMIT" and not x["price"]:  # an ATM leg's, before its order goes out
        return " LIMIT @ LTP"
    return ("" if t == "MARKET" else f" LIMIT @ {x['price']:.2f}" if t == "LIMIT"
            else f" SL @ {x['price']:.2f} trg {x['trigger_price']:.2f}" if t == "SL" else f" SL-M trg {x['trigger_price']:.2f}")


def _to_tick(price: float, tick: float, side: str) -> float:
    """A price put on the tick, never worse than it: a BUY down, a SELL up."""
    n = math.ceil(price / tick - 1e-9) if side == "SELL" else math.floor(price / tick + 1e-9)
    return round(n * tick, 4)


def live_expiries(store, name: str) -> list[date]:
    """The option expiries still trading (today's until its close)."""
    now = datetime.now(IST)
    exch = store._deriv_exchange.get(name, "NFO")
    return [e for e in store.expiries(name)
            if e > now.date() or (e == now.date() and now.time() < expiry_close(e, exch))]


def clean_atm(store, x: dict) -> dict:
    """An ATM leg's definition, checked: name, kind (CE / PE), steps (strikes above ATM; negative: below), expiry
    (YYYY-MM-DD, or "" for the nearest one at that time)."""
    name, kind = str(x.get("name") or "").strip().upper(), str(x.get("kind") or "").upper()
    if not store.expiries(name):
        raise AlgoError(f"no options listed for {name or '?'}")
    if kind not in ("CE", "PE"):
        raise AlgoError("an ATM leg must be CE or PE")
    steps = _whole(x.get("steps") or 0, f"{name} ATM: steps")
    if abs(steps) > MAX_STEPS:
        raise AlgoError(f"{name} ATM: at most {MAX_STEPS} steps")
    expiry = str(x.get("expiry") or "")
    if expiry:
        try:
            expiry = date.fromisoformat(expiry).isoformat()
        except ValueError:
            raise AlgoError(f"{name} ATM: expiry must be YYYY-MM-DD")
    return {"name": name, "kind": kind, "steps": steps, "expiry": expiry}


def atm_text(x: dict) -> str:
    return f"{x['name']} ATM{x['steps']:+d} {x['kind']}" if x["steps"] else f"{x['name']} ATM {x['kind']}"


def atm_chain(store, x: dict):
    """An ATM leg's strikes now, {strike: instrument}, and what gives its ATM: the index / stock, or for a commodity
    the future its options are on."""
    exps = live_expiries(store, x["name"])
    exp = date.fromisoformat(x["expiry"]) if x["expiry"] else (exps[0] if exps else None)
    if exp not in exps:
        raise AlgoError(f"{atm_text(x)}: " + (f"its expiry {exp} is over or not listed" if exp else "no expiry listed"))
    chain = {k: v[x["kind"]] for k, v in store.chain(x["name"], exp).items() if x["kind"] in v}
    und = store.option_underlying(next(iter(chain.values())))[0] if chain else None
    if not und:
        raise AlgoError(f"{atm_text(x)}: nothing gives the price of {x['name']}")
    return chain, und


def atm_pick(x: dict, chain: dict, spot: Optional[float]):
    """(the contract, the ATM strike) with the underlying at spot."""
    if not spot:
        raise AlgoError(f"{atm_text(x)}: no price for {x['name']}")
    strikes = sorted(chain)
    k = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
    if not 0 <= k + x["steps"] < len(strikes):
        raise AlgoError(f"{atm_text(x)}: that strike isn't listed")
    return chain[strikes[k + x["steps"]]], strikes[k]


def _num(v) -> str:
    return f"{float(v):.10g}"  # plain :g keeps 6 digits: 26150.25 would become 26150.2


def migrate(a: dict) -> list[str]:
    """Old algos: the built-in entry types and exit rules become custom rules (joined by OR, as before).
    Returns what couldn't be carried over, for the log."""
    lost = []
    a.setdefault("rules", [])
    if a.get("mode") == "watch":  # alerts used to be watch-only algos: "exit" was a notification that ended them
        for r in a["rules"]:
            if r.get("then") == "exit":
                r.update(then="alert", times=1, stop=True)
        if a["state"] not in ("running", "draft"):
            if a["state"] in ACTIVE:
                a["state"] = "stopped"
            for l in a.get("legs") or []:
                if l["status"] == "open":
                    l["status"] = "closed"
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
    def __init__(self, get_data: Callable, get_broker: Callable, place: Callable, batch: Callable, hub, evaluator: Evaluator,
                 interval: float = 1.0, state_file=STATE_FILE, desk: str = "main") -> None:
        self._get_data = get_data
        self._get_broker = get_broker
        self._place = place   # (token, side, qty, order_type, price, product, trigger_price=0) -> order id; raises on rejection
        self._batch = batch  # (orders, go=, say=, changed=) -> Batch.run()'s result; raises NothingSent
        self.hub = hub
        self.ev = evaluator
        self.interval = max(0.5, interval)
        self.state_file = state_file
        self.desk = desk  # "main" or "paper": tags websocket events so each page only shows its own algos
        self.lock = threading.RLock()
        self.algos: list[dict] = []
        self._orders_at = 0.0
        self._orders: dict[str, dict] = {}
        self._misses: dict[str, int] = {}  # order id -> order book reads in a row it was missing from
        self._gone: dict[str, tuple] = {}  # slice id -> (MISSING, row) while its order's other slices settle
        self._dirty_at = 0.0
        self._steps: dict[str, threading.Event] = {}  # algo id -> its step is running; set once the loop may go on
        self._bak = self.state_file.with_name(self.state_file.name + ".bak")
        self._no_save = False  # a corrupt file couldn't be set aside: never write over it
        self._load()

    @property
    def data(self):
        return self._get_data()

    # ---------------------------------------------------------------- persistence
    def _read_state(self) -> list:
        """algos.json, else its .bak (the copy before the last save). A corrupt file is renamed to
        .corrupt-<n> first, so it is never overwritten."""
        for path in (self.state_file, self._bak):
            if not path.exists():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, list):
                    raise ValueError("not a list of algos")
                if path is self._bak:
                    log.warning("algos: loaded the backup %s", path)
                return data
            except Exception:
                log.exception("could not read %s", path)
                n = 1
                while path.with_name(f"{path.name}.corrupt-{n}").exists():
                    n += 1
                aside = path.with_name(f"{path.name}.corrupt-{n}")
                try:
                    os.replace(path, aside)
                except OSError:
                    try:
                        shutil.copyfile(path, aside)
                    except OSError:
                        log.error("could not set %s aside; algos will not be saved, to keep it", path)
                        self._no_save = True
                        continue
                log.error("algos: %s was unreadable; kept as %s", path, aside)
        return []

    def _load(self) -> None:
        self.algos = self._read_state()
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
                self._log(a, "Server restarted; resumed", "warn", save=False)
            if a.get("sending"):  # what went out is followed as usual, the rest wasn't sent
                a["sending"] = ""
                self._log(a, "The server stopped while orders were going out: check Orders and Positions", "error", save=False)
                a["orders"] = [o for o in a["orders"] if o["status"] != "sending" or o["id"]]
                for o in a["orders"]:
                    if o["status"] == "sending":
                        o["status"] = "sent"
                if a["state"] == "entering":
                    self._mark_unsent(a, "not sent: the server stopped", began=True)

    def _save(self) -> None:
        """Never raises (a locked file must not break order tracking): written to a temp file and swapped in,
        the previous file kept as .bak."""
        if self._no_save:
            return
        with self.lock:
            try:
                out = json.dumps([{k: v for k, v in a.items() if not k.startswith("_")} for a in self.algos], indent=1)
                tmp = self.state_file.with_name(self.state_file.name + ".tmp")
                tmp.write_text(out, encoding="utf-8")
                if self.state_file.exists():
                    os.replace(self.state_file, self._bak)
                os.replace(tmp, self.state_file)
            except Exception as e:
                log.error("could not save %s: %s", self.state_file, e)

    def _log(self, a: dict, msg: str, level: str = "info", save: bool = True, notify: Optional[str] = None) -> None:
        """notify tags what the page should make noise about: condition (a rule was met), order (an order was
        sent), fill (an order filled) or error. Errors are always notified."""
        entry = {"time": datetime.now(IST).strftime("%H:%M:%S"), "msg": msg, "level": level}
        a["log"] = ([entry] + a.get("log", []))[:200]
        log.info("algo %s%s: %s", "[paper] " if self.desk == "paper" else "", a.get("name"), msg)
        try:
            self.hub.event({"type": "algo_log", "desk": self.desk, "id": a["id"], "name": a.get("name"), "entry": entry,
                            "notify": notify or ("error" if level == "error" else None)})
        except Exception:
            log.exception("algo log event")
        if save:
            self._save()

    # ---------------------------------------------------------------- building
    def _clean_legs(self, legs: list[dict], mode: str) -> list[dict]:
        store = self.data.instruments
        out, seen = [], set()
        for l in legs or []:
            atm = clean_atm(store, l["atm"]) if l.get("atm") else None
            if atm and l.get("held"):
                raise AlgoError("a held leg is the contract you hold, not ATM")
            strike = None
            if atm:  # its contract now; it follows the underlying until entry
                inst, strike = self.atm_contract(atm)
            else:
                inst = store.get(_whole(l.get("token") or 0, "leg instrument"))
            if not inst:
                raise AlgoError(f"unknown instrument {l.get('symbol') or l.get('token')}")
            if inst.kind == "IDX" and mode != "watch":
                raise AlgoError(f"{inst.symbol} is an index and can't be traded")
            held = bool(l.get("held"))
            # an ATM leg may be on another leg's contract now: only what it is at entry counts (_settle_atm)
            if (inst.token, held, bool(atm)) in seen:
                raise AlgoError(f"{atm_text(atm) if atm else inst.symbol} is a{' held' if held else ' new'} leg twice; remove one")
            seen.add((inst.token, held, bool(atm)))
            side = str(l.get("side", "BUY")).upper()
            if side not in ("BUY", "SELL"):
                raise AlgoError("leg side must be BUY or SELL")
            lots = _whole(l.get("lots") or 0, f"{inst.symbol}: lots")
            if lots < 1:
                raise AlgoError(f"{inst.symbol}: lots must be at least 1")
            units = lots * inst.lot_size
            if mode == "enter" and atm:
                otype, price, trig = self._atm_order(l, atm_text(atm)), 0.0, 0.0
            elif mode == "enter":
                otype, price, trig = _order_type(l, inst.symbol, getattr(inst, "tick_size", 0) or 0.05)
            else:  # an alert sends nothing
                otype, price, trig = "MARKET", 0.0, 0.0
            out.append({
                "token": inst.token, "symbol": inst.symbol, "exchange": inst.exchange, "kind": inst.kind,
                "lot_size": inst.lot_size, "multiplier": inst.multiplier, "side": side, "lots": lots,
                # the entry order's type (exits are always at market)
                "order_type": otype, "price": price, "trigger_price": trig,
                "qty": units if side == "BUY" else -units,
                "entry_price": None, "exit_price": None, "status": "pending",
                "entry_order": None, "exit_order": None, "exit_tries": 0, "note": "",
                # an existing position (picked from your positions): adopted at Start for P&L; its order is still sent
                # as typed (an alert only follows its P&L)
                "held": held,
                "atm": atm, "atm_strike": strike,
            })
        return out

    @staticmethod
    def _atm_order(x: dict, what: str) -> str:
        """The order type on an ATM leg: its price can't be typed, the contract isn't known yet."""
        otype = str(x.get("order_type") or "MARKET").upper()
        if otype not in ("MARKET", "LIMIT"):
            raise AlgoError(f"{what}: an ATM leg's order is MARKET, or LIMIT at the LTP when it is sent")
        return otype

    def _clean_rules(self, rules: list[dict], mode: str, key: str, legs: list[dict]) -> list[dict]:
        store, out = self.data.instruments, []
        _, label, act, _ = RULE_SETS[key]
        for n, r in enumerate(rules or [], 1):
            what = f"{label.lower()} {n}"
            when = str(r.get("when") or "").strip()
            if not when:
                raise AlgoError(f"{what}: write its condition")
            act = "alert" if mode == "watch" else act
            then = r.get("then") or act
            if then not in (act, *SENDS):
                raise AlgoError(f"{what}: then must be {act}, orders or basket")
            basket = str(r.get("basket") or "") if then == "basket" else ""
            if then == "basket" and not baskets.get(basket):
                raise AlgoError(f"{what}: pick the basket to execute")
            times = _whole(r.get("times") or 1, f"{what}: times")
            if not 1 <= times <= MAX_RULE_TIMES:
                raise AlgoError(f"{what}: it can fire 1 to {MAX_RULE_TIMES} times")
            actions = []
            for x in (r.get("actions") or []) if then == "orders" else []:
                leg = None if x.get("leg") is None else _whole(x["leg"], f"{what}: leg")  # on that leg, whatever its contract
                if leg is not None and not 0 <= leg < len(legs):
                    raise AlgoError(f"{what}: pick the instrument for each order")
                floats = leg is not None and bool(legs[leg].get("atm"))
                if floats and key == "entry_rules":
                    raise AlgoError(f"{what}: an ATM leg's contract is only set at entry; pick another instrument")
                inst = store.get(legs[leg]["token"] if leg is not None else _whole(x.get("token") or 0, f"{what}: instrument"))
                if not inst:
                    raise AlgoError(f"{what}: pick the instrument for each order")
                if inst.kind == "IDX":
                    raise AlgoError(f"{what}: {inst.symbol} is an index and can't be traded")
                side = str(x.get("side") or "").upper()
                if side not in ("BUY", "SELL", "CLOSE"):
                    raise AlgoError(f"{what}: an order must be BUY, SELL or CLOSE")
                qty = 0
                if side != "CLOSE":
                    qty = _whole(x.get("qty") or 0, f"{what}: quantity of {side} {inst.symbol}")
                    if qty <= 0:
                        raise AlgoError(f"{what}: enter the quantity for {side} {inst.symbol}")
                    if qty % inst.lot_size:
                        raise AlgoError(f"{what}: {inst.symbol} trades in lots of {inst.lot_size}; "
                                        f"{qty} isn't a whole number of lots")
                if floats:
                    otype, price, trig = self._atm_order(x, f"{what}: leg {leg + 1}"), 0.0, 0.0
                else:
                    otype, price, trig = _order_type(x, f"{what}: {inst.symbol}", getattr(inst, "tick_size", 0) or 0.05)
                actions.append({"leg": leg if floats else None, "token": inst.token, "symbol": inst.symbol, "exchange": inst.exchange,
                                "lot_size": inst.lot_size, "tick_size": getattr(inst, "tick_size", 0) or 0.05,
                                "side": side, "qty": qty,
                                "order_type": otype, "price": price, "trigger_price": trig})
            if then == "orders" and not actions:
                raise AlgoError(f"{what}: add at least one order")
            out.append({**_rule(when, then), "name": str(r.get("name") or "")[:60], "times": times,
                        "actions": actions, "basket": basket, "stop": bool(r.get("stop")) and then in FIRES})
        return out

    def _clean(self, body: dict, old: Optional[dict] = None) -> dict:
        a = dict(old) if old else {
            "id": uuid.uuid4().hex[:8], "state": "draft", "created": _now(), "legs": [], "log": [],
            "pnl": 0.0, "peak": None, "low": None, "realised": 0.0, "exit_reason": None, "started": None, "ended": None,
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
        if old and mode != a.get("mode"):  # an alert never becomes something that sends orders
            raise AlgoError("an alert can't become an algo, nor an algo an alert")
        product = str(body.get("product") or a.get("product") or "NRML").upper()
        if product not in ("NRML", "MIS", "CNC"):
            raise AlgoError("product must be NRML, MIS or CNC")
        # what its orders and exits go by can't change under it
        busy_legs = any(l["status"] in ("open", "entering", "exiting") for l in a["legs"])
        if old and (a["state"] in ACTIVE or busy_legs):
            if product != a.get("product"):
                raise AlgoError("stop the algo and close its legs before changing its product")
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
                a[key] = self._clean_rules(body[key], mode, key, a["legs"])
                for n in range(MAX_RULE_TIMES):
                    self.ev.reset(f"{a['id']}:{prefix}{n}")
        if mode == "watch":
            a["entry_rules"] = []
        for r in a["rules"]:  # legs changed without the rules
            if any(x.get("leg") is not None and not (x["leg"] < len(a["legs"]) and a["legs"][x["leg"]].get("atm")) for x in r["actions"]):
                raise AlgoError("a rule's order is on an ATM leg that was removed; pick its instrument again")
        return a

    # ---------------------------------------------------------------- ATM legs
    def atm_contract(self, x: dict):
        """(contract, ATM strike) of an ATM leg's definition now; the underlying's price is asked for if it isn't
        streaming yet."""
        chain, und = atm_chain(self.data.instruments, x)
        self.data.subscribe([und.token])
        if self._ltp(und.token) is None:
            try:
                self.data.quotes([und.token])
            except Exception as e:
                log.warning("quote of %s failed: %s", und.symbol, e)
        return atm_pick(x, chain, self._ltp(und.token))

    def _set_contract(self, a: dict, n: int, inst, strike: float) -> None:
        """Leg n is on this contract now, and with it the rule orders on that leg."""
        l = a["legs"][n]
        units = l["lots"] * inst.lot_size
        l.update(token=inst.token, symbol=inst.symbol, exchange=inst.exchange, kind=inst.kind, lot_size=inst.lot_size,
                 multiplier=inst.multiplier, qty=units if l["side"] == "BUY" else -units, atm_strike=strike)
        for key, (prefix, _, _, _) in RULE_SETS.items():
            for k, r in enumerate(a[key]):
                for x in r["actions"]:
                    if x.get("leg") == n:
                        x.update(token=inst.token, symbol=inst.symbol, exchange=inst.exchange, lot_size=inst.lot_size,
                                 tick_size=getattr(inst, "tick_size", 0) or 0.05)
                if re.search(r"\bLEG\s*\(", r["when"], re.I):  # a crossing of one contract's price to another's isn't one
                    self.ev.reset(f"{a['id']}:{prefix}{k}")

    def _follow_atm(self, a: dict) -> None:
        """Until entry, ATM legs follow the underlying (streamed prices only; without one they stay as they are)."""
        if a.get("_busy") or a["state"] not in ("draft", "waiting", "stopped", "done"):
            return
        for n, l in enumerate(a["legs"]):
            if not l.get("atm") or l["status"] != "pending":
                continue
            try:
                chain, und = atm_chain(self.data.instruments, l["atm"])
                self.data.subscribe([und.token])
                inst, strike = atm_pick(l["atm"], chain, self._ltp(und.token))
            except AlgoError:
                continue
            if inst.token != l["token"] or strike != l.get("atm_strike"):
                self._set_contract(a, n, inst, strike)
                self.data.subscribe([inst.token])

    def _ltp_now(self, a: dict, tokens: list[int]) -> dict[int, float]:
        """LTPs to send orders by: a tick of the last seconds, else a quote asked for now (without holding the
        engine lock), else the last tick if it is streamed and the feed is up. A token without one is left out."""
        streamed = {t for t in tokens if self.data.is_streaming(t)}
        self.data.subscribe(tokens)
        tick = lambda t: self.hub.latest.get(t) or {}
        old = [t for t in dict.fromkeys(tokens) if _now() - tick(t).get("ts", 0) > FRESH_SECONDS]
        got = {}
        if old:
            gen = a.get("_gen", 0)
            a["_busy"] = True
            self.lock.release()
            try:
                got = self.data.quotes(old) or {}
            except Exception as e:
                log.warning("quotes at entry failed: %s", e)
            finally:
                self.lock.acquire()
                a["_busy"] = False
            if a.get("_gen", 0) != gen:
                a["_stale"] = True
            self._check(a)
        out = {}
        for t in tokens:
            p = (got.get(t) or {}).get("ltp") if t in old else None
            if not p and (t not in old or (t in streamed and not self.data.feed_down_since)):
                p = tick(t).get("ltp")
            if p:
                out[t] = float(p)
        return out

    def _settle_atm(self, a: dict) -> bool:
        """Right before entry: every ATM leg's contract with the underlying where it is now, and its LIMIT price.
        False (nothing sent, the algo stopped) if one can't be worked out."""
        todo = [(n, l) for n, l in enumerate(a["legs"]) if l.get("atm") and l["status"] == "pending"]
        if not todo:
            return True
        try:
            chains = {n: atm_chain(self.data.instruments, l["atm"]) for n, l in todo}
            spot = self._ltp_now(a, [und.token for _, und in chains.values()])
            for n, l in todo:
                chain, und = chains[n]
                inst, strike = atm_pick(l["atm"], chain, spot.get(und.token))
                self._set_contract(a, n, inst, strike)
                self._log(a, f"Leg {n + 1}: {atm_text(l['atm'])} is {inst.symbol} ({und.symbol} at {spot[und.token]:,.2f})", save=False)
            new = [l["symbol"] for l in a["legs"] if not l.get("held")]
            twice = next((s for s in new if new.count(s) > 1), None)
            if twice:
                raise AlgoError(f"{twice} came out as two legs")
            ltp = self._ltp_now(a, [l["token"] for _, l in todo])  # MARKET too: the paper broker fills at the LTP
            for _, l in todo:
                if l["order_type"] == "LIMIT":
                    l["price"] = self._limit_at(l, l["side"], ltp)
        except AlgoError as e:
            self._set_stopped(a, f"Entry not sent: {e}. Algo stopped", "error")
            return False
        return True

    def _limit_at(self, x: dict, side: str, ltp: dict[int, float]) -> float:
        inst = self.data.instruments.get(x["token"])
        p = _to_tick(ltp.get(x["token"]) or 0, getattr(inst, "tick_size", 0) or 0.05, side)
        if p <= 0:
            raise AlgoError(f"no price for {x['symbol']}, for its LIMIT order")
        return p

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
            if old.get("_busy"):
                raise AlgoError(BUSY)
            if old["state"] in ("entering", "exiting"):
                raise AlgoError("wait for the pending orders to finish before editing")
            new = self._clean(body, old)
            # the same dict, edited: nothing holding it (the engine's step) is left with a stale copy
            old.clear()
            old.update(new)
            self._halt(old)
            self._log(old, "Settings updated")
            return self.view(old)

    def delete(self, algo_id: str) -> None:
        with self.lock:
            a = self.get(algo_id)
            if a.get("_busy"):
                raise AlgoError(BUSY)
            if a["state"] in ACTIVE:
                raise AlgoError("stop the algo before deleting it")
            self._halt(a)
            self.algos.remove(a)
            self._save()

    @staticmethod
    def _halt(a: dict) -> None:
        """A new generation: a step that was already sending for this algo sends nothing more (see _send)."""
        a["_gen"] = a.get("_gen", 0) + 1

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
                self.ev.algo_vars[key] = {"pnl": pnl, "peak": pnl, "legs": self._leg_refs(legs if legs is not None else a["legs"])}
            res = self.ev.test(expr, f"{key}:test")
            if res["ok"]:  # every formula here is a rule: TRUE or FALSE, as the engine reads it
                try:
                    res["value"] = rule_bool(res["value"])
                except ExprError as e:
                    res = {"ok": False, "error": e.code, "message": e.message}
            return res

    def _preview_pnl(self, legs: list, mode: str) -> Optional[float]:
        """ALGOPNL() if the algo started now: held legs count the broker's P&L column for their contracts (as
        adopted at Start); new trades and an alert's other legs start at 0."""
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
            if a.get("_busy"):
                raise AlgoError(BUSY)
            saved = copy.deepcopy({k: a.get(k) for k in ("legs", "rules", "pnl", "peak", "low", "realised", "state", "orders")})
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
                raise AlgoError("add a rule")
            if not a["legs"] and any(re.search(r"\bALGO(PNL|PEAK)\b", r["when"], re.I) for r in xrs):
                raise AlgoError("ALGOPNL() and ALGOPEAK() are the P&L of the alert's legs: add legs, or use PNL() for your positions")
        elif not a["legs"] and not any(r["then"] in SENDS for r in ers + xrs):
            raise AlgoError("add legs, or a rule that sends orders or executes a basket")
        open_legs = [l for l in a["legs"] if l["status"] == "open"]
        # resume only if it had entered; an algo stopped while waiting starts over
        entered = any(l.get("entry_order") or l.get("adjust_order") for l in a["legs"])
        resuming = a["mode"] == "enter" and a["state"] == "stopped" and open_legs and entered
        if not resuming:  # ATM legs: from the last run's contract back to ATM now
            for n, l in enumerate(a["legs"]):
                if l.get("atm"):
                    self._set_contract(a, n, *self.atm_contract(l["atm"]))
        self._set_vars(a)
        for key, (_, label, _, _) in RULE_SETS.items():  # a mistake in a formula is refused now, not found later
            for n, r in enumerate(a[key]):
                if r["then"] == "basket" and not baskets.get(r["basket"]):
                    raise AlgoError(f"{label.lower()} {n + 1}: its basket was deleted; pick another")
                try:
                    rule_bool(self.ev.evaluate(r["when"], f"{a['id']}:check"))
                except ExprError as e:
                    if e.code != LOADING:
                        raise AlgoError(f"{label.lower()} {n + 1}: {e.code} {e.message}")
        if not resuming:  # a fresh run: every rule may fire again
            for key, (prefix, _, _, _) in RULE_SETS.items():
                for n, r in enumerate(a[key]):
                    r.update(fired=0, armed=True, now=None, error=None)
                    self.ev.reset(f"{a['id']}:{prefix}{n}")
            a["orders"] = []
        if a["mode"] == "watch":
            self._watch_legs(a)
            first = a["pnl"] if self._pnl_complete(a) is not None else None
            a.update(state="running", peak=first, low=first)
        elif resuming:
            self._refuse_if_exit_met(a)
            a["state"] = "running"
            if a["peak"] is None:
                a["peak"] = a["pnl"]
            if a.get("low") is None:
                a["low"] = a["pnl"]
        else:
            held = [l for l in a["legs"] if l.get("held")]
            for l in a["legs"]:
                # back to the leg as defined (an earlier run may have changed it with an order)
                l["qty"] = (1 if l["side"] == "BUY" else -1) * l["lots"] * l["lot_size"]
                l.update(status="pending", entry_price=None, exit_price=None, entry_order=None,
                         exit_order=None, exit_tries=0, note="", adjust=0, adjust_order=None,
                         adjusting=False, adjusted=False, adjust_failed=False, booked=0.0, adopted=False,
                         product=a["product"], unsent=False, exit_wait=False, part_sent=False)
                l.pop("exit_qty", None)
            a.update(state="waiting", pnl=0.0, peak=None, low=None, realised=0.0, exit_reason=None)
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
            how = "checking its rules"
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
        """Works in every active state, even mid-send: its unfilled orders are cancelled (entry, rule and, while
        exiting, exit orders), nothing more is sent, and open legs are left as they are."""
        with self.lock:
            a = self.get(algo_id)
            if a["state"] not in ACTIVE:
                raise AlgoError("not running")
            self._halt(a)
            if a["mode"] == "watch":
                self._finish(a, "stopped", state="stopped")
                return self.view(a)
            self._set_stopped(a, "Stopped. Open legs are left as they are", exits=True)
            return self.view(a)

    def _set_stopped(self, a: dict, msg: str, level: str = "info", exits: bool = False) -> None:
        self._cancel_pending(a, exits=exits)
        if not a.get("_busy"):  # else its step does, once what it is sending is settled (_abandoned)
            self._mark_unsent(a, "not sent: the algo stopped")
        a["state"] = "stopped"
        a.pop("_exit_pending", None)
        if not a.get("_busy") and any(l["status"] in ("entering", "exiting") for l in a["legs"]):
            self._orders_at = 0  # one last read: fills that beat the cancels show as open legs
            self._track(a)
        self._log(a, msg, level)

    def _mark_unsent(self, a: dict, why: str, began: bool = False) -> None:
        """Once entry began, legs whose order was never sent say so (a fresh Start sends them again)."""
        if not began and not any(l.get("entry_order") or l.get("adjust_order") or l.get("unsent") for l in a["legs"]):
            return
        for l in a["legs"]:
            if l["status"] == "pending":
                l.update(status="unsent", note=why)
            elif l["status"] == "open" and l.get("adjust") and not (l.get("adjust_order") or l.get("adjusted")
                                                                   or l.get("adjust_failed")):
                l.update(unsent=True, note=why)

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
                if a.get("_busy"):  # the rules would act twice: once in that step, once here
                    raise AlgoError(BUSY)
                if which is None and len(opts) == 1:
                    which = opts[0]
                if which not in opts:
                    raise AlgoError("choose which rules to set TRUE: " + " or ".join(opts))
                a["_stale"] = False
                try:
                    self._force(a, which)
                except _Abandon:
                    self._abandoned(a)
            return self.view(a)

    def _force(self, a: dict, which: str) -> None:
        """Square off by the rules: every entry (or exit) rule is TRUE now, once: they act as they would."""
        if which == "entry":
            self._log(a, "Square off: entry rules set TRUE", "warn")
            res = self._fire(a, "entry_rules", [True] * len(a["entry_rules"]), force=True)
            if res and res.startswith("stop: "):
                self._set_stopped(a, f"{res[6:]}. Open legs are left as they are")
                return
            self._log(a, "Entry: square off" + ("; placing the legs' orders" if a["legs"] else ""))
            a["state"] = "entering"
            self._do_entry(a)
            self._orders_at = 0
            return
        self._log(a, "Square off: exit rules set TRUE", "warn")
        if a["state"] == "waiting":  # no longer waits for entry: what it holds now is what the exit rules act on
            pnl = self._pnl(a)
            a.update(state="running", pnl=pnl, peak=pnl, low=pnl)
        res = self._fire(a, "rules", [True] * len(a["rules"]), force=True)
        if res and res.startswith("stop: "):
            self._set_stopped(a, f"{res[6:]}. Open legs are left as they are")
        elif res and res.startswith("exit: "):
            if any(l["status"] == "open" for l in a["legs"]):
                self._go_exiting(a, res[6:], f"Exit: {res[6:]}")
            else:
                a["exit_reason"] = res[6:]
                self._finish(a, res[6:])

    def _square_off(self, a: dict, why: str, include_left: bool = False) -> None:
        if a["state"] == "exiting":
            raise AlgoError("already squaring off")
        entering = a["state"] == "entering"
        left = [l for l in a["legs"] if l["status"] == "left"] if include_left and a["mode"] == "enter" else []
        if not entering and not left and not any(l["status"] == "open" for l in a["legs"]):
            raise AlgoError("no open legs to square off")
        for l in left:
            l.update(status="open", note="")
        self._halt(a)  # a step sending entry or rule orders right now sends nothing more
        # while entering: the unfilled entry orders are cancelled; whatever filled (now or before the cancel
        # lands) is exited by the exiting step
        self._go_exiting(a, why, "Square off requested" + ("; exiting whatever filled" if entering else ""))

    def _go_exiting(self, a: dict, why: str, msg: str, notify: Optional[str] = None) -> None:
        """Exit every open leg at market (next step). Its unfilled entry and rule orders are cancelled first."""
        self._cancel_pending(a)
        if not a.get("_busy"):
            self._mark_unsent(a, "not sent: the algo exited")
        a.pop("_late_at", None)
        a.update(state="exiting", _exit_pending=True, exit_reason=why)
        self._log(a, msg, "warn", notify=notify)

    def _cancel_pending(self, a: dict, exits: bool = False) -> int:
        """Cancel this algo's orders that haven't filled: entry orders, rule orders (not those of a rule that
        stopped the algo: they are its last word) and, with exits, exit orders. Logs them; returns how many."""
        todo = []
        for l in a["legs"]:
            if l["status"] == "entering":
                adj = l.get("adjusting")
                todo.append((l.get("adjust_order") if adj else l.get("entry_order"),
                             f"{'order on held' if adj else 'entry'} {l['symbol']}", None))
            elif exits and l["status"] == "exiting":
                todo.append((l.get("exit_order"), f"exit {l['symbol']}", None))
        for o in a.get("orders") or []:
            if o["status"] == "sent" and not o.get("keep"):
                todo.append((o["id"], f"{o['side']} {o['qty']} {o['symbol']} ({o['rule']})", o))
        done, names = a.setdefault("_cancelled", set()), []
        for ref, what, o in todo:
            gone = True  # every slice cancelled now: a rule order is then marked cancelled
            for oid in _ids(ref):  # each slice of an order above the freeze quantity
                known = self._orders.get(oid)
                if oid in done or (known and str(known.get("status", "")).upper() in FILLED + FAILED):
                    gone = gone and oid in done
                    continue  # already final at the last read: nothing to cancel (a fill is tracked as usual)
                try:
                    self._get_broker().cancel_order(oid)
                    done.add(oid)
                    names.append(f"{what} · order {oid}")
                except Exception as e:  # filled meanwhile (or the broker refused): the fill is tracked as usual
                    gone = False
                    self._log(a, f"Could not cancel order {oid} ({what}): {getattr(e, 'detail', None) or e}", "warn", save=False)
            if o is not None and gone and _ids(ref):
                o["status"] = "cancelled"
        if names:
            self._log(a, f"Cancelled {len(names)} unfilled order(s): {'; '.join(names)}", "warn", save=False)
        self._orders_at = 0
        return len(names)

    # ---------------------------------------------------------------- positions and P&L
    def _adopt_positions(self, a: dict, legs: list[dict]) -> None:
        """Held legs: whatever you hold is adopted (its P&L counts), and the leg's side and quantity are sent at
        entry exactly as typed (adjust, signed units). Not held at all -> ordered like a new trade."""
        try:  # never adopt from a stale list
            pos = self.ev.positions(max_age=0, strict=True)
        except Exception as e:
            raise AlgoError(f"could not read your positions, so held legs can't be adopted: {getattr(e, 'detail', None) or e}")
        for l in legs:
            rows = [p for p in pos if int(p.get("qty") or 0)
                    and ((p.get("token") and int(p["token"]) == l["token"]) or p.get("symbol") == l["symbol"])]
            want = l["qty"]
            if not rows:
                l["note"] = "not held at Start: ordered at entry like a new trade"
                continue  # stays pending, in the algo's product
            # held in several products (MIS and NRML): the algo's product, else the largest
            own = order_product(l["exchange"], a["product"])
            p = _pick_row(rows, own)
            prod = str(p.get("product") or own).upper()
            if len(rows) > 1:
                self._log(a, f"{l['symbol']} is held in " + ", ".join(f"{r.get('product')} {int(r['qty']):+d}" for r in rows)
                          + f"; adopted the {prod} position", "warn", save=False)
            # adopted: its P&L is the broker's P&L column for the contract (_broker_pnl), live; its orders and
            # exit go in the product it is held in
            l.update(qty=int(p["qty"]), entry_price=float(p["avg_price"]), status="open", adjust=want, adopted=True,
                     product=prod)
        a["realised"] = 0.0
        a["pnl"] = self._pnl(a)
        a["peak"] = a["low"] = None

    def _watch_legs(self, a: dict) -> None:
        """An alert's legs, to follow their P&L: a position you hold as on Kite's Positions page, any other from
        its price now (filled in once a price arrives)."""
        self.data.subscribe([l["token"] for l in a["legs"]])
        for l in a["legs"]:
            l["qty"] = (1 if l["side"] == "BUY" else -1) * l["lots"] * l["lot_size"]
            l.update(status="open", entry_price=self._ltp(l["token"]), exit_price=None, entry_order=None,
                     exit_order=None, exit_tries=0, note="", adopted=False, adjust=0, booked=0.0)
            l.pop("exit_qty", None)
            l.pop("final_pnl", None)
        a.update(realised=0.0, exit_reason=None, peak=None, low=None)
        held = [l for l in a["legs"] if l.get("held")]
        if held:
            self._adopt_positions(a, held)
            for l in held:  # nothing is ordered
                l.update(adjust=0, note="" if l["adopted"] else "not held at Start: counted from its price then")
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
        pnl = self._pnl(a, max_age=0)
        self._mark_low(a, pnl)
        return pnl

    @staticmethod
    def _mark_low(a: dict, pnl: Optional[float]) -> None:
        """The page's Max loss: the lowest P&L since entry, the exit's fills included."""
        if pnl is not None and a.get("low") is not None:
            a["low"] = min(a["low"], pnl)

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
        self.ev.algo_vars[a["id"]] = {"pnl": pnl, "peak": None if pnl is None else max(pnl, peak) if peak is not None else pnl,
                                      "legs": self._leg_refs(a["legs"])}

    def _leg_refs(self, legs: list) -> list[Optional[str]]:
        """What LEG(1), LEG(2) ... are: each leg's contract now."""
        insts = [self.data.instruments.get(int(l.get("token") or 0)) for l in legs]
        return [f"{i.exchange}:{i.symbol}" if i else None for i in insts]

    # ---------------------------------------------------------------- rules
    def _rule_value(self, a: dict, key: str, n: int, r: dict, dry: bool = False) -> Optional[bool]:
        """A rule's own condition now: True / False, or None while it can't be worked out (reason in r['error']).
        A result that isn't TRUE / FALSE (a number) is an error, never "non-zero is TRUE"."""
        prefix, label, _, _ = RULE_SETS[key]
        try:
            v = rule_bool(self.ev.evaluate(r["when"], f"{a['id']}:{'check' if dry else ''}{prefix}{n}"))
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

    def _exit_hit(self, a: dict) -> Optional[str]:
        """While entering: why a rule that exits is TRUE now, else None (order / basket rules wait for entry)."""
        if not any(r["then"] == "exit" for r in a["rules"]):
            return None
        vals = self._rule_values(a, "rules")
        every = a.get("exit_join") == "and" and len(a["rules"]) > 1
        for n, (r, v) in enumerate(zip(a["rules"], vals)):
            if v and r["then"] == "exit":
                return f"all {len(vals)} exit rules are TRUE" if every else f"Exit rule {n + 1} is TRUE: {r['when']}"
        return None

    def _fire(self, a: dict, key: str, vals: list[Optional[bool]], force: bool = False) -> Optional[str]:
        """Act on the rules that are TRUE: send their orders / baskets (armed ones, up to N times). Returns
        "stop: <why>" to stop the algo, or "<enter|exit>: <why>" when a rule that enters / exits is TRUE.
        force (Square off): every rule is TRUE now and fires once more, armed or not, even past N times."""
        _, rule_label, act, join = RULE_SETS[key]
        if a["mode"] == "watch":
            return self._alert(a, vals)
        every = a.get(join) == "and" and len(a[key]) > 1
        hit = None
        exits = any(v and r["then"] == act for r, v in zip(a[key], vals))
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
            self._log(a, f"{label} set TRUE by square off{times}" if force else f"{label} is TRUE: {r['when']}{times}",
                      "warn", notify="condition")
            self._send_rule(a, r, label, watch=act == "exit" and not (force or exits or r.get("stop")))
            self._check(a)
            why = a.pop("_exit_why", None)
            if why:
                return f"exit: {why}"
            if r.get("stop"):
                return f"stop: {label} stops the algo"
        return hit

    def _alert(self, a: dict, vals: list[Optional[bool]]) -> Optional[str]:
        """An alert's rules that are TRUE: one notification each, or one for all when they are joined by AND.
        Never sends an order. Returns "stop: <why>" when a rule that ends the alert fired."""
        every = a.get("exit_join") == "and" and len(a["rules"]) > 1
        fired = []
        for n, (r, v) in enumerate(zip(a["rules"], vals)):
            if r["fired"] >= r["times"] or v is None:
                continue
            if not v:
                r["armed"] = True  # FALSE again: it may notify again, if it has times left
            elif r["armed"]:
                r["armed"] = False
                r["fired"] += 1
                fired.append((n, r))
        if not fired:
            return None
        texts = []
        for n, r in fired:
            label = f"Rule {n + 1}" + (f" ({r['name']})" if r.get("name") else "")
            times = f" (time {r['fired']} of {r['times']})" if r["times"] > 1 else ""
            names = f". Not sent: {self._names_orders(r)}" if r["then"] in SENDS else ""
            texts.append((label if every else f"{label} is TRUE") + f": {r['when']}{times}{names}")
        for t in [f"All {len(a['rules'])} rules are TRUE. " + "; ".join(texts)] if every else texts:
            self._log(a, t, "alert", notify="condition")
        return "stop: the alert has fired" if any(r.get("stop") for _, r in fired) else None

    def _send_rule(self, a: dict, r: dict, label: str, watch: bool = False) -> None:
        """A TRUE rule's orders or basket, as one batch. A basket with an item no longer listed sends nothing. watch: a
        rule that exits, TRUE meanwhile, ends it.
        Product: a basket's item its own; an order on one of the legs that leg's; any other order the algo's."""
        actions = r["actions"] if r["then"] == "orders" else self._basket_actions(a, r, label)
        if not actions:
            return
        todo, pos = [], None
        for x in actions:
            leg = self._leg_for(a, x["token"])
            prod = (self._prod(a, leg) if leg is not None and r["then"] == "orders"
                    else self._prod(a, x))
            side, qty = x["side"], x["qty"]
            if side == "CLOSE":  # whatever is held of it now (in that product)
                if pos is None:
                    try:
                        pos = self.ev.positions(max_age=0, strict=True)
                    except Exception as e:
                        self._log(a, f"{label}: could not read positions ({getattr(e, 'detail', None) or e}); "
                                     "none of its orders sent", "error")
                        return
                rows = [p for p in pos if p.get("token") and int(p["token"]) == x["token"] and int(p.get("qty") or 0)]
                if leg is None and rows:  # not a leg: the row in the algo's product, else the largest
                    prod = str(_pick_row(rows, prod).get("product") or prod).upper()
                held = sum(int(p["qty"]) for p in rows if str(p.get("product") or prod).upper() == prod)
                if not held:
                    self._log(a, f"{label}: no open {prod} position in {x['symbol']} to close; skipped", "warn")
                    continue
                side, qty = ("SELL" if held > 0 else "BUY"), abs(held)
            # it updates the leg when it fills only if it is in the leg's product (else it isn't that position)
            link = leg if leg is not None and leg["status"] == "open" and self._prod(a, leg) == prod else None
            todo.append(({**x, "product": prod}, side, qty, link))
        if not todo:
            return
        orders, rows = [], []
        for x, side, qty, link in todo:
            at_ltp = x.get("leg") is not None and x["order_type"] == "LIMIT"  # on an ATM leg: at the LTP as it is sent
            if at_ltp:
                try:
                    x["price"] = self._limit_at(x, side, self._ltp_now(a, [x["token"]]))
                except AlgoError as e:
                    self._log(a, f"{label}: nothing sent: {e}", "error")
                    return
            orders.append(self._order_out(x, side, qty, x["product"], at_ltp))
            rows.append({"id": [], "rule": label, "side": side, "qty": qty, "symbol": x["symbol"], "token": x["token"],
                         "product": x["product"], "leg": next((k for k, l in enumerate(a["legs"]) if l is link), None),
                         "status": "sending", "keep": bool(r.get("stop"))})  # a stopping rule's orders aren't cancelled
        a["orders"] = (a.get("orders") or [])[-200 + len(rows):] + rows

        def changed(now: list[dict]) -> None:
            for o, x in zip(rows, now):
                o["id"] = x["order_ids"]
        res = self._together(a, orders, label, watch, changed)
        gone = []
        for (x, side, qty, link), o, got in zip(todo, rows, res["rows"] or [None] * len(rows)):
            ids = got["order_ids"] if got else []
            if not ids and not (got and got["left"]):
                gone.append(o)
            elif res["outcome"] == "placed" or got["status"] == "unknown":
                o.update(id=ids, qty=got["sent"], status="sent")  # followed until it fills (_track_rule_orders)
            else:
                sign = 1 if side == "BUY" else -1
                o.update(id=ids, qty=got["left"] or qty, price=got["avg_price"],
                         status="filled" if got["left"] else "reversed" if got["reversed"] else "cancelled")
                if link is not None and link["entry_price"] is not None:
                    self._book(a, link, self._round_trip(got, sign, link))
                    if got["left"] and link["status"] == "open":
                        self._apply_delta(a, link, float(got["avg_price"] or self._ltp(x["token"]) or 0), sign * got["left"])
        a["orders"] = [o for o in a["orders"] if not any(o is g for g in gone)]

    def _order_out(self, x: dict, side: str, qty: int, product: str, at_ltp: bool) -> dict:
        """One order of a batch. at_ltp: its LIMIT is worked out again as it is sent (streamed price; else as it was)."""
        def reprice() -> Optional[float]:
            tick = self.hub.latest.get(x["token"]) or {}
            if _now() - tick.get("ts", 0) > FRESH_SECONDS:
                return None
            try:
                return self._limit_at(x, side, {x["token"]: tick.get("ltp")})
            except AlgoError:
                return None
        return {"token": x["token"], "side": side, "qty": qty, "order_type": x.get("order_type") or "MARKET",
                "price": float(x.get("price") or 0), "trigger_price": float(x.get("trigger_price") or 0),
                "product": product, "reprice": reprice if at_ltp else None}

    @staticmethod
    def _round_trip(got: dict, sign: int, l: dict) -> float:
        """The P&L of what a batch filled and reversed."""
        if not got["reversed"] or not got["avg_price"] or not got["reversed_price"]:
            return 0.0
        return (got["reversed_price"] - got["avg_price"]) * got["reversed"] * sign * l.get("multiplier", 1)

    def _together(self, a: dict, orders: list[dict], what: str, watch: bool, changed: Callable) -> dict:
        """Send these orders as one batch, without holding the engine lock: its result, "refused" if nothing could be
        sent. Stop / Square off end it, and with watch an exit rule that becomes TRUE (then in _exit_why)."""
        self._check(a)
        gen, at = a.get("_gen", 0), [_now()]
        a.update(_busy=True, sending=what, _exit_why=None)
        self._save()
        step = self._steps.get(a["id"])
        if step:  # the loop goes on with the other algos
            a["_detached"] = True
            step.set()

        def go() -> bool:
            if a.get("_gen", 0) != gen or a["_exit_why"]:
                return False
            if watch and _now() - at[0] >= self.interval:
                at[0] = _now()
                with self.lock:
                    if a["state"] == "running":
                        self._mark_pnl(a)
                    a["_exit_why"] = self._exit_hit(a)
            return a.get("_gen", 0) == gen and not a["_exit_why"]

        def say(msg: str, level: str = "info", kind: Optional[str] = None) -> None:
            with self.lock:
                self._log(a, f"{what}: {msg}", level, notify=kind)

        def on_change(rows: list[dict]) -> None:
            with self.lock:
                changed(rows)
                self._save()

        self.lock.release()
        try:
            res = self._batch(orders, go=go, say=say, changed=on_change)
        except Exception as e:
            if not isinstance(e, NothingSent):
                log.exception("batch of %s", a.get("name"))
            res = {"outcome": "refused", "why": getattr(e, "detail", None) or str(e), "rows": []}
        finally:
            self.lock.acquire()
            a.update(_busy=False, sending="")
        if a.get("_gen", 0) != gen:
            a["_stale"] = True
        if res["outcome"] == "refused":
            self._log(a, f"{what}: nothing sent: {res['why']}", "error")
        self._orders_at = 0
        return res

    def _leg_for(self, a: dict, token: int) -> Optional[dict]:
        """The algo's leg on this contract: an open one first."""
        legs = [l for l in a["legs"] if l["token"] == token]
        return next((l for l in legs if l["status"] == "open"), legs[0] if legs else None)

    @staticmethod
    def _prod(a: dict, l: dict) -> str:
        """The product its orders go in, so also the one its position is in (a stock in an NRML algo: CNC)."""
        return order_product(l["exchange"], l.get("product") or a["product"])

    def _names_orders(self, r: dict) -> str:
        """What a rule's orders / basket are, in words, for an alert."""
        if r["then"] == "orders":
            return ", ".join((f"close {x['symbol']}" if x["side"] == "CLOSE" else f"{x['side']} {x['qty']} {x['symbol']}")
                                        + _type_text(x) for x in r["actions"])
        b = baskets.get(r.get("basket") or "")
        if not b:
            return "a basket that was deleted"
        name = lambda k: getattr(self.data.instruments.by_key.get(k), "symbol", None) or k
        items = [f"{it['side']} {it['qty']} {name(it['key'])}" for it in sorted(b["items"], key=lambda x: x["side"] != "BUY")]
        return f"basket {b['name']}: " + (", ".join(items) or "no orders")

    @staticmethod
    def _sends_left(rules: list[dict]) -> bool:
        return any(r["then"] in FIRES and r["fired"] < r["times"] for r in rules)

    @staticmethod
    def _orders_pending(a: dict) -> bool:
        return any(o["status"] == "sent" for o in a.get("orders") or [])

    def _basket_actions(self, a: dict, r: dict, label: str) -> list[dict]:
        """The orders of a rule's basket as it is now (buys first), as rule actions with their own order details.
        All or nothing: if any of its instruments is no longer listed, none is sent."""
        b = baskets.get(r.get("basket") or "")
        if not b:
            self._log(a, f"{label}: its basket was deleted; nothing sent", "error")
            return []
        gone = [it["key"] for it in b["items"] if not self.data.instruments.by_key.get(it["key"])]
        if gone:
            self._log(a, f"{label}: basket {b['name']} not sent: {', '.join(gone)} not listed any more", "error")
            return []
        self._log(a, f"{label}: executing basket {b['name']} ({len(b['items'])} order(s))")
        out = []
        for it in sorted(b["items"], key=lambda x: x["side"] != "BUY"):
            inst = self.data.instruments.by_key.get(it["key"])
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
            l = a["legs"][o["leg"]] if o.get("leg") is not None and o["leg"] < len(a["legs"]) else None
            if l is not None and l["status"] == "exiting":
                continue  # counted once that exit is done: what it closes is the leg without this order
            st, b = self._group(a, o["id"], f"{o['side']} {o['qty']} {o['symbol']} ({o['rule']})")
            # the slices of an order above the freeze quantity that filled, when another failed
            part = int(b.get("filled_qty") or 0) if st in FAILED or st == MISSING else 0
            if st in FILLED or part:
                if part:
                    o.update(status=st.lower(), filled=part)
                    self._log(a, f"Order {st} for {o['side']} {o['qty']} {o['symbol']} ({o['rule']}): {b.get('message', '')}; "
                                 f"{part} of {o['qty']} filled", "error")
                else:
                    o["status"] = "filled"
                o["price"] = float(b.get("avg_price") or self._ltp(o.get("token") or 0) or 0)
                q = part or o["qty"]
                if l is not None and l["status"] == "closed" and a["state"] == "exiting":
                    self._reopen(a, l, o["price"], q if o["side"] == "BUY" else -q)
                elif l is not None and l["status"] == "open" and l["entry_price"] is not None:
                    self._apply_delta(a, l, o["price"], q if o["side"] == "BUY" else -q)
                elif not part:
                    self._log(a, f"Filled: {o['side']} {o['qty']} {o['symbol']} @ {o['price']:.2f} ({o['rule']})", notify="fill")
            elif st in FAILED or st == MISSING:
                o["status"] = st.lower()
                self._log(a, f"Order {st} for {o['side']} {o['qty']} {o['symbol']} ({o['rule']}): {b.get('message', '')}", "error")

    def _reopen(self, a: dict, l: dict, fill: float, d: int) -> None:
        """A rule's order filled after its leg was exited: those units are the leg now, and are exited too."""
        if l.get("exit_price") is not None and l["entry_price"] is not None:  # already in realised; kept in the leg's P&L
            l["booked"] = l.get("booked", 0.0) + ((l["exit_price"] - l["entry_price"]) * l.get("exit_qty", l["qty"])
                                                  * l.get("multiplier", 1))
        l.pop("exit_qty", None)
        l.update(status="open", qty=d, entry_price=fill, exit_price=None, exit_order=None, exit_tries=0, exit_wait=False, note="")
        self._log(a, f"Order filled: {'BUY' if d > 0 else 'SELL'} {abs(d)} {l['symbol']} @ {fill:.2f}, after its exit", "warn",
                  notify="fill")

    def _late_orders(self, a: dict) -> bool:
        """Whether to wait, before an exit counts as done, for a rule's order on a leg that may still fill (its
        cancel didn't go through). It is cancelled again; after LATE_WAIT seconds the algo ends with a warning."""
        late = [o for o in a.get("orders") or [] if o["status"] == "sent" and o.get("leg") is not None and not o.get("keep")]
        if not late:
            return False
        if "_late_at" not in a:
            a["_late_at"] = _now()
            self._cancel_pending(a)
            return True
        if _now() - a["_late_at"] < LATE_WAIT:
            return True
        self._log(a, "Could not confirm these orders are filled or cancelled; check them at the broker: "
                     + "; ".join(f"{o['side']} {o['qty']} {o['symbol']} · {_ids_text(o['id'])}" for o in late), "error")
        return False

    # ---------------------------------------------------------------- orders
    def _refresh_orders(self, force: bool = False) -> None:
        if not force and _now() - self._orders_at < 1.5:
            return
        try:
            book = {str(o["id"]): o for o in self._get_broker().orders()}
        except Exception as e:
            log.warning("order refresh: %s", e)
        else:
            self._orders = book
            for oid in list(self._misses):  # a read that worked: found, or missing once more
                if oid in book or self._misses[oid] > 100:
                    del self._misses[oid]
                else:
                    self._misses[oid] += 1
        self._orders_at = _now()

    def _order(self, oid) -> tuple[str, dict]:
        """An order's status (upper case) and row in the last order book read. MISSING once it was absent from
        MISS_READS reads in a row (an id from another day, or lost): the caller treats it as failed."""
        oid = str(oid)
        o = self._orders.get(oid)
        if o:
            self._misses.pop(oid, None)
            return str(o.get("status", "")).upper(), o
        if self._misses.setdefault(oid, 1) >= MISS_READS:
            del self._misses[oid]
            return MISSING, {"message": "order not found at broker"}
        return "", {}

    def _open_at_broker(self, ref) -> bool:
        """Whether an order (any of its slices) may still fill, from the last read (no side effects): unknown
        counts as open."""
        for oid in _ids(ref):
            o = self._orders.get(oid)
            if o:
                st = str(o.get("status", "")).upper()
                if st not in FILLED and st not in FAILED:
                    return True
            elif self._misses.get(oid, 0) < MISS_READS and oid not in self._gone:
                return True
        return False

    def _group(self, a: dict, ref, what: str) -> tuple[str, dict]:
        """Status of an order kept as a list of ids (the slices of one order; a list of one when not sliced), as
        _order gives for one id. COMPLETE once every slice is, with avg_price weighted by quantity and
        filled_qty. If a slice failed (or went missing), the slices still open are cancelled (logged) and, once
        none is open, the failed status is returned with what did fill (filled_qty, avg_price). A single id (state
        saved before slicing) is just _order, as before (a part fill of a failed order isn't counted)."""
        if not isinstance(ref, (list, tuple)):
            st, o = self._order(ref)
            return st, {k: v for k, v in o.items() if k != "filled_qty"}
        rows = []
        for oid in _ids(ref):
            st, o = self._gone.get(oid) or self._order(oid)
            if st == MISSING:  # _order says so once; remembered while the other slices settle
                self._gone[oid] = (st, o)
            rows.append((oid, st, o))
        bad = [(oid, st, o) for oid, st, o in rows if st in FAILED or st == MISSING]
        live = [oid for oid, st, o in rows if st not in FILLED and st not in FAILED and st != MISSING]
        if bad and live:
            done = a.setdefault("_cancelled", set())
            todo = [oid for oid in live if oid not in done]
            if todo:
                self._log(a, f"{what}: slice {bad[0][0]} {bad[0][1].lower()}; cancelling the {len(todo)} other "
                             f"slice(s) still open: {', '.join(todo)}", "error", save=False)
            for oid in todo:
                done.add(oid)
                try:
                    self._get_broker().cancel_order(oid)
                except Exception as e:  # filled meanwhile: counted as filled
                    self._log(a, f"Could not cancel order {oid} ({what}): {getattr(e, 'detail', None) or e}", "warn", save=False)
            self._orders_at = 0
        if live:
            return "", {}
        fills = [(int(o.get("filled_qty") or o.get("qty") or 0), float(o.get("avg_price") or 0))
                 for _, st, o in rows if st in FILLED or (st in FAILED and int(o.get("filled_qty") or 0))]
        qty = sum(q for q, _ in fills)
        avg = sum(q * px for q, px in fills) / qty if qty and all(px for _, px in fills) else None
        for oid, _, _ in rows:
            self._gone.pop(oid, None)
        if not bad:
            return FILLED[0], {"avg_price": avg, "filled_qty": qty}
        # the cause: a slice that failed by itself, not one cancelled because of it
        mine = a.get("_cancelled") or set()
        oid, st, o = next((b for b in bad if b[0] not in mine), bad[0])
        msg = o.get("message", "") if len(rows) == 1 else f"slice {oid}: {o.get('message', '')}"
        return st, {"message": msg, "avg_price": avg, "filled_qty": qty}

    def _send(self, a: dict, l: dict, side: str, qty: int, what: str) -> tuple[Optional[list[str]], int]:
        """One order, placed without holding the engine lock: (its ids, units sent), (None, 0) if nothing went
        out. Above the freeze quantity it is several orders (slices); if a slice fails, the ones before it stand
        and units sent is less than qty. If Stop / Square off came in meanwhile (a new generation), no further
        slice goes out, what was in flight is still returned for the caller to record, and the algo is marked
        stale: the next _send or _check raises _Abandon, so nothing more goes out."""
        self._check(a)
        gen, msg = a.get("_gen", 0), ""
        a["_busy"] = True  # Edit / Delete / Start / rule Square off are refused until it is back
        self.lock.release()  # don't block the API while the broker call is in flight
        try:
            # a leg's entry and a basket's order keep their own type and price; everything else is a market order
            ids = _ids(self._place(l["token"], side, qty, l.get("order_type") or "MARKET", float(l.get("price") or 0),
                                   self._prod(a, l), float(l.get("trigger_price") or 0),
                                   go=lambda: a.get("_gen", 0) == gen))
            sent = qty
        except Exception as e:
            msg = getattr(e, "detail", None) or str(e)
            ids, sent = _ids(getattr(e, "order_ids", None)) or None, int(getattr(e, "sent_qty", 0) or 0)
        finally:
            self.lock.acquire()
            a["_busy"] = False
        if a.get("_gen", 0) != gen:
            a["_stale"] = True
        if ids:
            self._log(a, f"{what}: {side} {sent} {l['symbol']}{_type_text(l)} · {self._prod(a, l)} · "
                         f"{_ids_text(ids)}", notify="order")
        if sent < qty:
            self._log(a, f"{what} FAILED for {l['symbol']}: {msg}", "error")
        return ids, sent

    @staticmethod
    def _check(a: dict) -> None:
        if a.get("_stale"):
            raise _Abandon()

    def _abandoned(self, a: dict) -> None:
        """Stop or Square off came in while this algo's step was sending: what went out meanwhile is cancelled
        if unfilled (as Stop / Square off did for the rest), and nothing more was sent."""
        a["_stale"] = False
        self._cancel_pending(a, exits=a["state"] == "stopped")
        self._mark_unsent(a, "not sent: stopped or squared off meanwhile")
        if a["state"] == "stopped" and any(l["status"] in ("entering", "exiting") for l in a["legs"]):
            self._orders_at = 0  # stopped: no step tracks it any more, so one last read
            self._track(a)
        self._log(a, f"{'Stop' if a['state'] == 'stopped' else 'Square off'} came in while orders were going out: "
                     "nothing more was sent", "warn")

    def _do_entry(self, a: dict) -> None:
        if not self._settle_atm(a):
            return
        todo = [(l, l["status"] == "open") for l in a["legs"]
                if l["status"] == "pending" or (l["status"] == "open" and l.get("adjust"))]  # held: the order as typed
        if not todo:
            return
        orders = []
        for l, held in todo:
            units = l["adjust"] if held else l["qty"]
            orders.append(self._order_out(l, "BUY" if units > 0 else "SELL", abs(units), self._prod(a, l),
                                          bool(l.get("atm")) and l["order_type"] == "LIMIT"))

        def changed(rows: list[dict]) -> None:
            for (l, held), x in zip(todo, rows):
                if x["order_ids"]:
                    l.update({"adjust_order" if held else "entry_order": x["order_ids"], "status": "entering"})
                    if held:
                        l["adjusting"] = True
        res = self._together(a, orders, "Entry", True, changed)
        out = res["outcome"]
        for (l, held), x in zip(todo, res["rows"]):
            self._entered(a, l, held, x, out == "placed")
        if out == "refused":
            self._mark_unsent(a, "not sent", began=True)
        self._check(a)
        why = a.pop("_exit_why", None)
        if why:
            self._go_exiting(a, why, f"Exit while entering: {why}", notify="condition")
        elif out == "undone":
            self._set_stopped(a, f"Entry taken back: {res['why']}. Algo stopped", "error")
        elif out == "stuck":
            self._set_stopped(a, f"Entry failed: {res['why']}, and not everything could be taken back. Algo stopped; "
                                 "check Orders and Positions", "error")
        elif out == "refused":
            self._set_stopped(a, "Entry not sent. Algo stopped", "error")

    def _entered(self, a: dict, l: dict, held: bool, x: dict, placed: bool) -> None:
        """What a leg is once the entry batch is settled (x: its row). placed: its order is followed until it fills;
        otherwise it is final, and the leg is what is left of it."""
        ids, want = x["order_ids"], x["qty"]
        sign = 1 if x["side"] == "BUY" else -1
        if l["order_type"] == "LIMIT":
            l["price"] = x["price"]
        note = {"not sent": "not sent", "cancelled": "order cancelled", "failed": x["error"] or "order failed",
                "reversed": f"filled @ {x['avg_price'] or 0:.2f}, reversed @ {x['reversed_price'] or 0:.2f}",
                "unknown": "order status unknown: check Orders"}.get(x["status"], x["error"])
        if ids and (placed or x["status"] == "unknown"):
            l.update({"adjust_order" if held else "entry_order": ids, "status": "entering", "adjusting": held})
            if x["sent"] < want:  # a freeze quantity slice failed: the leg is what went out, and counts as failed
                l.update({"part_sent": True, "note": f"only {x['sent']} of {want} sent: {x['error']}",
                          "adjust" if held else "qty": sign * x["sent"]})
            return
        self._book(a, l, self._round_trip(x, sign, l))
        left, px = x["left"], float(x["avg_price"] or self._ltp(l["token"]) or 0)
        if held:
            l.update(status="open", adjusting=False, adjust_order=ids or None, note=note)
            if x["status"] == "not sent":
                l["unsent"] = True
            else:
                l.update(adjusted=left == want, adjust_failed=left != want)
            if left:
                self._apply_delta(a, l, px, sign * left)
        elif left:
            l.update(status="open", entry_order=ids, qty=sign * left, entry_price=px, part_sent=left < want, note=note)
            self._log(a, f"Entry filled: {l['symbol']} {sign * left:+d} @ {px:.2f}", notify="fill")
        else:
            l.update(status="unsent" if x["status"] == "not sent" else "error", entry_order=ids or None, note=note)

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

    def _do_exit(self, a: dict, legs: list[dict], why: Optional[str] = None) -> bool:
        """Exit these legs at market, each in its own product, never more than is still held there. False
        (nothing sent, no try used) while positions can't be read: the exiting step calls again."""
        if a.get("mode") == "watch":
            self._watch_close(a, legs)
            return True
        try:  # a stale list could say "already flat" and send nothing
            pos = self.ev.positions(max_age=0, strict=True)
        except Exception as e:
            if not a.get("_pos_failed"):
                self._log(a, f"Could not read positions ({getattr(e, 'detail', None) or e}); exit not sent yet, "
                             "retrying every step", "warn")
            a["_pos_failed"] = True
            return False
        if a.pop("_pos_failed", False):
            self._log(a, "Positions read again; exiting")
        self._refresh_orders(force=True)
        held: dict[tuple, int] = {}
        for p in pos:
            if p.get("token"):
                k = (int(p["token"]), str(p.get("product") or "").upper())
                held[k] = held.get(k, 0) + int(p.get("qty") or 0)
        # exits still open at the broker on the same contracts (other algos', or this one's earlier tries): what
        # they take is not out of the positions yet
        others: dict[tuple, int] = {}
        for b in self.algos:
            for x in b["legs"]:
                if (x["status"] == "exiting" and x.get("exit_order") and not any(x is l for l in legs)
                        and self._open_at_broker(x["exit_order"])):
                    k = (x["token"], self._prod(b, x))
                    others[k] = others.get(k, 0) + x.get("exit_qty", x["qty"])
        # what ALGOPNL() stood at, leg by leg, so the fills can be checked against it
        parts = [f"{l['symbol']} {l['qty']:+d} @ {l['entry_price']:.2f}, LTP {self._ltp(l['token']) or 0:.2f}"
                 for l in legs if l["entry_price"] is not None]
        self._log(a, f"Exit sent at ALGOPNL ₹{self._pnl(a):,.2f} (booked ₹{a.get('realised', 0.0):,.2f}"
                     + (f"; {'; '.join(parts)}" if parts else "") + ")")
        # buy back shorts before selling longs
        for l in sorted(legs, key=lambda x: x["qty"] > 0):
            if self._hedges(a, l):
                l["note"] = "waiting until the short legs are bought back"
                continue
            k = (l["token"], self._prod(a, l))
            h, pend = held.get(k, 0), others.get(k, 0)
            if h == 0 or (h > 0) != (l["qty"] > 0):
                ltp = self._ltp(l["token"])
                l.update(status="closed", exit_price=ltp, exit_wait=False, note=f"already flat in {k[1]} at the broker; nothing sent")
                if ltp is not None and l["entry_price"] is not None:
                    self._book(a, l, (ltp - l["entry_price"]) * l["qty"] * l.get("multiplier", 1))
                self._log(a, f"{l['symbol']} is already flat in {k[1]} at the broker; skipped", "warn")
                continue
            want, free = abs(l["qty"]), h - pend  # free: what is left once the other exits fill
            if pend and ((free > 0) != (l["qty"] > 0) or abs(free) < want):
                # can't tell yet how much is ours to close: wait for those exits (no try used)
                if not l.get("exit_wait"):
                    self._log(a, f"{l['symbol']}: another exit on this {k[1]} position is still open; "
                                 "exiting once it is done", "warn")
                l.update(exit_wait=True, note="waiting for another exit on this contract")
                continue
            qty = min(want, abs(h))
            side = "SELL" if l["qty"] > 0 else "BUY"
            l["exit_wait"] = False
            mkt = {**l, "order_type": "MARKET", "price": 0, "trigger_price": 0, "product": k[1]}  # exits are always at market
            ids, sent = self._send(a, mkt, side, qty, "Exit")
            l["exit_tries"] += 1
            if ids:  # sent < qty: a freeze quantity slice failed; the rest is exited again once these fill
                signed = sent if l["qty"] > 0 else -sent
                l.update(exit_order=ids, status="exiting", exit_qty=signed, exit_short=sent < qty, exit_at=_now(),
                         exit_again=False, note="")
                held[k] = h - signed  # the next leg on this contract only sees what is left
            else:
                l["note"] = "exit order failed"
        self._check(a)
        return True

    def _hedges(self, a: dict, l: dict) -> bool:
        """Whether this long leg still covers a short leg of the algo on the same underlying."""
        name = lambda x: getattr(self.data.instruments.get(x["token"]), "name", None)
        return l["qty"] > 0 and any(x["qty"] < 0 and x["status"] in ("open", "entering", "exiting") and name(x) == name(l)
                                    for x in a["legs"] if x is not l)

    def _hurry_exits(self, a: dict) -> None:
        """An exit order still unfilled after EXIT_WAIT is cancelled, to be sent again; the last try is left to fill."""
        for l in a["legs"]:
            if (l["status"] != "exiting" or l.get("exit_again") or l["exit_tries"] >= MAX_EXIT_RETRIES
                    or _now() - (l.get("exit_at") or _now()) < EXIT_WAIT):
                continue
            l["exit_again"] = True
            self._log(a, f"Exit of {l['symbol']} not filled in {EXIT_WAIT:g} seconds: cancelling it to send it again", "warn")
            for oid in _ids(l["exit_order"]):
                try:
                    self._get_broker().cancel_order(oid)
                    a.setdefault("_cancelled", set()).add(oid)
                except Exception as e:  # filled meanwhile
                    log.warning("cancel %s: %s", oid, e)
            self._orders_at = 0

    def _watch_close(self, a: dict, legs: list[dict]) -> None:
        """An alert: no orders, its legs are no longer followed."""
        for l in legs:
            ltp = self._ltp(l["token"])
            l.update(status="closed", exit_price=ltp, note="followed until the alert ended")
            if ltp is not None and l["entry_price"] is not None:
                self._book(a, l, (ltp - l["entry_price"]) * l["qty"] * l.get("multiplier", 1))

    def _track(self, a: dict) -> None:
        """Move legs along as their orders fill or fail (or go missing from the order book)."""
        self._refresh_orders()
        # cancelled by Stop / Square off: expected, so not an error
        lvl = lambda st: "warn" if st == "CANCELLED" and a["state"] in ("exiting", "stopped") else "error"
        why = lambda st, o: "order not found at broker" if st == MISSING else f"{st.lower()}: {o.get('message', '')}"
        px_of = lambda o, l: float(o.get("avg_price") or self._ltp(l["token"]) or 0)
        # a sliced order (above the freeze quantity) with a failed slice: the slices that did fill
        part = lambda st, o: int(o.get("filled_qty") or 0) if st in FAILED or st == MISSING else 0
        for l in a["legs"]:
            if l["status"] == "entering" and l.get("adjusting"):
                st, o = self._group(a, l["adjust_order"], f"order on held {l['symbol']}")
                if st in FILLED:
                    l.update(adjusting=False, adjusted=True)
                    self._apply_delta(a, l, px_of(o, l), l["adjust"])
                elif st in FAILED or st == MISSING:
                    l.update(status="open", adjusting=False, adjust_failed=True, note=f"order {why(st, o)}")
                    self._log(a, f"Order on held position {st} for {l['symbol']}: {o.get('message', '')}", lvl(st))
                    if part(st, o):
                        self._apply_delta(a, l, px_of(o, l), part(st, o) * (1 if l["adjust"] > 0 else -1))
            elif l["status"] == "entering":
                st, o = self._group(a, l["entry_order"], f"entry {l['symbol']}")
                if st in FILLED or part(st, o):
                    l["entry_price"] = px_of(o, l)
                    l["status"] = "open"
                    if part(st, o):  # what filled is an open position: the leg keeps it, so an exit closes it
                        l.update(qty=part(st, o) * (1 if l["qty"] > 0 else -1), part_sent=True,
                                 note=f"entry {why(st, o)}; {part(st, o)} filled")
                        self._log(a, f"Entry {st} for {l['symbol']}: {o.get('message', '')}; {part(st, o)} filled "
                                     f"@ {l['entry_price']:.2f} and kept as the leg", lvl(st))
                    else:
                        self._log(a, f"Entry filled: {l['symbol']} @ {l['entry_price']:.2f}", notify="fill")
                elif st in FAILED or st == MISSING:
                    l.update(status="error", note=f"entry {why(st, o)}")
                    self._log(a, f"Entry {st} for {l['symbol']}: {o.get('message', '')}", lvl(st))
            elif l["status"] == "exiting":
                st, o = self._group(a, l["exit_order"], f"exit {l['symbol']}")
                xq = l.get("exit_qty", l["qty"])
                short = st in FILLED and l.get("exit_short")  # a slice wasn't sent: the rest is still held
                if st in FILLED and not short:
                    px = px_of(o, l)
                    l.update(exit_price=px, status="closed")
                    got = (px - l["entry_price"]) * xq * l.get("multiplier", 1)
                    self._book(a, l, got)
                    self._log(a, f"Exit filled: {l['symbol']} {xq:+d} @ {px:.2f}"
                                 + ("" if l.get("adopted") else f" (entry {l['entry_price']:.2f}): ₹{got + l.get('booked', 0.0):,.2f}"),
                              notify="fill")
                elif short or part(st, o):
                    # some of the exit filled: that part is booked, the rest stays open and is exited again
                    done = int(o.get("filled_qty") or 0)
                    l.update(status="open", exit_short=False, note=f"exit: {done} filled, the rest not")
                    l.pop("exit_qty", None)
                    if not short:
                        self._log(a, f"Exit {st} for {l['symbol']}: {o.get('message', '')}; {done} filled", lvl(st))
                    self._apply_delta(a, l, px_of(o, l), done * (-1 if xq > 0 else 1))
                elif st in FAILED or st == MISSING:
                    l["status"] = "open"
                    l["note"] = f"exit {why(st, o)}"
                    l.pop("exit_qty", None)  # nothing closed: a later close counts the whole leg
                    self._log(a, f"Exit {st} for {l['symbol']}: {o.get('message', '')}", lvl(st))

    def _finish(self, a: dict, why: str, state: str = "done") -> None:
        """Done; any open legs are still your positions, just no longer managed (and the algo can be edited)."""
        self._cancel_pending(a)
        if a["mode"] == "watch":
            self._watch_close(a, [l for l in a["legs"] if l["status"] == "open"])
        for l in a["legs"]:
            if l["status"] == "open":
                l["status"] = "left"
        a.update(state=state, ended=_now(), pnl=self._final_pnl(a), exit_reason=a.get("exit_reason") or why)
        self._log(a, "Stopped" if state == "stopped" else f"Done: {why}")

    # ---------------------------------------------------------------- loop
    def step(self) -> None:
        with self.lock:
            work = [a for a in self.algos if a["state"] in ACTIVE]
        for a in work:  # one after another, but one that is sending a batch doesn't hold up the rest
            if a["id"] in self._steps:
                continue
            go_on = self._steps[a["id"]] = threading.Event()
            threading.Thread(target=self._step_one, args=(a, go_on), daemon=True, name=f"algo-{a['id']}").start()
            go_on.wait()
        self.hub.event({"type": "algos", "desk": self.desk, "algos": self.list()})
        if work and _now() - self._dirty_at > 5:
            self._dirty_at = _now()
            self._save()

    def _step_one(self, a: dict, go_on: threading.Event) -> None:
        try:
            with self.lock:  # API actions (stop / exit / edit) wait for this algo's step, except while it sends
                if a["state"] not in ACTIVE or a.get("_busy") or not any(x is a for x in self.algos):
                    return  # stopped or deleted since the list was taken, or Square off is sending for it
                a.update(_stale=False, _detached=False)
                try:
                    self._step_algo(a)
                except _Abandon:
                    self._abandoned(a)
        except Exception:
            log.exception("algo %s step failed", a.get("name"))
        finally:
            self._steps.pop(a["id"], None)
            go_on.set()

    def _mark_pnl(self, a: dict) -> None:
        pnl = a["pnl"] = self._pnl(a)
        if self._pnl_complete(a) is not None:
            a["peak"] = pnl if a.get("peak") is None else max(a["peak"], pnl)
            a["low"] = pnl if a.get("low") is None else min(a["low"], pnl)

    def _step_algo(self, a: dict) -> None:
        self._follow_atm(a)
        self.data.subscribe([l["token"] for l in a["legs"]])
        st = a["state"]

        if st == "waiting":
            self._track_rule_orders(a)
            ers = a["entry_rules"]
            res = self._fire(a, "entry_rules", self._rule_values(a, "entry_rules")) if ers else None
            if res and res.startswith("stop: "):
                self._set_stopped(a, f"{res[6:]}. Open legs are left as they are")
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
            self._track_rule_orders(a)
            legs = a["legs"]
            if any(l["status"] == "entering" for l in legs):
                # an unfilled LIMIT / SL entry doesn't hold up the exit rules: they act on the legs that are open
                why = self._exit_hit(a)
                if why:
                    self._go_exiting(a, why, f"Exit while entering: {why}", notify="condition")
                return
            bad = [l for l in legs if l["status"] in ("error", "unsent") or l.get("adjust_failed") or l.get("unsent")
                   or l.get("part_sent")]
            if bad:
                self._set_stopped(a, f"{len(bad)} leg(s) failed to enter. Algo stopped; filled legs are still open. "
                                     "Exit them or restart the algo to monitor them.", "error")
            elif not a["rules"]:
                if self._orders_pending(a):  # an entry rule's orders: their fills are logged first
                    return
                self._finish(a, "entered; no exit rules, so positions are left as they are" if legs else "every rule has fired")
            else:
                pnl = self._pnl(a)
                a.update(state="running", pnl=pnl, peak=pnl, low=pnl)
                self._log(a, "Entered; checking the exit rules" if legs else "Checking the exit rules")
            return

        if st == "running":
            self._track_rule_orders(a)
            if a["mode"] == "watch":  # a leg with no price at Start is priced from its first tick
                for l in a["legs"]:
                    if l["status"] == "open" and l["entry_price"] is None:
                        l["entry_price"] = self._ltp(l["token"])
            self._mark_pnl(a)
            res = self._fire(a, "rules", self._rule_values(a, "rules"))
            if res and a["mode"] == "watch":
                self._finish(a, res[6:])
                return
            if res and res.startswith("stop: "):
                self._set_stopped(a, f"{res[6:]}. Open legs are left as they are")
                return
            if res and res.startswith("exit: "):
                if any(l["status"] == "open" for l in a["legs"]):
                    self._go_exiting(a, res[6:], f"Exit: {res[6:]}", notify="condition")
                else:
                    a["exit_reason"] = res[6:]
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
            if a.get("_detached"):  # other algos' steps are running: exits are worked out one algo at a time
                return
            self._track_rule_orders(a)  # a rule's order that filled just before (or during) the exit is exited too
            if a.pop("_exit_pending", False):
                if not self._do_exit(a, [l for l in a["legs"] if l["status"] == "open"]):
                    a["_exit_pending"] = True  # positions couldn't be read: again next step, no try used
                self._orders_at = 0
                return
            self._track(a)
            self._mark_low(a, self._pnl_complete(a))
            open_legs = [l for l in a["legs"] if l["status"] == "open"]
            self._hurry_exits(a)
            retry = [l for l in open_legs if l["exit_tries"] < MAX_EXIT_RETRIES and not self._hedges(a, l)]
            if retry:
                again = [l["symbol"] for l in retry if l["exit_tries"] and not l.get("exit_wait")]
                late = [l["symbol"] for l in retry if not l["exit_tries"] and not l.get("exit_wait")]
                if not a.get("_pos_failed"):
                    if again:
                        self._log(a, f"Retrying exit for {len(again)} leg(s): {', '.join(again)}", "warn")
                    if late:  # held back until now, or filled after the exit began
                        self._log(a, f"Exiting {', '.join(late)}", "warn")
                self._do_exit(a, retry)
                self._orders_at = 0
                return
            if any(l["status"] in ("exiting", "entering") for l in a["legs"]):
                return
            if not open_legs and self._late_orders(a):
                return
            a["pnl"] = self._pnl(a)
            if open_legs:
                kept = [l["symbol"] for l in open_legs if self._hedges(a, l)]
                self._set_stopped(a, f"EXIT FAILED for {len(open_legs) - len(kept)} leg(s) after {MAX_EXIT_RETRIES} tries. "
                                     + (f"{', '.join(kept)} kept as the hedge. " if kept else "") + "Close them manually.", "error")
            else:
                self._cancel_pending(a)
                a.update(state="done", ended=_now(), pnl=self._final_pnl(a))
                self._log(a, f"Exited ({a['exit_reason']}). Realised ₹{a['pnl']:,.2f}")

    def view(self, a: dict) -> dict:
        self._follow_atm(a)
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
            inst = self.data.instruments.get(l["token"])
            legs.append({**l, "ltp": ltp, "pnl": round(pnl, 2) if pnl is not None else None,
                         # for the page's own pickers
                         "name": inst.name if inst else None, "strike": inst.strike if inst else None,
                         "expiry": inst.expiry.isoformat() if inst and inst.expiry else None,
                         "max_qty": max_order_qty(inst) if inst else None,  # above it: sent in slices
                         "tick_size": (getattr(inst, "tick_size", 0) or 0.05) if inst else None})  # the page checks prices by it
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

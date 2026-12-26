"""Several orders sent as one: all of them get in, or what can be is taken back.

Order of sending: BUYs that close a short and bought options (the hedges), other BUYs, SELLs that open a short, SELLs
that close a long. An order that opens a short (or buys a future) goes out only once every BUY before it has filled, so
no short is ever open without its hedge. Not waited for: SL / SL-M buys, and a LIMIT buy on a contract the batch also
sells (its target or stop). Not filled in hedge_wait seconds: the batch is taken back.

An order the broker refuses or rejects is sent again, TRIES times in all, RETRY_GAP apart (the margin benefit of a
hedge can take a second to show). One whose fate is unknown is looked up by its tag and never sent again.

Taking back: every unfilled order is cancelled, then what did fill is reversed at market, shorts first; the bought
legs are sold only once every short is closed. A short that can't be bought back keeps its hedges, and is reported.
Fills that closed a position you held stay, and so do delivery (CNC) stocks. A SELL that closes a long failing takes
nothing back: it only leaves you holding it.

stop() ends it early: nothing more is sent, the unfilled orders are cancelled, and fills are left as they are.
Positions are read before anything is sent; if they can't be, nothing is.
"""
from __future__ import annotations

import logging
import time
from typing import Callable, Optional

log = logging.getLogger("batch")

TRIES = 3
RETRY_GAP = 1.0
POLL = 0.4
SETTLE = 5.0       # for a status past the broker's checks
CANCEL_WAIT = 10.0  # for cancelled orders to be final
UNDO_WAIT = 10.0   # for a reversing MARKET order to fill, before it is cancelled and sent again
HEDGE, BUY, SHORT, CLOSE = range(4)  # stages, in order


class Refused(Exception):
    """The broker did not take the order."""


class Unclear(Exception):
    """It may or may not have been placed: tag finds it in the order book if it was."""

    def __init__(self, msg: str, tag: str) -> None:
        super().__init__(msg)
        self.tag = tag


class NothingSent(Exception):
    pass


class _Abort(Exception):
    pass


class _Stop(Exception):
    pass


class _Piece:
    """One order at the broker: an item, or a freeze quantity slice of it."""

    def __init__(self, item: "_Item", v: dict, qty: int) -> None:
        self.item, self.v, self.qty = item, v, qty
        self.id: Optional[str] = None
        self.tag: Optional[str] = None
        self.st = "new"  # new | sent | open | done | dead (cancelled) | rejected | failed (out of tries) | unclear
        self.tries, self.filled, self.avg, self.msg, self.asked = 0, 0, 0.0, "", 0.0

    @property
    def text(self) -> str:
        return f"{self.v['side']} {self.qty} {self.v['inst'].symbol}"

    live = property(lambda self: self.st in ("sent", "open"))
    settled = property(lambda self: self.st in ("done", "dead", "rejected", "failed", "new"))


class _Item:
    def __init__(self, v: dict) -> None:
        self.v = v
        self.pieces: list[_Piece] = []
        self.closes = 0          # units that close a position held before
        self.stage = BUY
        self.undone, self.undo_value = 0, 0.0
        self.undo_ids: list[str] = []

    key = property(lambda self: (int(self.v["target"].token), self.v["product"]))
    sign = property(lambda self: 1 if self.v["side"] == "BUY" else -1)
    filled = property(lambda self: sum(p.filled for p in self.pieces))
    opened = property(lambda self: max(0, self.filled - self.closes))  # what it closed is counted first

    @property
    def avg(self) -> Optional[float]:
        got = [(p.filled, p.avg) for p in self.pieces if p.filled]
        return sum(q * a for q, a in got) / sum(q for q, _ in got) if got and all(a for _, a in got) else None


def _nap(s: float) -> None:
    time.sleep(s)


class Batch:
    """io: place(v, qty) -> id (raises Refused / Unclear), find(tag) -> id or None, book() -> {id: row}, cancel(id),
    held() -> {(token, product): signed qty}, slices(v) -> [qty]. orders: validated orders (inst, target, side, qty,
    order_type, price, trigger_price, product, and optionally reprice() -> a LIMIT's price as it is sent).
    say(msg, level, kind): each thing done. changed(rows): after each order placed."""

    def __init__(self, io, orders: list[dict], hedge_wait: float, go: Callable[[], bool] = lambda: True,
                 say: Callable = lambda msg, level="info", kind=None: None, changed: Callable = lambda rows: None) -> None:
        self.io, self.go, self.say, self.changed, self.hedge_wait = io, go, say, changed, hedge_wait
        self.items = [_Item(dict(v)) for v in orders]
        self.pieces: list[_Piece] = []
        self._undo_pieces: list[_Piece] = []

    # ---------------------------------------------------------------- the plan
    def _plan(self) -> None:
        for n in range(TRIES):
            try:
                held = dict(self.io.held())
                break
            except Exception as e:
                if n == TRIES - 1:
                    raise NothingSent(f"could not read your positions: {_text(e)}")
                _nap(RETRY_GAP)
        for it in sorted(self.items, key=lambda x: x.sign, reverse=True):
            v, h = it.v, held.get(it.key, 0)
            against = max(0, -h * it.sign)
            it.closes = v["qty"] if v["product"] == "CNC" and it.sign < 0 else min(v["qty"], against)  # CNC: only what you own
            held[it.key] = h + it.closes * it.sign
            opens = v["qty"] - it.closes
            if it.sign > 0:
                it.stage = HEDGE if not opens or v["inst"].kind in ("CE", "PE") else BUY
            else:
                it.stage = SHORT if opens else CLOSE
            it.pieces = [_Piece(it, v, q) for q in self.io.slices(v)]
        self.pieces = [p for it in sorted(self.items, key=lambda x: x.stage) for p in it.pieces]
        sold = {it.key for it in self.items if it.sign < 0}
        self.must_fill = {id(it) for it in self.items if it.sign > 0 and it.v["order_type"] not in ("SL", "SL-M")
                          and not (it.v["order_type"] == "LIMIT" and it.key in sold)}

    def _needs_hedge(self, stage: int) -> bool:
        items = [it for it in self.items if it.stage == stage]
        if stage == BUY:
            return any(it.v["inst"].kind == "FUT" for it in items)
        return stage == SHORT or any(it.v["product"] != "CNC" for it in items)

    # ---------------------------------------------------------------- sending
    def run(self) -> dict:
        self._plan()
        why, outcome = "", "placed"
        try:
            for stage in (HEDGE, BUY, SHORT, CLOSE):
                todo = [p for p in self.pieces if p.item.stage == stage]
                if not todo:
                    continue
                before = [p for p in self.pieces if p.item.stage < stage]
                if before:
                    self._wait(before, SETTLE)
                    if self._needs_hedge(stage):
                        self._wait([p for p in before if id(p.item) in self.must_fill], self.hedge_wait, fill=True)
                for p in todo:
                    if not self.go():
                        raise _Stop()
                    self._put(p)
                    self._judge(p)
            self._wait(self.pieces, SETTLE)
        except _Stop:
            outcome, why = "stopped", "stopped meanwhile"
        except _Abort as e:
            outcome, why = "undone" if self.go() else "stopped", str(e)  # stopped: its cancels end up here too
        except Exception as e:  # never leave it half sent
            log.exception("batch")
            outcome, why = "undone", f"unexpected error: {_text(e)}"
        if outcome != "placed":
            try:
                outcome = self._take_back(outcome, why)
            except Exception as e:
                log.exception("taking a batch back")
                outcome, why = "stuck", f"{why}; taking it back failed: {_text(e)}"
                self.say(f"{why}. Check Orders and Positions", "error")
        return {"outcome": outcome, "why": why, "rows": self.rows(outcome != "placed")}

    def _put(self, p: _Piece) -> None:
        """Send one order, again if it is refused, up to its last try."""
        while True:
            p.tries += 1
            fresh = p.v.get("reprice") if p.v["order_type"] == "LIMIT" else None
            if fresh:
                p.v["price"] = fresh() or p.v["price"]
            try:
                p.id, p.st, p.filled = str(self.io.place(p.v, p.qty)), "sent", 0
            except Refused as e:
                p.id, p.msg = None, _text(e)
                if not self._again(p):
                    return
                continue
            except Unclear as e:
                p.st, p.tag, p.msg = "unclear", e.tag, _text(e)
                self.say(f"{p.text}: {p.msg}", "error")
                return
            self.say(f"{p.text}{_price(p.v)} · {p.v['product']} · order {p.id}", "info", "order")
            self.changed(self.rows(False))
            return

    def _again(self, p: _Piece) -> bool:
        """After a refusal: whether to send it once more."""
        last = p.tries >= TRIES
        self.say(f"{p.text} refused: {p.msg} (try {p.tries} of {TRIES})", "error" if last else "warn")
        if last:
            p.st = "failed"
            return False
        p.st, p.id = "new", None
        _nap(RETRY_GAP)
        if not self.go():
            raise _Stop()
        return True

    def _judge(self, p: _Piece) -> None:
        if p.item.stage == CLOSE:  # fails on its own
            return
        if p.st == "failed":
            raise _Abort(f"{p.text} refused {TRIES} times: {p.msg}")
        if p.st == "unclear":
            raise _Abort(f"{p.text}: {p.msg}")
        if p.st == "dead":
            raise _Abort(f"{p.text} was cancelled at the broker" + (f": {p.msg}" if p.msg else ""))

    def _read(self) -> bool:
        """Every sent order's status, from one read of the order book."""
        try:
            book = self.io.book()
        except Exception as e:
            log.warning("order book: %s", e)
            return False
        for p in self.pieces + self._undo_pieces:
            row = book.get(p.id) if p.live else None
            if not row:
                continue
            s = str(row.get("status") or "").upper()
            p.filled, p.avg = int(row.get("filled_qty") or 0), float(row.get("avg_price") or 0)
            if s == "COMPLETE":
                p.st, p.filled = "done", p.filled or p.qty
            elif s == "REJECTED" and not p.filled:
                p.st, p.msg = "rejected", row.get("message") or "rejected"
            elif s == "REJECTED" or s.startswith("CANCELLED"):
                p.st, p.msg = "dead", row.get("message") or ""
            elif s and not ("REQ" in s or ("PENDING" in s and s != "TRIGGER PENDING")):
                p.st = "open"
        return True

    def _wait(self, pieces: list[_Piece], limit: float, fill: bool = False) -> None:
        """Until these orders are past the broker's checks (fill: filled); rejected ones are sent again."""
        end = time.time() + limit
        while pieces:
            if not self.go():
                raise _Stop()
            self._read()
            for p in pieces:
                if p.st == "rejected":
                    if self._again(p):
                        self._put(p)
                    end = max(end, time.time() + SETTLE)
                self._judge(p)
            left = [p for p in pieces if p.st == "sent" or (fill and p.st == "open")]
            if not left:
                return
            if time.time() >= end:
                if fill:
                    raise _Abort(f"{left[0].text} not filled in {self.hedge_wait:g} seconds")
                return
            _nap(POLL)

    # ---------------------------------------------------------------- taking back
    def _take_back(self, outcome: str, why: str) -> str:
        if any(p.filled or not p.settled for p in self.pieces):
            self.say(f"{why}: cancelling the unfilled orders" + ("" if outcome == "stopped" else ", reversing the filled ones"),
                     "warn" if outcome == "stopped" else "error")
        clear = self._cancel(self.pieces, CANCEL_WAIT)
        for p in self.pieces:
            if p.st == "rejected":
                p.st = "failed"
        if outcome == "stopped":
            return outcome
        ok = clear
        mine = [it for it in self.items if it.v["product"] != "CNC" and it.opened]
        net: dict[tuple, int] = {}
        for it in mine:
            net[it.key] = net.get(it.key, 0) + it.opened * it.sign
        for key in net:  # both sides of one contract filled: they closed each other, the profit counted once
            buys, sells = ([it for it in mine if it.key == key and it.sign == sg] for sg in (1, -1))
            q = min(sum(it.opened for it in buys), sum(it.opened for it in sells))
            if q:
                self._book(buys, q, sells[0].avg or 0)
                self._book(sells, q, sells[0].avg or 0)
        for key, n in net.items():
            if n < 0 and not self._reverse(key, -n, "BUY"):
                ok = False
        if any(p.v["side"] == "SELL" and not p.settled for p in self.pieces):
            ok = False
        if not ok and any(n > 0 for n in net.values()):
            self.say("A short may still be open: the bought legs are kept as its hedge. Check Orders and Positions", "error")
        elif not ok:
            self.say("Not everything could be taken back. Check Orders and Positions", "error")
        else:
            for key, n in net.items():
                if n > 0 and not self._reverse(key, n, "SELL"):
                    ok = False
                    self.say("A bought leg could not be sold back. Check Positions", "error")
        if ok and net:
            self.say("Everything that filled was reversed", "warn")
        return "undone" if ok else "stuck"

    def _cancel(self, pieces: list[_Piece], wait: float) -> bool:
        """Cancel what hasn't filled and wait until nothing can fill any more. False if that can't be told."""
        end = time.time() + wait
        while True:
            for p in pieces:
                if p.st == "unclear":
                    try:
                        oid = self.io.find(p.tag)
                    except Exception:
                        oid = None
                    if oid:
                        p.id, p.st = str(oid), "sent"
            self._read()
            left = [p for p in pieces if not p.settled]
            if not left:
                return True
            if time.time() >= end:
                return False
            for p in left:
                if p.live and time.time() - p.asked > 2:
                    p.asked = time.time()
                    try:
                        self.io.cancel(p.id)
                        self.say(f"Cancelled {p.text} · order {p.id}", "warn")
                    except Exception as e:  # filled meanwhile, or asked again below
                        log.warning("cancel %s: %s", p.id, e)
            _nap(POLL if not any(p.st == "unclear" for p in left) else 1.0)

    def _still_held(self, key: tuple, side: str, need: int) -> int:
        """How much of what is to be reversed the positions show: fewer if it was closed by hand meanwhile. Read again
        before believing that, as a fill can take a moment to show there."""
        have = need
        for n in range(3):
            if n:
                _nap(RETRY_GAP)
            try:
                h = int(self.io.held().get(key, 0))
            except Exception as e:
                log.warning("positions: %s", e)
                continue
            have = max(0, h if side == "SELL" else -h)
            if have >= need:
                return need
        return have

    def _reverse(self, key: tuple, qty: int, side: str) -> bool:
        """Trade qty back at market, never more than the positions show. False if some of it may still be open."""
        mine = [it for it in self.items if it.key == key and (it.sign > 0) == (side == "SELL") and it.opened > it.undone]
        missing = False
        need = qty
        for n in range(TRIES):
            have = self._still_held(key, side, need)
            missing = missing or have < need
            need = have
            if need <= 0:
                return False
            v = {**mine[0].v, "side": side, "order_type": "MARKET", "price": 0.0, "trigger_price": 0.0, "qty": need}
            pieces = [_Piece(mine[0], v, q) for q in self.io.slices(v)]
            self._undo_pieces = pieces
            for p in pieces:
                try:
                    p.id, p.st = str(self.io.place(v, p.qty)), "sent"
                    self.say(f"Reversing: {p.text} at market · order {p.id}", "warn", "order")
                    mine[0].undo_ids.append(p.id)
                except Refused as e:
                    p.st, p.msg = "failed", _text(e)
                    self.say(f"Reversing: {p.text} refused: {p.msg} (try {n + 1} of {TRIES})", "error")
                except Unclear as e:
                    p.st, p.tag = "unclear", e.tag
            end = time.time() + UNDO_WAIT
            while any(p.live for p in pieces) and time.time() < end:
                self._read()
                if any(p.live for p in pieces):
                    _nap(POLL)
            clear = self._cancel(pieces, CANCEL_WAIT)
            for p in pieces:
                self._book(mine, p.filled, p.avg)
                need -= p.filled
                if p.st == "rejected":
                    self.say(f"Reversing: {p.text} rejected: {p.msg} (try {n + 1} of {TRIES})", "error")
            if need <= 0:
                return not missing
            if not clear:  # an order that may still fill: another one could reverse the position
                return False
            _nap(RETRY_GAP)
        return False

    @staticmethod
    def _book(items: list[_Item], qty: int, price: float) -> None:
        """qty units of these items' fills were reversed at this price."""
        for it in items:
            q = max(0, min(qty, it.opened - it.undone))
            qty -= q
            it.undone += q
            it.undo_value += q * price

    # ---------------------------------------------------------------- the outcome
    def rows(self, over: bool) -> list[dict]:
        """One per order, as given. status: filled | partly filled | waiting | failed | cancelled | reversed | partly
        reversed (the rest closed a position) | open (should have been reversed) | unknown | not sent. left: units filled
        and still there."""
        out = []
        for it in self.items:
            ps = it.pieces
            left = it.filled - it.undone
            bad = next((p for p in ps if p.st in ("failed", "unclear")), None) or next((p for p in ps if p.st == "dead"), None)
            if any(p.st == "unclear" or (over and p.live) for p in ps):
                st = "unknown"
            elif left and over and it.opened > it.undone and it.v["product"] != "CNC":
                st = "open"
            elif it.undone:
                st = "partly reversed" if left else "reversed"
            elif left and it.filled < it.v["qty"] and bad:
                st = "partly filled"
            elif left and it.filled >= it.v["qty"]:
                st = "filled"
            elif any(p.st == "failed" for p in ps):
                st = "failed"
            elif any(p.live or p.filled for p in ps):
                st = "waiting"
            elif any(p.st == "dead" for p in ps):
                st = "cancelled"
            else:
                st = "not sent"
            sent = [p for p in ps if p.id and p.st not in ("rejected", "failed", "new")]
            out.append({"token": it.v["inst"].token, "symbol": it.v["inst"].symbol, "side": it.v["side"], "qty": it.v["qty"],
                        "status": st, "order_ids": [p.id for p in sent], "sent": sum(p.qty for p in sent),
                        "price": it.v["price"], "filled": it.filled, "avg_price": it.avg, "left": left, "reversed": it.undone,
                        "reversed_price": it.undo_value / it.undone if it.undone else None, "reverse_ids": it.undo_ids,
                        "error": bad.msg if bad else ""})
        return out


def _text(e) -> str:
    return str(getattr(e, "detail", None) or e)


def _price(v: dict) -> str:
    t = v["order_type"]
    return (" MARKET" if t == "MARKET" else f" LIMIT @ {v['price']:.2f}" if t == "LIMIT"
            else f" SL @ {v['price']:.2f} trg {v['trigger_price']:.2f}" if t == "SL" else f" SL-M trg {v['trigger_price']:.2f}")

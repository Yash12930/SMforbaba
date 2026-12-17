"""Paper broker: simulated order book and positions, filled against the live feed."""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime

from .config import DATA_DIR
from .greeks import IST
from .hub import TickHub
from .models import Instrument, max_order_qty
from .providers.base import ProviderError

STATE_FILE = DATA_DIR / "paper_state.json"


class PaperBroker:
    name = "paper"
    can_trade = True

    def __init__(self, hub: TickHub) -> None:
        self.hub = hub
        self._lock = threading.RLock()
        self._orders: list[dict] = []
        self._fills: list[dict] = []
        self._load()
        hub.on_flush.append(self._on_ticks)

    def status(self) -> dict:
        return {"name": "paper", "authenticated": True, "ready": True, "message": "simulated fills", "login_url": None}

    def is_authenticated(self) -> bool:
        return True

    # -- persistence ------------------------------------------------------
    def _load(self) -> None:
        if STATE_FILE.exists():
            try:
                d = json.loads(STATE_FILE.read_text())
                self._orders, self._fills = d.get("orders", []), d.get("fills", [])
            except Exception:
                pass

    def _save(self) -> None:
        STATE_FILE.write_text(json.dumps({"orders": self._orders, "fills": self._fills}, indent=1))

    def reset(self) -> None:
        with self._lock:
            self._orders, self._fills = [], []
            self._save()
        self.hub.event({"type": "orders"})

    # -- orders -----------------------------------------------------------
    def place_order(self, inst: Instrument, side: str, qty: int, order_type: str,
                    price: float, trigger_price: float, product: str, tag: str | None = None) -> str:
        cap = max_order_qty(inst)
        if cap and qty > cap:  # as the exchange does: the caller slices bigger orders
            raise ProviderError(f"quantity {qty} is above the freeze limit ({cap} per order) for {inst.symbol}")
        oid = uuid.uuid4().hex[:10].upper()
        order = {
            "id": oid, "time": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"), "symbol": inst.symbol,
            "exchange": inst.exchange, "token": inst.token, "side": side, "qty": int(qty), "filled_qty": 0,
            "price": float(price or 0), "trigger_price": float(trigger_price or 0), "avg_price": 0.0,
            "order_type": order_type, "product": product, "status": "OPEN", "message": "",
            "triggered": order_type in ("MARKET", "LIMIT"), "multiplier": inst.multiplier, "tag": tag,
        }
        with self._lock:
            self._orders.insert(0, order)
            ltp = self.hub.ltp(inst.token)
            if ltp is None and order_type == "MARKET":
                order["status"], order["message"] = "REJECTED", "no live price for this instrument yet"
            elif ltp is not None:
                self._try_fill(order, ltp, initial=True)
            if order["status"] == "OPEN" and order_type != "MARKET":
                order["status"] = "OPEN" if order["triggered"] else "TRIGGER PENDING"
            self._save()
        self.hub.event({"type": "orders"})
        if order["status"] == "REJECTED":
            raise ProviderError(order["message"])
        return oid

    def _try_fill(self, o: dict, ltp: float, initial: bool = False) -> bool:
        buy = o["side"] == "BUY"
        if not o["triggered"]:
            hit = ltp >= o["trigger_price"] if buy else ltp <= o["trigger_price"]
            if not hit:
                return False
            o["triggered"] = True
            o["status"] = "OPEN"
        kind = o["order_type"]
        if kind in ("MARKET", "SL-M"):
            px = ltp
        else:
            if (buy and ltp > o["price"]) or (not buy and ltp < o["price"]):
                return False
            # marketable on arrival -> fill at the market; resting order -> fill at its limit
            px = ltp if initial else o["price"]
        o.update(status="COMPLETE", filled_qty=o["qty"], avg_price=round(px, 2))
        self._fills.append({"token": o["token"], "symbol": o["symbol"], "exchange": o["exchange"],
                            "product": o["product"], "qty": o["qty"] if buy else -o["qty"], "price": px,
                            "multiplier": o.get("multiplier", 1), "ts": time.time()})
        return True

    def _on_ticks(self, ticks: dict[int, dict]) -> None:
        changed = False
        with self._lock:
            for o in self._orders:
                if o["status"] in ("OPEN", "TRIGGER PENDING") and o["token"] in ticks:
                    if self._try_fill(o, ticks[o["token"]]["ltp"]):
                        changed = True
            if changed:
                self._save()
        if changed:
            self.hub.event({"type": "orders"})

    def orders(self) -> list[dict]:
        with self._lock:
            return [{k: v for k, v in o.items() if k not in ("triggered", "multiplier")} for o in self._orders]

    def open_tokens(self) -> list[int]:
        with self._lock:
            return list({o["token"] for o in self._orders if o["status"] in ("OPEN", "TRIGGER PENDING")}
                        | {f["token"] for f in self._fills})

    def cancel_order(self, order_id: str) -> None:
        with self._lock:
            for o in self._orders:
                if o["id"] == order_id:
                    if o["status"] not in ("OPEN", "TRIGGER PENDING"):
                        raise ProviderError(f"order is {o['status']}")
                    o["status"] = "CANCELLED"
                    self._save()
                    break
            else:
                raise ProviderError("order not found")
        self.hub.event({"type": "orders"})

    def positions(self) -> list[dict]:
        book: dict[tuple, dict] = {}
        with self._lock:
            fills = list(self._fills)
        for f in fills:
            k = (f["token"], f["product"])
            p = book.setdefault(k, {"symbol": f["symbol"], "exchange": f["exchange"], "token": f["token"],
                                    "product": f["product"], "qty": 0, "avg_price": 0.0, "realised": 0.0,
                                    "multiplier": f.get("multiplier", 1)})
            q, fq, px = p["qty"], f["qty"], f["price"]
            if q == 0 or (q > 0) == (fq > 0):
                p["avg_price"] = (p["avg_price"] * abs(q) + px * abs(fq)) / (abs(q) + abs(fq))
                p["qty"] = q + fq
            else:
                closed = min(abs(q), abs(fq))
                p["realised"] += closed * (px - p["avg_price"]) * (1 if q > 0 else -1) * p["multiplier"]
                p["qty"] = q + fq
                if p["qty"] == 0:
                    p["avg_price"] = 0.0
                elif (p["qty"] > 0) != (q > 0):
                    p["avg_price"] = px  # flipped side: the remainder opened at this price
        out = []
        for p in book.values():
            ltp = self.hub.ltp(p["token"]) or p["avg_price"]
            unreal = (ltp - p["avg_price"]) * p["qty"] * p["multiplier"]
            out.append({**p, "avg_price": round(p["avg_price"], 2), "ltp": ltp,
                        "pnl": round(p["realised"] + unreal, 2), "realised": round(p["realised"], 2)})
        return out

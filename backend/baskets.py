"""Baskets: named lists of orders, placed together. Stored by instrument key (like watchlists), so they survive a
provider switch; shared by the live and paper desks (executing one places orders on the desk it is run from)."""
from __future__ import annotations

import json
import threading
import uuid
from typing import Optional

from .config import DATA_DIR

FILE = DATA_DIR / "baskets.json"
SIDES = ("BUY", "SELL")
ORDER_TYPES = ("MARKET", "LIMIT", "SL", "SL-M")
PRODUCTS = ("NRML", "MIS", "CNC")
MAX_ITEMS = 50

_lock = threading.Lock()


class BasketError(Exception):
    pass


def _read() -> list[dict]:
    if FILE.exists():
        try:
            return json.loads(FILE.read_text())
        except Exception:
            pass
    return []


def _write(baskets: list[dict]) -> None:
    FILE.write_text(json.dumps(baskets, indent=1))


def all_baskets() -> list[dict]:
    with _lock:
        return _read()


def get(basket_id: str) -> Optional[dict]:
    return next((b for b in all_baskets() if b["id"] == basket_id), None)


def clean_item(it: dict, inst) -> dict:
    """One order of a basket, checked: inst is the resolved instrument (kind, lot_size)."""
    side = str(it.get("side") or "BUY").upper()
    otype = str(it.get("order_type") or "MARKET").upper()
    product = str(it.get("product") or "NRML").upper()
    qty = int(it.get("qty") or 0)
    price, trig = float(it.get("price") or 0), float(it.get("trigger_price") or 0)
    if inst.kind == "IDX":
        raise BasketError(f"{inst.symbol}: indices are not tradable")
    if side not in SIDES:
        raise BasketError("side must be BUY or SELL")
    if otype not in ORDER_TYPES:
        raise BasketError("order type must be MARKET, LIMIT, SL or SL-M")
    if product not in PRODUCTS:
        raise BasketError("product must be NRML, MIS or CNC")
    if qty <= 0 or qty % inst.lot_size:
        raise BasketError(f"{inst.symbol}: quantity must be a positive multiple of the lot size ({inst.lot_size})")
    if otype in ("LIMIT", "SL") and price <= 0:
        raise BasketError(f"{inst.symbol}: price required for {otype}")
    if otype in ("SL", "SL-M") and trig <= 0:
        raise BasketError(f"{inst.symbol}: trigger price required for {otype}")
    return {"key": inst.key, "side": side, "qty": qty, "product": product, "order_type": otype,
            "price": price if otype in ("LIMIT", "SL") else 0.0, "trigger_price": trig if otype in ("SL", "SL-M") else 0.0}


def create(name: str, items: list[dict]) -> dict:
    with _lock:
        baskets = _read()
        b = {"id": uuid.uuid4().hex[:8], "name": name.strip()[:40] or "Basket", "items": items[:MAX_ITEMS]}
        baskets.append(b)
        _write(baskets)
        return b


def _mutate(basket_id: str, fn) -> dict:
    with _lock:
        baskets = _read()
        for b in baskets:
            if b["id"] == basket_id:
                fn(b, baskets)
                _write(baskets)
                return b
        raise KeyError(basket_id)


def update(basket_id: str, name: Optional[str], items: Optional[list[dict]]) -> dict:
    def fn(b, _):
        if name is not None:
            b["name"] = name.strip()[:40] or b["name"]
        if items is not None:
            b["items"] = items[:MAX_ITEMS]
    return _mutate(basket_id, fn)


def add_items(basket_id: str, items: list[dict]) -> dict:
    def fn(b, _):
        if len(b["items"]) + len(items) > MAX_ITEMS:
            raise BasketError(f"a basket holds at most {MAX_ITEMS} orders")
        b["items"].extend(items)
    return _mutate(basket_id, fn)


def delete(basket_id: str) -> None:
    _mutate(basket_id, lambda b, baskets: baskets.remove(b))

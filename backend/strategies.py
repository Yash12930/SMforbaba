"""Saved Strategy Builder strategies: an underlying and its legs by expiry / strike / type, so they survive a provider
switch. Shared by the live and paper desks."""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import date

from .config import DATA_DIR

FILE = DATA_DIR / "strategies.json"
KINDS = ("CE", "PE", "FUT")
SIDES = ("BUY", "SELL")
MAX_LEGS = 30

_lock = threading.Lock()


class StrategyError(Exception):
    pass


def _read() -> list[dict]:
    if FILE.exists():
        try:
            return json.loads(FILE.read_text())
        except Exception:
            pass
    return []


def _write(items: list[dict]) -> None:
    FILE.write_text(json.dumps(items, indent=1))


def clean_leg(leg: dict) -> dict:
    kind = str(leg.get("kind") or "").upper()
    side = str(leg.get("side") or "").upper()
    if kind not in KINDS:
        raise StrategyError("leg type must be CE, PE or FUT")
    if side not in SIDES:
        raise StrategyError("leg side must be BUY or SELL")
    try:
        expiry = date.fromisoformat(str(leg.get("expiry"))).isoformat()
    except ValueError:
        raise StrategyError("leg expiry must be YYYY-MM-DD")
    strike = leg.get("strike")
    if kind != "FUT" and not isinstance(strike, (int, float)):
        raise StrategyError("an option leg needs a strike")
    lots = leg.get("lots")
    if not isinstance(lots, (int, float)) or lots != int(lots) or lots < 1:
        raise StrategyError("lots must be a whole number, 1 or more")
    out = {"on": bool(leg.get("on", True)), "side": side, "kind": kind, "expiry": expiry,
           "strike": float(strike) if kind != "FUT" else None, "lots": int(lots), "entry": _num(leg.get("entry"), "entry")}
    # units per lot and rupees per point when saved, so a closed leg's booked P&L survives its contract expiring
    for k in ("lot_size", "multiplier"):
        if isinstance(leg.get(k), (int, float)) and leg[k] > 0:
            out[k] = leg[k]
    # closed at this price: its P&L is booked and it leaves the payoff
    if leg.get("exit") is not None:
        out["exit"] = _num(leg["exit"], "exit price")
    # the leg's LTP when it was first saved: "since saved" P&L counts from here
    if leg.get("mark") is not None:
        out["mark"] = _num(leg["mark"], "saved price")
    # a what-if IV (fraction) the builder prices this leg at instead of the market's
    if leg.get("iv") is not None:
        iv = _num(leg["iv"], "IV")
        if not 0 < iv <= 5:
            raise StrategyError("IV must be between 0 and 500%")
        out["iv"] = iv
    return out


def _num(v, what: str) -> float:
    try:
        x = float(v or 0)
    except (TypeError, ValueError):
        raise StrategyError(f"{what} must be a number")
    if x != x or x in (float("inf"), float("-inf")) or x < 0:
        raise StrategyError(f"{what} must be a number, 0 or more")
    return x


def clean(name: str, underlying: str, legs: list[dict]) -> dict:
    if not underlying:
        raise StrategyError("underlying required")
    if not legs:
        raise StrategyError("no legs to save")
    if len(legs) > MAX_LEGS:
        raise StrategyError(f"a strategy holds at most {MAX_LEGS} legs")
    return {"name": (name or "").strip()[:40] or "Strategy", "underlying": underlying, "legs": [clean_leg(l) for l in legs]}


def all_strategies() -> list[dict]:
    with _lock:
        return _read()


def create(body: dict) -> dict:
    with _lock:
        items = _read()
        s = {"id": uuid.uuid4().hex[:8], **body, "saved": int(time.time())}
        items.append(s)
        _write(items)
        return s


def update(sid: str, body: dict) -> dict:
    with _lock:
        items = _read()
        for s in items:
            if s["id"] == sid:
                s.update(body, saved=int(time.time()))
                _write(items)
                return s
    raise KeyError(sid)


def delete(sid: str) -> None:
    with _lock:
        items = _read()
        keep = [s for s in items if s["id"] != sid]
        if len(keep) == len(items):
            raise KeyError(sid)
        _write(keep)

"""Watchlists persisted as canonical instrument keys, so they survive switching data providers."""
from __future__ import annotations

import json
import threading
import uuid

from .config import DATA_DIR

FILE = DATA_DIR / "watchlists.json"

DEFAULT = [
    {"id": "indices", "name": "Indices", "keys": ["NIFTY|IDX", "BANKNIFTY|IDX", "FINNIFTY|IDX", "SENSEX|IDX", "BANKEX|IDX", "INDIAVIX|IDX"]},
    {"id": "favourites", "name": "Favourites",
     "keys": ["RELIANCE|EQ", "HDFCBANK|EQ", "ICICIBANK|EQ", "INFY|EQ", "TCS|EQ", "SBIN|EQ", "BHARTIARTL|EQ", "LT|EQ"]},
]

_lock = threading.Lock()


def _read() -> list[dict]:
    if FILE.exists():
        try:
            return json.loads(FILE.read_text())
        except Exception:
            pass
    return [dict(w, keys=list(w["keys"])) for w in DEFAULT]


def _write(lists: list[dict]) -> None:
    FILE.write_text(json.dumps(lists, indent=1))


def all_lists() -> list[dict]:
    with _lock:
        return _read()


def create(name: str) -> dict:
    with _lock:
        lists = _read()
        w = {"id": uuid.uuid4().hex[:8], "name": name.strip()[:40] or "Watchlist", "keys": []}
        lists.append(w)
        _write(lists)
        return w


def _mutate(list_id: str, fn) -> dict:
    with _lock:
        lists = _read()
        for w in lists:
            if w["id"] == list_id:
                fn(w, lists)
                _write(lists)
                return w
        raise KeyError(list_id)


def rename(list_id: str, name: str) -> dict:
    return _mutate(list_id, lambda w, _: w.update(name=name.strip()[:40] or w["name"]))


def delete(list_id: str) -> None:
    _mutate(list_id, lambda w, lists: lists.remove(w))


def add_key(list_id: str, key: str) -> dict:
    return _mutate(list_id, lambda w, _: None if key in w["keys"] else w["keys"].append(key))


def remove_key(list_id: str, key: str) -> dict:
    return _mutate(list_id, lambda w, _: w["keys"].remove(key) if key in w["keys"] else None)

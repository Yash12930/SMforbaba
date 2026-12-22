"""NSE's daily price files (bhavcopy): one small public file per session with every stock's open and close, so a days
scan of all NSE stocks needs no per-stock history calls.

The files are raw: not adjusted for splits, bonuses or demergers. A stock is only priced from them across sessions
where nothing like that can have happened (same ISIN, traded every session, never opened far below the last close);
the scanner takes any other stock from the provider's own adjusted candles. The provider's NIFTY candles say which
days were sessions: if a session's file isn't out yet, none of this is used until it is.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Callable, NamedTuple, Optional

import requests

from .config import DATA_DIR
from .greeks import IST

log = logging.getLogger("dayfiles")

URL = "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{:%Y%m%d}_F_0000.csv.zip"
SERIES = ("EQ", "BE", "BZ")   # a stock moves between these and keeps its symbol
GAP = 0.94                    # opened under this much of the last close: maybe a bonus / split / demerger
KEEP_SESSIONS = 32
RECHECK = 3600                # seconds between looks at the session calendar
RETRY = 300                   # after a failure (a file not out yet, no network)


class Table(NamedTuple):
    day: date                      # the date it was built on
    sessions: list[str]            # ISO dates, all before `day`
    closes: dict[str, list]        # symbol -> close per session (None: not traded)
    clean_from: dict[str, int]     # symbol -> first session its later closes compare fairly with


class DayFiles:
    def __init__(self, get_data: Callable, folder=DATA_DIR / "nse_daily") -> None:
        self._get_data = get_data
        self.folder = folder
        self._cv = threading.Condition()
        self._asked = False
        self._next = 0.0
        self._table: Optional[Table] = None
        self.error: Optional[str] = None
        threading.Thread(target=self._run, daemon=True, name="day-files").start()

    def _today(self) -> Optional[Table]:
        t = self._table
        return t if t and t.day == datetime.now(IST).date() else None

    def table(self) -> Optional[Table]:
        """Today's table, else None (and it is being fetched)."""
        if not self._get_data().daily_files:
            return None
        with self._cv:
            self._asked = True
            self._cv.notify()
        return self._today()

    @property
    def loading(self) -> bool:
        return self._get_data().daily_files and self.error is None and self._today() is None

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._asked:
                    self._cv.wait()
                self._asked = False
                due = time.time() >= self._next or (self._today() is None and self.error is None)
            if not due:
                time.sleep(1)
                continue
            try:
                self._build()
                self.error, self._next = None, time.time() + RECHECK
            except Exception as e:
                self.error, self._next = str(e), time.time() + RETRY
                log.warning("NSE daily files not used: %s", e)

    def _build(self) -> None:
        data, now = self._get_data(), datetime.now(IST)
        today = now.date()
        data.hist_wait()
        rows = data.candles(data.instruments.spot("NIFTY"), "1D", now - timedelta(days=70), now)
        days = sorted({datetime.fromtimestamp(r["time"], IST).date() for r in rows})
        days = [d for d in days if d < today][-KEEP_SESSIONS:]
        if len(days) < 2:
            raise RuntimeError("no session calendar")
        self.folder.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(6) as pool:
            files = list(pool.map(self._load, days))
        closes: dict[str, list] = {}
        clean: dict[str, int] = {}
        prev: dict[str, tuple] = {}               # symbol -> (session index, close, ISIN)
        for i, f in enumerate(files):
            for sym, (o, c, isin) in f.items():
                closes.setdefault(sym, [None] * len(days))[i] = c
                p = prev.get(sym)
                if not p or p[0] != i - 1 or p[2] != isin or o < p[1] * GAP:
                    clean[sym] = i
                prev[sym] = (i, c, isin)
        self._table = Table(today, [d.isoformat() for d in days], closes, clean)
        names = {f"{d:%Y%m%d}.json" for d in days}
        for old in self.folder.glob("*.json"):
            if old.name not in names:
                old.unlink(missing_ok=True)

    def _load(self, d: date) -> dict:
        """{symbol: [open, close, ISIN]} of one session, from disk or NSE."""
        path = self.folder / f"{d:%Y%m%d}.json"
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            pass
        r = requests.get(URL.format(d), headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        if r.status_code != 200:
            raise RuntimeError(f"NSE's file for {d} is not available (HTTP {r.status_code})")
        z = zipfile.ZipFile(io.BytesIO(r.content))
        out: dict[str, list] = {}
        with z.open(z.namelist()[0]) as f:
            for x in csv.DictReader(io.TextIOWrapper(f, "utf-8")):
                if x["TradDt"] != d.isoformat():
                    raise RuntimeError(f"NSE's file for {d} is dated {x['TradDt']}")
                if x["SctySrs"] in SERIES and (x["SctySrs"] == "EQ" or x["TckrSymb"] not in out):
                    o, c = float(x["OpnPric"] or 0), float(x["ClsPric"] or 0)
                    if o > 0 and c > 0:
                        out[x["TckrSymb"]] = [o, c, x["ISIN"]]
        if len(out) < 1000:
            raise RuntimeError(f"NSE's file for {d} has only {len(out)} stocks")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(out))
        tmp.replace(path)
        return out

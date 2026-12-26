"""Provider interface. A provider supplies market data and, optionally, acts as a broker."""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime
from typing import Optional

from ..config import DATA_DIR
from ..hub import TickHub
from ..instruments import InstrumentStore
from ..models import Instrument

log = logging.getLogger("provider")

INTERVALS = ("1m", "3m", "5m", "10m", "15m", "30m", "1h", "1D")


class ProviderError(Exception):
    pass


class Provider:
    name = "base"
    max_subscriptions: Optional[int] = None  # the live feed's token limit, if it has one
    hist_rate: Optional[float] = None        # historical-API calls a second, if limited
    daily_files = False                      # its NSE prices are the real ones, so NSE's daily files apply
    can_trade = False

    def __init__(self, hub: TickHub) -> None:
        self.hub = hub
        self.instruments = InstrumentStore()
        self.ready = False
        self.message = "starting"
        self._subscribed: set[int] = set()
        self._sub_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._hist_lock = threading.Lock()
        self._hist_next = 0.0
        self.feed_down_since: Optional[float] = None   # the live prices stopped then; None while they flow
        self.feed_gave_up = False   # no more reconnect attempts: only a restart brings the prices back

    # -- lifecycle ------------------------------------------------------
    def is_authenticated(self) -> bool:
        return True

    def login_url(self) -> Optional[str]:
        return None

    def start(self) -> None:
        """Blocking: load the instrument master and open the live feed. Safe to call again after login."""
        with self._start_lock:
            if self.ready:
                return
            if not self.is_authenticated():
                if "not set" not in self.message:  # keep "API key missing" style messages visible
                    self.message = f"Log in to {self.name} to start the feed"
                return
            try:
                self.message = "loading instruments"
                items = self.load_instruments()
                self.instruments.load(items)
                log.info("%s: %d instruments loaded", self.name, len(self.instruments))
                self.start_feed()
                self.ready = True
                self.message = "live"
                with self._sub_lock:
                    pending = list(self._subscribed)
                if pending:
                    self._do_subscribe(pending)
            except Exception as e:  # surface to the UI rather than crash the server
                log.exception("%s failed to start", self.name)
                self.message = f"start failed: {e}"

    def status(self) -> dict:
        return {
            "name": self.name,
            "authenticated": self.is_authenticated(),
            "ready": self.ready,
            "message": self.message,
            "login_url": None if self.is_authenticated() else f"/api/auth/{self.name}/login",
            "instruments": len(self.instruments),
            "feed_down_since": self.feed_down_since if self.ready else None,
            "feed_gave_up": self.feed_gave_up,
        }

    # -- data -----------------------------------------------------------
    def load_instruments(self) -> list[Instrument]:
        raise NotImplementedError

    def start_feed(self) -> None:
        raise NotImplementedError

    def is_streaming(self, token: int) -> bool:
        with self._sub_lock:
            return int(token) in self._subscribed

    def subscribe(self, tokens: list[int]) -> list[int]:
        """Stream these tokens. Returns the ones left out because the feed is at its token limit (quote them by REST)."""
        with self._sub_lock:
            new = list(dict.fromkeys(int(t) for t in tokens if int(t) not in self._subscribed))
            over = []
            if self.max_subscriptions is not None:
                room = max(self.max_subscriptions - len(self._subscribed), 0)
                new, over = new[:room], new[room:]
            self._subscribed.update(new)
        if over:
            log.warning("%s feed is at its %s-token limit: %d token(s) not streamed", self.name, self.max_subscriptions, len(over))
        if new and self.ready:
            self._do_subscribe(new)
        return over

    def _do_subscribe(self, tokens: list[int]) -> None:
        raise NotImplementedError

    def quotes(self, tokens: list[int]) -> dict[int, dict]:
        """REST snapshot, normalised like hub ticks. Also pushed into the hub."""
        raise NotImplementedError

    def hist_wait(self, weight: float = 1) -> None:
        """Background history fetchers (Analytics, Movers) take turns at hist_rate between them; the Chart tab's
        own calls get the rest of the limit. A call of weight 2 takes two turns: that fetcher goes at half the rate."""
        if not self.hist_rate:
            return
        with self._hist_lock:
            now = time.time()
            at = max(now, self._hist_next)
            self._hist_next = at + weight / self.hist_rate
        if at > now:
            time.sleep(at - now)

    def candles(self, inst: Instrument, interval: str, start: datetime, end: datetime) -> list[dict]:
        """Rows of {time (epoch seconds, UTC), open, high, low, close, volume} (+ oi for F&O)."""
        raise NotImplementedError

    # -- broker -------------------------------------------------------------
    def place_order(self, inst: Instrument, side: str, qty: int, order_type: str,
                    price: float, trigger_price: float, product: str, tag: Optional[str] = None) -> str:
        """The order id. ProviderError: refused, nothing placed. Any other error leaves it unknown whether the
        order was placed: the caller looks for tag (unique per order) in orders()."""
        raise ProviderError(f"{self.name} cannot place orders")

    def orders(self) -> list[dict]:
        """Today's orders: {id, time, symbol, exchange, token, side, qty, filled_qty, price, trigger_price,
        avg_price, order_type, product, status, message, tag}."""
        return []

    def cancel_order(self, order_id: str) -> None:
        raise ProviderError(f"{self.name} cannot cancel orders")

    def positions(self) -> list[dict]:
        return []

    def stream_prices(self, tokens: list[int], on_price) -> None:
        """Movers: keep exactly these tokens streaming to on_price(token, ltp, open, close), apart from the hub's
        feed (which orders are priced from). Called again and again; tokens past the stream's limit are left out."""

    def streaming(self) -> set[int]:
        """The tokens stream_prices is delivering right now; empty when it isn't connected."""
        return set()

    def snapshot(self, tokens: list[int]) -> dict[int, dict]:
        """{token: {ltp, open, close}} for many instruments at once (close = previous day's). Used by the scanner."""
        out = {}
        for t in tokens:
            q = self.hub.latest.get(t)
            if q and q.get("ltp"):
                out[t] = {"ltp": q["ltp"], "open": q.get("open"), "close": q.get("close")}
        return out

    def holdings(self) -> list[dict]:
        """Delivery holdings: {symbol, exchange, token, qty, t1_qty, avg_price, ltp, close}. Read-only."""
        return []

    def basket_margin(self, orders: list[dict], consider_positions: bool) -> dict:
        """Margin for orders placed together: {initial, final (with the hedge benefit), charges, orders: [each]}.
        orders: [{inst, side, qty, order_type, price, trigger_price, product}]."""
        raise ProviderError(f"{self.name} has no margin calculator; it comes from Kite")

    def funds(self) -> dict:
        """Margin available to trade, by segment: {"equity": float, "commodity": float}."""
        raise ProviderError(f"{self.name} has no funds")

    # -- token persistence --------------------------------------------------
    def _session_file(self):
        return DATA_DIR / f"session_{self.name}.json"

    def save_token(self, token: str) -> None:
        self._session_file().write_text(json.dumps({"token": token, "date": date.today().isoformat()}))

    def load_saved_token(self) -> Optional[str]:
        """Broker tokens are good for the trading day only, so ignore anything from an earlier date."""
        f = self._session_file()
        if not f.exists():
            return None
        try:
            d = json.loads(f.read_text())
            if d.get("date") == date.today().isoformat():
                return d.get("token")
        except Exception:
            pass
        return None

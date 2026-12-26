"""Zerodha Kite Connect provider: instruments, quotes, candles, KiteTicker feed and orders."""
from __future__ import annotations

import logging
import math
import time
from urllib.parse import quote
from datetime import datetime
from typing import Optional

from kiteconnect import KiteConnect, KiteTicker
from kiteconnect import exceptions as kex
from twisted.internet import reactor

from .. import config
from ..greeks import IST, note_exchange_time
from ..hub import normalize_tick
from ..instruments import BSE_INDICES, canonical_index_name, mcx_multiplier
from ..models import Instrument
from .base import Provider, ProviderError

log = logging.getLogger("kite")

if config.KITE_IPV4_ONLY:
    # Kite accepts API orders only from the whitelisted static IP, and api.kite.trade has IPv6 addresses too.
    # On a dual-stack connection (Airtel and most Indian ISPs) Windows would otherwise reach Kite over IPv6,
    # from an address that rotates, so orders would be refused even with the right IPv4 whitelisted.
    # This makes every HTTP request from this process (kiteconnect uses requests/urllib3) go over IPv4.
    import socket
    import urllib3.util.connection as _u3conn
    _u3conn.allowed_gai_family = lambda: socket.AF_INET

KITE_INTERVAL = {"1m": "minute", "3m": "3minute", "5m": "5minute", "10m": "10minute", "15m": "15minute",
                 "30m": "30minute", "1h": "60minute", "1D": "day"}
ORDER_TYPE = {"MARKET": "MARKET", "LIMIT": "LIMIT", "SL": "SL", "SL-M": "SL-M"}


def _auto_band(kind: str, ltp: float) -> float:
    """Kite's automatic market protection, % of LTP."""
    if kind in ("CE", "PE"):
        return 5 if ltp < 10 else 3 if ltp < 100 else 2 if ltp < 500 else 1
    return 2 if ltp < 100 else 1 if ltp < 500 else 0.5


SNAPSHOT_URL_BUDGET = 8000  # characters of query string per ohlc() call (~14,700 is where 414s start)


class KiteProvider(Provider):
    name = "kite"
    max_subscriptions = 2900  # Kite's websocket takes 3000 tokens; some room kept
    hist_rate = 2.0           # historical-API calls a second (Kite allows 3; the Chart tab needs some)
    daily_files = True
    can_trade = True
    MOVERS_MAX = 3000         # tokens on the Movers stream (a second websocket; Kite allows three)

    def __init__(self, hub) -> None:
        super().__init__(hub)
        if not config.KITE_API_KEY:
            self.message = "KITE_API_KEY is not set in .env"
        self.kite = KiteConnect(api_key=config.KITE_API_KEY or "unset")
        self.ticker: Optional[KiteTicker] = None
        self._mv: Optional[KiteTicker] = None     # the Movers stream
        self._mv_retry = 0.0
        self._mv_want: set[int] = set()
        self._mv_on: set[int] = set()             # subscribed on the open connection
        self.access_token = config.KITE_ACCESS_TOKEN or self.load_saved_token()
        if self.access_token:
            self.kite.set_access_token(self.access_token)
        self._refused = False     # Kite turned the login down while running: the page asks for a new one
        self._login_at = 0.0
        self.kite.set_session_expiry_hook(self._on_refused)

    # -- auth -------------------------------------------------------------
    def _on_refused(self) -> None:
        if time.time() - self._login_at > 15:  # not a call still out with the old token just after a login
            self._refused = True

    def start(self) -> None:
        if not self.ready:
            self._check_token()
        super().start()

    def _check_token(self) -> None:
        """Forget a login Kite no longer accepts (another login to the same app, a changed API key, a logout), so
        the page offers a new one. The instrument list loads without a valid login, so nothing else would notice."""
        for token in dict.fromkeys(t for t in (self.access_token, self.load_saved_token()) if t):
            self.kite.set_access_token(token)
            try:
                self.kite.profile()
            except kex.TokenException as e:
                log.warning("Kite refused the saved login (%s): log in again", e)
                if self.access_token == token:
                    self.access_token = None
                continue
            except Exception as e:  # no network, ...: not the login's fault
                log.warning("could not check the Kite login: %s", e)
            self.access_token, self._refused = token, False
            return
        if self.access_token:  # logged in while the old one was being checked
            self.kite.set_access_token(self.access_token)

    def status(self) -> dict:
        d = super().status()
        if self.ready and self._refused:
            d.update(message="Kite no longer accepts this login. Log in again", login_url=f"/api/auth/{self.name}/login")
        return d

    def is_authenticated(self) -> bool:
        return bool(config.KITE_API_KEY and self.access_token)

    def login_url(self) -> Optional[str]:
        if not config.KITE_API_KEY:
            raise ProviderError("Set KITE_API_KEY and KITE_API_SECRET in .env first")
        # Kite sends the login to the redirect URL saved for the app, whatever port that has, with these params added:
        # the server there passes it on to this one (main.kite_callback)
        return f"{self.kite.login_url()}&redirect_params=port%3D{config.PORT}"

    def complete_login(self, request_token: str) -> None:
        if not config.KITE_API_SECRET:
            raise ProviderError("KITE_API_SECRET is not set in .env")
        was = self._refused
        try:
            data = self.kite.generate_session(request_token, api_secret=config.KITE_API_SECRET)
        except Exception:
            self._refused = was  # it was the request token that was refused
            raise
        self._login_at = time.time()
        self.access_token = data["access_token"]
        self.kite.set_access_token(self.access_token)
        self.save_token(self.access_token)
        self._refused = False
        if self.ready:  # a new login while running: the streams are still on the old one
            reactor.callFromThread(self._restart_feed)

    def _restart_feed(self) -> None:
        """On the reactor thread."""
        old, self._mv = [self.ticker, self._mv], None
        self._mv_on, self._mv_retry = set(), 0.0
        self.start_feed()
        for kws in old:
            if kws:
                kws.stop_retry()
                if kws.is_connected():
                    kws.close()

    # -- instruments ------------------------------------------------------
    def load_instruments(self) -> list[Instrument]:
        items: list[Instrument] = []
        for row in self.kite.instruments("NSE"):
            seg, sym = row["segment"], row["tradingsymbol"]
            if seg == "INDICES":
                items.append(Instrument(row["instrument_token"], sym, "INDEX", canonical_index_name(sym), "IDX",
                                        tick_size=row["tick_size"] or 0.05, extra={"q": f"NSE:{sym}"}))
            elif seg == "NSE" and row["instrument_type"] == "EQ":
                items.append(Instrument(row["instrument_token"], sym, "NSE", sym, "EQ",
                                        lot_size=row["lot_size"] or 1, tick_size=row["tick_size"] or 0.05,
                                        extra={"q": f"NSE:{sym}"}))
        for row in self.kite.instruments("NFO"):
            kind = row["instrument_type"]
            if kind not in ("CE", "PE", "FUT"):
                continue
            items.append(Instrument(
                row["instrument_token"], row["tradingsymbol"], "NFO", row["name"], kind,
                expiry=row["expiry"], strike=float(row["strike"]) if kind != "FUT" else None,
                lot_size=int(row["lot_size"]), tick_size=row["tick_size"] or 0.05,
                extra={"q": f"NFO:{row['tradingsymbol']}"},
            ))
        for row in self.kite.instruments("BSE"):
            seg, sym = row["segment"], row["tradingsymbol"]
            if seg == "INDICES":
                name = canonical_index_name(sym)
                if name in BSE_INDICES:
                    items.append(Instrument(row["instrument_token"], sym, "INDEX", name, "IDX",
                                            tick_size=row["tick_size"] or 0.05, extra={"q": f"BSE:{sym}"}))
            elif seg == "BSE" and row["instrument_type"] == "EQ":
                items.append(Instrument(row["instrument_token"], sym, "BSE", sym, "EQ",
                                        lot_size=row["lot_size"] or 1, tick_size=row["tick_size"] or 0.05,
                                        extra={"q": f"BSE:{sym}"}))
        for row in self.kite.instruments("BFO"):
            kind, name = row["instrument_type"], canonical_index_name(row["name"] or "")
            if kind not in ("CE", "PE", "FUT") or name not in BSE_INDICES:
                continue  # index derivatives only (SENSEX, BANKEX, SENSEX 50)
            items.append(Instrument(
                row["instrument_token"], row["tradingsymbol"], "BFO", name, kind,
                expiry=row["expiry"], strike=float(row["strike"]) if kind != "FUT" else None,
                lot_size=int(row["lot_size"]), tick_size=row["tick_size"] or 0.05,
                extra={"q": f"BFO:{row['tradingsymbol']}"},
            ))
        for row in self.kite.instruments("MCX"):
            kind = row["instrument_type"]
            if kind not in ("CE", "PE", "FUT"):
                continue
            lot = int(row["lot_size"] or 1)
            items.append(Instrument(
                row["instrument_token"], row["tradingsymbol"], "MCX", row["name"], kind,
                expiry=row["expiry"], strike=float(row["strike"]) if kind != "FUT" else None,
                lot_size=lot, tick_size=row["tick_size"] or 0.05, multiplier=mcx_multiplier(row["name"], lot),
                extra={"q": f"MCX:{row['tradingsymbol']}"},
            ))
        return items

    # -- live feed --------------------------------------------------------
    @staticmethod
    def _more(q: dict) -> dict:
        """What hub.more keeps of a full-mode tick or a REST quote, which name some fields differently."""
        def first(*names):
            return next((q[n] for n in names if q.get(n) is not None), None)
        at, depth = q.get("last_trade_time"), q.get("depth") or {}
        levels = {k: [(x["price"], x["quantity"], x["orders"]) for x in depth[side]] for k, side in (("bids", "buy"), ("asks", "sell")) if depth.get(side)}
        out = {"buy_qty": first("total_buy_quantity", "buy_quantity"), "sell_qty": first("total_sell_quantity", "sell_quantity"),
               "ltq": first("last_traded_quantity", "last_quantity"), "atp": first("average_traded_price", "average_price"),
               "ltt": (at if at.tzinfo else at.replace(tzinfo=IST)).timestamp() if isinstance(at, datetime) else None,
               "oi_high": q.get("oi_day_high"), "oi_low": q.get("oi_day_low"), **levels}
        if q.get("upper_circuit_limit") is not None:  # REST only
            out.update(circuit_low=q.get("lower_circuit_limit"), circuit_high=q["upper_circuit_limit"], circuit_at=time.time())
        return {k: v for k, v in out.items() if v is not None}

    def start_feed(self) -> None:
        kws = KiteTicker(config.KITE_API_KEY, self.access_token)

        def on_ticks(ws, ticks):
            out = []
            for t in ticks:
                ohlc = t.get("ohlc") or {}
                depth = t.get("depth") or {}
                buy, sell = depth.get("buy") or [], depth.get("sell") or []
                ex = t.get("exchange_timestamp")
                if ex is not None:
                    inst = self.instruments.get(t["instrument_token"])
                    if inst:  # Kite's datetimes are IST without a zone
                        note_exchange_time(inst.exchange, (ex if ex.tzinfo else ex.replace(tzinfo=IST)).timestamp())
                out.append(normalize_tick(
                    t["instrument_token"], t.get("last_price", 0.0), ohlc.get("close"),
                    open=ohlc.get("open"), high=ohlc.get("high"), low=ohlc.get("low"),
                    volume=t.get("volume_traded"), oi=t.get("oi"),
                    bid=buy[0]["price"] if buy else None, ask=sell[0]["price"] if sell else None, more=self._more(t),
                ))
            self.hub.push_many(out)

        def on_connect(ws, response):
            with self._sub_lock:
                toks = list(self._subscribed)
            if toks:
                ws.subscribe(toks)
                ws.set_mode(ws.MODE_FULL, toks)
            self.message = "live"
            self.feed_down_since = None
            self.feed_gave_up = False

        # a stream replaced after a new login has no more say
        def on_close(ws, code, reason):
            if ws is not self.ticker:
                return
            self.feed_down_since = self.feed_down_since or time.time()
            self.message = f"ticker closed: {reason}"
            log.warning("kite ticker closed %s %s", code, reason)

        def on_error(ws, code, reason):
            log.warning("kite ticker error %s %s", code, reason)

        def on_reconnect(ws, attempt):  # also when the very first connection fails, which on_close never hears of
            if ws is self.ticker:
                self.feed_down_since = self.feed_down_since or time.time()

        def on_noreconnect(ws):
            if ws is not self.ticker:
                return
            self.feed_gave_up = True
            log.error("kite ticker gave up reconnecting")

        kws.on_ticks, kws.on_connect, kws.on_close, kws.on_error = on_ticks, on_connect, on_close, on_error
        kws.on_reconnect, kws.on_noreconnect = on_reconnect, on_noreconnect
        self.ticker = kws
        kws.connect(threaded=True)

    def _do_subscribe(self, tokens: list[int]) -> None:
        if self.ticker and self.ticker.is_connected():
            self.ticker.subscribe(tokens)
            self.ticker.set_mode(self.ticker.MODE_FULL, tokens)
        # otherwise on_connect subscribes everything in self._subscribed

    # Movers' own websocket. Nothing from it goes to the hub: quote-mode ticks carry no bid / ask, and orders are
    # priced from the hub's. Everything here runs on the reactor thread, which the main ticker started.
    def stream_prices(self, tokens, on_price) -> None:
        self._mv_want = set(tokens[:self.MOVERS_MAX])
        if not self.ticker or not self.ticker.is_connected():
            return
        reactor.callFromThread(self._mv_sync, on_price)

    def streaming(self) -> set[int]:
        return self._mv_on if self._mv and self._mv.is_connected() else set()

    def _mv_sync(self, on_price) -> None:
        if self._mv is None:
            if time.time() < self._mv_retry:
                return
            self._mv_retry = time.time() + 60
            kws = KiteTicker(config.KITE_API_KEY, self.access_token)

            def on_ticks(ws, ticks):
                for t in ticks:
                    ohlc = t.get("ohlc") or {}
                    if t.get("last_price"):
                        on_price(t["instrument_token"], t["last_price"], ohlc.get("open"), ohlc.get("close"))

            def on_connect(ws, response):
                self._mv_on = set()
                self._mv_subscribe()

            def on_close(ws, code, reason):
                if self._mv is not kws:
                    return
                self._mv_on = set()
                log.warning("movers stream closed %s %s", code, reason)

            def on_noreconnect(ws):   # gave up: a new one is opened a minute later
                if self._mv is kws:
                    self._mv, self._mv_retry = None, time.time() + 60

            kws.on_ticks, kws.on_connect, kws.on_close, kws.on_noreconnect = on_ticks, on_connect, on_close, on_noreconnect
            kws.on_error = lambda ws, code, reason: log.warning("movers stream error %s %s", code, reason)
            self._mv = kws
            kws.connect(threaded=True)
        elif self._mv.is_connected():
            self._mv_subscribe()

    def _mv_subscribe(self) -> None:
        gone, new = list(self._mv_on - self._mv_want), list(self._mv_want - self._mv_on)
        if gone:
            self._mv.unsubscribe(gone)
        if new:
            self._mv.subscribe(new)
            self._mv.set_mode(self._mv.MODE_QUOTE, new)
        if gone or new:
            self._mv_on = set(self._mv_want)

    def quotes(self, tokens: list[int]) -> dict[int, dict]:
        keys = {}
        for t in tokens:
            inst = self.instruments.get(t)
            if inst:
                keys[inst.extra["q"]] = inst.token
        out: dict[int, dict] = {}
        names = list(keys)
        for i in range(0, len(names), 500):
            for k, q in self.kite.quote(names[i:i + 500]).items():
                ohlc = q.get("ohlc") or {}
                depth = q.get("depth") or {}
                buy, sell = depth.get("buy") or [], depth.get("sell") or []
                tok = q.get("instrument_token") or keys[k]
                out[tok] = normalize_tick(
                    tok, q.get("last_price", 0.0), ohlc.get("close"),
                    open=ohlc.get("open"), high=ohlc.get("high"), low=ohlc.get("low"),
                    volume=q.get("volume"), oi=q.get("oi"),
                    bid=buy[0]["price"] if buy and buy[0]["price"] else None,
                    ask=sell[0]["price"] if sell and sell[0]["price"] else None, more=self._more(q),
                )
        self.hub.push_many(list(out.values()))
        return out

    def candles(self, inst: Instrument, interval: str, start: datetime, end: datetime) -> list[dict]:
        rows = self.kite.historical_data(inst.token, start, end, KITE_INTERVAL[interval], oi=inst.exchange in ("NFO", "BFO", "MCX"))
        return [{"time": int(r["date"].timestamp()), "open": r["open"], "high": r["high"], "low": r["low"],
                 "close": r["close"], "volume": r.get("volume", 0), **({"oi": r["oi"]} if "oi" in r else {})} for r in rows]

    # -- broker -----------------------------------------------------------
    # Kite answered with one of these: the order was refused and not placed. Others (a timeout, General /
    # Data / Network exceptions) leave it unknown, so the caller looks the order up by its tag.
    REFUSED = (kex.InputException, kex.OrderException, kex.TokenException, kex.PermissionException)

    def place_order(self, inst, side, qty, order_type, price, trigger_price, product, tag=None) -> str:
        params = dict(
            variety=self.kite.VARIETY_REGULAR, exchange=inst.exchange,
            tradingsymbol=inst.symbol, transaction_type=side, quantity=int(qty), product=product,
            order_type=ORDER_TYPE[order_type], validity=self.kite.VALIDITY_DAY,
        )
        if tag:
            params["tag"] = tag
        if order_type in ("LIMIT", "SL"):
            params["price"] = price
        if order_type in ("SL", "SL-M"):
            params["trigger_price"] = trigger_price
        if order_type == "MARKET":
            params["market_protection"] = self._protection(inst, side)
            log.info("MARKET %s %s %s: market_protection %s", side, qty, inst.symbol, params["market_protection"])
        elif order_type == "SL-M":
            # Since April 2026 Kite rejects API market and SL-M orders without market protection;
            # -1 lets Kite apply its automatic protection band
            params["market_protection"] = -1
        try:
            return str(self.kite.place_order(**params))
        except self.REFUSED as e:
            raise ProviderError(f"kite rejected the order: {e}")

    PROTECT_TICKS = 2  # ticks past the best offer / bid that a MARKET order's limit reaches
    PROTECT_MIN_TICKS = 5  # MARKET_PROTECTION_MAX never caps the distance below this many ticks

    def _quote(self, inst) -> dict:
        """LTP, best bid and best offer: from the feed when fresh, else one REST quote."""
        q = self.hub.latest.get(inst.token) or {}
        if q.get("ltp") and q.get("bid") and q.get("ask") and time.time() - q.get("ts", 0) <= 5:
            return q
        try:
            r = self.kite.quote([f"{inst.exchange}:{inst.symbol}"]).get(f"{inst.exchange}:{inst.symbol}") or {}
        except Exception as e:
            log.warning("quote for market protection failed: %s", e)
            return {}
        depth = r.get("depth") or {}
        buy, sell = depth.get("buy") or [], depth.get("sell") or []
        return {"ltp": r.get("last_price"),
                "bid": buy[0]["price"] if buy and buy[0].get("price") else None,
                "ask": sell[0]["price"] if sell and sell[0].get("price") else None}

    def _protection(self, inst, side) -> int:
        """Kite turns an API MARKET order into a LIMIT at LTP ± market_protection %. Its automatic band (-1) is
        5% for options under Rs 10, less than one tick on a Rs 0.40 option, so the order can sit at LTP waiting
        for the offer to come down. This sets the % from the live quote so the limit reaches the best offer
        (buy) or bid (sell) plus PROTECT_TICKS ticks, and fills at once. The distance is capped at
        MARKET_PROTECTION_MAX % of LTP (at least PROTECT_MIN_TICKS ticks), so a one-sided book can't fill it far
        away: with a wider spread the order may rest as a limit. Never below Kite's automatic band.
        -1 when MARKET_PROTECTION=auto, or there is no usable quote."""
        if config.MARKET_PROTECTION != "quote":
            return -1
        q = self._quote(inst)
        ltp = q.get("ltp")
        tick = inst.tick_size or 0.05
        if not ltp or ltp <= 0:
            return -1
        if side == "BUY":
            if not q.get("ask"):
                return -1
            best = q["ask"]
            pct, cap = (best + self.PROTECT_TICKS * tick) / ltp * 100 - 100, 100
        else:
            if not q.get("bid"):
                return -1
            best = q["bid"]
            target = max(best - self.PROTECT_TICKS * tick, tick)
            pct, cap = 100 - target / ltp * 100, math.floor(100 - tick / ltp * 100)  # keep the limit at least a tick
            if cap < 1:
                return -1
        widest = max(config.MARKET_PROTECTION_MAX / 100 * ltp, self.PROTECT_MIN_TICKS * tick) / ltp * 100
        if pct > widest + 1e-9:
            log.warning("%s %s: wide spread (LTP %s, best %s %s): market protection capped at %.1f%%; the order "
                        "may rest as a limit", side, inst.symbol, ltp, "offer" if side == "BUY" else "bid", best, widest)
            pct = max(math.floor(widest + 1e-9), 1)  # whole %: rounded down, so never past the cap
        return int(min(max(math.ceil(pct - 1e-9), _auto_band(inst.kind, ltp)), cap))

    def orders(self) -> list[dict]:
        out = []
        for o in self.kite.orders():
            out.append({
                "id": o["order_id"], "time": str(o.get("order_timestamp") or ""), "symbol": o["tradingsymbol"],
                "exchange": o["exchange"], "token": o.get("instrument_token"), "side": o["transaction_type"],
                "qty": o["quantity"], "filled_qty": o.get("filled_quantity", 0), "price": o.get("price") or 0,
                "trigger_price": o.get("trigger_price") or 0, "avg_price": o.get("average_price") or 0,
                "order_type": o["order_type"], "product": o["product"], "status": o["status"],
                "message": o.get("status_message") or "", "variety": o.get("variety", "regular"),
                "tag": o.get("tag"),
            })
        out.sort(key=lambda r: r["time"], reverse=True)
        return out

    def cancel_order(self, order_id: str) -> None:
        variety = next((o["variety"] for o in self.orders() if o["id"] == order_id), self.kite.VARIETY_REGULAR)
        self.kite.cancel_order(variety=variety, order_id=order_id)

    def positions(self) -> list[dict]:
        return [{
            "symbol": p["tradingsymbol"], "exchange": p["exchange"], "token": p["instrument_token"],
            "product": p["product"], "qty": p["quantity"], "avg_price": p["average_price"],
            "ltp": p["last_price"], "pnl": p["pnl"], "multiplier": p.get("multiplier") or 1,
        } for p in self.kite.positions().get("net", [])]

    def snapshot(self, tokens: list[int]) -> dict[int, dict]:
        # ohlc() is GET-only with every instrument in the URL, and the server answers 414 once the URL gets too
        # long. Numeric tokens ("408065") are about half the length of "NSE:RELIANCE", and batches are cut by
        # encoded length as well as by the documented 1000-instrument cap.
        keys = [str(t) for t in tokens if self.instruments.get(t)]
        batches, cur, size = [], [], 0
        for k in keys:
            n = len(quote(k, safe="")) + 3   # "i=" + value + "&"
            if cur and (size + n > SNAPSHOT_URL_BUDGET or len(cur) >= 1000):
                batches.append(cur)
                cur, size = [], 0
            cur.append(k)
            size += n
        if cur:
            batches.append(cur)
        out: dict[int, dict] = {}
        errors = []
        for b, batch in enumerate(batches):
            if b:
                time.sleep(1.05)   # quote endpoints allow about one call per second
            try:
                for v in self.kite.ohlc(batch).values():
                    ohlc = v.get("ohlc") or {}
                    out[int(v["instrument_token"])] = {"ltp": v.get("last_price"), "open": ohlc.get("open"), "close": ohlc.get("close")}
            except Exception as e:   # keep the batches that worked
                errors.append(str(e))
        if errors and not out:
            raise ProviderError(errors[0])
        if errors:
            log.warning("snapshot: %d of %d batches failed: %s", len(errors), len(batches), errors[0][:200])
        return out

    def basket_margin(self, orders: list[dict], consider_positions: bool) -> dict:
        params = [dict(exchange=o["inst"].exchange, tradingsymbol=o["inst"].symbol, transaction_type=o["side"],
                       variety=self.kite.VARIETY_REGULAR, product=o["product"], order_type=ORDER_TYPE[o["order_type"]],
                       quantity=int(o["qty"]), price=float(o.get("price") or 0), trigger_price=float(o.get("trigger_price") or 0))
                  for o in orders]
        r = self.kite.basket_order_margins(params, consider_positions="true" if consider_positions else "false")
        total = lambda b: round(float((b or {}).get("total") or 0), 2)
        each = r.get("orders") or []
        # per-order charges: the basket's own charges block can leave out transaction tax (Kite's docs)
        charges = sum(float(((x.get("charges") or {}).get("total")) or 0) for x in each)
        return {"initial": total(r.get("initial")), "final": total(r.get("final")), "charges": round(charges, 2),
                "orders": [total(x) for x in each]}

    def funds(self) -> dict:
        # "net": what is available to trade in that segment
        return {seg: round(float(v.get("net") or 0), 2) for seg, v in (self.kite.margins() or {}).items()
                if isinstance(v, dict) and v.get("enabled", True)}

    def holdings(self) -> list[dict]:
        return [{
            "symbol": h["tradingsymbol"], "exchange": h["exchange"], "token": h["instrument_token"],
            "qty": (h.get("quantity") or 0) + (h.get("t1_quantity") or 0), "t1_qty": h.get("t1_quantity") or 0,
            "avg_price": h["average_price"], "ltp": h["last_price"], "close": h.get("close_price") or h["last_price"],
        } for h in self.kite.holdings()]

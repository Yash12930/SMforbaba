"""Arrow Trading provider (pyarrow-client): instruments, quotes, candles, DataStream feed and orders.

Arrow returns prices as integers in paise on REST quotes, candles and the binary
data stream; `_px` converts them (switches: ARROW_REST_PAISE / ARROW_WS_PAISE).
"""
from __future__ import annotations

import csv
import io
import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Optional

import requests
from pyarrow_client import (ArrowClient, ArrowStreams, DataMode, Exchange, OrderType, ProductType, QuoteMode,
                            Retention, TransactionType, Variety)

from .. import config
from ..greeks import IST
from ..hub import normalize_tick
from ..instruments import canonical_index_name
from ..models import Instrument
from .base import Provider, ProviderError

log = logging.getLogger("arrow")

ARROW_INTERVAL = {"1m": "min", "5m": "5min", "15m": "15min", "1h": "hour", "1D": "day"}
ORDER_TYPE = {"MARKET": OrderType.MARKET, "LIMIT": OrderType.LIMIT,
              "SL": OrderType.STOP_LOSS_LIMIT, "SL-M": OrderType.STOP_LOSS_MARKET}
PRODUCT = {"MIS": ProductType.MIS, "NRML": ProductType.NRML, "CNC": ProductType.CNC}
PRODUCT_NAME = {"I": "MIS", "M": "NRML", "C": "CNC"}
# e.g. NIFTY16JUN26C23150, NIFTY27OCT26F, JIOFIN23NOV26C257.5
FO_SYMBOL = re.compile(r"^(?P<name>.+?)(?P<exp>\d{2}[A-Z]{3}\d{2})(?P<kind>[CPF])(?P<strike>[\d.]*)$")


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _parse_expiry(s: str) -> Optional[date]:
    s = (s or "").strip()
    for fmt in ("%d-%b-%Y", "%d%b%y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s.title() if "%b" in fmt else s, fmt).date()
        except ValueError:
            continue
    return None


class ArrowProvider(Provider):
    name = "arrow"
    can_trade = True

    def __init__(self, hub) -> None:
        super().__init__(hub)
        if not config.ARROW_APP_ID:
            self.message = "ARROW_APP_ID is not set in .env"
        self.client = ArrowClient(app_id=config.ARROW_APP_ID or "unset", timeout=15)
        self.streams: Optional[ArrowStreams] = None
        self.access_token = config.ARROW_ACCESS_TOKEN or self.load_saved_token()
        if self.access_token:
            self.client.set_token(self.access_token)
        elif config.ARROW_APP_ID and config.ARROW_USER_ID and config.ARROW_PASSWORD and config.ARROW_TOTP_SECRET:
            try:
                self.auto_login()
            except Exception as e:
                log.warning("arrow auto-login failed: %s", e)
                self.message = f"auto-login failed: {e}"

    # -- auth -------------------------------------------------------------
    def is_authenticated(self) -> bool:
        return bool(config.ARROW_APP_ID and self.access_token)

    def login_url(self) -> Optional[str]:
        if not config.ARROW_APP_ID:
            raise ProviderError("Set ARROW_APP_ID and ARROW_APP_SECRET in .env first")
        return self.client.login_url()

    def complete_login(self, request_token: str) -> None:
        if not config.ARROW_APP_SECRET:
            raise ProviderError("ARROW_APP_SECRET is not set in .env")
        self.client.login(request_token=request_token, api_secret=config.ARROW_APP_SECRET)
        self._store_token()

    def auto_login(self) -> None:
        self.client.auto_login(user_id=config.ARROW_USER_ID, password=config.ARROW_PASSWORD,
                               api_secret=config.ARROW_APP_SECRET, totp_secret=config.ARROW_TOTP_SECRET)
        self._store_token()

    def _store_token(self) -> None:
        token = self.client.get_token()
        if not token:
            raise ProviderError("Arrow login returned no token")
        self.access_token = token
        self.save_token(token)

    @staticmethod
    def _px(v: Any, paise: bool) -> float:
        x = _num(v)
        return x / 100.0 if paise else x

    # -- instruments ------------------------------------------------------
    def _download_master(self) -> str:
        r = requests.get(f"{self.client.root_url}/all", timeout=60,
                         headers={"appID": config.ARROW_APP_ID, "token": self.access_token})
        r.raise_for_status()
        return r.content.decode("utf-8-sig", errors="replace")

    def load_instruments(self) -> list[Instrument]:
        items: list[Instrument] = []
        for row in csv.DictReader(io.StringIO(self._download_master())):
            try:
                inst = self._row_to_instrument({(k or "").strip(): (v or "").strip() for k, v in row.items()})
            except Exception:
                inst = None
            if inst:
                items.append(inst)
        return items

    def _row_to_instrument(self, r: dict) -> Optional[Instrument]:
        exch, seg = r.get("Exchange", "").upper(), r.get("ExchSeg", "").upper()
        tsym = r.get("TradingSymbol") or r.get("Symbol")
        token = int(_num(r.get("Token"), -1))
        if token < 0 or not tsym:
            return None
        lot = int(_num(r.get("LotSize"), 1)) or 1
        tick = _num(r.get("TickSize"), 0.05)
        if tick >= 1:  # tick size given in paise
            tick /= 100.0
        tick = tick or 0.05
        extra = {"tsym": tsym}

        if "IDX" in seg or r.get("Segment", "").upper() in ("INDEX", "IDX"):
            name = canonical_index_name(r.get("Symbol") or tsym)
            return Instrument(token, tsym, "INDEX", name, "IDX", tick_size=tick, extra=extra)

        if exch == "NSE" and "FO" in seg:
            m = FO_SYMBOL.match(tsym.upper())
            opt = r.get("OptionType", "").upper()
            expiry = _parse_expiry(r.get("Expiry", "")) or (_parse_expiry(m.group("exp")) if m else None)
            if not expiry:
                return None
            underlying = r.get("Underlying", "").upper()
            name = underlying if underlying and not underlying.isdigit() else (m.group("name") if m else r.get("Symbol", ""))
            if opt in ("CE", "PE") or (m and m.group("kind") in "CP" and m.group("strike")):
                kind = opt if opt in ("CE", "PE") else ("CE" if m.group("kind") == "C" else "PE")
                strike = _num(m.group("strike")) if m and m.group("strike") else _num(r.get("StrikePrice"))
                return Instrument(token, tsym, "NFO", name, kind, expiry=expiry, strike=strike,
                                  lot_size=lot, tick_size=tick, extra=extra)
            return Instrument(token, tsym, "NFO", name, "FUT", expiry=expiry, lot_size=lot, tick_size=tick, extra=extra)

        if exch == "NSE" and tsym.upper().endswith("-EQ"):
            name = r.get("Symbol") or tsym[:-3]
            return Instrument(token, tsym, "NSE", name.upper().removesuffix("-EQ"), "EQ",
                              lot_size=lot, tick_size=tick, extra=extra)
        return None

    # -- live feed --------------------------------------------------------
    def start_feed(self) -> None:
        self.streams = ArrowStreams(appID=config.ARROW_APP_ID, token=self.access_token, debug=False)
        ds = self.streams.data_stream
        paise = config.ARROW_WS_PAISE

        def on_ticks(t):
            if not t.ltp:
                return
            px = lambda v: self._px(v, paise) if v else None  # noqa: E731
            bids, asks = getattr(t, "bids", None) or [], getattr(t, "asks", None) or []
            self.hub.push(normalize_tick(
                t.token, px(t.ltp), px(t.close), open=px(t.open), high=px(t.high), low=px(t.low),
                volume=t.volume or None, oi=t.oi or None,
                bid=px(bids[0].get("price")) if bids else None, ask=px(asks[0].get("price")) if asks else None,
            ))

        def on_connect():
            with self._sub_lock:
                toks = list(self._subscribed)
            if toks:
                self.streams.subscribe_market_data(DataMode.FULL, toks)
            self.message = "live"

        def on_disconnect(*_):
            self.message = "data stream disconnected (reconnecting)"

        def on_error(err):
            log.warning("arrow data stream error: %s", err)

        ds.on_ticks, ds.on_connect, ds.on_disconnect, ds.on_error = on_ticks, on_connect, on_disconnect, on_error
        self.streams.connect_data_stream()

    def _do_subscribe(self, tokens: list[int]) -> None:
        if self.streams is None:
            return
        try:
            if self.streams.get_status().get("data_stream") == "connected":
                self.streams.subscribe_market_data(DataMode.FULL, tokens)
        except Exception as e:
            log.warning("arrow subscribe failed: %s", e)

    def _exchange(self, inst: Instrument) -> Exchange:
        return {"NSE": Exchange.NSE, "NFO": Exchange.NFO, "INDEX": Exchange.INDEX}[inst.exchange]

    def quotes(self, tokens: list[int]) -> dict[int, dict]:
        insts = [i for i in (self.instruments.get(t) for t in tokens) if i]
        out: dict[int, dict] = {}
        paise = config.ARROW_REST_PAISE
        for i in range(0, len(insts), 50):
            batch = insts[i:i + 50]
            rows = self.client.get_quotes(QuoteMode.FULL, symbols=[(x.symbol, self._exchange(x)) for x in batch]) or []
            for q in rows:
                tok = int(_num(q.get("token"), -1))
                if tok not in self.instruments.by_token:
                    continue
                bids, asks = q.get("bids") or [], q.get("asks") or []
                px = lambda v: self._px(v, paise) if v else None  # noqa: E731
                out[tok] = normalize_tick(
                    tok, px(q.get("ltp")) or 0.0, px(q.get("close")), open=px(q.get("open")),
                    high=px(q.get("high")), low=px(q.get("low")), volume=q.get("volume"), oi=q.get("oi"),
                    bid=px(bids[0].get("price")) if bids else None, ask=px(asks[0].get("price")) if asks else None,
                )
        self.hub.push_many(list(out.values()))
        return out

    def candles(self, inst: Instrument, interval: str, start: datetime, end: datetime) -> list[dict]:
        fmt = "%Y-%m-%dT%H:%M:%S"
        frm, to = start.astimezone(IST).strftime(fmt), end.astimezone(IST).strftime(fmt)
        iv = ARROW_INTERVAL[interval]
        if inst.kind == "IDX":
            raw = self.client.candle_data(exchange=Exchange.NSE, token=str(inst.token), interval=iv,
                                          from_timestamp=frm, to_timestamp=to)
        elif inst.kind == "EQ":
            raw = self.client.historical_data("NSECM", iv, frm, to, symbol=inst.name)
        else:
            raw = self.client.historical_data(
                "NSEFO", iv, frm, to, underlying=inst.name, expiry=inst.expiry.strftime("%d-%b-%Y"),
                option_type=inst.kind if inst.kind in ("CE", "PE") else "XX",
                strike=int(round(inst.strike * 100)) if inst.strike else None)
        return self._parse_candles(raw)

    def _parse_candles(self, raw: Any) -> list[dict]:
        if isinstance(raw, dict):
            raw = raw.get("candles") or raw.get("data") or raw.get("rows") or []
        paise = config.ARROW_REST_PAISE
        out = []
        for row in raw or []:
            if isinstance(row, dict):
                ts = row.get("time") or row.get("timestamp") or row.get("t")
                o, h, l, c, v = (row.get(k) for k in ("open", "high", "low", "close", "volume"))
            else:
                ts, o, h, l, c = row[:5]
                v = row[5] if len(row) > 5 else 0
            out.append({"time": self._epoch(ts), "open": self._px(o, paise), "high": self._px(h, paise),
                        "low": self._px(l, paise), "close": self._px(c, paise), "volume": int(_num(v))})
        out.sort(key=lambda r: r["time"])
        return out

    @staticmethod
    def _epoch(ts: Any) -> int:
        if isinstance(ts, (int, float)) or (isinstance(ts, str) and ts.isdigit()):
            n = float(ts)
            return int(n / 1000 if n > 1e12 else n)
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return int(dt.timestamp())

    # -- broker -----------------------------------------------------------
    def place_order(self, inst, side, qty, order_type, price, trigger_price, product) -> str:
        market = order_type in ("MARKET", "SL-M")
        return str(self.client.place_order(
            exchange=self._exchange(inst), symbol=inst.symbol, quantity=int(qty), disclosed_quantity=0,
            product=PRODUCT[product], order_type=ORDER_TYPE[order_type], variety=Variety.REGULAR,
            transaction_type=TransactionType.BUY if side == "BUY" else TransactionType.SELL,
            price=0 if market else float(price), validity=Retention.DAY,
            trigger_price=float(trigger_price) if order_type in ("SL", "SL-M") else None,
            mpp=True if market else False,
        ))

    def orders(self) -> list[dict]:
        out = []
        for o in self.client.get_order_book() or []:
            side = str(o.get("transactionType", "")).upper()
            out.append({
                "id": str(o.get("id")), "time": str(o.get("orderTime") or o.get("timeStamp") or ""),
                "symbol": o.get("symbol"), "exchange": o.get("exchange"), "token": o.get("token"),
                "side": "BUY" if side in ("B", "BUY") else "SELL", "qty": int(_num(o.get("quantity"))),
                "filled_qty": int(_num(o.get("cumulativeFillQty"))), "price": _num(o.get("price")),
                "trigger_price": _num(o.get("triggerPrice")), "avg_price": _num(o.get("averagePrice")),
                "order_type": o.get("order"), "product": PRODUCT_NAME.get(str(o.get("product")), o.get("product")),
                "status": o.get("orderStatus"), "message": o.get("rejectReason") or "",
            })
        out.sort(key=lambda r: r["time"], reverse=True)
        return out

    def cancel_order(self, order_id: str) -> None:
        self.client.cancel_order(order_id)

    def positions(self) -> list[dict]:
        out = []
        for p in self.client.get_positions() or []:
            qty = int(_num(p.get("qty")))
            avg, ltp = _num(p.get("avgPrice")), _num(p.get("ltp"))
            buy_q, sell_q = _num(p.get("dayBuyQty")), _num(p.get("daySellQty"))
            realised = min(buy_q, sell_q) * (_num(p.get("daySellAvgPrice")) - _num(p.get("dayBuyAvgPrice")))
            out.append({
                "symbol": p.get("symbol"), "exchange": p.get("exchange"), "token": p.get("token"),
                "product": PRODUCT_NAME.get(str(p.get("product")), p.get("product")), "qty": qty,
                "avg_price": avg, "ltp": ltp, "pnl": round(realised + (ltp - avg) * qty, 2),
            })
        return out

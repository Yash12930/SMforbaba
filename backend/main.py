"""FastAPI app: REST + websocket API for the terminal, and the static frontend."""
from __future__ import annotations

import math

import asyncio
import json
import logging
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import baskets, config, strategies, watchlists
from . import forward as fwdmod
from .analytics import Analytics
from .forward import current_rate, forward, parity_tokens
from .greeks import IST, expiry_close, greeks, implied_vol, market_now, years_to_expiry
from .hub import Client, TickHub
from .models import order_product, order_slices, price_error
from .pairs import Pairs
from .paper import PaperBroker
from .providers import Provider, ProviderError, make_provider
from .algos import AlgoEngine, AlgoError, clean_atm, live_expiries
from .scanner import MAX_DAYS, MAX_MINUTES, UNIVERSES, Scanner
from .expr.evaluator import Evaluator
from .expr.functions import reference as function_reference

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("terminal")

hub = TickHub()
data: Provider = make_provider(config.DATA_PROVIDER, hub)
providers: dict[str, Provider] = {data.name: data}
paper = PaperBroker(hub)
if config.BROKER == "paper":
    broker = paper
elif config.BROKER == data.name:
    broker = data
else:
    broker = make_provider(config.BROKER, hub)
    providers[broker.name] = broker


class Desk:
    """Where orders go, plus the algos and formula evaluator that trade through it.

    The main desk (PORT) uses BROKER. When BROKER isn't paper, a paper desk is also served on PAPER_PORT: it
    shares this process's login, price feed, instruments, scanner and watchlists, so it costs no extra Kite
    connection or rate limit, but it has its own simulated orders, positions and algos.
    """

    def __init__(self, name: str, brk: Provider, algo_file) -> None:
        self.name, self.broker = name, brk
        self.evaluator = Evaluator(lambda: data, lambda: brk, hub)
        self.algos = AlgoEngine(lambda: data, lambda: brk, self._algo_place, hub, self.evaluator,
                                config.ALGO_INTERVAL, state_file=algo_file, desk=name)

    @property
    def paper(self) -> bool:
        return self.broker is paper

    def _algo_place(self, token: int, side: str, qty: int, order_type: str, price: float, product: str,
                    trigger_price: float = 0, go=None) -> list[str]:
        return _place(OrderIn(token=token, side=side, qty=qty, order_type=order_type, price=price,
                              trigger_price=trigger_price, product=product), self, go)


desks = {"main": Desk("main", broker, config.DATA_DIR / "algos.json")}
if broker is not paper and config.PAPER_PORT and config.PAPER_PORT != config.PORT:
    desks["paper"] = Desk("paper", paper, config.DATA_DIR / "algos_paper.json")
scanner = Scanner(lambda: data, config.SCAN_INTERVAL, config.SCAN_MAX_MINUTES)


def _desk(request) -> Desk:
    """The desk a request came in on, by the port it reached (works for HTTP and websocket requests)."""
    server = request.scope.get("server") or (None, None)
    if "paper" in desks and server[1] == config.PAPER_PORT:
        return desks["paper"]
    return desks["main"]


def _start_in_background(p: Provider) -> None:
    threading.Thread(target=p.start, daemon=True, name=f"start-{p.name}").start()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(hub.run())
    for p in providers.values():
        _start_in_background(p)
    for d in desks.values():
        d.algos.start_loop()
    scanner.start_loop()
    yield
    task.cancel()


app = FastAPI(title="Gamma Desk", lifespan=lifespan)


@app.middleware("http")
async def no_stale_frontend(request, call_next):
    # make browsers revalidate the page and its scripts, so an update is picked up on a normal reload
    resp = await call_next(request)
    if not request.url.path.startswith(("/api/", "/ws")):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


def _require_ready() -> None:
    if not data.ready:
        raise HTTPException(503, f"{data.name}: {data.message}")


def _inst(token: int):
    inst = data.instruments.get(token)
    if not inst:
        raise HTTPException(404, f"unknown instrument {token}")
    return inst


def _ensure_quotes(tokens: list[int]) -> None:
    """Subscribe, and REST-fill anything the feed hasn't ticked yet or can't stream (at its token limit)."""
    over = set(data.subscribe(tokens) or [])
    missing = [t for t in tokens if t in over or t not in hub.latest]
    if missing:
        try:
            data.quotes(missing)
        except Exception as e:
            log.warning("quote snapshot failed: %s", e)


fwdmod.RATE = fwdmod.MarketRate(lambda: data)
analytics = Analytics(data, hub, _ensure_quotes)
pairs = Pairs(data)


# -- status & auth ------------------------------------------------------------
@app.get("/api/status")
def status(request: Request):
    d = _desk(request)
    return {
        "data": data.status(),
        "broker": d.broker.status(),
        "providers": {n: p.status() for n, p in providers.items()},
        "live_orders": not d.paper and config.ALLOW_LIVE_ORDERS,
        "order_mode": "paper" if d.paper else ("live" if config.ALLOW_LIVE_ORDERS else "live-locked"),
        "desk": d.name,
        "account": config.ACCOUNT_NAME,
        "desks": {n: (config.PAPER_PORT if n == "paper" else config.PORT) for n in desks},
        "underlying": config.UNDERLYING,
        "notify_seconds": config.NOTIFY_SECONDS,
    }


@app.get("/api/auth/{name}/login")
def auth_login(name: str):
    p = providers.get(name)
    if not p:
        raise HTTPException(404, f"{name} is not configured as DATA_PROVIDER or BROKER")
    try:
        return RedirectResponse(p.login_url())
    except ProviderError as e:
        raise HTTPException(400, str(e))


def _finish_login(name: str, request_token: Optional[str]):
    p = providers.get(name)
    if not p or not request_token:
        raise HTTPException(400, "missing provider or request token")
    try:
        p.complete_login(request_token)
    except Exception as e:
        log.exception("login failed")
        raise HTTPException(400, f"{name} login failed: {e}")
    _start_in_background(p)
    return RedirectResponse("/")


@app.get("/api/auth/kite/callback")
def kite_callback(request: Request):
    port = request.query_params.get("port") or ""
    if port and port != str(config.PORT):  # another account's login: its app's redirect URL has this server's port
        if not port.isdigit() or int(port) not in config.account_ports():
            raise HTTPException(400, f"login for port {port[:10]}, which no .env file here uses")
        return RedirectResponse(str(request.url.replace(port=int(port))))
    return _finish_login("kite", request.query_params.get("request_token"))


# -- instruments & quotes -----------------------------------------------------
@app.get("/api/search")
def search(q: str, limit: int = 30, options: bool = False, expiry: Optional[str] = None):
    """options=true also lists options for a bare name (NIFTY), nearest expiry and closest to the money first.
    expiry=YYYY-MM-DD keeps only contracts expiring that day."""
    _require_ready()
    try:
        exp = date.fromisoformat(expiry) if expiry else None
    except ValueError:
        raise HTTPException(400, "expiry must be YYYY-MM-DD")
    store = data.instruments

    def ref(name: str) -> Optional[float]:
        und = store.spot(name) or next(iter(store.futures(name)), None)
        if not und:
            return None
        _ensure_quotes([und.token])  # a name nobody has looked at yet has no live price
        return hub.ltp(und.token)

    return [i.to_dict() for i in store.search(q, min(limit, 100), options=options, ref=ref, expiry=exp)]


@app.get("/api/instrument/{token}")
def instrument(token: int):
    _require_ready()
    return _inst(token).to_dict()


@app.get("/api/spot")
def spot(underlying: str = config.UNDERLYING):
    _require_ready()
    inst = data.instruments.spot(underlying)
    if not inst:
        raise HTTPException(404, f"no spot instrument for {underlying}")
    vix = data.instruments.spot("INDIAVIX")
    sensex = data.instruments.spot("SENSEX")
    return {"spot": inst.to_dict(), "vix": vix.to_dict() if vix else None, "sensex": sensex.to_dict() if sensex else None}


@app.get("/api/quotes")
def quotes(tokens: str):
    _require_ready()
    toks = [int(t) for t in tokens.split(",") if t.strip().isdigit()][:500]
    _ensure_quotes(toks)
    return {t: hub.latest.get(t) for t in toks}


CANDLE_LOOKBACK = {"1m": 4, "5m": 20, "15m": 50, "1h": 150, "1D": 900, "1W": 1990}  # days; Kite gives at most 2000 of daily


def _weekly(rows: list[dict]) -> list[dict]:
    """Daily candles joined into Monday-to-Sunday weeks (IST), each stamped on its Monday."""
    out: list[dict] = []
    for r in rows:
        monday = r["time"] - datetime.fromtimestamp(r["time"], IST).weekday() * 86400
        if out and out[-1]["time"] // 86400 == monday // 86400:
            w = out[-1]
            w["high"], w["low"] = max(w["high"], r["high"]), min(w["low"], r["low"])
            w["close"] = r["close"]
            w["volume"] = (w.get("volume") or 0) + (r.get("volume") or 0)
            if "oi" in r:
                w["oi"] = r["oi"]
        else:
            out.append({**r, "time": monday})
    return out


@app.get("/api/candles")
def candles(token: int, interval: str = "5m"):
    _require_ready()
    if interval not in CANDLE_LOOKBACK:
        raise HTTPException(400, f"interval must be one of {list(CANDLE_LOOKBACK)}")
    inst = _inst(token)
    end = datetime.now().astimezone()
    try:
        start = end - timedelta(days=CANDLE_LOOKBACK[interval])
        if interval == "1W":
            start -= timedelta(days=start.weekday())  # a whole first week
            rows = _weekly(data.candles(inst, "1D", start.replace(hour=0, minute=0, second=0, microsecond=0), end))
        else:
            rows = data.candles(inst, interval, start, end)
    except Exception as e:
        log.warning("candles failed: %s", e)
        raise HTTPException(502, f"candles unavailable from {data.name}: {e}")
    data.subscribe([token])
    return {"instrument": inst.to_dict(), "interval": interval, "candles": rows}


@app.get("/api/pair")
def pair(a: str, b: str, interval: str = "1D"):
    """Two instruments (by key, e.g. RELIANCE|EQ) on the bars they share, plus their daily closes."""
    _require_ready()
    if interval not in CANDLE_LOOKBACK:
        raise HTTPException(400, f"interval must be one of {list(CANDLE_LOOKBACK)}")
    insts = []
    for k in (a, b):
        inst = data.instruments.by_key.get(k)
        if not inst:
            raise HTTPException(404, f"{k.split('|')[0]} is not listed")
        insts.append(inst)
    try:
        out = pairs.series(*insts, interval, CANDLE_LOOKBACK[interval], _weekly)
    except Exception as e:
        log.warning("pair candles failed: %s", e)
        raise HTTPException(502, f"candles unavailable from {data.name}: {e}")
    _ensure_quotes([i.token for i in insts])
    return {"a": insts[0].to_dict(), "b": insts[1].to_dict(), "interval": interval, **out}


# -- option chain -------------------------------------------------------------
@app.get("/api/underlyings")
def underlyings():
    _require_ready()
    names = data.instruments.option_underlyings()
    return sorted(names, key=lambda n: n != config.UNDERLYING)  # store order otherwise: indices, commodities, stocks


@app.get("/api/expiries")
def expiries(underlying: str = config.UNDERLYING):
    _require_ready()
    return [e.isoformat() for e in data.instruments.expiries(underlying)]


@app.get("/api/contracts")
def contracts(name: str, expiry: Optional[str] = None):
    """What can be picked for a name: its spot, futures and live option expiries; with expiry, also that expiry's
    strikes, [strike, CE token, PE token]. No prices."""
    _require_ready()
    store, name = data.instruments, name.strip().upper()
    spot, futs, exps = store.spot(name), store.futures(name), live_expiries(store, name)
    if not (spot or futs or exps):
        raise HTTPException(404, f"no instrument called {name}")
    out = {"name": name, "spot": spot.to_dict() if spot else None, "futures": [f.to_dict() for f in futs],
           "expiries": [e.isoformat() for e in exps]}
    if expiry:
        try:
            chain = store.chain(name, date.fromisoformat(expiry))
        except ValueError:
            raise HTTPException(400, "expiry must be YYYY-MM-DD")
        out["strikes"] = [[k, *(chain[k][s].token if s in chain[k] else None for s in ("CE", "PE"))] for k in sorted(chain)]
    return out


@app.get("/api/atm")
def atm(request: Request, name: str, kind: str, steps: int = 0, expiry: str = ""):
    """The contract an ATM leg is on now (expiry empty: the nearest), with the ATM strike."""
    _require_ready()
    try:
        x = clean_atm(data.instruments, {"name": name, "kind": kind, "steps": steps, "expiry": expiry})
        inst, strike = _desk(request).algos.atm_contract(x)
    except AlgoError as e:
        raise HTTPException(400, str(e))
    return {**inst.to_dict(), "atm_strike": strike}


def _leg(inst, spot: float, t: float, r: float) -> dict:
    q = hub.latest.get(inst.token) or {}
    ltp = q.get("ltp")
    bid, ask = q.get("bid"), q.get("ask")
    # price IV off the mid when the book is two-sided, else the last trade
    ref = (bid + ask) / 2 if bid and ask and ask >= bid else ltp
    is_call = inst.kind == "CE"
    iv = implied_vol(ref, spot, inst.strike, t, r, is_call) if ref else None
    g = greeks(spot, inst.strike, t, r, iv, is_call) if iv else {}
    return {
        "token": inst.token, "symbol": inst.symbol, "ltp": ltp, "change": q.get("change"),
        "change_pct": q.get("change_pct"), "oi": q.get("oi"), "volume": q.get("volume"),
        "bid": bid, "ask": ask, "iv": round(iv * 100, 2) if iv else None,
        **{k: round(v, 4) for k, v in g.items()},
    }


@app.get("/api/optionchain")
def option_chain(underlying: str = config.UNDERLYING, expiry: Optional[str] = None,
                 strikes: int = config.OPTION_CHAIN_STRIKES):
    """strikes: how many each side of ATM; 0 = every strike."""
    _require_ready()
    store = data.instruments
    exps = store.expiries(underlying)
    if not exps:
        raise HTTPException(404, f"no options listed for {underlying}")
    exp = date.fromisoformat(expiry) if expiry else exps[0]
    chain = store.chain(underlying, exp)
    if not chain:
        raise HTTPException(404, f"no {underlying} options for {exp}")
    any_leg = next(iter(next(iter(chain.values())).values()))
    und, und_is_fut = store.option_underlying(any_leg)   # MCX: the matching future, else the spot
    futs = store.futures(underlying)
    fut = und if und_is_fut else (futs[0] if futs else None)
    _ensure_quotes(list({x.token for x in (und, fut) if x}))
    spot = hub.ltp(und.token) if und else None
    if not spot and fut:
        und, und_is_fut, spot = fut, True, hub.ltp(fut.token)
    if not spot:
        raise HTTPException(503, f"no live price for {underlying} yet")

    all_strikes = sorted(chain)
    atm = min(all_strikes, key=lambda k: abs(k - spot))
    i = all_strikes.index(atm)
    window = all_strikes if strikes <= 0 else all_strikes[max(0, i - strikes): i + strikes + 1]
    legs = [chain[k][side] for k in window for side in ("CE", "PE") if side in chain[k]]
    t = years_to_expiry(exp, exchange=any_leg.exchange)
    r = current_rate()
    _ensure_quotes(list({leg.token for leg in legs} | (set() if und_is_fut else set(parity_tokens(chain, spot, t, r)))))

    # priced off the forward (Black-76) = Black-Scholes on the discounted forward. The forward is the future itself
    # for options on a future, else implied by the market (put-call parity; see forward.py)
    if und_is_fut:
        fwd, fwd_src = spot, "future"
    else:
        fwd, fwd_src = forward(store, lambda x: hub.latest.get(x.token), underlying, exp, spot, t, r, chain)
    s_eff = fwd * math.exp(-r * t)
    rows, ce_oi, pe_oi = [], 0, 0
    for k in window:
        row = {"strike": k}
        for side in ("CE", "PE"):
            if side in chain[k]:
                row[side.lower()] = _leg(chain[k][side], s_eff, t, r)
        ce_oi += (row.get("ce") or {}).get("oi") or 0
        pe_oi += (row.get("pe") or {}).get("oi") or 0
        rows.append(row)

    def pain(s: float) -> float:
        return sum(((r.get("ce") or {}).get("oi") or 0) * max(s - r["strike"], 0) +
                   ((r.get("pe") or {}).get("oi") or 0) * max(r["strike"] - s, 0) for r in rows)

    # ATM IV: at the strike nearest the forward (ATM-forward)
    atm_f = min((row["strike"] for row in rows), key=lambda k: abs(k - fwd))
    atm_row = next(row for row in rows if row["strike"] == atm_f)
    ivs = [x for x in ((atm_row.get("ce") or {}).get("iv"), (atm_row.get("pe") or {}).get("iv")) if x]
    lot = next(iter(chain[atm].values())).lot_size
    return {
        "underlying": underlying, "exchange": legs[0].exchange if legs else None, "expiry": exp.isoformat(), "expiries": [e.isoformat() for e in exps],
        "spot": spot, "spot_token": und.token if und else None, "underlying_is_future": und_is_fut,
        "future": {"token": fut.token, "symbol": fut.symbol, "expiry": fut.expiry.isoformat() if fut.expiry else None,
                   "ltp": hub.ltp(fut.token), "tick_size": fut.tick_size or 0.05} if fut else None,
        "multiplier": any_leg.multiplier, "expiry_close": expiry_close(exp, any_leg.exchange).strftime("%H:%M"),
        # the market's clock (ms): now while the session is open, else its last close; the builder values from here
        "asof": int(market_now(any_leg.exchange).timestamp() * 1000),
        # forward = spot * e^(carry * years): what the Strategy Builder prices with (0 when spot is the future)
        "forward": round(fwd, 2), "forward_source": fwd_src,
        "carry": 0.0 if und_is_fut or t <= 0 else math.log(fwd / spot) / t,
        "atm": atm, "lot_size": lot, "tick_size": any_leg.tick_size or 0.05, "dte": round(t * 365, 2), "years": t, "rate": r,
        "rate_source": fwdmod.RATE.source() if fwdmod.RATE else "default (RISK_FREE_RATE)",
        "pcr": round(pe_oi / ce_oi, 3) if ce_oi else None,
        "max_pain": min((r["strike"] for r in rows), key=pain) if ce_oi or pe_oi else None,
        "atm_iv": round(sum(ivs) / len(ivs), 2) if ivs else None,
        "rows": rows,
    }


# -- F&O list -----------------------------------------------------------------
# -- analytics ------------------------------------------------------------------
@app.get("/api/analytics/oi")
def analytics_oi(underlying: str = config.UNDERLYING, expiry: Optional[str] = None, strikes: int = 15, track: str = ""):
    """OI by strike (+ change since the previous session); PCR, max pain and the tracked contracts' OI through the
    session. track: comma-separated tokens."""
    _require_ready()
    exps = data.instruments.expiries(underlying)
    if not exps:
        raise HTTPException(404, f"no options listed for {underlying}")
    try:
        exp = date.fromisoformat(expiry) if expiry else exps[0]
        return analytics.oi(underlying, exp, max(1, min(strikes, 40)),
                            [int(t) for t in track.split(",") if t.strip().isdigit()][:8])
    except ValueError:
        raise HTTPException(400, "expiry must be YYYY-MM-DD")
    except LookupError as e:
        raise HTTPException(503, str(e))


@app.get("/api/analytics/buildup")
def analytics_buildup(segment: str = "stocks"):
    """Near-month futures: price change and OI change since the previous session."""
    _require_ready()
    if segment not in ("stocks", "indices", "all"):
        raise HTTPException(400, "segment must be stocks, indices or all")
    try:
        return analytics.buildup(segment)
    except Exception as e:
        raise HTTPException(502, str(e))


@app.get("/api/analytics/vol")
def analytics_vol(underlying: str = config.UNDERLYING, smile: str = "", strikes: int = 12):
    """ATM IV of every expiry (term structure) and the IV smile of the chosen expiries (comma-separated)."""
    _require_ready()
    try:
        chosen = [date.fromisoformat(x) for x in smile.split(",") if x.strip()][:4]
    except ValueError:
        raise HTTPException(400, "smile: expiries as YYYY-MM-DD")
    try:
        return analytics.vol(underlying, chosen, max(3, min(strikes, 30)))
    except LookupError as e:
        raise HTTPException(503, str(e))
    except Exception as e:
        raise HTTPException(502, str(e))


@app.get("/api/fno")
def fno():
    _require_ready()
    return data.instruments.fno_underlyings()


# -- watchlists ---------------------------------------------------------------
def _resolve(w: dict) -> dict:
    items = []
    for k in w["keys"]:
        inst = data.instruments.by_key.get(k) if data.ready else None
        items.append({"key": k, "instrument": inst.to_dict() if inst else None})
    return {"id": w["id"], "name": w["name"], "items": items}


class NameIn(BaseModel):
    name: str


class ItemIn(BaseModel):
    token: int


@app.get("/api/watchlists")
def get_watchlists():
    return [_resolve(w) for w in watchlists.all_lists()]


@app.post("/api/watchlists")
def create_watchlist(body: NameIn):
    return _resolve(watchlists.create(body.name))


@app.patch("/api/watchlists/{list_id}")
def rename_watchlist(list_id: str, body: NameIn):
    try:
        return _resolve(watchlists.rename(list_id, body.name))
    except KeyError:
        raise HTTPException(404, "watchlist not found")


@app.delete("/api/watchlists/{list_id}")
def delete_watchlist(list_id: str):
    try:
        watchlists.delete(list_id)
    except KeyError:
        raise HTTPException(404, "watchlist not found")
    return {"ok": True}


@app.post("/api/watchlists/{list_id}/items")
def add_item(list_id: str, body: ItemIn):
    _require_ready()
    try:
        return _resolve(watchlists.add_key(list_id, _inst(body.token).key))
    except KeyError:
        raise HTTPException(404, "watchlist not found")


@app.delete("/api/watchlists/{list_id}/items")
def remove_item(list_id: str, key: str):
    try:
        return _resolve(watchlists.remove_key(list_id, key))
    except KeyError:
        raise HTTPException(404, "watchlist not found")


# -- orders -------------------------------------------------------------------
class OrderIn(BaseModel):
    token: int
    side: str                   # BUY | SELL
    qty: int                    # units (lots x lot size for F&O)
    order_type: str = "MARKET"  # MARKET | LIMIT | SL | SL-M
    price: float = 0
    trigger_price: float = 0
    product: str = "NRML"       # MIS | NRML | CNC


class BasketIn(BaseModel):
    orders: list[OrderIn]


def _product(inst, product: str) -> str:
    return order_product(inst.exchange, product)


def _target(inst, desk: Desk):
    """The broker's own instrument for inst, once this desk may send orders at all (the live-orders lock)."""
    broker = desk.broker
    if broker is paper:
        data.subscribe([inst.token])
        return inst
    if not config.ALLOW_LIVE_ORDERS:
        raise HTTPException(403, "Live orders are locked. Set ALLOW_LIVE_ORDERS=true in .env to send real orders.")
    if not broker.is_authenticated():
        raise HTTPException(401, f"log in to {broker.name} first")
    target = inst if broker is data else broker.instruments.by_key.get(inst.key)
    if not target:
        raise HTTPException(400, f"{inst.symbol} not found in {broker.name}'s instrument list")
    return target


def _held(desk: Desk, cache: dict) -> dict:
    """{(broker token, product): net qty}, read fresh from the broker once per cache."""
    if "pos" not in cache:
        try:
            rows = desk.broker.positions()
        except Exception as e:
            raise HTTPException(502, f"could not read positions to check the quantity: {e}")
        pos: dict = {}
        for p in rows:
            k = (int(p["token"]), str(p["product"]).upper())
            pos[k] = pos.get(k, 0) + int(p.get("qty") or 0)
        cache["pos"] = pos
    return cache["pos"]


def _validate(o: OrderIn, desk: Desk, cache: Optional[dict] = None) -> dict:
    """Every check an order gets before it is sent; nothing is sent here. cache: shared by a basket's orders
    (positions read once, and what each reducing order closes is taken off for the next)."""
    _require_ready()
    inst = _inst(o.token)
    side, otype, product = o.side.upper(), o.order_type.upper(), o.product.upper()
    if inst.kind == "IDX":
        raise HTTPException(400, "indices are not tradable; trade the future or options")
    if side not in ("BUY", "SELL"):
        raise HTTPException(400, "side must be BUY or SELL")
    if otype not in ("MARKET", "LIMIT", "SL", "SL-M"):
        raise HTTPException(400, "order_type must be MARKET, LIMIT, SL or SL-M")
    err = price_error(inst, otype, o.price, o.trigger_price)
    if err:
        raise HTTPException(400, err)
    if o.qty <= 0:
        raise HTTPException(400, f"quantity must be a positive multiple of the lot size ({inst.lot_size})")
    product = _product(inst, product)
    target = _target(inst, desk)
    if o.qty % inst.lot_size:
        # allowed only to close part of an open position: one left off a lot multiple when the exchange
        # revised the lot size can still be squared off
        pos = _held(desk, cache if cache is not None else {})
        k = (int(target.token), product)
        held = pos.get(k, 0)
        if not (side == "SELL" and 0 < o.qty <= held) and not (side == "BUY" and 0 < o.qty <= -held):
            raise HTTPException(400, f"quantity must be a positive multiple of the lot size ({inst.lot_size}), "
                                     "or reduce an open position of that product")
        pos[k] = held - o.qty if side == "SELL" else held + o.qty
    return {"inst": inst, "target": target, "side": side, "order_type": otype, "product": product, "qty": int(o.qty),
            "price": float(o.price or 0), "trigger_price": float(o.trigger_price or 0)}


UNKNOWN = "order status unknown: check Orders before retrying"


def _by_tag(broker, tag: str) -> Optional[str]:
    """The id of today's order sent with this tag, if the order book shows one (read a few times: an order
    accepted just before a timeout can take a moment to appear)."""
    for i in range(3):
        if i:
            time.sleep(1)
        try:
            for r in broker.orders():
                if r.get("tag") == tag:
                    return str(r["id"])
        except Exception as e:
            log.warning("order book read after a failed placement: %s", e)
    return None


class PartlySent(HTTPException):
    """A sliced order stopped part way: order_ids (sent_qty units) went out, the rest was not sent."""

    def __init__(self, status: int, detail: str, order_ids: list[str], sent_qty: int) -> None:
        super().__init__(status, detail)
        self.order_ids, self.sent_qty = order_ids, sent_qty


SLICE_GAP = 0.12  # seconds between a sliced order's slices on a live desk: Kite takes at most 10 orders a second


def _send(v: dict, desk: Desk, go=None) -> list[str]:
    """Send one validated order; its order ids. Above the freeze quantity it goes out as several orders (slices)
    one after another. A slice that fails stops the rest: PartlySent if earlier slices went out (they stand).
    go(): checked before each further slice; False (the algo was stopped) sends no more."""
    qtys = order_slices(v["inst"], v["qty"])
    ids: list[str] = []
    for n, q in enumerate(qtys):
        try:
            if n:
                if go is not None and not go():
                    raise HTTPException(409, "stopped meanwhile")
                if not desk.paper:
                    time.sleep(SLICE_GAP)
            ids.append(_send_one({**v, "qty": q}, desk))
        except HTTPException as e:
            if not ids:
                raise
            sent = sum(qtys[:n])
            log.error("%s %s %s: slice %d of %d failed after %s went out: %s", v["side"], v["qty"],
                      v["inst"].symbol, n + 1, len(qtys), ", ".join(ids), e.detail)
            raise PartlySent(e.status_code, f"only {sent} of {v['qty']} sent (slice {n + 1} of {len(qtys)}: "
                                            f"{e.detail}); order(s) {', '.join(ids)} stand", ids, sent)
    if len(ids) > 1:
        log.info("%s %s %s sent in %d slices (freeze quantity): %s", v["side"], v["qty"], v["inst"].symbol,
                 len(ids), ", ".join(ids))
    return ids


def _send_one(v: dict, desk: Desk) -> str:
    """Send one order (one slice). Each order carries a unique tag, so an error that leaves its fate unclear
    (a timeout after the broker accepted it) is settled from the order book, never by sending it again."""
    broker = desk.broker
    tag = "GD" + uuid.uuid4().hex[:18]  # Kite: alphanumeric, at most 20 characters
    try:
        oid = broker.place_order(v["target"], v["side"], v["qty"], v["order_type"], v["price"], v["trigger_price"],
                                 v["product"], tag=tag)
    except ProviderError as e:  # refused: nothing was placed
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception("order placement failed; looking it up by tag %s", tag)
        oid = _by_tag(broker, tag)
        if not oid:
            raise HTTPException(502, f"{UNKNOWN} ({broker.name}: {e})")
        log.warning("order %s (tag %s) was placed despite the error", oid, tag)
    hub.event({"type": "orders"})
    return str(oid)


def _place(o: OrderIn, desk: Desk, go=None) -> list[str]:
    return _send(_validate(o, desk), desk, go)


@app.post("/api/orders")
def place_order(o: OrderIn, request: Request):
    """order_ids: one per slice (one unless above the freeze quantity); order_id: the first."""
    ids = _place(o, _desk(request))
    return {"order_id": ids[0], "order_ids": ids}


BUY_SETTLE = 3.0                       # seconds a basket waits for its buys' first status before the sells
DEAD = ("REJECTED", "CANCELLED")


def _label(o: OrderIn) -> str:
    inst = data.instruments.get(o.token)
    return f"{o.side.upper()} {o.qty} {inst.symbol if inst else o.token}"


def _dead_buys(broker, ids: dict) -> dict:
    """{order id: reason} for the basket's buys the broker rejected or cancelled after accepting them (a hedge
    refused for margin comes back this way), read until each has a status past validation or BUY_SETTLE ends."""
    out, end = {}, time.time() + BUY_SETTLE
    while True:
        try:
            book = {str(r["id"]): r for r in broker.orders()}
        except Exception as e:
            log.warning("basket: order book read failed: %s", e)
            book = {}
        pending = False
        for oid in ids:
            r = book.get(oid)
            st = str((r or {}).get("status") or "").upper()
            if st in DEAD:
                out[oid] = f"{st.lower()}: {(r or {}).get('message') or ''}".rstrip(": ")
            elif not st or ("PENDING" in st and st != "TRIGGER PENDING") or "REQ" in st:
                pending = True
        if not pending or time.time() >= end:
            return out
        time.sleep(0.4)


@app.post("/api/orders/basket")
def place_basket(b: BasketIn, request: Request):
    """Every order is checked first; if any can't go, nothing is sent (400 listing each problem). Then buys go
    first, so hedges are in place before short legs. A buy that isn't placed (or is rejected right after) holds
    back every sell: no short goes out without its hedge. results[].status: placed | failed | rejected | not sent |
    partly sent (an order above the freeze quantity whose later slices failed). order_ids: one per slice."""
    desk = _desk(request)
    _require_ready()
    if not b.orders:
        raise HTTPException(400, "no orders")
    cache, checked, problems = {}, [], []
    for o in b.orders:
        try:
            checked.append((o, _validate(o, desk, cache)))
        except HTTPException as e:
            if e.status_code in (401, 403, 502, 503):  # the desk, not the order: same for every order
                raise HTTPException(e.status_code, f"Nothing sent: {e.detail}")
            problems.append(f"{_label(o)}: {e.detail}")
    if problems:
        raise HTTPException(400, "Nothing sent. " + "; ".join(problems))
    results, failed, buys = [], None, {}
    checked.sort(key=lambda x: x[1]["side"] != "BUY")
    for o, v in checked:
        row = {"token": o.token, "symbol": v["inst"].symbol, "side": v["side"], "qty": v["qty"]}
        if v["side"] == "SELL" and failed is None and buys:
            dead = _dead_buys(desk.broker, buys)
            if dead:
                for r in results:
                    ids = r.get("order_ids") or []
                    why = next((dead[i] if len(ids) == 1 else f"order {i} (slice {n + 1} of {len(ids)}) {dead[i]}"
                                for n, i in enumerate(ids) if i in dead), None)
                    if why:  # a sliced buy: one slice rejected is the hedge not (fully) in place
                        r.update(ok=False, status="rejected", error=why)
                failed = next(r["symbol"] for r in results if r["status"] == "rejected")
            buys = {}
        if v["side"] == "SELL" and failed is not None:
            results.append({**row, "ok": False, "status": "not sent", "error": f"BUY {failed} failed"})
            continue
        try:
            ids = _send(v, desk)
            results.append({**row, "ok": True, "status": "placed", "order_id": ids[0], "order_ids": ids})
            if v["side"] == "BUY":
                buys.update(dict.fromkeys(ids, True))
        except PartlySent as e:  # some slices out: not the order as asked, so like a failed one (holds back sells)
            results.append({**row, "ok": False, "status": "partly sent", "error": e.detail,
                            "order_id": e.order_ids[0], "order_ids": e.order_ids})
            if v["side"] == "BUY" and failed is None:
                failed = row["symbol"]
        except HTTPException as e:
            results.append({**row, "ok": False, "status": "failed", "error": e.detail})
            if v["side"] == "BUY" and failed is None:
                failed = row["symbol"]
    count = lambda st: sum(r["status"] == st for r in results)
    return {"results": results, "placed": count("placed"),
            "failed": count("failed") + count("rejected") + count("partly sent"),
            "not_sent": count("not sent")}


class MarginIn(BaseModel):
    orders: list[OrderIn]


@app.post("/api/margin")
def margin(body: MarginIn, request: Request):
    """Kite's margin for these orders placed together (with the hedge benefit), and what is available.
    On the live desk it counts your open positions and compares with your funds; on a paper desk neither."""
    _require_ready()
    kite = providers.get("kite")
    if not kite:
        raise HTTPException(501, "margin comes from Kite, which isn't connected here")
    if not kite.is_authenticated():
        raise HTTPException(401, "log in to Kite to see margin")
    if not body.orders:
        raise HTTPException(400, "no orders")
    orders, segs = [], set()
    for o in body.orders:
        inst = _inst(o.token)
        target = inst if kite is data else kite.instruments.by_key.get(inst.key)
        if not target or inst.kind == "IDX":
            raise HTTPException(400, f"{inst.symbol} can't be traded")
        otype = o.order_type.upper()
        err = next((f"{inst.symbol}: {w} must be a finite number" for w, v in (("price", o.price), ("trigger price", o.trigger_price))
                    if not math.isfinite(v)), None)
        if err:
            raise HTTPException(400, err)
        orders.append({"inst": target, "side": o.side.upper(), "qty": o.qty, "order_type": otype,
                       "price": o.price, "trigger_price": o.trigger_price, "product": _product(inst, o.product.upper())})
        segs.add("commodity" if inst.exchange == "MCX" else "equity")
    live = _desk(request).broker is kite
    try:
        out = kite.basket_margin(orders, consider_positions=live)
    except Exception as e:
        raise HTTPException(502, f"Kite margin: {getattr(e, 'message', None) or e}")
    out.update(live=live, available=None, segment=None)
    if live and len(segs) == 1:
        seg = segs.pop()
        try:
            out.update(available=kite.funds().get(seg), segment=seg)
        except Exception as e:
            log.warning("funds: %s", e)
    return out


# -- baskets ------------------------------------------------------------------
class BasketItemIn(BaseModel):
    token: int
    side: str = "BUY"
    qty: int
    product: str = "NRML"
    order_type: str = "MARKET"
    price: float = 0
    trigger_price: float = 0


class BasketSaveIn(BaseModel):
    name: Optional[str] = None
    items: Optional[list[BasketItemIn]] = None


def _basket_items(items: list[BasketItemIn]) -> list[dict]:
    try:
        return [baskets.clean_item(it.model_dump(), _inst(it.token)) for it in items]
    except baskets.BasketError as e:
        raise HTTPException(400, str(e))


def _basket_out(b: dict) -> dict:
    items = []
    for it in b["items"]:
        inst = data.instruments.by_key.get(it["key"]) if data.ready else None
        items.append({**it, "instrument": inst.to_dict() if inst else None})
    return {"id": b["id"], "name": b["name"], "items": items}


@app.get("/api/baskets")
def get_baskets():
    return [_basket_out(b) for b in baskets.all_baskets()]


@app.post("/api/baskets")
def create_basket(body: BasketSaveIn):
    _require_ready()
    return _basket_out(baskets.create(body.name or "Basket", _basket_items(body.items or [])))


@app.put("/api/baskets/{basket_id}")
def save_basket(basket_id: str, body: BasketSaveIn):
    _require_ready()
    items = _basket_items(body.items) if body.items is not None else None
    try:
        return _basket_out(baskets.update(basket_id, body.name, items))
    except KeyError:
        raise HTTPException(404, "basket not found")


@app.post("/api/baskets/{basket_id}/items")
def add_basket_items(basket_id: str, body: BasketSaveIn):
    _require_ready()
    try:
        return _basket_out(baskets.add_items(basket_id, _basket_items(body.items or [])))
    except KeyError:
        raise HTTPException(404, "basket not found")
    except baskets.BasketError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/baskets/{basket_id}")
def delete_basket(basket_id: str):
    try:
        baskets.delete(basket_id)
    except KeyError:
        raise HTTPException(404, "basket not found")
    return {"ok": True}


@app.post("/api/baskets/{basket_id}/execute")
def execute_basket(basket_id: str, request: Request):
    """Place every order of the basket on this desk, buys first."""
    _require_ready()
    b = baskets.get(basket_id)
    if not b:
        raise HTTPException(404, "basket not found")
    if not b["items"]:
        raise HTTPException(400, "the basket is empty")
    orders = []
    for it in b["items"]:
        inst = data.instruments.by_key.get(it["key"])
        if not inst:
            raise HTTPException(400, f"{it['key']} is not listed any more; remove it from the basket")
        orders.append(OrderIn(token=inst.token, side=it["side"], qty=it["qty"], order_type=it["order_type"],
                              price=it["price"], trigger_price=it["trigger_price"], product=it["product"]))
    return place_basket(BasketIn(orders=orders), request)


# -- saved strategies (Strategy Builder) ---------------------------------------
class StrategyIn(BaseModel):
    name: str = ""
    underlying: str
    legs: list[dict]


def _strategy_body(body: StrategyIn) -> dict:
    try:
        s = strategies.clean(body.name, body.underlying, body.legs)
    except strategies.StrategyError as e:
        raise HTTPException(400, str(e))
    # an open leg saved for the first time is marked at its LTP now; a leg that has a mark keeps it
    if data.ready:
        legs = _strategy_out(s)["legs"]
        todo = [(leg, out["token"]) for leg, out in zip(s["legs"], legs)
                if out["token"] and leg.get("mark") is None and leg.get("exit") is None]
        if todo:
            _ensure_quotes([t for _, t in todo])
            for leg, t in todo:
                ltp = hub.ltp(t)
                if ltp:
                    leg["mark"] = ltp
    return s


def _strategy_out(s: dict) -> dict:
    """Each leg with the contract it is today: token / symbol, None once expired or unlisted."""
    store = data.instruments if data.ready else None
    legs = []
    for leg in s["legs"]:
        inst = None
        if store:
            exp = date.fromisoformat(leg["expiry"])
            if leg["kind"] == "FUT":
                inst = next((f for f in store.futures(s["underlying"]) if f.expiry == exp), None)
            else:
                inst = store.chain(s["underlying"], exp).get(leg["strike"], {}).get(leg["kind"])
        legs.append({**leg, "token": inst.token if inst else None, "symbol": inst.symbol if inst else None})
    return {**s, "legs": legs}


@app.get("/api/strategies")
def get_strategies():
    return [_strategy_out(s) for s in strategies.all_strategies()]


@app.get("/api/strategies/pnl")
def strategies_pnl():
    """Each saved strategy's P&L now, at market prices: open legs at LTP, closed legs at their exit price.
    pnl: from each leg's Entry price (as if traded there). moved: from each leg's LTP when first saved (legs saved
    without one don't count; unmarked says how many). missing counts open legs with no price (expired, unlisted, no quote).
    {id: {pnl, booked, moved, unmarked, open, missing}}"""
    _require_ready()
    saved = [_strategy_out(s) for s in strategies.all_strategies()]
    _ensure_quotes(list({l["token"] for s in saved for l in s["legs"] if l["token"] and l.get("exit") is None}))
    out = {}
    for s in saved:
        booked = open_pnl = moved = 0.0
        n_open = missing = unmarked = 0
        for l in s["legs"]:
            if not l["on"]:
                continue
            inst = data.instruments.get(l["token"]) if l["token"] else None
            lot = inst.lot_size if inst else l.get("lot_size", 0)
            units = l["lots"] * lot * (1 if l["side"] == "BUY" else -1)
            m = inst.multiplier if inst else l.get("multiplier", 1)
            mark = l.get("mark")
            if l.get("exit") is not None:
                booked += (l["exit"] - l["entry"]) * units * m
                if mark is not None:
                    moved += (l["exit"] - mark) * units * m
                continue
            ltp = hub.ltp(l["token"]) if inst else None
            if not ltp:
                missing += 1
                continue
            n_open += 1
            open_pnl += (ltp - l["entry"]) * units * m
            if mark is None:
                unmarked += 1
            else:
                moved += (ltp - mark) * units * m
        out[s["id"]] = {"pnl": round(booked + open_pnl, 2), "booked": round(booked, 2), "moved": round(moved, 2),
                        "unmarked": unmarked, "open": n_open, "missing": missing}
    return out


@app.post("/api/strategies")
def create_strategy(body: StrategyIn):
    return _strategy_out(strategies.create(_strategy_body(body)))


@app.put("/api/strategies/{sid}")
def save_strategy(sid: str, body: StrategyIn):
    try:
        return _strategy_out(strategies.update(sid, _strategy_body(body)))
    except KeyError:
        raise HTTPException(404, "strategy not found")


@app.delete("/api/strategies/{sid}")
def delete_strategy(sid: str):
    try:
        strategies.delete(sid)
    except KeyError:
        raise HTTPException(404, "strategy not found")
    return {"ok": True}


@app.get("/api/orders")
def get_orders(request: Request):
    try:
        return _desk(request).broker.orders()
    except Exception as e:
        raise HTTPException(502, str(e))


@app.delete("/api/orders/{order_id}")
def cancel_order(order_id: str, request: Request):
    desk = _desk(request)
    if not desk.paper and not config.ALLOW_LIVE_ORDERS:  # the lock covers every change to the real order book
        raise HTTPException(403, "Live orders are locked. Set ALLOW_LIVE_ORDERS=true in .env to change real orders.")
    try:
        desk.broker.cancel_order(order_id)
    except ProviderError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, str(e))
    hub.event({"type": "orders"})
    return {"ok": True}


@app.get("/api/positions")
def get_positions(request: Request):
    broker = _desk(request).broker
    if broker is paper and data.ready:
        data.subscribe(paper.open_tokens())
    try:
        return broker.positions()
    except Exception as e:
        raise HTTPException(502, str(e))


class ExitIn(BaseModel):
    token: int
    product: str


DONE_ST = ("COMPLETE", "REJECTED", "CANCELLED")
_exit_lock = threading.Lock()


@app.post("/api/positions/exit")
def exit_position(body: ExitIn, request: Request):
    """Square off one position at MARKET: the quantity is read fresh from the broker, so it is exactly what is
    open now (not what the page last showed). Refused while a MARKET order closing it is still open (a second
    click). Other open orders on it are left alone and listed in "open_orders"."""
    desk = _desk(request)
    _require_ready()
    inst = _inst(body.token)
    if inst.kind == "IDX":
        raise HTTPException(400, "indices are not tradable")
    product = _product(inst, body.product.upper())
    with _exit_lock:  # two clicks: the second reads positions / orders after the first was sent
        target = _target(inst, desk)
        try:
            rows = desk.broker.positions()
            book = desk.broker.orders()
        except Exception as e:
            raise HTTPException(502, f"could not read positions: {e}")
        qty = sum(int(p.get("qty") or 0) for p in rows
                  if int(p["token"]) == int(target.token) and str(p["product"]).upper() == product)
        if not qty:
            raise HTTPException(400, "already flat")
        side = "SELL" if qty > 0 else "BUY"
        mine = [r for r in book if str(r.get("token")) == str(target.token) and str(r.get("product")).upper() == product
                and str(r.get("status")).upper() not in DONE_ST]
        if any(r["side"] == side and r["order_type"] == "MARKET" for r in mine):
            raise HTTPException(409, "a MARKET order closing this position is still open; check Orders")
        ids = _place(OrderIn(token=inst.token, side=side, qty=abs(qty), order_type="MARKET", product=product), desk)
    return {"order_id": ids[0], "order_ids": ids, "side": side, "qty": abs(qty), "product": product,
            "open_orders": [str(r["id"]) for r in mine]}


@app.get("/api/holdings")
def get_holdings(request: Request):
    broker = _desk(request).broker
    # Paper trading has no demat account, so show the real account's holdings from the data provider (read-only).
    source = data if broker is paper else broker
    if not source.ready:
        raise HTTPException(503, f"{source.name}: {source.message}")
    try:
        rows = source.holdings()
    except Exception as e:
        raise HTTPException(502, str(e))
    data.subscribe([int(h["token"]) for h in rows if h.get("token")])
    return {"source": source.name, "can_sell": broker is not paper, "rows": rows}


@app.get("/api/scanner")
def scan(universe: str = "fno", minutes: float = 5, pct: float = 2, direction: str = "up", days: int = 0,
         since_open: bool = False):
    """Moved pct% in the last `minutes`, since today's open, or (days > 0) since the close `days` sessions ago."""
    _require_ready()
    try:
        return scanner.scan(universe, minutes, pct, direction, days, since_open)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/scanner/universes")
def scan_universes():
    return {"universes": UNIVERSES, "max_minutes": MAX_MINUTES, "max_days": MAX_DAYS, "interval": config.SCAN_INTERVAL}


@app.post("/api/paper/reset")
def paper_reset():
    paper.reset()
    return {"ok": True}


# -- algos ------------------------------------------------------------------
class ExprIn(BaseModel):
    expr: str
    algo: Optional[str] = None  # the algo whose rule this is: ALGOPNL() / ALGOPEAK() then have a value
    mode: Optional[str] = None  # the algo as being edited (maybe unsaved): ALGOPNL() before Start from these
    legs: Optional[list[dict]] = None


def _algo_call(fn, *args):
    try:
        return fn(*args)
    except KeyError:
        raise HTTPException(404, "algo not found")
    except AlgoError as e:
        raise HTTPException(400, str(e))


@app.get("/api/algos")
def algos_list(request: Request):
    return _desk(request).algos.list()


@app.post("/api/algos")
def algos_create(body: dict, request: Request):
    _require_ready()
    return _algo_call(_desk(request).algos.create, body)


@app.put("/api/algos/{algo_id}")
def algos_update(algo_id: str, body: dict, request: Request):
    _require_ready()
    return _algo_call(_desk(request).algos.update, algo_id, body)


@app.delete("/api/algos/{algo_id}")
def algos_delete(algo_id: str, request: Request):
    _algo_call(_desk(request).algos.delete, algo_id)
    return {"ok": True}


@app.post("/api/algos/{algo_id}/start")
def algos_start(algo_id: str, request: Request):
    return _algo_call(_desk(request).algos.start, algo_id)


@app.post("/api/algos/{algo_id}/stop")
def algos_stop(algo_id: str, request: Request):
    return _algo_call(_desk(request).algos.stop, algo_id)


@app.post("/api/algos/{algo_id}/exit")
def algos_exit(algo_id: str, request: Request, body: Optional[dict] = None):
    """Square off one algo. body {"which": "entry" | "exit"}: the rules to set TRUE, when it has both."""
    return _algo_call(_desk(request).algos.exit_now, algo_id, (body or {}).get("which"))


@app.post("/api/expr/test")
def expr_test(body: ExprIn, request: Request):
    _require_ready()
    return _desk(request).algos.test(body.algo, body.expr, body.mode, body.legs)


@app.get("/api/expr/functions")
def expr_functions():
    return function_reference()


# -- websocket ----------------------------------------------------------------
@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    await websocket.accept()
    client = Client(websocket)
    hub.clients.add(client)
    try:
        while True:
            msg = json.loads(await websocket.receive_text())
            toks = [int(t) for t in msg.get("tokens", []) if str(t).isdigit()]
            if msg.get("op") == "subscribe" and toks:
                client.tokens.update(toks)
                await asyncio.to_thread(data.subscribe, toks)
                snap = [hub.latest[t] for t in toks if t in hub.latest]
                if snap:
                    await websocket.send_text(json.dumps({"type": "ticks", "data": snap}))
            elif msg.get("op") == "unsubscribe":
                client.tokens.difference_update(toks)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        hub.clients.discard(client)


app.mount("/", StaticFiles(directory=config.FRONTEND_DIR, html=True), name="frontend")

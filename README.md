# NIFTY Terminal

A browser-based trading terminal for NIFTY and NSE F&O, built on Zerodha Kite Connect, with a Python (FastAPI) backend.

- **Live NIFTY chart**: candlesticks with volume (1m / 5m / 15m / 1h / 1D) that update from the live feed
- **Option chain with Greeks**: IV, Delta, Gamma, Theta and Vega (Black-Scholes, computed locally), OI bars, ITM shading, a spot marker, PCR, max pain and ATM IV
- **Multiple watchlists**: create, rename, delete and search, stored by instrument rather than broker token, so they survive a provider switch
- **F&O watchlist**: every F&O underlying with spot, near-month future and lot size
- **Order book and positions**: live P&L, cancel, one-click exit
- **Strategy builder**: 14 templates (spreads, straddles, strangles, condors and more), multi-expiry legs, a payoff chart at expiry and at a target date, IV shift, net Greeks, breakevens, max profit/loss, probability of profit, and one-click basket orders
- **Algo sheet**: an Excel-style grid with formulas on live data (`=LTP("NIFTY")`, `=EMA("NIFTY","5m",9)`, `=OPT("NIFTY",ATM("NIFTY"),"CE")`, `=CROSSUP(B4,B5)` …) and rules that place orders when a cell turns TRUE
- **Data provider**: **Zerodha Kite Connect** (`kiteconnect`), plus a **mock** feed that works with no keys
- **Paper trading by default**: real orders only go out when you explicitly enable them

## Quick start

```powershell
# Windows: creates .venv, installs requirements, creates .env, starts the server
.\run.ps1
```

```bash
# macOS / Linux
./run.sh
```

Open http://127.0.0.1:8000.

Everything installs into the project's `.venv`. Nothing goes into your system Python.

Manual setup:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env      # then edit .env
.\.venv\Scripts\python.exe -m backend
```

To try the UI with no API keys, set `DATA_PROVIDER=mock` in `.env`. All prices are then simulated.

## Configuring providers (`.env`)

| Setting | Values | Meaning |
|---|---|---|
| `DATA_PROVIDER` | `kite` / `mock` | Source of quotes, candles, the option chain and the instrument list |
| `BROKER` | `paper` / `kite` | Where orders go. `paper` simulates fills against the live Kite feed |
| `ALLOW_LIVE_ORDERS` | `false` / `true` | Real orders are refused unless this is `true` |
| `SHEET_INTERVAL` | seconds (default `1`) | How often the algo sheet recalculates and checks rules |

To send real orders through Kite, set `BROKER=kite` and `ALLOW_LIVE_ORDERS=true`.

### Zerodha Kite Connect

1. Create an app at https://developers.kite.trade and set its redirect URL to `http://127.0.0.1:8000/api/auth/kite/callback`.
2. Set `KITE_API_KEY` and `KITE_API_SECRET` in `.env`.
3. Click **Log in to kite** in the banner. The access token is cached for the day.

Kite's historical candles need the Historical Data add-on on your Kite Connect subscription. Without it, the chart shows an error and everything else keeps working.

## Algo sheet

The **Algo Sheet** tab is a 12 × 50 grid (A1:L50). It works like Excel, and the server recalculates it every second from the live Kite feed. It keeps running when the browser tab is closed.

- Type a value, or a formula starting with `=`. Cells can reference other cells (`=B9+B11`) and ranges (`=SUM(B2:B5)`).
- Arrow keys move around; Enter or F2 edits; Delete clears. While typing a formula, clicking a cell inserts its reference.
- You can paste a block straight from Excel or Google Sheets. Import and export use CSV.
- The cells a selected formula reads are shaded, so dependencies stay visible.
- **Functions** opens a searchable reference. The main groups:

| Group | Functions |
|---|---|
| Market data | `LTP OPEN HIGH LOW CLOSE VOLUME OI BID ASK CHG CHGPCT LOTSIZE` |
| Options | `ATM(und,[steps],[expiry_n])`, `OPT(und,strike,"CE"/"PE",[expiry_n])`, `FUT(und,[n])`, `EXPIRY`, `DTE`, `IV DELTA GAMMA THETA VEGA` |
| Indicators | `SMA EMA RSI ATR VWAP HHV LLV CANDLE`, all taking an interval: `1m 5m 15m 1h 1D` |
| Signals | `CROSSUP CROSSDOWN ABOVE BELOW LATCH PREV HOLD` |
| Positions | `POS(symbol)`, `AVGPRICE(symbol)`, `PNL([symbol])` |
| Time | `TIME()` (compare as text, e.g. `TIME()>="09:20"`), `TODAY WEEKDAY MARKETOPEN` |
| Logic / math | `IF IFERROR ISERROR AND OR NOT SUM AVERAGE MIN MAX COUNT ABS ROUND MROUND FLOOR CEILING MOD SQRT LN EXP CONCAT TEXT` |

Instruments can be written as `"NIFTY"`, `"RELIANCE"`, `"NIFTY FUT"`, `"NIFTY 26000 CE"` (nearest expiry) or an exact Kite symbol such as `"NFO:NIFTY26DEC26000CE"`.

**Rules** (right-hand panel) turn the sheet into an algo. Each rule has a condition, a side, an instrument, lots, an order type and a product. Fields starting with `=` are formulas, so a rule can trade whatever symbol a cell computes, for example the ATM call.

Safety model:
- Rules only place orders while **Auto-trading** is ON. It starts OFF every time the server starts.
- A rule fires when its condition **changes from FALSE to TRUE**. It never fires just because the condition was already TRUE when you armed it or switched auto-trading on.
- Each rule has a fire limit (default 1, after which it disarms itself) and a cooldown. Editing a rule disarms it.
- Orders take the same path as manual orders. They are paper trades by default, and real only with `BROKER=kite` and `ALLOW_LIVE_ORDERS=true`.
- Every placement, error and disarm appears in the Activity log.

The sheet starts with an example: EMA 9/21 crossover on NIFTY 5m, RSI filter, a trading window and ATM option lookup, plus one disarmed rule that buys the ATM call on a bullish cross.

## How it works

```
backend/
  main.py          FastAPI routes + /ws websocket, serves frontend/
  providers/       kite.py and mock.py behind one Provider interface
  instruments.py   instrument master: search, option chains, F&O list
  hub.py           tick hub: provider threads -> batched websocket pushes (250 ms)
  greeks.py        Black-Scholes price, Greeks, implied volatility
  paper.py         paper broker (market / limit / SL / SL-M, positions, P&L)
  watchlists.py    watchlists in data/watchlists.json
  sheet/           algo sheet: formula.py (parser), functions.py (library), engine.py (recalc + rules)
frontend/          plain HTML/CSS/ES modules, no build step
  js/chart.js      TradingView lightweight-charts candles
  js/chain.js      option chain
  js/strategy.js   strategy builder and payoff chart
  js/orders.js     order ticket, order book, positions
  js/watchlist.js  watchlists, F&O list, search
  js/sheet.js      algo sheet grid, rules, activity log
```

- Greeks use spot, `RISK_FREE_RATE` (default 6.5%) and expiry at 15:30 IST. IV is solved from the bid/ask mid when both sides are quoted, and from LTP otherwise. Theta is per calendar day; vega is per 1 vol point.
- The option chain subscribes its strikes to the live stream and refreshes every 1.5 s from the server's tick cache, so it doesn't hammer the REST API.

## Safety

- `.env` (keys) and `data/` (access tokens, paper orders, sheet, watchlists) are git-ignored. Never commit them.
- The default broker is `paper`. With a real broker, orders are still refused until `ALLOW_LIVE_ORDERS=true`, and the header shows a red **LIVE ORDERS** badge when they're on. The algo sheet's Auto-trading switch also turns red in live mode.
- This is a personal tool, not investment advice. Test with paper trading first.

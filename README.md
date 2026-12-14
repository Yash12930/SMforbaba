# NIFTY Terminal

A browser-based trading terminal for NIFTY and NSE F&O, with a Python (FastAPI) backend.

- **Live NIFTY chart**: candlesticks with volume (1m / 5m / 15m / 1h / 1D) that update from the live feed
- **Option chain with Greeks**: IV, Delta, Gamma, Theta and Vega (Black-Scholes, computed locally), OI bars, ITM shading, a spot marker, PCR, max pain and ATM IV
- **Multiple watchlists**: create, rename, delete and search, stored by instrument rather than broker token, so they survive a provider switch
- **F&O watchlist**: every F&O underlying with spot, near-month future and lot size
- **Order book and positions**: live P&L, cancel, one-click exit
- **Strategy builder**: 14 templates (spreads, straddles, strangles, condors and more), multi-expiry legs, a payoff chart at expiry and at a target date, IV shift, net Greeks, breakevens, max profit/loss, probability of profit, and one-click basket orders
- **Data providers**: **Arrow** (`pyarrow-client`) and **Zerodha Kite Connect** (`kiteconnect`), plus a **mock** feed that works with no keys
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
| `DATA_PROVIDER` | `arrow` / `kite` / `mock` | Source of quotes, candles, the option chain and the instrument list |
| `BROKER` | `paper` / `arrow` / `kite` | Where orders go. `paper` simulates fills against the live feed |
| `ALLOW_LIVE_ORDERS` | `false` / `true` | Real orders are refused unless this is `true` |

You can mix providers, for example Arrow for data and Kite for orders (`DATA_PROVIDER=arrow`, `BROKER=kite`). Instruments are matched across brokers by underlying, expiry, strike and type.

### Arrow

1. In the Arrow app, open **Trading API** and create an app. Note the **App ID** and **App Secret**.
2. Register the redirect URL `http://127.0.0.1:8000/api/auth/arrow/callback`. Arrow also requires a static IP whitelisted on the app.
3. Set `ARROW_APP_ID` and `ARROW_APP_SECRET` in `.env`.
4. Start the terminal and click **Log in to arrow** in the banner. For headless login, also set `ARROW_USER_ID`, `ARROW_PASSWORD` and `ARROW_TOTP_SECRET`. The terminal then logs in automatically, or you can use the **TOTP auto-login** button.

Arrow tokens last for one trading day. The terminal caches the day's token in `data/` (git-ignored).

### Zerodha Kite Connect

1. Create an app at https://developers.kite.trade and set its redirect URL to `http://127.0.0.1:8000/api/auth/kite/callback`.
2. Set `KITE_API_KEY` and `KITE_API_SECRET` in `.env`.
3. Click **Log in to kite** in the banner. The access token is cached for the day.

Kite's historical candles need the Historical Data add-on on your Kite Connect subscription. Without it, the chart shows an error and everything else keeps working.

## How it works

```
backend/
  main.py          FastAPI routes + /ws websocket, serves frontend/
  providers/       arrow.py, kite.py, mock.py behind one Provider interface
  instruments.py   instrument master: search, option chains, F&O list
  hub.py           tick hub: provider threads -> batched websocket pushes (250 ms)
  greeks.py        Black-Scholes price, Greeks, implied volatility
  paper.py         paper broker (market / limit / SL / SL-M, positions, P&L)
  watchlists.py    watchlists in data/watchlists.json
frontend/          plain HTML/CSS/ES modules, no build step
  js/chart.js      TradingView lightweight-charts candles
  js/chain.js      option chain
  js/strategy.js   strategy builder and payoff chart
  js/orders.js     order ticket, order book, positions
  js/watchlist.js  watchlists, F&O list, search
```

- Greeks use spot, `RISK_FREE_RATE` (default 6.5%) and expiry at 15:30 IST. IV is solved from the bid/ask mid when both sides are quoted, and from LTP otherwise. Theta is per calendar day; vega is per 1 vol point.
- The option chain subscribes its strikes to the live stream and refreshes every 1.5 s from the server's tick cache, so it doesn't hammer the REST API.
- Arrow sends prices in paise. The terminal converts them. If a live call ever shows rupees instead, set `ARROW_REST_PAISE` / `ARROW_WS_PAISE` to `false`.

## Safety

- `.env` (keys) and `data/` (access tokens, paper orders) are git-ignored. Never commit them.
- The default broker is `paper`. With a real broker, orders are still refused until `ALLOW_LIVE_ORDERS=true`, and the header shows a red **LIVE ORDERS** badge when they're on.
- This is a personal tool, not investment advice. Test with paper trading first.

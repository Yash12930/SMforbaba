# Gamma Desk

A browser-based trading terminal for NSE, BSE and MCX (NIFTY, SENSEX, BANKEX, stocks, F&O and commodities), built on Zerodha Kite Connect, with a Python (FastAPI) backend.

- **Live NIFTY chart**: candlesticks with volume (1m / 5m / 15m / 1h / 1D) that update from the live feed
- **Option chain with Greeks**: IV, Delta, Gamma, Theta and Vega (Black-Scholes, computed locally), OI bars, ITM shading, a spot marker, PCR, max pain and ATM IV
- **Multiple watchlists**: create, rename, delete and search, stored by instrument rather than broker token, so they survive a provider switch
- **F&O watchlist**: every F&O underlying with spot, near-month future and lot size
- **Positions and Orders** (sidebar tabs): live P&L, B / S, cancel, one-click exit
- **Algo** on hover (watchlists, F&O, search, positions, orders): adds the instrument as a leg of the algo being edited, or of a new algo. A position is added as a held leg; an order as a new leg with its side and quantity
- **Movers**: stocks (or commodities, or your watchlists) that moved X% or more in the last N minutes. You set X, N and the direction
- **Baskets**: named lists of orders, executed together (buys first). Filled from the order ticket (**Add to basket**), **Basket** on hover in every sidebar row (a position as held, an order as placed, anything else 1 lot BUY), the Strategy Builder and Algos (**Save to basket**: every leg as written). Execute places one order per row, each filled or rejected on its own. An algo rule can execute one
- **Holdings**: your demat stocks with invested value, current value, total and day's P&L, updated live. While paper trading, it reads your real Kite holdings read-only and offers no Sell button
- **Strategy builder**: 14 templates (spreads, straddles, strangles, condors and more), multi-expiry legs, a payoff chart at expiry and at a target date, IV shift, net Greeks, breakevens, max profit/loss, probability of profit, and one-click basket orders
- **Algos**: group a few legs (positions you already hold, or new trades) and give them rules, such as "square everything off when the combined profit reaches ₹1,000". The server watches them and places the orders itself. Rules can be target, stop loss, trailing stop, time, price level, per-leg stop, or a custom condition written with a function library (`RSI("NIFTY","5m") > 70`, `CROSSUP(EMA("NIFTY","5m",9), EMA("NIFTY","5m",21))` …)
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
| `ALGO_INTERVAL` | seconds (default `1`) | How often running algos check their rules |
| `SCAN_INTERVAL` | seconds (default `10`) | How often the Movers scanner samples prices |
| `SCAN_MAX_MINUTES` | minutes (default `60`) | Longest look-back the Movers tab can use |
| `PAPER_PORT` | port (default `8001`, `0` = off) | When `BROKER` isn't `paper`, a paper desk on this port (see below) |
| `DATA_DIR` | folder (default `data`) | Where the Kite login, watchlists, paper orders and algos are saved |

To run a throwaway test server next to your real one without touching your files, give it its own folder and port:

```powershell
$env:DATA_DIR="data-test"; $env:DATA_PROVIDER="mock"; $env:BROKER="paper"; $env:PORT="8765"; .\.venv\Scripts\python.exe -m backend
```

Settings given this way win over `.env`, and last only for that terminal.

Folders named `data-*` are git-ignored.

To send real orders through Kite, set `BROKER=kite` and `ALLOW_LIVE_ORDERS=true`.

### Layout

The Algos list sits on the left or as a row of tabs on top (**List: Side / Top** in the Algos toolbar; remembered).

Drag the thin lines between panels to resize them: the watchlist sidebar, the Algos list, and the Strategy Builder's two halves. Sizes are remembered in the browser. Double-click a line to reset it.

### Paper desk on port 8001

With `BROKER=kite`, the same server also serves a paper desk at http://127.0.0.1:8001. You log in to Kite once, on 8000, and both pages use that login, the same live prices, the same instrument list and the same watchlists, with no second Kite connection. Orders placed on 8001 are simulated, and the paper desk has its own orders, positions and algos (`data/paper_state.json`, `data/algos_paper.json`). Each page has a link to the other in the header, and the paper tab is titled "PAPER · Gamma Desk". If port 8001 is taken, the server starts without the paper desk and says so.

### Zerodha Kite Connect

1. Create an app at https://developers.kite.trade and set its redirect URL to `http://127.0.0.1:8000/api/auth/kite/callback`.
2. Set `KITE_API_KEY` and `KITE_API_SECRET` in `.env`.
3. Click **Log in to kite** in the banner. The access token is cached for the day.

Kite's historical candles need the Historical Data add-on on your Kite Connect subscription. Without it, the chart shows an error and everything else keeps working.

## Algos

The **Algos** tab is where you automate entries and exits. An algo is a group of legs plus rules. The server runs it every second from the live Kite feed. It keeps running when the browser tab is closed, and an active algo resumes after a server restart.

1. **+ New algo**, then pick a type:
   - **Enter new trades**: add legs with **+ Add instrument** (search, then B or S). The algo places the entry orders itself, when the entry condition is met. You can also add positions you already hold with **+ From my positions**; they are adopted at your average price at Start. A held leg left unchanged gets no order and is only monitored. A changed side or quantity is the order sent at entry, as typed. A held leg you no longer hold is ordered in full. Only unchanged held legs with entry **Immediately**: it monitors them from Start (old *Monitor* algos are converted to this).

     The Status column shows the plan for each leg before you start, and the Start confirmation lists every order it will send. A leg added with **+ Add instrument** is always a *new trade*, even if you already hold that instrument.
   - **Watch only (no orders)**: add any instruments or groups with **+ Add instrument**, including ones you don't hold. P&L counts from the prices when you press Start. When a rule is met you get an alert (a message that stays on screen, a beep, and a desktop notification if the tab is in the background) and the legs are marked closed at their last price. Nothing is ever sent to the broker.

   In **+ Add instrument**, a name alone (NIFTY, SENSEX, CRUDEOIL) lists the futures, then options closest to the money for the expiry picked in the dropdown (nearest by default). Add a strike or CE/PE to narrow it (`NIFTY 26000 PE`). An expiry can also be typed, here and in the sidebar search: `JAN`, `5 JAN`, `05JAN`.
2. Set the quantity in **Lots** or **Qty**: they stay in step, so typing 130 in Qty for a 65-lot option gives 2 lots. A Qty that isn't a whole number of lots turns red.
3. Tick the **exit rules** you want. When any ticked rule is met, every open leg is squared off at market. For **Enter new trades** they are optional: with none ticked, the algo stops once its orders fill and leaves all your positions alone (legs show *left open*).

| Rule | Exits when |
|---|---|
| Target | combined P&L of the legs ≥ ₹X |
| Stop loss | combined P&L ≤ −₹X |
| P&L floor | combined P&L falls below ₹X |
| Trailing stop | profit has reached ₹A, then falls ₹T from its peak |
| Time | the clock reaches HH:MM IST |
| Price level | a symbol (default NIFTY) goes above or below a level |
| Per-leg stop | one leg loses X% of its entry premium. Only that leg is closed. |
| Group A vs B | group A's combined premium (each leg's price × lots) goes above or below group B's, optionally by more than N points. Sells group A, group B or all legs. If one group is sold, the algo keeps running for the other. |
| Custom | a condition you write is TRUE. You choose what happens; see below. |

**Custom rules.** Under Exit rules, **+ Add custom rule** as many times as you like. Each rule is *when this is TRUE, then …*:
- **exit: square off every leg**: the algo exits, like the other exit rules. Start refuses if it is already TRUE.
- **send these orders**: the orders you list, at market, in that order. Each order is an instrument (one of the legs, or *other instrument…* to search any), BUY or SELL a quantity in units (a whole number of lots), or *close position* (whatever you hold of it at that moment). The orders go to Kite as they are and Kite nets them into your positions. An order on one of the algo's legs also updates that leg when it fills (its size and average price), so a later exit closes the right amount.
- **execute a basket**: places the basket's orders as they are in the Baskets tab at that moment (each with its own type, price and product), buys first.

Rules are independent: each one acts when its own condition is TRUE (OR). For AND, put the conditions in one rule: `AND(cond1, cond2)`.

A rule that sends orders fires once, or up to the number of times you set. After firing it waits for its condition to go FALSE before it can fire again, so it never repeats every second. A rule that is already TRUE when you press Start fires straight away; the Start confirmation warns you. Tick *then stop the algo* to stop everything once that rule's orders are sent. Start refuses a rule whose basket was deleted. On a watch-only algo a custom rule can only alert.

**Entry rules** (Enter algos) work the same way while the algo waits for entry. *Then* is **enter** (place the legs' orders), **send these orders** or **execute a basket**. With the entry set to *Only by an entry rule*, only a rule that enters starts the trade.


**Groups.** Each leg is in group A or B (the Group column). With the group rule on, each batch of legs you add goes into the next group. Pick 2 options and add them (group A), then pick 2 more and add them (group B).

**Sounds.** Every algo event makes a sound, on whichever tab of the page is open:
- **Rule or entry condition met:** a rising chime, played twice. The message stays until you click it, and a desktop notification appears if the tab is in the background.
- **Order sent:** two short beeps.
- **Order filled:** one high ping.
- **Order failed or refused:** a low buzz, with an error message.

**🔔 Sound on / 🔕 Sound off** in the Algos toolbar turns them off and on; turning them on plays a sample. Browsers only allow sound after you've clicked somewhere on the page once.

4. For **Enter new trades**, choose the entry: immediately, at a time, when a symbol crosses above or below a level, when the P&L of your held legs rises above or falls below ₹X, or only by an entry rule. The P&L entry counts all held legs, or one group's. Start refuses if it is already met.
5. **Start**. The panel shows live combined P&L, the peak, the trailing stop, a meter between stop loss and target, per-leg P&L, and an activity log. **Exit now** squares the algo off by hand. **Square off all algos** exits every active algo at once.

**Custom conditions** use the function library. You don't have to type instrument names. Under the formula box:
- **Insert [LTP ▾] of [search]** writes, for example, `LTP("BFO:SENSEX26D1885000CE")` at the cursor, the way clicking a cell works in Excel. Choose the function first: LTP, CHGPCT, HIGH, IV, DELTA, POS, PNL … or *name only*.
- **This algo's legs** inserts a leg in one click. **A premium** / **B premium** inserts that group's sum of price × lots.
- The operator buttons (`+ - * / > < >= <= ( ) AND( OR(`) finish the formula. **Test** shows its current value, and **Available functions** lists everything:

| Group | Functions |
|---|---|
| Market data | `LTP OPEN HIGH LOW CLOSE VOLUME OI BID ASK CHG CHGPCT LOTSIZE` |
| Options | `ATM(und,[steps],[expiry_n])`, `OPT(und,strike,"CE"/"PE",[expiry_n])`, `FUT(und,[n])`, `EXPIRY`, `DTE`, `IV DELTA GAMMA THETA VEGA` |
| Indicators | `SMA EMA RSI ATR VWAP HHV LLV CANDLE`, all taking an interval: `1m 5m 15m 1h 1D` |
| Signals | `CROSSUP CROSSDOWN ABOVE BELOW LATCH PREV HOLD` |
| Positions | `POS(symbol)`, `AVGPRICE(symbol)`, `PNL([symbol])` |
| Time | `TIME()` (compare as text, e.g. `TIME()>="09:20"`), `TODAY WEEKDAY MARKETOPEN` |
| Logic / math | `IF IFERROR ISERROR AND OR NOT SUM AVERAGE MIN MAX COUNT ABS ROUND MROUND FLOOR CEILING MOD SQRT LN EXP CONCAT TEXT` |

Instruments can be written as `"NIFTY"`, `"SENSEX"`, `"RELIANCE"` (NSE), `"BSE:RELIANCE"`, `"NIFTY FUT"`, `"SENSEX 85000 CE"` (nearest expiry) or an exact Kite symbol such as `"NFO:NIFTY26DEC26000CE"` or `"BFO:SENSEX..."`.

Safety model:
- **Start refuses** if there is nothing to do (no orders to send and no exit rules), if a rule would already trigger, or if the exit or entry time has passed. The **Can't start yet** box says why before you press Start.
- Cross and custom **entries fire on a change**, not on a state. If the condition is already TRUE when you start, the algo waits for it to turn FALSE and then TRUE again.
- Before exiting, the algo re-reads your positions and skips any leg you already closed by hand, so it never reverses a position. Shorts are bought back before longs are sold.
- A failed exit order is retried up to 3 times. After that the algo stops and the log says **EXIT FAILED**: close those legs yourself.
- Orders take the same path as manual orders. They are paper trades by default, and real only with `BROKER=kite` and `ALLOW_LIVE_ORDERS=true`. The Start confirmation says which mode is on.

## Exchanges

- **NSE**: indices, cash stocks, and NFO futures and options.
- **BSE**: SENSEX, BANKEX and SENSEX 50 indices; BSE cash stocks; and BFO futures and options on those three indices. BSE stock derivatives aren't loaded.
- **MCX**: commodity futures and options (CRUDEOIL, NATURALGAS, GOLD, SILVER, COPPER …). MCX options are priced against the matching future (Black-76). Expiry time is MCX's evening close: 23:30, or 23:55 when the US is on standard time.
  - Kite gives MCX quantity in lots, and a lot is many units: CRUDEOIL is 100 barrels, so 1 point = ₹100 per lot. Paper P&L, algo P&L and the strategy builder use a built-in multiplier table (`MCX_MULTIPLIERS` in `backend/instruments.py`). Real Kite positions use Kite's own P&L.
- A stock listed on both exchanges shows up twice in search. The BSE one is labelled "(BSE)". Plain `RELIANCE` means the NSE listing.

## Movers

The **Movers** tab lists instruments that moved **X% or more in the last N minutes**. Pick the list (F&O stocks, all NSE stocks, MCX near-month futures, or everything in your watchlists), the direction (up, down or either), the percentage and the minutes (1–60). The settings are remembered.

- The server samples prices every `SCAN_INTERVAL` seconds from the moment it starts, whether or not the tab is open. F&O stocks, MCX and watchlists are always sampled. *All NSE stocks* (about 2,400 EQ-series lines and ETFs; bonds, SME and BE lines are left out) is sampled only while you use it, so its history starts when you first pick it.
- Kite's `ohlc` endpoint is GET-only, with the instruments in the URL. Requests send instrument tokens and are split to keep the URL short; a very long URL gets HTTP 414. About 2,400 stocks take 3 requests.
- Right after a restart there isn't N minutes of history yet. The tab says so, and compares against the oldest sample it has.
- Click a row to open its chart. **B** / **S** open the order ticket, and **+** adds it to the open watchlist.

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
  baskets.py       baskets in data/baskets.json (shared by the live and paper desks)
  algos.py         algo engine: legs, entry/exit rules, order tracking, data/algos.json
  scanner.py       movers scanner: price samples in ring buffers, X% in N minutes
  expr/            custom conditions: formula.py (parser), functions.py (library), evaluator.py
frontend/          plain HTML/CSS/ES modules, no build step
  js/chart.js      TradingView lightweight-charts candles
  js/chain.js      option chain
  js/strategy.js   strategy builder and payoff chart
  js/orders.js     order ticket; Positions and Orders sidebar tabs
  js/holdings.js   holdings tab
  js/baskets.js    baskets tab, Add to basket
  js/movers.js     movers tab
  js/watchlist.js  watchlists, F&O list, sidebar tabs, search
  js/algos.js      algos tab: legs, rules, live P&L, activity log
```

- Greeks use spot, `RISK_FREE_RATE` (default 6.5%) and expiry at 15:30 IST. IV is solved from the bid/ask mid when both sides are quoted, and from LTP otherwise. Theta is per calendar day; vega is per 1 vol point.
- The option chain subscribes its strikes to the live stream and refreshes every 1.5 s from the server's tick cache, so it doesn't hammer the REST API.

## Safety

- `.env` (keys) and `data/` (access tokens, paper orders, algos, watchlists) are git-ignored. Never commit them.
- The default broker is `paper`. With a real broker, orders are still refused until `ALLOW_LIVE_ORDERS=true`, and the header shows a red **LIVE ORDERS** badge when they're on. Starting an algo asks for confirmation and says whether its orders will be paper or real.
- This is a personal tool, not investment advice. Test with paper trading first.

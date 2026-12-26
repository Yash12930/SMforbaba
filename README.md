# Gamma Desk

A browser-based trading terminal for NSE, BSE and MCX (NIFTY, SENSEX, BANKEX, stocks, F&O and commodities), built on Zerodha Kite Connect, with a Python (FastAPI) backend.

- **Live NIFTY chart**: candlesticks with volume (1m / 5m / 15m / 1h / 1D / 1W) that update from the live feed. **Option chain** (shown when the instrument has listed options) opens its chain in the Option Chain tab
- **Option chain with Greeks**: IV, Delta, Gamma, Theta and Vega (priced off the market forward, computed locally), OI bars, ITM shading, a spot marker, PCR, max pain, ATM IV and the forward. ±10 to ±30 strikes, or all. **Columns** picks which columns show (OI, volume, IV, each Greek, change, change %)
- **Multiple watchlists**: create, rename, delete and search. **Sort** (name, LTP, change, change %, open, high, low, close, volume, OI, lot size, expiry; either way; remembered per list) follows the live prices, and holds still while the mouse is over the list. Stored by instrument rather than broker token, so they survive a provider switch
- **F&O watchlist**: every F&O underlying with spot, near-month future and lot size
- **Show** menus (watchlists, F&O, Movers, Positions, Holdings, futures buildup) pick what each row or table shows, remembered in the browser. Watchlist and F&O rows: change in rupees and/or %, a direction arrow, change from the previous close or today's open, open / high / low, previous close, volume, OI and bid / ask (on F&O rows, volume and OI are the future's)
- **Positions and Orders** (sidebar tabs): live P&L, B / S, cancel, one-click exit (the server reads the position fresh and closes exactly what is open; the button stays off until positions refresh)
- **Algo** on hover (watchlists, F&O, search, positions, orders): adds the instrument as a leg of the algo being edited, or of a new algo. A position is added as a held leg; an order as a new leg with its side and quantity
- **Movers**: stocks (or commodities, or your watchlists) that moved X% or more in the last N minutes or hours, since today's open, or since the close N sessions ago, live. You set X, N and the direction
- **Order ticket**: opens as LIMIT at the LTP, on the tick. The price stays put while the LTP beside it moves. Shows Kite's required margin for the order and, on the live desk, the available margin
- **Baskets**: named lists of orders, executed together (buys first). An instrument or position added there is a LIMIT at the LTP of that moment; an order keeps its own type. Filled from the order ticket (**Add to basket**), **Basket** on hover in every sidebar row (a position as held, an order as placed, anything else 1 lot BUY), the Strategy Builder and Algos (**Save to basket**: every leg as written). Execute (and the Strategy Builder's basket order) checks every order first and sends nothing if one is invalid, listing each problem. They go out together (see *Orders sent together* under Safety), and the result lists what became of each. The basket shows Kite's margin for it (with the hedge benefit and, on the live desk, your open positions) against your available funds, and Execute warns when it is short. An algo rule can execute one
- **Holdings**: your demat stocks with invested value, current value, total and day's P&L, updated live. While paper trading, it reads your real Kite holdings read-only and offers no Sell button
- **Strategy builder**: 14 templates (spreads, straddles, strangles, condors and more), multi-expiry legs, a payoff chart at expiry and at a target date, IV shift, net Greeks, breakevens, max profit/loss, probability of profit, Kite's margin for the legs, and one-click basket orders. Orders go as *Limit @ LTP* unless changed: the LTP when you place them, on the tick. *Limit @ entry price* puts each leg's Entry on the tick (BUY down, SELL up); an empty or 0 Entry, or lots that aren't a whole number, block the order, and the confirmation shows each limit beside its LTP. **From positions** loads your open F&O positions as legs at their average price. Strategies can be saved, loaded and **compared** (up to 4: payoffs on one chart, figures side by side). While the market is shut, time stands at the last close (or the exchange's last tick, on a holiday), so the payoff and Greeks don't decay over a weekend. Open legs are valued at LTP and closed legs at their exit price, two ways: **P&L at entry** counts from each leg's Entry price (as if traded there); **Since saved** counts from each leg's LTP when the strategy was first saved (a leg keeps that price when saved again; a new leg gets the LTP then). Per leg: a what-if IV (empty = the market's), P&L, optional Greeks (**Leg Greeks**), ▶ to place that leg alone, ✓ to close it at an exit price (booked; it leaves the payoff) and ↺ to reopen it. **Strikes − / +** moves every open option leg one strike. The chart has ±1σ/±2σ lines to the first expiry, a **Table** of P&L at each strike step (target date and expiry) and **Premium**: the open option legs' combined premium through the last session (SELL +, BUY −). The target date runs to the first open leg's expiry. **Portfolio** lists saved strategies with saved date, booked P&L, P&L at entry and Since saved, refreshed every 5 s (strategies saved before this show Since saved as - until saved again)
- **Pairs**: two instruments and their price ratio on one time axis (5m to 1W), the ratio's rolling mean, ±2 SD and z-score, and the pair's correlation: rolling through history, and over 1M to 5Y of daily bars. **View** (or ⤢ on a chart) shows one chart over the whole area
- **Analytics**: OI and change in OI by strike, PCR and max pain through the session, OI of chosen contracts through the session, the IV smile and ATM IV term structure, and futures long / short buildup (price change against OI change since the previous session). Panels in a **Grid** or one large one per row (**Scroll**), as **Charts** or **Tables** (all, or one with its own button); ⤢ or the list enlarges one over the whole area. Remembered
- **Algos**: a few legs (positions you already hold, or new trades) plus entry and exit rules, such as "square everything off when the combined profit reaches ₹1,000" (`ALGOPNL() >= 1000`). The server watches them and places the orders itself. Rules are formulas written with a function library, joined by AND or OR (`RSI(NIFTY, 5m) > 70`, `CROSSUP(EMA(NIFTY, 5m, 9), EMA(NIFTY, 5m, 21))` …)
- **Alerts**: the same rules and formulas, but they only notify; no order is ever sent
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
| `MARKET_PROTECTION` | `quote` / `auto` | Kite turns MARKET orders into LIMIT orders at LTP ± a protection %. `quote` sets it from the live quote to reach the best offer / bid plus 2 ticks; `auto` uses Kite's band |
| `MARKET_PROTECTION_MAX` | % (default `20`) | With `quote`: the most the protection reaches past LTP (at least 5 ticks, never below Kite's band). A wider spread is not chased: the order may rest as a limit, and the log warns |
| `FREEZE_QTY` | `NAME=units,...` | Exchange freeze quantity per underlying, over the built-in defaults (NSE / BSE index limits as of Dec 2026, in `backend/config.py`). `0` turns slicing off for one. Unlisted underlyings are never sliced |
| `HEDGE_WAIT` | seconds (default `60`) | Orders sent together: how long a SELL waits for the BUYs before it to fill, before all are taken back |
| `ALGO_INTERVAL` | seconds (default `1`) | How often running algos check their rules |
| `SCAN_INTERVAL` | seconds (default `10`) | How often the Movers scanner samples prices over REST, behind its live stream |
| `SCAN_MAX_MINUTES` | minutes (default `60`) | How far back Movers keeps every sample; older ones, up to a day, are kept one a minute |
| `NOTIFY_SECONDS` | seconds (default `7`) | How long a notification stays, counted from when the page is in view. `0`: until clicked |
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

The button at the left of the header hides or shows the left pane (remembered). Opening a tab that is in it shows it again.

The Strategy Builder is one scrolling page: legs, summary, Greeks, order buttons, then the graph.

Drag the thin lines between panels to resize them: the watchlist sidebar, and the Algos and Alerts lists. Sizes are remembered in the browser as a share of the window, so they hold at any zoom. Double-click a line to reset it.

If Kite's live prices stop, the header shows **PRICES STOPPED** with the time. Algo rules run on those same prices, so a stop loss can't react until they are back.

### Paper desk on port 8001

With `BROKER=kite`, the same server also serves a paper desk at http://127.0.0.1:8001. You log in to Kite once, on 8000, and both pages use that login, the same live prices, the same instrument list and the same watchlists, with no second Kite connection. Orders placed on 8001 are simulated, and the paper desk has its own orders, positions and algos (`data/paper_state.json`, `data/algos_paper.json`). Each page has a link to the other in the header, and the paper tab is titled "PAPER · Gamma Desk". If port 8001 is taken, the server starts without the paper desk and says so.

### Zerodha Kite Connect

1. Create an app at https://developers.kite.trade and set its redirect URL to `http://127.0.0.1:8000/api/auth/kite/callback`.
2. Set `KITE_API_KEY` and `KITE_API_SECRET` in `.env`.
3. Click **Log in to kite** in the banner. The access token is cached for the day. If Kite stops accepting it (a login to the same app from another computer, a new API key, a logout), the banner comes back: log in again, no restart needed.

Kite's historical candles need the Historical Data add-on on your Kite Connect subscription. Without it, the chart shows an error and everything else keeps working.

### Several Zerodha accounts

One running server is one account. Each further account gets its own settings file, `.env.NAME`, and its own server, all from this one folder. Logins, orders, algos and watchlists stay apart: account NAME keeps its own in `data-NAME`.

1. Create the settings files: `.\run.ps1 harsh sunil`. Each gets its own free ports, and the redirect URL for its Kite app is printed.
2. At https://developers.kite.trade create an app for each account, with that account's Zerodha client ID and that redirect URL.
3. Put each app's `KITE_API_KEY` and `KITE_API_SECRET` in its file. An account with the port or key of another file doesn't start. `ACCOUNT_NAME` in `.env` names the first account.
4. `.\run.ps1` starts every account, each in its own minimized window. Run it again to start one that stopped; the running ones are left alone. `.\run.ps1 harsh` runs one account in the current window (`main` is the one in `.env`).
   A login returns to the redirect URL saved for that Kite app. If it has another account's port, that account's server passes the login on to the right one, so that server must be running; with its own port it isn't needed.
5. Log in to each account in its own browser profile: Kite's website remembers one login per profile.

Close an account's window to stop it.

Kite accepts orders only from the static IP registered for the account.

## Algos

The **Algos** tab is where you automate entries and exits. An algo is a set of legs plus entry and exit rules. The server runs it every second from the live Kite feed. It keeps running when the browser tab is closed, and an active algo resumes after a server restart.

1. **+ New algo**:
   - **+ Add leg** adds a row, and the instrument is chosen in the row: name, CE / PE (or FUT, stock), ATM or a strike, steps, expiry. The algo places the legs' orders itself at entry. **+ From basket** adds a basket's orders as legs (at market, in the algo's product). You can also add positions you already hold with **+ From my positions**; they are adopted at Start, and their P&L is Kite's P&L column for those contracts (today's closed trades in them plus what is open), live. Every leg's order is sent at entry exactly as typed, held or not; a held leg also counts what you already hold in the algo's P&L. Legs are optional when a rule sends orders or executes a basket.

     Each leg has its own product: a new leg the algo's, a held leg the product of the position it adopts (held in several: the algo's product, else the largest; the log says which). Its entry order, exit and a rule's order on it go in that product. Product can't change while the algo runs or holds legs. The legs' orders go out together (see *Orders sent together* under Safety); if one fails, they are taken back and the algo stops. The same contract can't be a leg twice (one held leg and one new leg is allowed).

     The Status column shows the plan for each leg before you start, and the Start confirmation lists every order it will send. A leg added with **+ Add leg** is always a *new trade*, even if you already hold that instrument.

   **ATM legs**: with **ATM** picked, the leg follows the underlying until entry. When the entry rules come TRUE its strike is worked out again from the price at that moment, and that contract is ordered and kept from then on; the log says which. *Steps* are listed strikes above (+) or below (-) ATM. *Nearest* expiry is the nearest one at entry. A commodity's ATM goes by the future its options are on. The order is MARKET, or LIMIT at the contract's LTP when it is sent. If a strike or its price can't be worked out, or two new legs come out as the same contract, no leg's order is sent and the algo stops. Each fresh Start works it out again; Resume keeps the contracts.

   **A fixed contract**: pick its strike in the list where ATM is, or type the whole contract in the name box (`NIFTY 26000 PE`, an expiry as `JAN`, `5 JAN`, `05JAN`, or a trading symbol). The sidebar search takes the same.
2. Set the quantity in **Lots** or **Qty**: they stay in step, so typing 130 in Qty for a 65-lot option gives 2 lots. Boxes are kept as typed, never rounded: lots that aren't a whole number (1.9), a Qty that isn't a whole number of lots, or a LIMIT / SL price or trigger that is empty, 0 or off the instrument's tick turn red and block Save and Start, naming the leg (rule orders and basket items too). A new leg's entry order is a LIMIT at the LTP when it was added (an ATM leg's: at entry); exits are at market.
3. Add **entry rules** and **exit rules**. Each rule is *when this formula is TRUE, then …*:
   - **enter** (entry rules): place the legs' orders.
   - **exit** (exit rules): square off every open leg at market, shorts first.
   - **send these orders**: the orders you list, together (see *Orders sent together* under Safety); if one fails, they are taken back and the algo goes on. Each order is an instrument (one of the legs, or *other instrument…* to search any), BUY or SELL a quantity in units (a whole number of lots), or *close position* (whatever you hold of it at that moment: a leg's in its product, another instrument's in the algo's product, else its largest). In an exit rule, an order on an ATM leg goes by the contract it entered. An order on a leg goes in the leg's product, any other in the algo's. The orders go to Kite as they are and Kite nets them into your positions. An order on one of the algo's legs also updates that leg when it fills (its size and average price), so a later exit closes the right amount.
   - **execute a basket**: places the basket's orders as they are in the Baskets tab at that moment (each with its own type, price and product), together, as above. If one of its instruments is no longer listed, none is sent.

   With two or more rules in a list, **Act when** joins them: **ANY is TRUE (OR)**, so each rule acts on its own, or **ALL are TRUE (AND)**, so they act together only when every one is TRUE.

   The four combinations:

| Entry rules | Exit rules | What happens |
|---|---|---|
| yes | yes | waits for the entry rules, enters, then exits by the exit rules |
| yes | none | waits for the entry rules, enters, then is done; positions are left as they are |
| none | yes | enters at Start, then exits by the exit rules |
| none | none | enters at Start and is done once the orders fill (direct execution) |

   A rule that sends orders fires once, or up to the number of times you set. After firing it waits for its condition to go FALSE before it can fire again, so it never repeats every second. Tick *then stop the algo* to stop everything once that rule's orders are sent. With no *enter* rule, the algo enters once every entry rule has fired.
4. **Start**. Start saves unsaved edits first and starts only if that worked. Its confirmation reads your positions again and lists every leg's order exactly as it will be sent (side, quantity, type, price beside the LTP), buys first; a held leg adds what you hold now and after, or *positions unavailable*. The editor is locked until the start is done; an edit that gets in anyway stops it (press Start again). **Resume** (a stopped algo with open legs that had entered) sends no entry orders: it monitors those legs again and checks the exit rules, which keep their fired counts; it is refused if an exit rule is TRUE now, and with no exit rules it finishes at once. Buttons ignore a second click while the first is still going. The panel shows live combined P&L, the peak, per-leg P&L, each rule's state, and an activity log. **Square off** (on the algo and its card in the list) sets its entry or exit rules TRUE, asking which when both are set; with no rules being checked, it exits its open legs at market. While a LIMIT / SL entry waits to fill, exit rules that exit are still checked against the legs that are open: one TRUE cancels the unfilled entry orders and exits the rest. **Stop** works in every state: it cancels the algo's unfilled orders and leaves open legs as they are. Exiting, finishing or stopping cancels the algo's resting rule orders (not those of a rule set to *then stop the algo*).

**Formulas** use the function library; [docs/algo-functions.pdf](docs/algo-functions.pdf) describes every function. Names, intervals, times and dates need no quotes; formulas with quotes work the same. Some exits written as formulas:

| Exit | Formula |
|---|---|
| target ₹1,500 | `ALGOPNL() >= 1500` |
| stop loss ₹800 | `ALGOPNL() <= -800` |
| trailing: after ₹1,000 profit, ₹300 off the peak | `AND(ALGOPEAK() >= 1000, ALGOPNL() <= ALGOPEAK() - 300)` |
| at 15:15 | `TIME() >= 15:15` |
| NIFTY above 26,500 | `LTP(NIFTY) >= 26500` |

A rule must come out TRUE or FALSE: `ALGOPNL() -2000` is an error (#VALUE!), not "non-zero is TRUE". Two clock times compare as times: `TIME() >= 9:20` is TRUE from 09:20:00.

`ALGOPNL()` is the algo's combined P&L: held legs count Kite's P&L column for their contracts; legs the algo opened count from their fills, plus P&L booked by its exits. `ALGOPEAK()` is the highest ALGOPNL() since entry. Beside the P&L the page shows this **Peak** and the **Max loss** (the lowest P&L since entry, 0 if it was never in loss). Both work only in an algo's rules. Before Start, **Test** shows what they would be if it started now: held legs at Kite's P&L column, new trades at 0.

A function's inputs are typed in the formula or filled in the boxes under it:
- **Functions**: every function by group; a click inserts it with the cursor inside its brackets, and the first input box is next.
- **Input boxes**: one per input of the function the cursor is on: an instrument (search, or one of the legs), an interval (number and unit), a choice, a number or a formula. What is entered is written into the formula. Enter goes to the next box, then back to the formula.
- Typing lists the matching functions and, inside one, the instruments, intervals or choices it takes there: Enter, Tab or a click takes one, the arrow keys move, Esc closes the list.
- **This algo** inserts `ALGOPNL()`, `ALGOPEAK()`, `TIME()` or a leg. An ATM leg goes in as `LEG(n)`: the contract leg n is on at that moment.
- The operator buttons (`+ - * / > < >= <= ( ) AND( OR(`) finish the formula. **Test** shows its current value. All functions:

| Group | Functions |
|---|---|
| Market data | `LTP OPEN HIGH LOW CLOSE CHG CHGPCT INTRACHG INTRACHGPCT VOLUME ATP LTQ LTT TOTALBUY TOTALSELL OI OIHIGH OILOW UPPERCIRCUIT LOWERCIRCUIT LOTSIZE`; market depth, level 1 (best) to 5: `BID ASK BIDQTY ASKQTY BIDORDERS ASKORDERS`. No value (#N/A) where Kite has none: an index has no quantities or depth, an untraded contract no open, high, low or ATP. Circuit limits are read again every minute |
| Options | `ATM(und,[steps],[expiry_n])`, `OPT(und,strike,CE/PE,[expiry_n])`, `FUT(und,[n])`, `EXPIRY`, `DTE`, `IV DELTA GAMMA THETA VEGA` |
| Indicators | `SMA EMA RSI ROC ATR VWAP HHV LLV CANDLE`, all taking an interval: any whole number of `m` `h` `D` `W` `mo` (minutes, hours, days, weeks, months; up to 1440m, 24h, 250D, 52W, 24mo). Ones Kite has no candles for are joined from smaller ones; intraday candles start at the market's open |
| Signals | `CROSSUP CROSSDOWN ABOVE BELOW LATCH PREV HOLD` |
| Positions | `POS(symbol)`, `AVGPRICE(symbol)`, `PNL([symbol])` |
| Algo | `ALGOPNL()`, `ALGOPEAK()`, `LEG(n)` |
| Time | `TIME()` (compared with `H:MM` or `H:MM:SS`, 24-hour), `TODAY WEEKDAY MARKETOPEN` |
| Logic / math | `IF IFERROR ISERROR AND OR NOT SUM AVERAGE MIN MAX COUNT ABS ROUND MROUND FLOOR CEILING MOD SQRT LN EXP CONCAT TEXT` |

Instruments can be written as `NIFTY`, `SENSEX`, `RELIANCE` (NSE), `BSE:RELIANCE`, `NIFTY FUT`, `SENSEX 85000 CE` (nearest expiry) or an exact Kite symbol such as `NFO:NIFTY26DEC26000CE` or `BFO:SENSEX...`. Any other text (in `CONCAT` or a comparison) goes in quotes.

### Alerts

The **Alerts** tab has the algos' rules and formulas, but a TRUE rule only notifies: a message, a chime, and a desktop notification when the page isn't in front. No order is ever sent, and an alert can't be turned into an algo. The server checks the rules every second, also with the page closed; notifications need the page open in a browser (the alert's Activity log keeps every one).

- **+ New alert**, write the rule, **Start**. Rules are joined by OR (each notifies on its own) or AND (one notification when all are TRUE).
- **notify up to N time(s)**: after notifying, a rule waits for its condition to go FALSE before it can notify again. The alert is done once every rule has used its times, or after a rule set to **then stop the alert**. **Start** arms it again.
- **notify, naming these orders / a basket** lists them in the notification. They are not sent.
- **Legs** are optional, for `ALGOPNL()` and `ALGOPEAK()`: a position you hold counts Kite's P&L column, any other instrument (indices too) its P&L from the price at Start. `PNL()` is the P&L of all your positions, `PNL(symbol)` of one, without legs.

Watch-only algos from before are in this tab.

**Sounds.** Every algo and alert event makes a sound, on whichever tab of the page is open:
- **Rule met:** a rising chime, played twice. A message appears, and a desktop notification if the page isn't in front. Both disappear after `NOTIFY_SECONDS`; the algo's log keeps every event.
- **Order sent:** two short beeps.
- **Order filled:** one high ping.
- **Order failed or refused:** a low buzz, with an error message.

**🔔 Sound on / 🔕 Sound off** in the Algos and Alerts toolbars turns them off and on; turning them on plays a sample. Browsers only allow sound after you've clicked somewhere on the page once.

**Older algos** are converted on load: the old entry types and built-in exit rules become the formulas above, joined by OR. The per-leg stop and the group A vs B rule no longer exist; the algo's log says when one was dropped.

Safety model:
- **Start refuses** if there is nothing to do (no orders to send and no rules), if a formula has an error, if a rule's basket was deleted, or, with no entry rules, if an exit rule is already TRUE. The **Can't start yet** box says why before you press Start, and the Start confirmation marks rules that are TRUE now.
- Before exiting, the algo re-reads your positions and skips any leg you already closed by hand, so it never reverses a position. Each leg exits in its own product, never for more than is still held there: two legs on one contract share what is held, and an exit another algo has open on it is waited for. If positions can't be read, nothing is sent; it retries every second without using up a try. Shorts are bought back first: a long is sold only once the algo's shorts on that underlying are closed, and is kept as their hedge if one can't be. An exit order not filled in 10 seconds is cancelled and sent again (the third is left to fill).
- An order above the freeze quantity goes out in slices (see Safety). It counts as filled once every slice is. If a slice fails, the leg's other open slices are cancelled and what filled stays the leg's (an exit then retries the rest); a leg that entered short of its quantity stops the algo like a failed entry. The Start confirmation says when a leg's order will be sliced.
- A failed exit order is retried up to 3 times. After that the algo stops and the log says **EXIT FAILED**: close those legs yourself.
- An order the algo tracks that is missing from the broker's order book for 5 reads in a row (about 8 seconds) counts as failed: *order not found at broker*.
- Stop or Square off pressed while orders are going out: the unfilled ones are cancelled, nothing more is sent, and what filled stays the algo's (Square off then exits it). An exit rule that exits, TRUE meanwhile, does the same as Square off. Edit, Delete and setting rules TRUE wait until it is back.
- `algos.json` is saved to a temp file and swapped in; the previous copy is kept as `algos.json.bak`. An unreadable `algos.json` is kept as `algos.json.corrupt-<n>` and the backup is loaded.
- Orders take the same path as manual orders. They are paper trades by default, and real only with `BROKER=kite` and `ALLOW_LIVE_ORDERS=true`. The Start confirmation says which mode is on.

## Exchanges

- **NSE**: indices, cash stocks, and NFO futures and options.
- **BSE**: SENSEX, BANKEX and SENSEX 50 indices; BSE cash stocks; and BFO futures and options on those three indices. BSE stock derivatives aren't loaded.
- **MCX**: commodity futures and options (CRUDEOIL, NATURALGAS, GOLD, SILVER, COPPER …). MCX options are priced against the matching future (Black-76). Expiry time is MCX's evening close: 23:30, or 23:55 when the US is on standard time.
  - Kite gives MCX quantity in lots, and a lot is many units: CRUDEOIL is 100 barrels, so 1 point = ₹100 per lot. Paper P&L, algo P&L and the strategy builder use a built-in multiplier table (`MCX_MULTIPLIERS` in `backend/instruments.py`). Real Kite positions use Kite's own P&L.
- A stock listed on both exchanges shows up twice in search. The BSE one is labelled "(BSE)". Plain `RELIANCE` means the NSE listing.

## Movers

The **Movers** tab lists instruments that moved **X% or more** in the last N minutes or hours (up to 24 hours), since the close N sessions ago (up to 30), or since today's open. **Sort** orders it by name, LTP, change or day change, either way; the default is the biggest move first. Pick the list (F&O stocks, all NSE stocks, MCX near-month futures, or everything in your watchlists), the direction and the percentage. The settings are remembered.

- **Prices now** come from a second Kite websocket used only by Movers (Kite allows three per API key; orders are never priced from it), with a REST sample of the whole list every `SCAN_INTERVAL` seconds behind it. The newer one is used. The list is worked out again every 2 seconds, and the rows tick in between. If neither source is delivering, the rows are removed and the tab says since when; old prices are not shown.
- **Prices N minutes ago** come from the server's own samples, saved in `data/movers` so a restart keeps them. Where the server was off at that time, Kite's 1-minute candle is fetched instead, about one stock a second; the tab says how many are loading, and those stocks are left out until then.
- **Closes N sessions ago** come from NSE's daily price files (one small public file per session, kept in `data/nse_daily`). They aren't adjusted for splits and bonuses, so a stock that may have had one, and anything not on NSE, uses Kite's adjusted daily candles.
- F&O stocks, MCX and watchlists are always followed. *All NSE stocks* (EQ-series lines and ETFs) is followed only while you use it, so its own samples start when you first pick it.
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
  batch.py         orders sent together: hedges first, retries, taking back
  baskets.py       baskets in data/baskets.json (shared by the live and paper desks)
  strategies.py    saved Strategy Builder strategies in data/strategies.json
  forward.py       each expiry's forward (put-call parity) and the market-implied rate
  analytics.py     OI / PCR / max pain history, futures buildup, IV smile and term structure
  pairs.py         two instruments' candles on the bars they share
  algos.py         algo engine: legs, entry/exit rules, order tracking, data/algos.json
  scanner.py       movers scanner: live prices against samples, candles or daily closes
  dayfiles.py      NSE's daily price files
  expr/            custom conditions: formula.py (parser), functions.py (library), evaluator.py
frontend/          plain HTML/CSS/ES modules, no build step
  js/chart.js      TradingView lightweight-charts candles
  js/chain.js      option chain
  js/strategy.js   strategy builder and payoff chart
  js/orders.js     order ticket; Positions and Orders sidebar tabs
  js/holdings.js   holdings tab
  js/baskets.js    baskets tab, Add to basket
  js/movers.js     movers tab
  js/pairs.js      pairs tab: both charts, ratio, correlation
  js/watchlist.js  watchlists, F&O list, sidebar tabs, search
  js/algos.js      algos tab: legs, rules, live P&L, activity log
  js/formula.js    where the functions and their inputs are in a formula being typed
  js/analytics.js  analytics tab (OI, volatility, futures buildup); js/charts.js its canvas charts
```

- IV and Greeks are priced off each expiry's forward (Black-76), not spot: the forward is read from put-call parity at the strikes nearest it, else the same-expiry future. Options on a future (MCX) use that future. The rate only discounts the premium; it is read from the market too (a box spread on the NIFTY expiry 25 to 120 days out, refreshed every 15 minutes), with `RISK_FREE_RATE` (default 5.5%) as the fallback. Expiry is at 15:30 IST (MCX: its own close). IV is solved from the bid/ask mid when both sides are quoted, and from LTP otherwise. Theta is per calendar day; vega is per 1 vol point.
- Analytics history (previous session's OI, OI through the session) comes from Kite's historical API at 2 calls a second, in the background, so a new expiry or the futures list takes a while to fill in the first time; progress shows top right.
- Kite's live stream takes 3000 instruments. Past that, the rest are quoted by REST instead of streamed.
- The option chain subscribes its strikes to the live stream and refreshes every 1.5 s from the server's tick cache, so it doesn't hammer the REST API.

## Safety

- `.env` (keys) and `data/` (access tokens, paper orders, algos, watchlists) are git-ignored. Never commit them.
- The default broker is `paper`. With a real broker, orders (and cancels) are still refused until `ALLOW_LIVE_ORDERS=true`, and the header shows a red **LIVE ORDERS** badge when they're on. Starting an algo asks for confirmation and says whether its orders will be paper or real.
- Prices are never rounded: a LIMIT / SL price or a trigger that isn't a multiple of the instrument's tick is refused, as is any price that isn't a finite number.
- Quantity must be a multiple of the lot size, except for an order that only reduces an open position of the same product (one left off a lot multiple after a lot-size revision).
- **Orders sent together** (baskets, the Strategy Builder, an algo's entry, a rule's orders or basket):
  - Order: BUYs that close a short and bought options, other BUYs, SELLs that open a short, SELLs that close a long. A future is bought, and anything sold, only once every BUY before it has filled. Not waited for: SL / SL-M buys, and a LIMIT buy on a contract the same lot also sells. Delivery (CNC) sales wait for nothing.
  - A refused or rejected order is sent again, 3 tries in all, 1 second apart. One whose status is unknown, or that you cancelled, is not.
  - If one still fails, or the BUYs don't fill in `HEDGE_WAIT` seconds, the unfilled orders are cancelled and what filled is reversed at market: shorts bought back first, then longs sold. If a short can't be bought back (3 tries), its hedges are kept and an error says so. Fills that closed a position you held, and delivery stocks, are not reversed. A SELL that only closes a long failing reverses nothing.
  - If positions can't be read first, nothing is sent.
- Freeze quantity: an F&O order above its underlying's limit (`FREEZE_QTY`) is sent as several orders of at most that many units, in whole lots, the rest last. The paper broker refuses an unsliced one, as the exchange does. For a single order, if a slice fails the ones already sent stand and no more go out: it is reported as `only N of M sent`. `POST /api/orders`, basket results and `POST /api/positions/exit` return `order_ids` (one per slice) and `order_id` (the first).
- Every Kite order carries a unique tag. If placing it errors without a clear refusal (a timeout), the order book is searched for the tag: found means placed; otherwise the order is reported as *status unknown: check Orders before retrying*, never resent.
- `POST /api/positions/exit` `{token, product}` squares off one position at MARKET with the quantity read fresh from the broker (`400 already flat`; `409` while a MARKET order closing it is still open).
- This is a personal tool, not investment advice. Test with paper trading first.

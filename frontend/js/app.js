// Bootstrap: status/login banner, header tickers, tabs, and module init once the feed is ready.
import { api, Feed } from "./api.js";
import { px, pct, cls, el, icon, setNotifySeconds } from "./fmt.js";
import { getTheme, setTheme, onTheme } from "./theme.js";
import { initChart } from "./chart.js";
import { initWatchlists } from "./watchlist.js";
import { initChain, setChainActive } from "./chain.js";
import { initStrategy } from "./strategy.js";
import { initAnalytics, setAnalyticsActive } from "./analytics.js";
import { initOrders, setOrderMode, refreshOrders, refreshPositions } from "./orders.js";
import { initAlgos } from "./algos.js";
import { initHoldings, refreshHoldings } from "./holdings.js";
import { initMovers, setMoversActive } from "./movers.js";
import { initPairs, setPairsActive } from "./pairs.js";
import { initBaskets, refreshBaskets } from "./baskets.js";
import { initSplitters } from "./split.js";
import { initLayout, visiblePanels } from "./layout.js";

// the Dark / Light picker in the header
{
  const pick = document.getElementById("theme-pick");
  for (const b of pick.querySelectorAll("button")) {
    b.prepend(icon(b.dataset.t === "light" ? "sun" : "moon"));
    b.addEventListener("click", () => setTheme(b.dataset.t));
  }
  const paint = () => pick.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.t === getTheme()));
  onTheme(paint);
  paint();
}

// the mouse wheel over a focused number box would step its value (a price of 0.5 becomes 0.05 in nine notches):
// the box lets go of focus instead, and the page scrolls
document.addEventListener("wheel", (e) => {
  const t = e.target;
  if (t instanceof HTMLInputElement && t.type === "number" && t === document.activeElement) t.blur();
}, { passive: true, capture: true });

let started = false;
let status = null;

function setBadge(id, text, kind) {
  const b = document.getElementById(id);
  // the feed badge only shows up when something is wrong (connecting, reconnecting, offline, login needed)
  b.className = `badge ${kind}${id === "hdr-feed" && kind === "live" ? " hidden" : ""}`;
  b.querySelector(".txt").textContent = text;
}

function renderStatus(s) {
  status = s;
  setNotifySeconds(s.notify_seconds);
  const d = s.data;
  const down = d.feed_down_since && new Date(d.feed_down_since * 1000).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false });
  setBadge("hdr-feed", `${d.name.toUpperCase()} · ${down ? `PRICES STOPPED ${down}` : d.ready ? (Feed.connected ? "LIVE" : "RECONNECTING") : d.message}`,
    down ? "bad" : d.ready && Feed.connected ? "live" : d.ready ? "warn" : "bad");

  document.title = `${s.account ? `${s.account.toUpperCase()} · ` : ""}${s.desk === "paper" ? "PAPER · " : ""}Gamma Desk`;
  const acct = document.getElementById("hdr-account");
  acct.textContent = s.account || "";
  acct.classList.toggle("hidden", !s.account);
  const mode = document.getElementById("hdr-mode");
  if (s.order_mode === "paper") { mode.className = "badge paper"; mode.textContent = "PAPER TRADING"; }
  else if (s.order_mode === "live") { mode.className = "badge real"; mode.textContent = `LIVE ORDERS · ${s.broker.name.toUpperCase()}`; }
  else { mode.className = "badge paper"; mode.textContent = `${s.broker.name.toUpperCase()} · LIVE LOCKED`; }

  // link to the other desk when the server runs both (live on PORT, paper on PAPER_PORT)
  const other = s.desk === "paper" ? "main" : "paper";
  const link = document.getElementById("hdr-desk");
  if (s.desks && s.desks[other]) {
    link.classList.remove("hidden");
    link.href = `${location.protocol}//${location.hostname}:${s.desks[other]}/`;
    link.textContent = other === "paper" ? "Open paper desk ↗" : "Open live desk ↗";
  } else link.classList.add("hidden");

  // banner: anything that needs the user's attention (login, misconfig)
  const banner = document.getElementById("banner");
  const needs = Object.values(s.providers).filter((p) => !p.ready || p.login_url);
  if (!needs.length && !down) { banner.classList.add("hidden"); return; }
  banner.classList.remove("hidden");
  const stopped = down ? [el("span", {}, `Live prices stopped at ${down}; ${d.feed_gave_up ? "restart the server to reconnect" : "reconnecting"}. Prices on this page are from then, and algo rules see them too.`)] : [];
  banner.replaceChildren(...stopped, ...needs.flatMap((p) => {
    const parts = [el("span", {}, `${p.name.toUpperCase()}: ${p.message}`)];
    if (p.login_url) parts.push(el("a", { class: "btn small primary", href: p.login_url }, `Log in to ${p.name}`));
    return parts;
  }));
}

async function poll() {
  try {
    const s = await api("/api/status");
    renderStatus(s);
    if (started) setOrderMode(s);
    if (s.data.ready && !started) {
      started = true;
      await start(s);
    }
  } catch (e) {
    setBadge("hdr-feed", "SERVER OFFLINE", "bad");
  }
}

async function start(s) {
  setOrderMode(s);
  const spot = await api(`/api/spot?underlying=${encodeURIComponent(s.underlying)}`);
  const nifty = spot.spot, vix = spot.vix, sensex = spot.sensex;
  const hdr = [[nifty, "hdr-nifty"], [sensex, "hdr-sensex"], [vix, "hdr-vix"]].filter(([i]) => i);
  Feed.subscribe(hdr.map(([i]) => i.token));
  Feed.onTicks((batch) => {
    for (const [inst, id] of hdr) {
      const t = batch.find((x) => x.token === inst.token);
      if (!t) continue;
      document.getElementById(id).textContent = px(t.ltp);
      const c = document.getElementById(`${id}-chg`);
      c.textContent = `${t.change != null ? (t.change >= 0 ? "+" : "") + t.change.toFixed(2) : ""} ${pct(t.change_pct)}`;
      c.className = `chg num ${cls(t.change)}`;
    }
  });
  try {
    Feed.seed(await api(`/api/quotes?tokens=${hdr.map(([i]) => i.token).join(",")}`));
  } catch { /* websocket will fill in */ }

  initChart(nifty, sensex);
  initOrders();
  await initWatchlists();
  await initChain();
  await initStrategy();
  await initAnalytics();
  await initAlgos();
  initHoldings();
  await initMovers();
  initPairs();
  await initBaskets();
  ready = true;
  panelsShown(visiblePanels());
}

// Tabs that poll or load while on screen are told when they come into view or leave it. Both sides show a tab
// at once, so more than one can be live.
const ON_SHOW = {
  chain: (on) => setChainActive(on),
  movers: (on) => setMoversActive(on),
  analytics: (on) => setAnalyticsActive(on),
  pairs: (on) => setPairsActive(on),
  holdings: (on) => on && refreshHoldings(),
  baskets: (on) => on && refreshBaskets(),
  positions: (on) => on && refreshPositions(),
  orders: (on) => on && refreshOrders(),
};
let ready = false;        // every module initialised
let live = new Set();     // tabs last told they are on screen

function panelsShown(now) {
  if (!ready) return;
  for (const id of new Set([...live, ...now])) {
    if (live.has(id) !== now.has(id)) ON_SHOW[id]?.(now.has(id));
  }
  live = new Set(now);
  window.dispatchEvent(new Event("resize"));  // canvases size themselves when they come into view
}

initLayout(panelsShown);
initSplitters();
Feed.onEvent((ev) => { if (ev.type === "feed" && status) renderStatus(status); });
poll();
setInterval(poll, 4000);

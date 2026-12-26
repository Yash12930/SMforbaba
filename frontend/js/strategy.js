// Option strategy builder: legs, templates, payoff (expiry + target date), net Greeks, POP, basket orders.
import { api, Feed, on } from "./api.js";
import { px, money, signed, el, expiryLabel, toast, fixed, pick, isWhole, toTick } from "./fmt.js";
import * as BS from "./bs.js";
import { fetchChain, getChain } from "./chain.js";
import { addToBasket, marginFor, paintMargin, sendTogether, showBasketError, showBasketResult, TOGETHER } from "./baskets.js";
import { Chart, PALETTE, istTime } from "./charts.js";
import { css, onTheme, alpha } from "./theme.js";

const COL_EXPIRY = "#338ced", COL_TARGET = "#e76624";

const st = {
  underlying: "NIFTY",
  chains: new Map(),  // expiry -> chain payload
  expiry: null,
  // {id, on, side, kind: CE|PE|FUT, expiry, strike, lots, entry, token, symbol, iv, ivOver (what-if IV), exit (closed at)}
  legs: [],
  days: 0, ivShift: 0, range: 6,
  view: "payoff", legGreeks: false,  // payoff | table | premium; per-leg Greek columns
  curve: null,
  saved: [], savedId: null,  // saved strategies; the one loaded
};
let nextId = 1;

const TEMPLATES = {
  "Long Call": [["BUY", "CE", 0]],
  "Long Put": [["BUY", "PE", 0]],
  "Bull Call Spread": [["BUY", "CE", 0], ["SELL", "CE", 2]],
  "Bear Put Spread": [["BUY", "PE", 0], ["SELL", "PE", -2]],
  "Bull Put Spread": [["SELL", "PE", 0], ["BUY", "PE", -2]],
  "Bear Call Spread": [["SELL", "CE", 0], ["BUY", "CE", 2]],
  "Long Straddle": [["BUY", "CE", 0], ["BUY", "PE", 0]],
  "Short Straddle": [["SELL", "CE", 0], ["SELL", "PE", 0]],
  "Long Strangle": [["BUY", "CE", 3], ["BUY", "PE", -3]],
  "Short Strangle": [["SELL", "CE", 3], ["SELL", "PE", -3]],
  "Iron Condor": [["SELL", "CE", 3], ["BUY", "CE", 6], ["SELL", "PE", -3], ["BUY", "PE", -6]],
  "Iron Butterfly": [["SELL", "CE", 0], ["SELL", "PE", 0], ["BUY", "CE", 5], ["BUY", "PE", -5]],
  "Call Ratio Spread": [["BUY", "CE", 0], ["SELL", "CE", 3, 2]],
  "Jade Lizard": [["SELL", "PE", -3], ["SELL", "CE", 3], ["BUY", "CE", 6]],
};

// ---------- data ----------
function currentChain() {
  const g = getChain();
  return st.chains.get(st.expiry) || (g && g.underlying === st.underlying ? g : null);
}

async function setUnderlying(name) {
  st.underlying = name;
  st.chains = new Map();
  st.legs = [];
  st.savedId = null;
  st.expiry = null;
  document.getElementById("st-underlying").value = name;
  try {
    const c = await chainFor(null);
    st.expiry = c.expiry;
    fillExpiries(c);
  } catch (e) { toast(e.message, "err"); }
  renderAll();
}

async function chainFor(expiry) {
  if (st.chains.has(expiry)) return st.chains.get(expiry);
  const c = await fetchChain(st.underlying, expiry);
  st.chains.set(c.expiry, c);
  return c;
}

function spot() {
  const c = currentChain();
  if (!c) return null;
  const t = c.spot_token != null ? Feed.get(c.spot_token) : null;
  return t ? t.ltp : c.spot;
}

function legFromChain(chain, kind, strike) {
  const row = chain.rows.find((r) => r.strike === strike);
  return row ? row[kind.toLowerCase()] : null;
}

function makeLeg(chain, side, kind, strike, lots = 1) {
  if (kind === "FUT") {
    const f = chain.future;
    if (!f) return null;
    const t = Feed.get(f.token);
    return { id: nextId++, on: true, side, kind, expiry: f.expiry || chain.expiry, strike: null, lots, entry: t ? t.ltp : f.ltp, token: f.token, symbol: f.symbol, iv: null,
      tick: f.tick_size || 0.05 };
  }
  const q = legFromChain(chain, kind, strike);
  if (!q) return null;
  return {
    id: nextId++, on: true, side, kind, expiry: chain.expiry, strike, lots,
    entry: q.ltp ?? 0, ltp: q.ltp, token: q.token, symbol: q.symbol, iv: q.iv ? q.iv / 100 : (chain.atm_iv || 15) / 100, tick: chain.tick_size || 0.05,
  };
}

function lotSize() {
  const c = currentChain();
  return c ? c.lot_size : 1;
}

// rupees per point per unit (MCX: units in one lot); 1 for NSE/BSE
function mult() {
  const c = currentChain();
  return (c && c.multiplier) || 1;
}

function closeOf() {
  const c = currentChain();
  return (c && c.expiry_close) || "15:30";
}

// The market's clock (ms) from the server: now while the session is open, else when it last closed, so a shut market
// stands still (frozen premiums don't decay in the model)
function asof() { const c = currentChain(); return (c && c.asof) || Date.now(); }
const isOpen = (l) => l.exit == null;  // a closed leg (exit price set) is booked P&L, not part of the payoff
const ivOf = (l) => l.ivOver || l.liveIv || l.iv || 0.15;
const unitsOf = (l) => l.lots * lotSize() * mult() * (l.side === "BUY" ? 1 : -1);
const bookedOf = (l) => (l.exit - l.entry) * unitsOf(l);
const openLegs = () => st.legs.filter((l) => l.on && isOpen(l));

// refresh live prices / IVs of legs from the latest chain snapshots
function refreshLegQuotes() {
  for (const l of st.legs) {
    const c = st.chains.get(l.expiry);
    if (!c || l.kind === "FUT") continue;
    const q = legFromChain(c, l.kind, l.strike);
    if (q) { l.ltp = q.ltp; if (q.iv) l.liveIv = q.iv / 100; }
  }
}

// ---------- maths ----------
// Options are priced off each expiry's forward (from the chain: put-call parity, else its future), not spot at a fixed
// rate: forward = spot * e^(carry * T). Black-Scholes on the discounted forward, rate only for discounting.
function rateOf() { const c = currentChain(); return c && c.rate != null ? c.rate : 0.055; }
function carryOf(expiry) {
  const c = st.chains.get(expiry) || currentChain();
  return c && c.carry != null ? c.carry : rateOf();
}
// the spot Black-Scholes is run on: the forward discounted at the rate
const sEffFactor = (expiry, T, r) => Math.exp((carryOf(expiry) - r) * T);

function legValue(l, S, atMs, ivShift, r) {
  const T = BS.yearsTo(l.expiry, atMs, closeOf());
  if (l.kind === "FUT") return S * Math.exp(carryOf(l.expiry) * T);
  const iv = Math.max(ivOf(l) * (1 + ivShift / 100), 0.001);
  return BS.price(S * sEffFactor(l.expiry, T, r), l.strike, T, r, iv, l.kind === "CE");
}

function pnlAt(legs, S, atMs, ivShift, r) {
  let total = 0;
  for (const l of legs) {
    const qty = l.lots * lotSize() * mult() * (l.side === "BUY" ? 1 : -1);
    total += qty * (legValue(l, S, atMs, ivShift, r) - l.entry);
  }
  return total;
}

// all: the ticked legs of one strategy (closed ones count as booked P&L). days / ivShift / range: the sliders.
function analyse(all = st.legs.filter((l) => l.on), { days = st.days, ivShift = st.ivShift, range = st.range } = {}) {
  const legs = all.filter(isOpen);
  const booked = all.filter((l) => !isOpen(l)).reduce((t, l) => t + bookedOf(l), 0);
  const S0 = spot();
  if (!S0 || !legs.length) return null;
  const c = currentChain();
  const r = rateOf();
  const firstExp = legs.map((l) => l.expiry).sort()[0];
  const expMs = BS.expiryTime(firstExp, closeOf());
  const nowMs = asof();
  const targetMs = Math.min(nowMs + days * 86400000, expMs);

  const lo = S0 * (1 - range / 100), hi = S0 * (1 + range / 100);
  const N = 400, xs = [], yExp = [], yT = [];
  for (let i = 0; i <= N; i++) {
    const S = lo + ((hi - lo) * i) / N;
    xs.push(S);
    yExp.push(booked + pnlAt(legs, S, expMs, 0, r));
    yT.push(booked + pnlAt(legs, S, targetMs, ivShift, r));
  }

  // max profit / loss on a wide grid (plus every strike, where the expiry payoff bends); the slope at the far right
  // tells if it's unbounded
  const W = [];
  for (let i = 0; i <= 2000; i++) W.push((S0 * 3 * i) / 2000);
  for (const l of legs) if (l.strike) W.push(l.strike);
  W.sort((a, b) => a - b);
  const wv = W.map((S) => booked + pnlAt(legs, S, expMs, 0, r));
  const slope = wv[W.length - 1] - wv[W.length - 2];
  let maxP = Math.max(...wv), maxL = Math.min(...wv);
  if (slope > 1e-6) maxP = Infinity;
  if (slope < -1e-6) maxL = -Infinity;

  // breakevens + probability of profit (lognormal, ATM IV, to the first expiry)
  const bes = [];
  for (let i = 1; i < W.length; i++) {
    const a = wv[i - 1], b = wv[i];
    if ((a < 0 && b >= 0) || (a >= 0 && b < 0)) bes.push(W[i - 1] + ((W[i] - W[i - 1]) * (0 - a)) / (b - a));
  }
  const sigma = (c && c.atm_iv ? c.atm_iv : 15) / 100;
  const T = BS.yearsTo(firstExp, nowMs, closeOf());
  let pop = 0;
  for (let i = 1; i < W.length; i++) {
    const mid = (wv[i - 1] + wv[i]) / 2;
    if (mid > 0) pop += BS.probBetween(S0, W[i - 1], i === W.length - 1 ? Infinity : W[i], T, carryOf(firstExp), sigma);
  }

  // net premium and Greeks
  let premium = 0;
  const g = { delta: 0, gamma: 0, theta: 0, vega: 0 };
  for (const l of legs) {
    const qty = unitsOf(l);
    if (l.kind === "FUT") {
      const d = qty * Math.exp(carryOf(l.expiry) * BS.yearsTo(l.expiry, nowMs, closeOf()));
      l.g = { delta: d, gamma: 0, theta: 0, vega: 0 };
      g.delta += d;
      continue;
    }
    premium -= qty * l.entry;
    const Tl = BS.yearsTo(l.expiry, nowMs, closeOf());
    const f = sEffFactor(l.expiry, Tl, r), se = S0 * f;
    const gg = BS.greeks(se, l.strike, Tl, r, ivOf(l), l.kind === "CE");
    // per point of spot: the forward moves with spot, and drifts to spot as time passes
    l.g = { delta: qty * gg.delta * f, gamma: qty * gg.gamma * f * f,
      theta: qty * (gg.theta + (gg.delta * se * (r - carryOf(l.expiry))) / 365), vega: qty * gg.vega };
    for (const k of Object.keys(g)) g[k] += l.g[k];
  }
  // P&L now at market prices (LTP; the model only where there is no quote), plus what closed legs booked
  const nowPnl = booked + legs.reduce((t, l) => t + unitsOf(l) * ((ltpOf(l) ?? legValue(l, S0, nowMs, 0, r)) - l.entry), 0);
  // the move since the strategy was saved: from each leg's LTP then (only legs saved with one)
  const marked = all.filter((l) => l.mark != null);
  const moved = marked.length ? marked.reduce((t, l) => t + unitsOf(l) * ((isOpen(l) ? ltpOf(l) ?? legValue(l, S0, nowMs, 0, r) : l.exit) - l.mark), 0) : null;
  // one standard deviation of the move to the first expiry, as a log-return (ATM IV)
  const sd = sigma * Math.sqrt(T);
  return { S0, xs, yExp, yT, maxP, maxL, bes, pop, premium, g, firstExp, targetMs, nowPnl, booked, moved, sd, legs, r, expMs, ivShift };
}

// ---------- UI ----------
export async function initStrategy() {
  const tpl = document.getElementById("st-templates");
  tpl.replaceChildren(...Object.keys(TEMPLATES).map((name) => el("button", { class: "btn", onclick: () => applyTemplate(name) }, name)));

  document.getElementById("st-expiry").addEventListener("change", async (e) => { st.expiry = e.target.value; await chainFor(st.expiry); renderAll(); });
  const uSel = document.getElementById("st-underlying");
  try {
    const names = await api("/api/underlyings");
    uSel.replaceChildren(...names.map((n) => el("option", { value: n, selected: n === st.underlying }, n)));
  } catch { /* filled in once the feed is ready */ }
  uSel.addEventListener("change", () => {
    if (st.legs.length && !confirm("Switching the underlying clears the current legs. Continue?")) { uSel.value = st.underlying; return; }
    setUnderlying(uSel.value);
  });
  document.getElementById("st-add-ce").addEventListener("click", () => addAtm("CE"));
  document.getElementById("st-add-pe").addEventListener("click", () => addAtm("PE"));
  document.getElementById("st-add-fut").addEventListener("click", () => addAtm("FUT"));
  document.getElementById("st-clear").addEventListener("click", () => { st.legs = []; st.savedId = null; fillSaved(); renderAll(); });
  document.getElementById("st-place").addEventListener("click", placeBasket);
  document.getElementById("st-product").addEventListener("change", () => refreshMargin());
  document.getElementById("st-otype").addEventListener("change", () => refreshMargin());
  document.getElementById("st-save").addEventListener("click", saveStrategy);
  document.getElementById("st-del").addEventListener("click", deleteStrategy);
  document.getElementById("st-compare").addEventListener("click", openCompare);
  document.getElementById("st-portfolio").addEventListener("click", openPortfolio);
  document.getElementById("st-shift-dn").addEventListener("click", () => shiftStrikes(-1));
  document.getElementById("st-shift-up").addEventListener("click", () => shiftStrikes(1));
  document.getElementById("st-leggreeks").addEventListener("change", (e) => { st.legGreeks = e.target.checked; renderAll(); });
  for (const b of document.querySelectorAll("#st-views button")) b.addEventListener("click", () => {
    st.view = b.dataset.v;
    st.premium = null;
    document.getElementById("payoff-tip").classList.add("hidden");
    document.querySelectorAll("#st-views button").forEach((x) => x.classList.toggle("on", x === b));
    draw();
  });
  document.getElementById("st-positions").addEventListener("click", fromPositions);
  document.getElementById("st-saved").addEventListener("change", (e) => {
    const s = st.saved.find((x) => x.id === e.target.value);
    if (s) loadStrategy(s);
  });
  loadSavedList();
  document.getElementById("st-save-basket").addEventListener("click", saveToBasket);

  const bind = (id, key, fmt) => {
    const n = document.getElementById(id), v = document.getElementById(`${id}-v`);
    n.addEventListener("input", () => { st[key] = Number(n.value); v.textContent = fmt(st[key]); draw(); });
  };
  bind("st-days", "days", () => targetLabel());
  bind("st-ivshift", "ivShift", (d) => `${d >= 0 ? "+" : ""}${d}%`);
  bind("st-range", "range", (d) => `±${d}%`);

  document.getElementById("st-legend").replaceChildren(
    el("span", {}, el("i", { style: `background:${COL_EXPIRY}` }), "At expiry"),
    el("span", { id: "st-legend-t" }, el("i", { style: `background:${COL_TARGET}` }), "Target date (T+0)"),
    el("span", {}, el("i", { style: "background:var(--warn)" }), "Spot"),
    el("span", {}, el("i", { style: "background:var(--muted)" }), "±1σ / ±2σ to expiry"),
  );

  on("chain", (c) => {
    if (c.underlying !== st.underlying) return;
    st.chains.set(c.expiry, c);
    if (!st.expiry) { st.expiry = c.expiry; fillExpiries(c); renderAll(); }
    refreshLegQuotes();
    if (document.getElementById("view-strategy").classList.contains("active")) renderAll(false);
  });
  on("strategy:add", async ({ side, kind, strike, expiry, chain }) => {
    if (chain.underlying !== st.underlying) {
      if (st.legs.length) toast(`Strategy switched to ${chain.underlying}; the ${st.underlying} legs were cleared`);
      await setUnderlying(chain.underlying);
    }
    st.chains.set(expiry, chain);
    if (!st.expiry) { st.expiry = expiry; fillExpiries(chain); }
    const leg = makeLeg(chain, side, kind, strike);
    if (leg) st.legs.push(leg);
    renderAll();
  });

  const canvas = document.getElementById("payoff");
  new ResizeObserver(() => draw()).observe(canvas.parentElement);
  onTheme(() => draw());
  canvas.addEventListener("mousemove", hover);
  canvas.addEventListener("mouseleave", () => { document.getElementById("payoff-tip").classList.add("hidden"); draw(); });

  try {
    const c = await chainFor(null);
    st.expiry = c.expiry;
    fillExpiries(c);
  } catch (e) { /* chain not ready yet; the chain event will fill it in */ }
  renderAll();
  // keep leg quotes fresh while this tab is open
  setInterval(async () => {
    if (!document.getElementById("view-strategy").classList.contains("active")) return;
    const exps = [...new Set(st.legs.map((l) => l.expiry).concat(st.expiry ? [st.expiry] : []))];
    for (const e of exps) {
      try { st.chains.set(e, await fetchChain(st.underlying, e)); } catch { /* keep the stale copy */ }
    }
    refreshLegQuotes();
    renderAll(false);
  }, 3000);
}

function fillExpiries(c) {
  const sel = document.getElementById("st-expiry");
  sel.replaceChildren(...c.expiries.map((e) => el("option", { value: e, selected: e === st.expiry }, expiryLabel(e))));
  updateDaysMax();
}

// the target date runs from the market's clock to the first expiry among the open legs
function updateDaysMax() {
  const c = currentChain();
  if (!c) return;
  const open = openLegs();
  const first = open.length ? open.map((l) => l.expiry).sort()[0] : c.expiries[0];
  const days = Math.max(0, Math.floor(BS.yearsTo(first, asof(), closeOf()) * 365));
  const d = document.getElementById("st-days");
  d.max = String(days);
  if (st.days > days) { st.days = days; d.value = String(days); }
  document.getElementById("st-days-v").textContent = targetLabel();
}
const targetLabel = () => `T+${st.days} · ${new Date(asof() + st.days * 86400000).toLocaleDateString("en-IN", { day: "2-digit", month: "short", timeZone: "Asia/Kolkata" })}`;

async function applyTemplate(name) {
  try {
    const c = await chainFor(st.expiry);
    const strikes = c.rows.map((r) => r.strike);
    const ai = strikes.indexOf(c.atm);
    st.legs = [];
    st.savedId = null;
    fillSaved();
    for (const [side, kind, off, lots = 1] of TEMPLATES[name]) {
      const k = strikes[Math.min(Math.max(ai + off, 0), strikes.length - 1)];
      const leg = makeLeg(c, side, kind, k, lots);
      if (leg) st.legs.push(leg);
    }
    renderAll();
  } catch (e) { toast(e.message, "err"); }
}

async function addAtm(kind) {
  try {
    const c = await chainFor(st.expiry);
    const leg = makeLeg(c, "BUY", kind, c.atm);
    if (leg) st.legs.push(leg); else toast("No future listed for this underlying", "err");
    renderAll();
  } catch (e) { toast(e.message, "err"); }
}

function renderAll(rebuildLegs = true) {
  Feed.subscribe(st.legs.filter((l) => l.kind === "FUT").map((l) => l.token));  // options come with the chain
  const S = spot();
  document.getElementById("st-spot").textContent = px(S);
  document.getElementById("st-lot").textContent = mult() > 1 ? `${lotSize()} (×${mult()})` : lotSize();
  updateDaysMax();
  if (rebuildLegs) renderLegs(); else updateLegLtps();
  draw();
}

function renderLegs() {
  const tbl = document.getElementById("st-legs");
  const cols = ["", "Side", "Type", "Expiry", "Strike", "Lots", "Entry", "LTP", "IV", ...(st.legGreeks ? ["Δ", "Γ", "Θ", "V"] : []), "P&L", ""];
  const head = el("tr", {}, ...cols.map((h, i) => el("th", { class: i <= 4 ? "l" : "", title: h === "IV" ? "Type a what-if IV; empty = the market's" : "" }, h)));
  if (!st.legs.length) {
    tbl.replaceChildren(head, el("tr", {}, el("td", { class: "l muted", colspan: cols.length, style: "padding:14px" }, "Pick a template, add legs, or use “Add to strategy” on the option chain.")));
    return;
  }
  tbl.replaceChildren(head, ...st.legs.map((l) => {
    const c = st.chains.get(l.expiry);
    const strikes = c ? c.rows.map((r) => r.strike) : [];
    if (l.strike != null && !strikes.includes(l.strike)) strikes.push(l.strike), strikes.sort((a, b) => a - b);
    const strikeSel = l.kind === "FUT" ? el("span", { class: "muted" }, "-") :
      el("select", { onchange: (e) => changeStrike(l, Number(e.target.value)) },
        ...strikes.map((k) => el("option", { value: k, selected: k === l.strike }, k)));
    const exps = (c || st.chains.get(st.expiry))?.expiries || [l.expiry];
    const expSel = l.kind === "FUT" ? el("span", { class: "muted" }, expiryLabel(l.expiry)) :
      el("select", { onchange: (e) => changeExpiry(l, e.target.value) },
        ...(exps.includes(l.expiry) ? exps : [l.expiry, ...exps]).map((e) => el("option", { value: e, selected: e === l.expiry }, expiryLabel(e))));
    const kindSel = el("select", { onchange: (e) => changeKind(l, e.target.value) }, ...["CE", "PE", "FUT"].map((k) => el("option", { value: k, selected: k === l.kind }, k)));
    // lots as typed: not a whole number -> red, and orders are refused (the payoff keeps the last good value)
    const lots = el("input", { class: `lots num ${l.lotsBad != null ? "bad" : ""}`, type: "number", min: "1", step: "1", value: l.lotsBad ?? l.lots, oninput: (e) => {
      const ok = isWhole(e.target.value);
      e.target.classList.toggle("bad", !ok);
      l.lotsBad = ok ? null : e.target.value;
      if (ok) l.lots = Number(e.target.value);
      draw(); } });
    const entry = el("input", { class: "n num", type: "number", step: "0.05", value: fixed(l.entry, 2), oninput: (e) => { l.entry = Number(e.target.value) || 0; draw(); } });
    // a what-if IV: typed, the leg is priced at it; cleared, back to the market's
    const iv = l.kind === "FUT" ? el("span", { class: "muted" }, "-") : el("input", { class: `n num iv-in ${l.ivOver ? "over" : ""}`, type: "number", step: "0.1", min: "0",
      value: fixed(ivOf(l) * 100), oninput: (e) => {
        const v = Number(e.target.value);
        l.ivOver = e.target.value !== "" && v > 0 ? v / 100 : null;
        e.target.classList.toggle("over", !!l.ivOver);
        draw(); },
      onblur: (e) => { if (!l.ivOver) e.target.value = fixed(ivOf(l) * 100); } });
    const closed = !isOpen(l);
    const acts = el("div", { class: "act-row" },
      closed ? null : el("button", { class: "act", title: "Place this leg", onclick: () => placeLeg(l) }, "▶"),
      el("button", { class: "act", title: closed ? "Reopen" : "Close at an exit price", onclick: () => toggleClosed(l) }, closed ? "↺" : "✓"),
      el("button", { class: "act", title: "Remove", onclick: () => { st.legs = st.legs.filter((x) => x !== l); renderAll(); } }, "×"));
    return el("tr", { class: `${l.on ? "" : "off"} ${closed ? "closed" : ""}`, dataset: { id: l.id } },
      el("td", { class: "l" }, el("input", { type: "checkbox", checked: l.on, onchange: (e) => { l.on = e.target.checked; renderAll(); } })),
      el("td", { class: "l" }, el("button", { class: `pill ${l.side}`, onclick: () => { l.side = l.side === "BUY" ? "SELL" : "BUY"; renderAll(); } }, l.side === "BUY" ? "B" : "S")),
      el("td", { class: "l" }, kindSel),
      el("td", { class: "l" }, expSel),
      el("td", { class: "l" }, strikeSel),
      el("td", {}, lots), el("td", {}, entry),
      el("td", { class: "num ltp" }, "-"),
      el("td", { class: "num" }, iv),
      ...(st.legGreeks ? ["delta", "gamma", "theta", "vega"].map((k) => el("td", { class: `num g-${k}` }, "-")) : []),
      el("td", { class: "num pnl" }, "-"),
      el("td", {}, acts));
  }));
  updateLegLtps();
}

// a leg's P&L now: closed at its exit price, else at LTP (null without a quote)
function legPnl(l) {
  if (!isOpen(l)) return bookedOf(l);
  const p = ltpOf(l);
  return p == null ? null : unitsOf(l) * (p - l.entry);
}

function updateLegLtps() {
  for (const l of st.legs) {
    const tr = document.querySelector(`#st-legs tr[data-id="${l.id}"]`);
    if (!tr) continue;
    const ltp = ltpOf(l);
    tr.querySelector(".ltp").textContent = isOpen(l) ? px(ltp ?? l.entry) : `exit ${px(l.exit)}`;
    const ivIn = tr.querySelector(".iv-in");
    if (ivIn && !l.ivOver && document.activeElement !== ivIn) ivIn.value = fixed(ivOf(l) * 100);
    const p = legPnl(l), pc = tr.querySelector(".pnl");
    pc.textContent = p == null ? "-" : signed(p);
    pc.className = `num pnl ${p == null ? "" : p >= 0 ? "up" : "down"}`;
    if (st.legGreeks) for (const k of ["delta", "gamma", "theta", "vega"]) {
      const c = tr.querySelector(`.g-${k}`);
      if (c) c.textContent = !isOpen(l) || !l.on || !l.g ? "-" : k === "gamma" ? fixed(l.g[k], 3) : k === "delta" ? fixed(l.g[k]) : money(l.g[k]);
    }
  }
}

// close a leg at an exit price (booked; it leaves the payoff), or reopen it
function toggleClosed(l) {
  if (!isOpen(l)) { l.exit = null; renderAll(); return; }
  const v = prompt(`Exit price for ${l.side} ${l.symbol}`, fixed(ltpOf(l) ?? l.entry, 2));
  if (v == null) return;
  const x = Number(v);
  if (v.trim() === "" || !Number.isFinite(x) || x < 0) { toast("Exit price must be a number, 0 or more", "err"); return; }
  l.exit = x;
  renderAll();
}

// every open option leg one strike up (dir 1) or down (-1), at the new strikes' prices
async function shiftStrikes(dir) {
  const legs = st.legs.filter((l) => l.kind !== "FUT" && isOpen(l));
  if (!legs.length) { toast("No open option legs to shift", "err"); return; }
  const to = new Map();
  for (const l of legs) {
    let ks = [];
    try { ks = (await chainFor(l.expiry)).rows.map((r) => r.strike); } catch { /* none */ }
    const k = ks[ks.indexOf(l.strike) + dir];
    if (ks.indexOf(l.strike) < 0 || k == null) { toast(`${l.symbol}: no strike ${dir > 0 ? "above" : "below"} in the chain`, "err"); return; }
    to.set(l, k);
  }
  for (const [l, k] of to) await replaceLeg(l, l.kind, l.expiry, k);
}

async function replaceLeg(l, kind, expiry, strike) {
  // a future's expiry may have no options: fall back to the selected expiry
  const exps = currentChain()?.expiries || [];
  if (kind === "FUT" || !exps.includes(expiry)) expiry = st.expiry;
  try {
    const c = await chainFor(expiry);
    const k = kind === "FUT" ? null : (c.rows.find((r) => r.strike === strike) ? strike : c.atm);
    const n = makeLeg(c, l.side, kind, k, l.lots);
    if (!n) { toast("Not available", "err"); return; }
    n.on = l.on;
    st.legs = st.legs.map((x) => (x === l ? n : x));
    renderAll();
  } catch (e) { toast(e.message, "err"); }
}
const changeStrike = (l, k) => replaceLeg(l, l.kind, l.expiry, k);
const changeExpiry = (l, e) => replaceLeg(l, l.kind, e, l.strike);
const changeKind = (l, k) => replaceLeg(l, k, l.expiry, l.strike ?? (st.chains.get(l.expiry) || {}).atm);

function sumCard(k, v, c = "") {
  return el("div", {}, el("div", { class: "k" }, k), el("div", { class: `v num ${c}` }, v));
}

function renderSummary(a) {
  const box = document.getElementById("st-summary");
  const gbox = document.getElementById("st-greeks");
  if (!a) {
    const done = st.legs.filter((l) => l.on && !isOpen(l));
    const booked = done.reduce((t, l) => t + bookedOf(l), 0);
    box.replaceChildren(done.length && !openLegs().length
      ? sumCard("Booked (all legs closed)", signed(booked), booked >= 0 ? "up" : "down")
      : el("div", { class: "muted" }, "Add legs to see the payoff."));
    gbox.replaceChildren();
    return;
  }
  const be = a.bes.length ? a.bes.map((b) => fixed(b)).join(" / ") : "None";
  box.replaceChildren(
    sumCard(a.premium >= 0 ? "Net credit" : "Net debit", money(Math.abs(a.premium)), a.premium >= 0 ? "up" : "down"),
    sumCard("Max profit", a.maxP === Infinity ? "Unlimited" : money(a.maxP), "up"),
    sumCard("Max loss", a.maxL === -Infinity ? "Unlimited" : money(a.maxL), "down"),
    sumCard("Breakeven(s)", be),
    sumCard("Prob. of profit", `${(a.pop * 100).toFixed(2)}%`),
    el("div", { title: "From each leg's Entry price, as if traded there: open legs at LTP, closed legs at exit" }, sumCard("P&L at entry", signed(a.nowPnl), a.nowPnl >= 0 ? "up" : "down")),
    ...(a.moved != null ? [el("div", { title: "From each leg's LTP when first saved: open legs at LTP, closed legs at exit" }, sumCard("Since saved", signed(a.moved), a.moved >= 0 ? "up" : "down"))] : []),
    ...(a.booked ? [sumCard("Booked (closed legs)", signed(a.booked), a.booked >= 0 ? "up" : "down")] : []),
  );
  gbox.replaceChildren(
    sumCard("Delta", fixed(a.g.delta)),
    sumCard("Gamma", fixed(a.g.gamma, 3)),
    sumCard("Theta / day", money(a.g.theta), a.g.theta >= 0 ? "up" : "down"),
    sumCard("Vega / 1%", money(a.g.vega)),
    sumCard("Expiry", expiryLabel(a.firstExp)),
    sumCard("Target", new Date(a.targetMs).toLocaleDateString("en-IN", { day: "2-digit", month: "short", timeZone: "Asia/Kolkata" })),
  );
}

// ---------- payoff chart (canvas) ----------
const PAD = { l: 70, r: 18, t: 16, b: 34 };

function draw(hoverX = null) {
  refreshMargin();
  const a = analyse();
  st.curve = a;
  renderSummary(a);
  document.getElementById("st-legend-t").lastChild.textContent = `Target ${targetLabel()}`;
  const tableBox = document.getElementById("st-ptable");
  tableBox.classList.toggle("hidden", st.view !== "table");
  tableBox.parentElement.classList.toggle("table", st.view === "table");  // as tall as its rows
  document.getElementById("st-legend").classList.toggle("hidden", st.view !== "payoff");
  if (st.view === "table") { renderTable(a, tableBox); return; }
  if (st.view === "premium") { drawPremium(hoverX); return; }
  const canvas = document.getElementById("payoff");
  const box = canvas.parentElement.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, box.width * dpr);
  canvas.height = Math.max(1, box.height * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const W = box.width, H = box.height;
  ctx.clearRect(0, 0, W, H);
  ctx.font = "11px Segoe UI, system-ui";
  if (!a) {
    ctx.fillStyle = css("--muted");
    ctx.textAlign = "center";
    ctx.fillText("No legs", W / 2, H / 2);
    return;
  }
  const ys = a.yExp.concat(a.yT);
  let yMin = Math.min(0, ...ys), yMax = Math.max(0, ...ys);
  const padY = (yMax - yMin) * 0.08 || 1000;
  yMin -= padY; yMax += padY;
  const x0 = a.xs[0], x1 = a.xs[a.xs.length - 1];
  const X = (v) => PAD.l + ((v - x0) / (x1 - x0)) * (W - PAD.l - PAD.r);
  const Y = (v) => PAD.t + ((yMax - v) / (yMax - yMin)) * (H - PAD.t - PAD.b);
  a.X = X; a.Y = Y; a.W = W; a.H = H;

  // grid + y ticks
  ctx.strokeStyle = css("--line"); ctx.fillStyle = css("--muted"); ctx.lineWidth = 1; ctx.textAlign = "right"; ctx.textBaseline = "middle";
  for (const v of niceTicks(yMin, yMax, 6)) {
    ctx.beginPath(); ctx.moveTo(PAD.l, Y(v)); ctx.lineTo(W - PAD.r, Y(v)); ctx.stroke();
    ctx.fillText(compactMoney(v), PAD.l - 8, Y(v));
  }
  ctx.textAlign = "center"; ctx.textBaseline = "top";
  for (const v of niceTicks(x0, x1, 8)) {
    ctx.beginPath(); ctx.moveTo(X(v), PAD.t); ctx.lineTo(X(v), H - PAD.b); ctx.stroke();
    ctx.fillText(+v.toFixed(2), X(v), H - PAD.b + 8);
  }

  // profit / loss fill under the expiry curve
  const zero = Y(0);
  const area = new Path2D();
  a.xs.forEach((x, i) => (i ? area.lineTo(X(x), Y(a.yExp[i])) : area.moveTo(X(x), Y(a.yExp[i]))));
  area.lineTo(X(x1), zero); area.lineTo(X(x0), zero); area.closePath();
  for (const [top, bottom, color] of [[PAD.t, zero, alpha(css("--up"), 0.14)], [zero, H - PAD.b, alpha(css("--down"), 0.14)]]) {
    ctx.save();
    ctx.beginPath(); ctx.rect(PAD.l, top, W - PAD.l - PAD.r, bottom - top); ctx.clip();
    ctx.fillStyle = color; ctx.fill(area);
    ctx.restore();
  }
  ctx.strokeStyle = css("--faint"); ctx.beginPath(); ctx.moveTo(PAD.l, zero); ctx.lineTo(W - PAD.r, zero); ctx.stroke();

  const line = (ysArr, color, dash = []) => {
    ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.setLineDash(dash); ctx.beginPath();
    a.xs.forEach((x, i) => (i ? ctx.lineTo(X(x), Y(ysArr[i])) : ctx.moveTo(X(x), Y(ysArr[i]))));
    ctx.stroke(); ctx.setLineDash([]);
  };
  line(a.yT, COL_TARGET);
  line(a.yExp, COL_EXPIRY);

  // spot + breakevens
  ctx.strokeStyle = css("--warn"); ctx.setLineDash([4, 4]); ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(X(a.S0), PAD.t); ctx.lineTo(X(a.S0), H - PAD.b); ctx.stroke(); ctx.setLineDash([]);
  ctx.fillStyle = css("--warn"); ctx.textAlign = "center"; ctx.textBaseline = "bottom";
  ctx.fillText(`Spot ${fixed(a.S0)}`, X(a.S0), PAD.t + 12);
  // ±1σ / ±2σ moves to the first expiry
  ctx.font = "10px Segoe UI, system-ui"; ctx.textBaseline = "top";
  for (const k of [1, 2]) for (const sg of [-1, 1]) {
    const x = a.S0 * Math.exp(sg * k * a.sd);
    if (!(x > x0 && x < x1)) continue;
    ctx.strokeStyle = alpha(css("--muted"), k === 1 ? 0.8 : 0.5); ctx.setLineDash([2, 4]); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(X(x), PAD.t + 42); ctx.lineTo(X(x), H - PAD.b); ctx.stroke(); ctx.setLineDash([]);
    ctx.fillStyle = css("--muted"); ctx.fillText(`${sg > 0 ? "+" : "−"}${k}σ ${fixed(x)}`, X(x), PAD.t + (k === 1 ? 16 : 28));  // two rows: they would run into each other
  }
  ctx.font = "11px Segoe UI, system-ui";
  ctx.fillStyle = css("--text");
  for (const b of a.bes) if (b >= x0 && b <= x1) {
    ctx.beginPath(); ctx.arc(X(b), zero, 4, 0, Math.PI * 2); ctx.fill();
  }

  if (hoverX != null) {
    ctx.strokeStyle = css("--muted"); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(hoverX, PAD.t); ctx.lineTo(hoverX, H - PAD.b); ctx.stroke();
  }
}

function hover(e) {
  if (st.view === "premium") { hoverPremium(e); return; }
  if (st.view !== "payoff") return;
  const a = st.curve;
  const tip = document.getElementById("payoff-tip");
  if (!a || !a.X) return;
  const rect = e.target.getBoundingClientRect();
  const mx = e.clientX - rect.left;
  if (mx < PAD.l || mx > a.W - PAD.r) { tip.classList.add("hidden"); return; }
  const x0 = a.xs[0], x1 = a.xs[a.xs.length - 1];
  const S = x0 + ((mx - PAD.l) / (a.W - PAD.l - PAD.r)) * (x1 - x0);
  const i = Math.round(((S - x0) / (x1 - x0)) * (a.xs.length - 1));
  draw(mx);
  const ex = a.yExp[i], tt = a.yT[i];
  tip.innerHTML = `<div class="num"><b>${fixed(a.xs[i])}</b> <span class="muted">(${((a.xs[i] / a.S0 - 1) * 100).toFixed(2)}%)</span></div>` +
    `<div class="num"><span style="color:${COL_EXPIRY}">■</span> Expiry <b class="${ex >= 0 ? "up" : "down"}">${signed(ex)}</b></div>` +
    `<div class="num"><span style="color:${COL_TARGET}">■</span> ${targetLabel()} <b class="${tt >= 0 ? "up" : "down"}">${signed(tt)}</b></div>`;
  tip.classList.remove("hidden");
  const tx = mx + 14 + 170 > a.W ? mx - 180 : mx + 14;
  tip.style.left = `${tx}px`;
  tip.style.top = `${Math.max(PAD.t, a.Y(ex) - 30)}px`;
}

function niceTicks(lo, hi, n) {
  const span = hi - lo;
  if (span <= 0) return [lo];
  const step0 = span / n;
  const mag = 10 ** Math.floor(Math.log10(step0));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= step0) || step0;
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi; v += step) out.push(+v.toFixed(6));
  return out;
}

function compactMoney(v) {
  const a = Math.abs(v);
  const s = a >= 1e7 ? `${(v / 1e7).toFixed(2)}Cr` : a >= 1e5 ? `${(v / 1e5).toFixed(2)}L` : a >= 1e3 ? `${(v / 1e3).toFixed(2)}K` : `${+v.toFixed(2)}`;
  return `₹${s}`;
}

// ---------- payoff table: P&L at spot levels, one strike step apart ----------
function renderTable(a, box) {
  if (!a) { box.replaceChildren(el("div", { class: "muted", style: "padding:14px" }, "No legs")); return; }
  const c = currentChain();
  const ks = (c?.rows || []).map((r) => r.strike);
  const step = ks.length > 1 ? Math.min(...ks.slice(1).map((k, i) => k - ks[i]).filter((d) => d > 0)) : Math.round(a.S0 * 0.005);
  const lo = a.xs[0], hi = a.xs[a.xs.length - 1];
  const levels = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi; v += step) levels.push(v);
  const at = levels.reduce((b, v) => (Math.abs(v - a.S0) < Math.abs(b - a.S0) ? v : b), levels[0]);
  const tgt = Math.min(a.targetMs, a.expMs);
  const cell = (v) => el("td", { class: `num ${v >= 0 ? "up" : "down"}` }, signed(v));
  box.replaceChildren(el("table", { class: "grid" },
    el("tr", {}, ...["Spot", "Chg", "Chg %", `P&L ${targetLabel()}`, "P&L expiry"].map((h) => el("th", {}, h))),
    ...levels.slice().reverse().map((S) => el("tr", { class: S === at ? "at" : "" },
      el("td", { class: "num" }, String(S)),
      el("td", { class: "num" }, signed(S - a.S0)),
      el("td", { class: "num" }, `${((S / a.S0 - 1) * 100).toFixed(2)}%`),
      cell(a.booked + pnlAt(a.legs, S, tgt, a.ivShift, a.r)),
      cell(a.booked + pnlAt(a.legs, S, a.expMs, 0, a.r))))));
}

// ---------- combined premium of the open option legs through the last session ----------
// Each leg's 1-minute closes, carried forward, summed with SELL as + and BUY as − (credit positive), per lot as set
const premCache = new Map();  // token -> {at, candles}
let premSeq = 0;
async function premiumSeries() {
  const legs = openLegs().filter((l) => l.kind !== "FUT");
  if (!legs.length) return { error: "No open option legs" };
  const sets = [];
  for (const l of legs) {
    let c = premCache.get(l.token);
    if (!c || Date.now() - c.at > 60000) {
      const r = await api(`/api/candles?token=${l.token}&interval=1m`);
      c = { at: Date.now(), candles: r.candles || [] };
      premCache.set(l.token, c);
    }
    sets.push({ l, candles: c.candles });
  }
  // the last IST session that any leg traded in
  const day = (t) => new Date((t + 19800) * 1000).toISOString().slice(0, 10);
  const last = sets.flatMap((x) => x.candles.map((k) => day(k.time))).sort().pop();
  if (!last) return { error: "No candles for these legs" };
  const times = [...new Set(sets.flatMap((x) => x.candles.filter((k) => day(k.time) === last).map((k) => k.time)))].sort((a, b) => a - b);
  const pts = [];
  const lastClose = new Map();
  const idx = sets.map(() => 0);
  for (const t of times) {
    sets.forEach((x, i) => {
      while (idx[i] < x.candles.length && x.candles[idx[i]].time <= t) { lastClose.set(i, x.candles[idx[i]].close); idx[i]++; }
    });
    if (lastClose.size < sets.length) continue;  // every leg needs a price first
    pts.push([t, sets.reduce((s, x, i) => s + (x.l.side === "SELL" ? 1 : -1) * x.l.lots * lastClose.get(i), 0)]);
  }
  return pts.length ? { pts, day: last } : { error: "The legs did not all trade in the same session" };
}

async function drawPremium(hoverX = null) {
  const canvas = document.getElementById("payoff");
  const box = canvas.parentElement.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, box.width * dpr);
  canvas.height = Math.max(1, box.height * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const W = box.width, H = box.height;
  const seq = ++premSeq;
  let res = st.premium;
  if (hoverX == null || !res) {
    try { res = await premiumSeries(); } catch (e) { res = { error: e.message }; }
    if (seq !== premSeq || st.view !== "premium") return;  // a newer draw, or another view
    st.premium = res;
  }
  ctx.clearRect(0, 0, W, H);
  ctx.font = "11px Segoe UI, system-ui";
  if (res.error) {
    ctx.fillStyle = css("--muted"); ctx.textAlign = "center"; ctx.fillText(res.error, W / 2, H / 2);
    return;
  }
  const { pts } = res;
  const t0 = pts[0][0], t1 = pts[pts.length - 1][0] || t0 + 60;
  const vs = pts.map((p) => p[1]);
  let yMin = Math.min(...vs), yMax = Math.max(...vs);
  const pad = (yMax - yMin) * 0.08 || Math.abs(yMax) * 0.05 || 1;
  yMin -= pad; yMax += pad;
  const X = (t) => PAD.l + ((t - t0) / Math.max(t1 - t0, 60)) * (W - PAD.l - PAD.r);
  const Y = (v) => PAD.t + ((yMax - v) / (yMax - yMin)) * (H - PAD.t - PAD.b);
  res.X = X; res.Y = Y; res.W = W; res.t0 = t0; res.t1 = t1;
  ctx.strokeStyle = css("--line"); ctx.fillStyle = css("--muted"); ctx.lineWidth = 1; ctx.textAlign = "right"; ctx.textBaseline = "middle";
  for (const v of niceTicks(yMin, yMax, 6)) {
    ctx.beginPath(); ctx.moveTo(PAD.l, Y(v)); ctx.lineTo(W - PAD.r, Y(v)); ctx.stroke();
    ctx.fillText(fixed(v, 2), PAD.l - 8, Y(v));
  }
  ctx.textAlign = "center"; ctx.textBaseline = "top";
  const step = [900, 1800, 3600].find((s) => (t1 - t0) / s <= 8) || 3600;
  for (let t = Math.ceil((t0 + 19800) / step) * step - 19800; t <= t1; t += step) {
    ctx.beginPath(); ctx.moveTo(X(t), PAD.t); ctx.lineTo(X(t), H - PAD.b); ctx.stroke();
    ctx.fillText(istTime(t), X(t), H - PAD.b + 8);
  }
  ctx.strokeStyle = COL_EXPIRY; ctx.lineWidth = 2; ctx.beginPath();
  pts.forEach(([t, v], i) => (i ? ctx.lineTo(X(t), Y(v)) : ctx.moveTo(X(t), Y(v))));
  ctx.stroke();
  ctx.fillStyle = css("--muted"); ctx.textAlign = "left"; ctx.textBaseline = "top";
  ctx.fillText(`Combined premium (SELL +, BUY −) · ${res.day}`, PAD.l + 6, PAD.t + 2);
  if (hoverX != null) {
    ctx.strokeStyle = css("--muted"); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(hoverX, PAD.t); ctx.lineTo(hoverX, H - PAD.b); ctx.stroke();
  }
}

function hoverPremium(e) {
  const res = st.premium, tip = document.getElementById("payoff-tip");
  if (!res || !res.pts || !res.X) return;
  const rect = e.target.getBoundingClientRect();
  const mx = e.clientX - rect.left;
  if (mx < PAD.l || mx > res.W - PAD.r) { tip.classList.add("hidden"); return; }
  const t = res.t0 + ((mx - PAD.l) / (res.W - PAD.l - PAD.r)) * Math.max(res.t1 - res.t0, 60);
  const p = res.pts.reduce((b, q) => (Math.abs(q[0] - t) < Math.abs(b[0] - t) ? q : b));
  drawPremium(res.X(p[0]));
  tip.innerHTML = `<div class="num"><b>${istTime(p[0])}</b></div><div class="num">Premium <b>${fixed(p[1], 2)}</b></div>`;
  tip.classList.remove("hidden");
  tip.style.left = `${res.X(p[0]) + 14 + 150 > res.W ? res.X(p[0]) - 160 : res.X(p[0]) + 14}px`;
  tip.style.top = `${Math.max(PAD.t, res.Y(p[1]) - 30)}px`;
}

// ---------- orders ----------
const ltpOf = (l) => (l.kind === "FUT" ? Feed.get(l.token)?.ltp : l.ltp);
const otypeOf = () => document.getElementById("st-otype").value;  // LTP | LIMIT (at the Entry box) | MARKET
// a LIMIT leg's price: the LTP now, or its Entry box (a computed or average price), put on the tick on the side that
// never pays more (BUY down, SELL up); 0 when there is none
const limitOf = (l, otype = otypeOf()) => {
  const v = Number(otype === "LTP" ? ltpOf(l) : l.entry);
  return v > 0 ? toTick(v, l.tick || 0.05, l.side) : 0;
};

function basketOrders(legs) {
  const product = document.getElementById("st-product").value;
  const market = otypeOf() === "MARKET";
  return legs.map((l) => ({
    token: l.token, side: l.side, qty: l.lots * lotSize(), order_type: market ? "MARKET" : "LIMIT",
    // no LTP: Entry, for the margin only (orderProblems stops the order itself)
    price: market ? 0 : limitOf(l) || limitOf(l, "LIMIT"), product,
  }));
}

// what stops the ticked legs going out as orders: lots not a whole number, a LIMIT with no price
function orderProblems(legs) {
  const otype = otypeOf();
  return legs.flatMap((l) => l.lotsBad != null ? [`${l.symbol}: lots must be a whole number, 1 or more`]
    : otype !== "MARKET" && !limitOf(l) ? [`${l.symbol}: no price for LIMIT (${otype === "LTP" ? "no LTP" : "Entry is empty or 0"})`] : []);
}

// the ticked legs as orders in a saved basket (Baskets tab), not placed now
let busy = false;
async function saveToBasket() {
  const legs = openLegs();
  if (!legs.length) { toast("No legs to save", "err"); return; }
  const bad = orderProblems(legs);
  if (bad.length) { toast(`Not added: ${bad.join("; ")}`, "err"); return; }
  if (busy) return;
  busy = true;
  try { await addToBasket(basketOrders(legs), `${legs.length} leg(s)`); } finally { busy = false; }
}

async function placeBasket() {
  const legs = openLegs();
  if (!legs.length) { toast("No legs to place", "err"); return; }
  const bad = orderProblems(legs);
  if (bad.length) { toast(`Not placed: ${bad.join("; ")}`, "err"); return; }
  if (busy) return;  // a second click while the first is still going
  busy = true;
  const btn = document.getElementById("st-place");
  btn.disabled = true;
  try {
    const orders = basketOrders(legs);  // what is confirmed is what is sent
    const lines = legs.map((l, i) => {
      if (orders[i].order_type !== "LIMIT") return `${l.side} ${l.lots} x ${l.symbol} @ MKT`;
      const ltp = ltpOf(l), p = orders[i].price;
      return `${l.side} ${l.lots} x ${l.symbol} LMT ${px(p)} (LTP ${ltp != null ? px(ltp) : "-"}${otypeOf() === "LIMIT" && Math.abs(p - Number(l.entry)) > 1e-9 ? `; Entry ${fixed(l.entry)} put on the tick` : ""})`;
    }).join("\n");
    if (!confirm(`Place ${legs.length} order(s)?\n\n${lines}${legs.length > 1 ? `\n\n${TOGETHER}` : ""}`)) return;
    showBasketResult(await sendTogether("/api/orders/basket", { body: { orders } }, "Strategy"), "Strategy");
  } catch (e) { showBasketError(e); } finally { busy = false; btn.disabled = false; }
}

// one leg as an order, in the product and order type chosen below the legs
async function placeLeg(l) {
  const bad = orderProblems([l]);
  if (bad.length) { toast(`Not placed: ${bad[0]}`, "err"); return; }
  if (busy) return;
  busy = true;
  try {
    const o = basketOrders([l])[0];  // what is confirmed is what is sent
    const ltp = ltpOf(l);
    const how = o.order_type === "LIMIT" ? `LMT ${px(o.price)} (LTP ${ltp != null ? px(ltp) : "-"})` : "@ MKT";
    if (!confirm(`Place ${l.side} ${l.lots} x ${l.symbol} ${how} ${o.product}?`)) return;
    const r = await api("/api/orders", { method: "POST", body: o });
    toast(`Placed ${l.side} ${l.symbol}: order ${(r.order_ids || [r.order_id]).join(", ")}`, "ok");
  } catch (e) { toast(e.message, "err"); } finally { busy = false; }
}

// ---------- margin (Kite, for the ticked legs as orders) ----------
let marginTimer = null, marginSeq = 0, marginSig = "";
function refreshMargin() {
  const box = document.getElementById("st-margin");
  const legs = openLegs();
  const orders = legs.length ? basketOrders(legs) : [];
  const sig = JSON.stringify(orders.map((o) => [o.token, o.side, o.qty, o.product, o.order_type, otypeOf() === "LTP" ? 0 : o.price]));  // not asked again on every tick
  if (sig === marginSig) return;
  marginSig = sig;
  clearTimeout(marginTimer);
  if (!orders.length) { box.replaceChildren(); return; }
  paintMargin(null, box);
  marginTimer = setTimeout(async () => {
    const seq = ++marginSeq;
    const m = await marginFor(orders);
    if (seq === marginSeq) paintMargin(m, box);
  }, 700);
}

// ---------- saved strategies ----------
async function loadSavedList() {
  try { st.saved = await api("/api/strategies"); } catch (e) { toast(`Strategies: ${e.message}`, "err"); }
  fillSaved();
}

function fillSaved() {
  const sel = document.getElementById("st-saved");
  sel.replaceChildren(el("option", { value: "" }, st.saved.length ? "Saved strategies" : "No saved strategies"),
    ...st.saved.map((s) => el("option", { value: s.id, selected: s.id === st.savedId }, `${s.name} · ${s.underlying}`)));
}

const specOf = (l) => ({ on: l.on, side: l.side, kind: l.kind, expiry: l.expiry, strike: l.strike, lots: l.lots, entry: l.entry,
  exit: l.exit ?? null, iv: l.ivOver ?? null, lot_size: lotSize(), multiplier: mult(),
  mark: l.mark ?? (isOpen(l) ? ltpOf(l) ?? null : null) });  // first saved: at the LTP shown

async function saveStrategy() {
  if (!st.legs.length) { toast("No legs to save", "err"); return; }
  const cur = st.saved.find((s) => s.id === st.savedId && s.underlying === st.underlying);
  const name = prompt(cur ? "Strategy name (same name overwrites)" : "Strategy name", cur ? cur.name : `${st.underlying} ${st.saved.length + 1}`);
  if (name == null) return;
  const body = { name: name.trim(), underlying: st.underlying, legs: st.legs.map(specOf) };
  try {
    const s = cur && body.name === cur.name
      ? await api(`/api/strategies/${cur.id}`, { method: "PUT", body })
      : await api("/api/strategies", { method: "POST", body });
    s.legs.forEach((x, j) => { if (st.legs[j]) st.legs[j].mark = x.mark ?? null; });  // marked at LTP by the server
    const i = st.saved.findIndex((x) => x.id === s.id);
    if (i >= 0) st.saved[i] = s; else st.saved.push(s);
    draw();
    st.savedId = s.id;
    fillSaved();
    toast(`Saved "${s.name}"`, "ok");
  } catch (e) { toast(e.message, "err"); }
}

async function deleteStrategy() {
  const id = document.getElementById("st-saved").value;
  const s = st.saved.find((x) => x.id === id);
  if (!s) { toast("Pick a saved strategy", "err"); return; }
  if (!confirm(`Delete "${s.name}"?`)) return;
  try {
    await api(`/api/strategies/${id}`, { method: "DELETE" });
    st.saved = st.saved.filter((x) => x.id !== id);
    if (st.savedId === id) st.savedId = null;
    fillSaved();
  } catch (e) { toast(e.message, "err"); }
}

// a leg from a saved / position spec {side, kind, expiry, strike, lots, entry, token, symbol, on}; null if not listed
async function legFromSpec(x) {
  if (!x.token) return null;
  const leg = { id: nextId++, on: x.on !== false, side: x.side, kind: x.kind, expiry: x.expiry, strike: x.kind === "FUT" ? null : x.strike,
    lots: x.lots, entry: x.entry, token: x.token, symbol: x.symbol, iv: null, tick: 0.05, exit: x.exit ?? null, ivOver: x.iv ?? null,
    mark: x.mark ?? null };
  if (x.kind === "FUT") { try { leg.tick = (await api(`/api/instrument/${x.token}`)).tick_size || 0.05; } catch { /* 0.05 */ } }
  if (x.kind !== "FUT") {
    try {
      const c = await chainFor(x.expiry);
      leg.tick = c.tick_size || 0.05;
      const q = legFromChain(c, x.kind, x.strike);
      leg.iv = q && q.iv ? q.iv / 100 : (c.atm_iv || 15) / 100;
      if (q) leg.ltp = q.ltp;
    } catch { leg.iv = 0.15; }
  }
  return leg;
}

async function useLegs(underlying, specs, savedId = null) {
  if (underlying !== st.underlying) await setUnderlying(underlying);
  const legs = [];
  for (const x of specs) { const l = await legFromSpec(x); if (l) legs.push(l); }
  st.legs = legs;
  st.savedId = savedId;
  fillSaved();
  renderAll();
  const gone = specs.length - legs.length;
  if (gone) toast(`${gone} leg(s) skipped: expired or not listed`, "err");
}

async function loadStrategy(s) {
  if (st.legs.length && !confirm(`Replace the current legs with "${s.name}"?`)) { fillSaved(); return; }
  await useLegs(s.underlying, s.legs, s.id);
}

// ---------- current positions as legs ----------
async function fromPositions() {
  let pos;
  try { pos = (await api("/api/positions")).filter((p) => p.qty); } catch (e) { toast(e.message, "err"); return; }
  const insts = await Promise.all(pos.map((p) => api(`/api/instrument/${p.token}`).catch(() => null)));
  const by = new Map();
  pos.forEach((p, i) => {
    const inst = insts[i];
    if (!inst || !["CE", "PE", "FUT"].includes(inst.kind)) return;
    if (!by.has(inst.name)) by.set(inst.name, []);
    by.get(inst.name).push({ on: true, side: p.qty > 0 ? "BUY" : "SELL", kind: inst.kind, expiry: inst.expiry,
      strike: inst.kind === "FUT" ? null : inst.strike, lots: Math.max(1, Math.round(Math.abs(p.qty) / inst.lot_size)),
      entry: p.avg_price, token: inst.token, symbol: inst.symbol });
  });
  if (!by.size) { toast("No open F&O positions", "err"); return; }
  const name = by.size === 1 ? [...by.keys()][0]
    : await pick("Positions of", [...by].map(([n, legs]) => ({ value: n, label: n, note: `${legs.length} leg(s)` })));
  if (!name) return;
  if (st.legs.length && !confirm(`Replace the current legs with the ${name} positions?`)) return;
  await useLegs(name, by.get(name));
}

// ---------- compare ----------
async function openCompare() {
  const cands = [];
  const cur = st.legs.filter((l) => l.on);
  if (cur.length) cands.push({ id: "", name: "Current", legs: cur });
  for (const s of st.saved.filter((x) => x.underlying === st.underlying)) {
    const legs = [];
    for (const x of s.legs.filter((y) => y.on)) { const l = await legFromSpec(x); if (l) legs.push(l); }
    if (legs.length) cands.push({ id: s.id, name: s.name, legs });
  }
  if (cands.length < 2) { toast(`Nothing to compare: save another ${st.underlying} strategy`, "err"); return; }
  cands.slice(0, 4).forEach((c, i) => { c.slot = i; });

  const chartBox = el("div", { class: "cmp-chart" });
  const table = el("table", { class: "grid cmp-table" });
  const picks = el("div", { class: "an-chips" });
  const bg = el("div", { class: "modal-bg", onclick: (e) => { if (e.target === bg) bg.remove(); } },
    el("div", { class: "modal cmp" },
      el("div", { class: "mh", style: "background:var(--panel-3)" }, el("span", { class: "sym" }, `Compare · ${st.underlying}`),
        el("span", { class: "muted", style: "font-size:12px" }, "P&L at each strategy's first expiry")),
      el("div", { class: "mb" }, picks, chartBox, table),
      el("div", { class: "mf" }, el("span", { class: "spacer" }), el("button", { class: "btn", onclick: () => bg.remove() }, "Close"))));
  document.body.append(bg);
  const chart = new Chart(chartBox);
  const margins = new Map();

  const render = () => {
    const on = cands.filter((c) => c.slot != null);
    picks.replaceChildren(...cands.map((c) => el("label", { class: "chip" },
      el("input", { type: "checkbox", checked: c.slot != null, onchange: (e) => {
        if (e.target.checked) {
          const used = cands.filter((x) => x.slot != null).map((x) => x.slot);
          if (used.length >= 4) { e.target.checked = false; toast("At most 4", "err"); return; }
          c.slot = [0, 1, 2, 3].find((i) => !used.includes(i));
        } else c.slot = null;
        render();
      } }),
      c.slot != null ? el("i", { style: `background:${PALETTE[c.slot]}` }) : null, c.name)));
    const res = on.map((c) => ({ c, a: analyse(c.legs, { days: 0, ivShift: 0 }) })).filter((x) => x.a);
    chart.set({
      kind: "line", xName: "Spot", xFmt: (v) => fixed(v), xTickFmt: (v) => +v.toFixed(2),
      series: res.map(({ c, a }) => ({ name: c.name, color: PALETTE[c.slot], points: a.xs.map((x, i) => [x, a.yExp[i]]) })),
      yFmt: (v) => signed(v), yAxisFmt: compactMoney, yZero: true,
      marks: res.length ? [{ x: res[0].a.S0, label: `Spot ${fixed(res[0].a.S0)}` }] : [],
    });
    const money0 = (v) => (v === Infinity ? "Unlimited" : v === -Infinity ? "Unlimited" : money(v));
    const lines = [
      ["Net credit / debit", (a) => `${a.premium >= 0 ? "Credit" : "Debit"} ${money(Math.abs(a.premium))}`],
      ["Max profit", (a) => money0(a.maxP)],
      ["Max loss", (a) => money0(a.maxL)],
      ["Breakeven(s)", (a) => (a.bes.length ? a.bes.map((b) => fixed(b)).join(" / ") : "None")],
      ["Prob. of profit", (a) => `${(a.pop * 100).toFixed(2)}%`],
      ["Delta", (a) => fixed(a.g.delta)],
      ["Theta / day", (a) => money(a.g.theta)],
      ["Vega / 1%", (a) => money(a.g.vega)],
      ["First expiry", (a) => expiryLabel(a.firstExp)],
      ["Margin", (a, c) => { const m = margins.get(c); return !m ? "…" : m.error ? "-" : money(m.final); }],
    ];
    table.replaceChildren(
      el("tr", {}, el("th", { class: "l" }, ""), ...res.map(({ c }) => el("th", {}, el("i", { class: "sw", style: `background:${PALETTE[c.slot]}` }), c.name))),
      ...lines.map(([k, f]) => el("tr", {}, el("td", { class: "l muted" }, k), ...res.map(({ c, a }) => el("td", { class: "num" }, f(a, c))))));
    for (const { c } of res) if (!margins.has(c)) {
      margins.set(c, null);
      const open = c.legs.filter(isOpen);
      (open.length ? marginFor(basketOrders(open)) : Promise.resolve({ error: "none" }))
        .then((m) => { margins.set(c, m); if (document.body.contains(bg)) render(); });
    }
  };
  render();
}

// ---------- portfolio: saved strategies with P&L at market prices ----------
async function openPortfolio() {
  await loadSavedList();
  const table = el("table", { class: "grid" });
  const note = el("span", { class: "muted", style: "font-size:12px" }, "Open legs at LTP, closed legs at exit");
  const tipEntry = "From each leg's Entry price, as if traded there";
  const tipMoved = "From each leg's LTP when first saved";
  const bg = el("div", { class: "modal-bg", onclick: (e) => { if (e.target === bg) close(); } },
    el("div", { class: "modal cmp" },
      el("div", { class: "mh", style: "background:var(--panel-3)" }, el("span", { class: "sym" }, "Portfolio"), note),
      el("div", { class: "mb" }, table),
      el("div", { class: "mf" }, el("span", { class: "spacer" }), el("button", { class: "btn", onclick: () => close() }, "Close"))));
  document.body.append(bg);
  let timer = null;
  const close = () => { clearInterval(timer); bg.remove(); };
  const head = el("tr", {}, ...[["Name"], ["Underlying"], ["Saved"], ["Legs"], ["Booked", "Closed legs, from Entry to exit"], ["P&L at entry", tipEntry], ["Since saved", tipMoved], [""]]
    .map(([h, t], i) => el("th", { class: i < 3 ? "l" : "", title: t || "" }, h)));
  const paint = (pnl) => {
    if (!st.saved.length) { table.replaceChildren(head, el("tr", {}, el("td", { class: "l muted", colspan: 8 }, "No saved strategies"))); return; }
    let tb = 0, tp = 0, tm = 0;
    const rows = st.saved.map((s) => {
      const p = pnl?.[s.id];
      const open = s.legs.filter((l) => l.on && l.exit == null).length, closed = s.legs.filter((l) => l.on && l.exit != null).length;
      if (p) { tb += p.booked; tp += p.pnl; tm += p.moved; }
      const marked = s.legs.some((l) => l.on && l.mark != null);
      const val = (v, miss, more = "") => el("td", { class: `num ${v == null ? "" : v >= 0 ? "up" : "down"}`,
        title: [miss ? `${miss} leg(s) without a price` : "", more].filter(Boolean).join("; ") },
        v == null ? "…" : `${signed(v)}${miss || more ? " *" : ""}`);
      return el("tr", {},
        el("td", { class: "l" }, s.name),
        el("td", { class: "l" }, s.underlying),
        el("td", { class: "l" }, s.saved ? new Date(s.saved * 1000).toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "Asia/Kolkata" }) : "-"),
        el("td", { class: "num" }, closed ? `${open} open · ${closed} closed` : `${open}`),
        val(p?.booked), val(p?.pnl, p?.missing),
        !p ? val(null) : !marked ? el("td", { class: "num muted", title: "Saved before saved prices were kept: save it again to start" }, "-")
          : val(p.moved, p.missing, p.unmarked ? `${p.unmarked} leg(s) saved without a price, left out` : ""),
        el("td", {}, el("button", { class: "btn", onclick: async () => { close(); await loadStrategy(s); } }, "Open")));
    });
    table.replaceChildren(head, ...rows, el("tr", {},
      el("td", { class: "l", colspan: 4 }, el("b", {}, "Total")),
      el("td", { class: `num ${tb >= 0 ? "up" : "down"}` }, signed(tb)),
      el("td", { class: `num ${tp >= 0 ? "up" : "down"}` }, el("b", {}, signed(tp))),
      el("td", { class: `num ${tm >= 0 ? "up" : "down"}` }, el("b", {}, signed(tm))), el("td")));
  };
  const refresh = async () => {
    try { paint(await api("/api/strategies/pnl")); } catch (e) { note.textContent = e.message; }
  };
  paint(null);
  await refresh();
  timer = setInterval(() => { if (document.body.contains(bg)) refresh(); else clearInterval(timer); }, 5000);
}

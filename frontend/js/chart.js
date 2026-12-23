// Live candlestick chart (TradingView lightweight-charts v4).
import { api, Feed, on } from "./api.js";
import { px, pct, cls, instLabel, toast, el } from "./fmt.js";
import { openTicket } from "./orders.js";
import { css, onTheme, alpha } from "./theme.js";
import { openChain } from "./chain.js";
import { showPanel } from "./layout.js";

export const IST = 19800; // seconds; lightweight-charts renders UTC, so shift times to show IST
export const STEP = { "1m": 60, "5m": 300, "15m": 900, "1h": 3600, "1D": 86400, "1W": 604800 };
const SESSION_OPEN = 9 * 3600 + 15 * 60;
let UP = "#1fb94a", DOWN = "#eb6263";
const volColor = (b) => alpha(b.close >= b.open ? UP : DOWN, 0.35);

// a lightweight-chart's colours, and its candles', from the theme (CSS variables)
export const themeOptions = () => ({
  layout: { background: { type: "solid", color: css("--bg") }, textColor: css("--muted") },
  grid: { vertLines: { color: css("--chart-grid") }, horzLines: { color: css("--chart-grid") } },
  rightPriceScale: { borderColor: css("--border") },
  timeScale: { borderColor: css("--border") },
});
export const candleColors = () => ({ upColor: css("--up"), downColor: css("--down"), wickUpColor: css("--up"), wickDownColor: css("--down") });

// bars and volume are recoloured too
function applyTheme() {
  UP = css("--up"); DOWN = css("--down");
  chart.applyOptions(themeOptions());
  candleSeries.applyOptions(candleColors());
  const key = current && `${current.token}:${interval}`;
  const c = key && cache.get(key);
  if (c && lastBar) {  // volume bars carry their own colour
    const rows = c.rows.map((r) => (r.time === lastBar.time ? { ...r, ...lastBar } : r));
    if (rows.some((r) => r.volume)) volSeries.setData(rows.map((r) => ({ time: r.time, value: r.volume, color: volColor(r) })));
  }
}

let chart, candleSeries, volSeries;
let current = null;   // instrument
let interval = "5m";
let lastBar = null;
let lastCumVol = null;
let defaultInst = null;
let optionNames = new Set();  // underlyings with listed options
let loadSeq = 0;
let loadTimer = null;
// candles already loaded, per instrument and interval: drawn at once when you come back within the same candle
// (every earlier candle is final then; the current one follows the ticks), and always replaced by a fresh load
const cache = new Map();   // "token:interval" -> {at: ms loaded, rows (times shifted to IST)}
const CACHE_MAX = 40;
const FETCH_DELAY = 120;   // ms: clicking through intervals / instruments only fetches the one you stop on

export function initChart(niftyInst, sensexInst = null) {
  defaultInst = niftyInst;
  const sx = document.getElementById("chart-sensex");
  if (sensexInst) { sx.classList.remove("hidden"); sx.addEventListener("click", () => showInstrument(sensexInst)); }
  const box = document.getElementById("chart");
  chart = LightweightCharts.createChart(box, {
    autoSize: true,
    layout: { fontFamily: "Segoe UI, system-ui", attributionLogo: false },
    timeScale: { timeVisible: true, secondsVisible: false, rightOffset: 6 },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
  });
  candleSeries = chart.addCandlestickSeries({
    upColor: UP, downColor: DOWN, borderVisible: false, wickUpColor: UP, wickDownColor: DOWN,
  });
  candleSeries.priceScale().applyOptions({ scaleMargins: { top: 0.06, bottom: 0.22 } });
  volSeries = chart.addHistogramSeries({ priceFormat: { type: "volume" }, priceScaleId: "vol", lastValueVisible: false, priceLineVisible: false });
  chart.priceScale("vol").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
  applyTheme();
  onTheme(applyTheme);
  // drawn while its tab was hidden (zero width): set the starting view once it is on screen
  new ResizeObserver(() => { if (box.clientWidth && pendingView) { pendingView = false; startView(); } }).observe(box);

  chart.subscribeCrosshairMove((p) => {
    const bar = p && p.seriesData ? p.seriesData.get(candleSeries) : null;
    renderLegend(bar || lastBar);
  });

  document.querySelectorAll("#chart-intervals button").forEach((b) =>
    b.addEventListener("click", () => {
      document.querySelectorAll("#chart-intervals button").forEach((x) => x.classList.toggle("on", x === b));
      interval = b.dataset.iv;
      load();
    }));
  document.getElementById("chart-nifty").addEventListener("click", () => showInstrument(defaultInst));
  instrumentSearch(document.getElementById("chart-q"), document.getElementById("chart-results"), showInstrument);
  document.getElementById("chart-buy").addEventListener("click", () => current && openTicket(current, "BUY"));
  document.getElementById("chart-sell").addEventListener("click", () => current && openTicket(current, "SELL"));

  document.getElementById("chart-chain").addEventListener("click", () => {
    if (!current) return;
    openChain(current.name, ["CE", "PE"].includes(current.kind) ? current.expiry : null);
    showPanel("chain");
  });
  api("/api/underlyings").then((names) => { optionNames = new Set(names); paintChainButton(); }).catch(() => { /* no button */ });

  Feed.onTicks(onTicks);
  on("chart", (inst) => showInstrument(inst));
  showInstrument(niftyInst);
}

// any instrument: type a name, pick from the list (arrow keys and Enter work too)
export function instrumentSearch(input, box, onPick) {
  let timer = null, results = [], sel = 0;
  const close = () => { box.classList.add("hidden"); results = []; };
  const pick = (i) => { close(); input.value = ""; input.blur(); onPick(i); };
  const draw = () => {
    box.replaceChildren(...(results.length ? results.map((i, k) => el("div", { class: `res ${k === sel ? "sel" : ""}`, onmousedown: (e) => { e.preventDefault(); pick(i); } },
      el("span", { class: "kind" }, i.kind), el("span", { class: "sym" }, instLabel(i)), el("span", { class: "muted" }, i.exchange)))
      : [el("div", { class: "empty" }, "No results")]));
    box.classList.remove("hidden");
  };
  input.addEventListener("input", () => {
    clearTimeout(timer);
    const q = input.value.trim();
    if (!q) { close(); return; }
    timer = setTimeout(async () => {
      try { results = await api(`/api/search?q=${encodeURIComponent(q)}&limit=25&options=true`); sel = 0; draw(); } catch (e) { toast(e.message, "err"); }
    }, 150);
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { close(); input.blur(); return; }
    if (!results.length) return;
    if (e.key === "ArrowDown") { sel = Math.min(sel + 1, results.length - 1); draw(); e.preventDefault(); }
    else if (e.key === "ArrowUp") { sel = Math.max(sel - 1, 0); draw(); e.preventDefault(); }
    else if (e.key === "Enter") pick(results[sel]);
  });
  input.addEventListener("blur", () => setTimeout(close, 150));
}

// only for something with an option chain: an F&O stock or index, or one of its futures / options
function paintChainButton() {
  document.getElementById("chart-chain").classList.toggle("hidden", !(current && optionNames.has(current.name)));
}

export function showInstrument(inst) {
  if (!inst) return;
  current = inst;
  document.getElementById("chart-title").textContent = instLabel(inst);
  document.getElementById("chart-buy").classList.toggle("hidden", !inst.tradable);
  document.getElementById("chart-sell").classList.toggle("hidden", !inst.tradable);
  paintChainButton();
  Feed.subscribe([inst.token]);
  load();
}

function load() {
  if (!current) return;
  const key = `${current.token}:${interval}`, token = current.token, iv = interval;
  const seq = ++loadSeq;
  const c = cache.get(key);
  // still inside the candle that was the latest when it loaded (a day for 1D, a week for 1W)
  const nowShifted = Math.floor(Date.now() / 1000) + IST;
  const hit = c && bucketFor(nowShifted) === bucketFor(Math.floor(c.at / 1000) + IST) ? c.rows : null;
  if (hit) draw(hit, true);
  clearTimeout(loadTimer);
  loadTimer = setTimeout(async () => {
    try {
      const res = await api(`/api/candles?token=${token}&interval=${iv}`);
      const rows = res.candles.map((c) => ({ ...c, time: c.time + IST }));
      cache.delete(key);
      cache.set(key, { at: Date.now(), rows });
      if (cache.size > CACHE_MAX) cache.delete(cache.keys().next().value);
      if (seq !== loadSeq) return; // you moved on to another chart meanwhile
      draw(rows, !hit);            // a quiet refresh keeps where you scrolled / zoomed to
    } catch (e) {
      if (seq !== loadSeq) return;
      if (hit) { cache.delete(key); toast(`Chart: couldn't refresh (${e.message}); showing the candles loaded earlier`, "err"); return; }
      candleSeries.setData([]);
      volSeries.setData([]);
      lastBar = null;
      toast(`Chart: ${e.message}`, "err");
    }
  }, hit ? 0 : FETCH_DELAY);
}

let shown = 0;  // bars drawn
let pendingView = false;

// the latest 150 bars (all of them if fewer)
function startView() {
  const ts = chart.timeScale();
  ts.fitContent();
  if (shown > 150) ts.setVisibleLogicalRange({ from: shown - 150, to: shown + 5 });
}
function draw(rows, resetView) {
  const ts = chart.timeScale();
  // a quiet refresh keeps the view: still following the latest candle if it was, else the same stretch of time
  const lr = resetView ? null : ts.getVisibleLogicalRange();
  const atEnd = lr && lr.to >= shown - 1;
  const keep = lr && !atEnd ? ts.getVisibleRange() : null;
  const grew = rows.length - shown;
  candleSeries.setData(rows.map(({ time, open, high, low, close }) => ({ time, open, high, low, close })));
  const hasVol = rows.some((r) => r.volume);
  volSeries.setData(hasVol ? rows.map((r) => ({ time: r.time, value: r.volume, color: volColor(r) })) : []);
  lastBar = rows.length ? { ...rows[rows.length - 1] } : null;
  lastCumVol = null;
  shown = rows.length;
  if (atEnd) ts.setVisibleLogicalRange({ from: lr.from + grew, to: lr.to + grew });
  else if (keep) ts.setVisibleRange(keep);
  else if (document.getElementById("chart").clientWidth) startView();
  else pendingView = true;
  renderLegend(lastBar);
  const t = Feed.get(current.token);
  if (t) onTicks([t]);
}

// the day number (since 1970, a Thursday) of the week's Monday
export function mondayOf(tsShifted) {
  const day = Math.floor(tsShifted / 86400);
  return day - ((day + 3) % 7);
}

function bucketFor(tsShifted) {
  const step = STEP[interval];
  const dayStart = Math.floor(tsShifted / 86400) * 86400;
  if (interval === "1D") return dayStart + SESSION_OPEN;
  if (interval === "1W") return mondayOf(tsShifted) * 86400 + SESSION_OPEN;
  const tod = tsShifted - dayStart;
  return dayStart + SESSION_OPEN + Math.floor((tod - SESSION_OPEN) / step) * step;
}

function onTicks(batch) {
  if (!current) return;
  const t = batch.find((x) => x.token === current.token);
  if (!t) return;
  const ltpEl = document.getElementById("chart-ltp");
  ltpEl.innerHTML = `${px(t.ltp)} <span class="${cls(t.change)}">${t.change != null ? `${t.change > 0 ? "+" : ""}${px(t.change)} ` : ""}${pct(t.change_pct)}</span>`;
  if (!lastBar) return;
  const now = Math.floor((t.ts || Date.now() / 1000)) + IST;
  let time = bucketFor(now);
  if (interval === "1D") {
    // daily bars from the API sit at the session open; keep their stamp for today's bar
    if (Math.floor(lastBar.time / 86400) === Math.floor(now / 86400)) time = lastBar.time;
  } else if (interval === "1W" && mondayOf(lastBar.time) === mondayOf(now)) time = lastBar.time;
  if (time < lastBar.time) return;
  const dv = lastCumVol != null && t.volume != null ? Math.max(t.volume - lastCumVol, 0) : 0;
  if (t.volume != null) lastCumVol = t.volume;
  if (time === lastBar.time) {
    lastBar.close = t.ltp;
    lastBar.high = Math.max(lastBar.high, t.ltp);
    lastBar.low = Math.min(lastBar.low, t.ltp);
    lastBar.volume = (lastBar.volume || 0) + dv;
  } else {
    lastBar = { time, open: t.ltp, high: t.ltp, low: t.ltp, close: t.ltp, volume: dv };
  }
  candleSeries.update({ time: lastBar.time, open: lastBar.open, high: lastBar.high, low: lastBar.low, close: lastBar.close });
  if (lastBar.volume) volSeries.update({ time: lastBar.time, value: lastBar.volume, color: volColor(lastBar) });
  renderLegend(lastBar);
}

function renderLegend(b) {
  const box = document.getElementById("chart-legend");
  if (!b) { box.textContent = ""; return; }
  const c = b.close >= b.open ? "up" : "down";
  box.innerHTML = `O <b class="num">${px(b.open)}</b> &nbsp;H <b class="num">${px(b.high)}</b> &nbsp;L <b class="num">${px(b.low)}</b> &nbsp;C <b class="num ${c}">${px(b.close)}</b>`;
}

// Pairs tab: two instruments, their price ratio (A / B) and their rolling correlation, as four charts that scroll,
// zoom and point together. The server sends both on the bars they share; everything else is worked out here, so the
// window and the live ticks need no new request.
import { api, Feed } from "./api.js";
import { px, pct, cls, el, instLabel, toast } from "./fmt.js";
import { css, onTheme } from "./theme.js";
import { IST, STEP, mondayOf, themeOptions, candleColors, instrumentSearch } from "./chart.js";

const KEY = "pair";
const REFRESH = 120000;   // ms between reloads while on screen; ticks move the last bar in between
const START_BARS = 250;
const BANDS = 2;          // SDs each side of the ratio's mean
const PERIODS = [["1M", 30], ["3M", 91], ["6M", 182], ["1Y", 365], ["3Y", 1095], ["5Y", 1826]];  // calendar days
const WIN = [5, 500];

const P = { a: "HDFCBANK|EQ", b: "ICICIBANK|EQ", interval: "1D", window: 60, basis: "returns", view: "all" };  // a, b: keys; view: all four charts, or the one shown; remembered
try {
  const s = JSON.parse(localStorage.getItem(KEY)) || {};
  for (const k of ["a", "b"]) if (typeof s[k] === "string") P[k] = s[k];
  if (["5m", "15m", "1h", "1D", "1W"].includes(s.interval)) P.interval = s.interval;
  if (Number.isInteger(s.window) && s.window >= WIN[0] && s.window <= WIN[1]) P.window = s.window;
  if (["returns", "prices"].includes(s.basis)) P.basis = s.basis;
  if (["all", "a", "b", "ratio", "corr"].includes(s.view)) P.view = s.view;
} catch { /* bad value: defaults */ }
const save = () => localStorage.setItem(KEY, JSON.stringify(P));

let active = false, seq = 0, loadedAt = 0;
let inst = { a: null, b: null };   // the two picked; D.inst are the two drawn
let D = null;             // {inst, interval, t: [], a: [[o, h, l, c]], b, daily: [[time, a, b]]} and, from calc(): ratio, mean, sd, corr
let index = new Map();    // bar time -> its place
let hover = null;         // the bar under the crosshair
let pendingView = false;
let digits = 4;           // decimals of the ratio

const $ = (id) => document.getElementById(id);
const panes = {};         // a, b, ratio, corr -> {box, grow, plot, legend, chart, main, extra: {}}
const rfmt = (v) => (v == null ? "-" : v.toFixed(digits));
const cfmt = (v) => (v == null ? "-" : v.toFixed(2));

export function initPairs() {
  for (const side of ["a", "b"]) {
    const input = $(`pr-${side}`);
    const label = () => { input.value = inst[side] ? instLabel(inst[side]) : ""; };
    instrumentSearch(input, $(`pr-${side}-results`), (i) => {
      if (i.key === P[side === "a" ? "b" : "a"]) { toast("Pick two different instruments", "err"); return; }
      P[side] = i.key;
      inst = { ...inst, [side]: i };
      label();
      load(true);
    });
    input.addEventListener("focus", () => input.select());
    input.addEventListener("blur", label);
  }
  $("pr-swap").addEventListener("click", () => {
    [P.a, P.b] = [P.b, P.a];
    inst = { a: inst.b, b: inst.a };
    paintNames();
    load(true);
  });
  const seg = (id, attr, key, done) => {
    const all = [...$(id).querySelectorAll("button")];
    const paint = () => all.forEach((b) => b.classList.toggle("on", b.dataset[attr] === P[key]));
    all.forEach((b) => b.addEventListener("click", () => { P[key] = b.dataset[attr]; paint(); done(); }));
    paint();
  };
  seg("pr-intervals", "iv", "interval", () => load(true));
  seg("pr-basis", "b", "basis", recalc);
  $("pr-view").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => setView(b.dataset.v)));
  const win = $("pr-window");
  win.value = P.window;
  win.addEventListener("change", () => {
    const n = Number(win.value);
    if (!Number.isInteger(n) || n < WIN[0] || n > WIN[1]) { toast(`Window: a whole number, ${WIN[0]} to ${WIN[1]}`, "err"); win.value = P.window; return; }
    P.window = n;
    recalc();
  });
  Feed.onTicks((batch) => {
    if (active && D && batch.some((t) => t.token === D.inst.a.token || t.token === D.inst.b.token)) onTicks();
  });
  onTheme(applyTheme);
  setInterval(() => { if (active && Date.now() - loadedAt > REFRESH) load(false); }, 5000);
}

export function setPairsActive(on) {
  active = on;
  if (!on) return;
  if (!panes.a) build();
  if (!D || Date.now() - loadedAt > REFRESH) load(!D);
}

// ---------------------------------------------------------------- charts
function build() {
  const host = $("pr-charts");
  for (const id of ["a", "b", "ratio", "corr"]) {
    const plot = el("div", { class: "plot" }), legend = el("div", { class: "chart-legend" });
    const grow = el("button", { class: "act pr-grow", onclick: () => setView(P.view === id ? "all" : id) });
    const box = el("div", { class: `pr-pane ${id}` }, plot, legend, grow);
    host.append(box);
    const chart = LightweightCharts.createChart(plot, {
      autoSize: true,
      layout: { fontFamily: "Segoe UI, system-ui", attributionLogo: false },
      // price scales of one width, so the bars line up
      timeScale: { timeVisible: true, secondsVisible: false, rightOffset: 6 },
      rightPriceScale: { minimumWidth: 84 },
      crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    });
    panes[id] = { box, grow, plot, legend, chart, extra: {} };
  }
  const quiet = { lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false, lineWidth: 1 };
  for (const id of ["a", "b"]) {
    panes[id].main = panes[id].chart.addCandlestickSeries({ borderVisible: false });
    panes[id].main.priceScale().applyOptions({ scaleMargins: { top: 0.18, bottom: 0.06 } });
  }
  const r = panes.ratio, c = panes.corr;
  r.extra.up = r.chart.addLineSeries({ ...quiet, lineStyle: LightweightCharts.LineStyle.Dashed });
  r.extra.low = r.chart.addLineSeries({ ...quiet, lineStyle: LightweightCharts.LineStyle.Dashed });
  r.extra.mean = r.chart.addLineSeries({ ...quiet });
  r.main = r.chart.addLineSeries({ lineWidth: 2 });
  r.main.priceScale().applyOptions({ scaleMargins: { top: 0.16, bottom: 0.06 } });
  // the whole -1 to 1, so a small wobble doesn't look like a break
  c.main = c.chart.addLineSeries({
    lineWidth: 2, priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    autoscaleInfoProvider: () => ({ priceRange: { minValue: -1, maxValue: 1 } }),
  });
  c.zero = c.main.createPriceLine({ price: 0, lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Solid, axisLabelVisible: false });
  c.main.priceScale().applyOptions({ scaleMargins: { top: 0.16, bottom: 0.06 } });
  applyTheme();
  setView(P.view);

  const all = Object.values(panes);
  for (const p of all) {
    p.chart.timeScale().subscribeVisibleLogicalRangeChange((lr) => {
      if (!lr) return;
      for (const o of all) {
        if (o === p) continue;
        const now = o.chart.timeScale().getVisibleLogicalRange();
        if (now && Math.abs(now.from - lr.from) < 0.01 && Math.abs(now.to - lr.to) < 0.01) continue;
        o.chart.timeScale().setVisibleLogicalRange(lr);
      }
    });
    p.chart.subscribeCrosshairMove((m) => pointAt(m.time != null && index.has(m.time) ? index.get(m.time) : null, p));
  }
  // loaded while the tab was hidden (zero width): set the starting view once it is on screen
  new ResizeObserver(() => { if (pendingView && D && panes.a.plot.clientWidth) startView(); }).observe(panes.a.plot);
}

// all four charts, or one over the whole area. The others stay under it at the same size (see .pr-charts.solo), so
// they keep following its scroll and zoom.
function setView(v) {
  P.view = v;
  save();
  $("pr-view").querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.v === v));
  $("pr-charts").classList.toggle("solo", v !== "all");
  for (const [id, p] of Object.entries(panes)) {
    p.box.classList.toggle("on", id === v);
    p.grow.textContent = id === v ? "⤡" : "⤢";
    p.grow.title = id === v ? "Show all four" : "Show only this chart";
    p.chart.timeScale().applyOptions({ visible: id === (v === "all" ? "corr" : v) });  // under the lowest chart shown
  }
}

function applyTheme() {
  if (!panes.a) return;
  for (const p of Object.values(panes)) p.chart.applyOptions(themeOptions());
  for (const id of ["a", "b"]) panes[id].main.applyOptions(candleColors());
  panes.ratio.main.applyOptions({ color: css("--accent") });
  panes.ratio.extra.mean.applyOptions({ color: css("--series-2") });
  for (const k of ["up", "low"]) panes.ratio.extra[k].applyOptions({ color: css("--muted") });
  panes.corr.main.applyOptions({ color: css("--accent") });
  panes.corr.zero.applyOptions({ color: css("--faint") });
  paintLegends();
}

// the crosshair of the other three on the same bar
function pointAt(i, from) {
  if (i === hover) return;
  hover = i;
  for (const [id, p] of Object.entries(panes)) {
    if (p === from) continue;
    const v = i == null ? null : id === "a" || id === "b" ? D[id][i][3] : D[id][i];
    if (v == null) p.chart.clearCrosshairPosition();
    else p.chart.setCrosshairPosition(v, D.t[i], p.main);
  }
  paintLegends();
}

function startView() {
  pendingView = !panes.a.plot.clientWidth;
  if (pendingView) return;
  const n = D.t.length, range = { from: Math.max(n - START_BARS, 0) - 0.5, to: n + 5 };
  for (const p of Object.values(panes)) p.chart.timeScale().setVisibleLogicalRange(range);
}

// ---------------------------------------------------------------- data
async function load(reset) {
  save();
  if (!active) return;
  const mine = ++seq, asked = { a: P.a, b: P.b, interval: P.interval };
  loadedAt = Date.now();
  if (reset) $("pr-status").textContent = "Loading…";
  try {
    const d = await api(`/api/pair?${new URLSearchParams(asked)}`);
    if (mine !== seq) return;
    inst = { a: d.a, b: d.b };
    paintNames();
    if (!d.rows.length) throw new Error("no bars in common");
    D = { inst, interval: d.interval, t: d.rows.map((r) => r[0] + IST), a: d.rows.map((r) => r[1]), b: d.rows.map((r) => r[2]), daily: d.daily };
    index = new Map(D.t.map((t, i) => [t, i]));
    hover = null;
    $("pr-status").textContent = "";
    Feed.subscribe([inst.a.token, inst.b.token]);
    calc();
    draw(reset);
    onTicks();
  } catch (e) {
    if (mine !== seq) return;
    $("pr-status").textContent = "";
    toast(`Pairs: ${e.message}`, "err");
    if (reset) clear();   // a failed refresh keeps what is drawn
  }
}

function paintNames() {
  for (const side of ["a", "b"]) {
    if (document.activeElement !== $(`pr-${side}`)) $(`pr-${side}`).value = inst[side] ? instLabel(inst[side]) : "";
  }
}

function clear() {
  D = null;
  index = new Map();
  hover = null;
  for (const p of Object.values(panes)) for (const s of [p.main, ...Object.values(p.extra)]) s.setData([]);
  paintLegends();
  $("pr-stats").replaceChildren();
}

// Pearson correlation of x and y over places from..to; null with a gap in it or a side that never moved
function corrOf(x, y, from, to) {
  const n = to - from + 1;
  if (from < 0 || n < 3) return null;
  let mx = 0, my = 0;
  for (let i = from; i <= to; i++) {
    if (x[i] == null || y[i] == null) return null;
    mx += x[i]; my += y[i];
  }
  mx /= n; my /= n;
  let xx = 0, yy = 0, xy = 0;
  for (let i = from; i <= to; i++) {
    const dx = x[i] - mx, dy = y[i] - my;
    xx += dx * dx; yy += dy * dy; xy += dx * dy;
  }
  return xx > 0 && yy > 0 ? xy / Math.sqrt(xx * yy) : null;
}

// what is correlated: closes, or each bar's log return (the first bar has none)
const basisOf = (closes) => (P.basis === "prices" ? closes : closes.map((c, i) => (i ? Math.log(c / closes[i - 1]) : null)));

function calcAt(i) {
  const w = P.window;
  D.ratio[i] = D.a[i][3] / D.b[i][3];
  D.mean[i] = D.sd[i] = null;
  if (i >= w - 1) {
    let m = 0, v = 0;
    for (let k = i - w + 1; k <= i; k++) m += D.ratio[k];
    m /= w;
    for (let k = i - w + 1; k <= i; k++) v += (D.ratio[k] - m) ** 2;
    D.mean[i] = m;
    D.sd[i] = Math.sqrt(v / (w - 1));
  }
  D.corr[i] = corrOf(D.x, D.y, i - w + 1, i);
}

function calc() {
  const n = D.t.length;
  D.x = basisOf(D.a.map((r) => r[3]));
  D.y = basisOf(D.b.map((r) => r[3]));
  for (const k of ["ratio", "mean", "sd", "corr"]) D[k] = new Array(n).fill(null);
  for (let i = 0; i < n; i++) calcAt(i);
  // correlation over the last month, quarter, ... of daily bars; none where the shared history is shorter
  const days = D.daily, x = basisOf(days.map((r) => r[1])), y = basisOf(days.map((r) => r[2]));
  const end = days.length ? days[days.length - 1][0] : 0;
  D.periods = PERIODS.map(([label, back]) => {
    const start = end - back * 86400;
    const from = days.findIndex((r) => r[0] >= start);
    const whole = days.length && days[0][0] <= start + 7 * 86400;
    return [label, whole ? corrOf(x, y, Math.max(from, P.basis === "returns" ? 1 : 0), days.length - 1) : null];
  });
}

function recalc() {
  save();
  if (!D) return;
  calc();
  draw(false);
}

// ---------------------------------------------------------------- drawing
const candle = (side, i) => { const [open, high, low, close] = D[side][i]; return { time: D.t[i], open, high, low, close }; };
const dot = (i, value) => (value == null ? { time: D.t[i] } : { time: D.t[i], value });  // a bar without a value keeps its place
const band = (i, k) => (D.mean[i] == null ? null : D.mean[i] + k * BANDS * D.sd[i]);
// every line of the four charts: [series, the point it draws at bar i]
const lines = () => [
  [panes.a.main, (i) => candle("a", i)], [panes.b.main, (i) => candle("b", i)],
  [panes.ratio.main, (i) => dot(i, D.ratio[i])], [panes.ratio.extra.mean, (i) => dot(i, D.mean[i])],
  [panes.ratio.extra.up, (i) => dot(i, band(i, 1))], [panes.ratio.extra.low, (i) => dot(i, band(i, -1))],
  [panes.corr.main, (i) => dot(i, D.corr[i])],
];

function draw(reset) {
  const last = D.t.length - 1, view = reset ? null : panes.a.chart.timeScale().getVisibleLogicalRange();
  digits = Math.min(8, Math.max(2, 4 - Math.floor(Math.log10(D.ratio[last]))));
  const priceFormat = { type: "price", precision: digits, minMove: 10 ** -digits };
  for (const s of [panes.ratio.main, ...Object.values(panes.ratio.extra)]) s.applyOptions({ priceFormat });
  for (const [s, at] of lines()) s.setData(D.t.map((_, i) => at(i)));
  if (view) for (const p of Object.values(panes)) p.chart.timeScale().setVisibleLogicalRange(view);
  else startView();
  paintLegends();
  paintStats();
}

function paintLegends() {
  if (!panes.a) return;
  if (!D) { for (const p of Object.values(panes)) p.legend.replaceChildren(); return; }
  const i = hover ?? D.t.length - 1;
  const val = (k, v, c = "") => el("span", {}, `${k} `, el("b", { class: `num ${c}` }, v));
  const key = (color, text) => el("span", {}, el("i", { style: `background:${css(color)}` }), text);
  for (const side of ["a", "b"]) {
    const [o, h, l, c] = D[side][i], prev = i ? D[side][i - 1][3] : null, ch = prev ? (c / prev - 1) * 100 : null;
    panes[side].legend.replaceChildren(el("span", { class: "name" }, instLabel(D.inst[side])),
      val("O", px(o)), val("H", px(h)), val("L", px(l)), val("C", px(c)), el("span", { class: `num ${cls(ch)}` }, pct(ch)));
  }
  panes.ratio.legend.replaceChildren(el("span", { class: "name" }, `${instLabel(D.inst.a)} / ${instLabel(D.inst.b)}`),
    el("span", {}, key("--accent", "Ratio "), el("b", { class: "num" }, rfmt(D.ratio[i]))),
    el("span", {}, key("--series-2", `Mean ${P.window} `), el("b", { class: "num" }, rfmt(D.mean[i]))),
    el("span", {}, key("--muted", `±${BANDS} SD `), el("b", { class: "num" }, `${rfmt(band(i, -1))} – ${rfmt(band(i, 1))}`)));
  panes.corr.legend.replaceChildren(el("span", { class: "name" }, "Correlation"),
    val(`${P.window} × ${D.interval} ${P.basis}`, cfmt(D.corr[i])));
}

function paintStats() {
  const i = D.t.length - 1, z = D.sd[i] ? (D.ratio[i] - D.mean[i]) / D.sd[i] : null;
  const stat = (k, v, title) => el("div", { class: "stat", title }, el("div", { class: "k" }, k), el("div", { class: "v num" }, v));
  $("pr-stats").replaceChildren(
    stat("Ratio", rfmt(D.ratio[i])),
    stat(`Mean (${P.window})`, rfmt(D.mean[i])),
    stat("Z-score", z == null ? "-" : `${z > 0 ? "+" : ""}${z.toFixed(2)}`, "SDs the ratio is from its rolling mean"),
    stat(`Correlation (${P.window})`, cfmt(D.corr[i]), `Rolling, ${D.interval} ${P.basis}`),
    el("div", { class: "sep" }),
    ...D.periods.map(([label, v]) => stat(`Corr ${label}`, cfmt(v), `Correlation of daily ${P.basis}`)));
}

// ---------------------------------------------------------------- live
const dayOf = (t) => Math.floor(t / 86400);
const isMcx = (x) => x.exchange === "MCX";
// trading hours, IST seconds of the day
const hours = (x) => (isMcx(x) ? [9 * 3600, 23 * 3600 + 55 * 60] : [9 * 3600 + 15 * 60, 15 * 3600 + 30 * 60]);
function trading(x, t) {
  const [open, close] = hours(x), tod = t % 86400, weekday = (dayOf(t) + 3) % 7;  // 0 = Monday
  return weekday < 5 && tod >= open && tod < close;
}

// the stamp of the bar a moment falls in, on the grid of the bars already there
function barTime(t) {
  const last = D.t[D.t.length - 1], iv = D.interval;
  const open = Math.max(hours(D.inst.a)[0], hours(D.inst.b)[0]);
  if (iv === "1D") return dayOf(t) === dayOf(last) ? last : dayOf(t) * 86400 + open;
  if (iv === "1W") return mondayOf(t) === mondayOf(last) ? last : mondayOf(t) * 86400 + open;
  const from = dayOf(t) === dayOf(last) ? last : dayOf(t) * 86400 + open;
  return from + Math.floor((t - from) / STEP[iv]) * STEP[iv];
}

function onTicks() {
  const tick = { a: Feed.get(D.inst.a.token), b: Feed.get(D.inst.b.token) };
  if (!tick.a?.ltp || !tick.b?.ltp) return;
  const at = {}, when = {};
  for (const s of ["a", "b"]) { when[s] = Math.floor(tick[s].ts || Date.now() / 1000) + IST; at[s] = barTime(when[s]); }
  let i = D.t.length - 1;
  const fresh = at.a > D.t[i] && at.a === at.b && trading(D.inst.a, when.a) && trading(D.inst.b, when.b)
    && (tick.a.ltp !== D.a[i][3] || tick.b.ltp !== D.b[i][3]);
  if (fresh) {  // the next bar, once both are trading in it
    D.t.push(at.a);
    for (const s of ["a", "b"]) D[s].push(new Array(4).fill(tick[s].ltp));
    index.set(at.a, ++i);
  } else {
    let moved = false;
    for (const s of ["a", "b"]) {
      const r = D[s][i], v = tick[s].ltp;
      if (at[s] !== D.t[i] || r[3] === v) continue;
      D[s][i] = [r[0], Math.max(r[1], v), Math.min(r[2], v), v];
      moved = true;
    }
    if (!moved) return;
  }
  for (const [k, s] of [["x", "a"], ["y", "b"]]) D[k][i] = P.basis === "prices" ? D[s][i][3] : i ? Math.log(D[s][i][3] / D[s][i - 1][3]) : null;
  calcAt(i);
  for (const [s, point] of lines()) s.update(point(i));
  paintLegends();
  paintStats();
}

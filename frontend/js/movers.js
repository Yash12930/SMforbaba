// Movers: instruments that moved X% or more within the last N minutes, or since the close N sessions ago.
import { api, Feed, showChart } from "./api.js";
import { px, el, toast, instLabel, cls } from "./fmt.js";
import { openTicket } from "./orders.js";
import { addToActive } from "./watchlist.js";
import { getShown, showButton, sortButton, signedPx } from "./show.js";

const COL_OPTS = [
  { k: "ref", label: "Reference price", on: true },
  { k: "change", label: "Change", on: true },
  { k: "change_pct", label: "Change %", on: true },
  { k: "day_change", label: "Day change", on: true },
  { k: "day_change_pct", label: "Day change %", on: true },
];
let shown = getShown("movers", COL_OPTS);
const SORTS = [
  { k: "name", label: "Name", asc: true, of: (r) => instLabel(r.instrument) },
  { k: "ltp", label: "LTP" },
  { k: "change", label: "Change" },
  { k: "change_pct", label: "Change %" },
  { k: "day_change", label: "Day change" },
  { k: "day_change_pct", label: "Day change %" },
];
let lastData = null;

const KEY = "movers-settings";
const S = Object.assign({ universe: "fno", minutes: 5, hours: 3, days: 5, unit: "min", pct: 2, direction: "up", auto: true, sort: null }, JSON.parse(localStorage.getItem(KEY) || "{}"));
const REFRESH_MS = 2000;
const PRESETS = { open: [], min: [1, 3, 5, 15, 30, 60], hours: [1, 2, 3, 4, 6], days: [1, 2, 3, 5, 10, 20] };
const FIELD = { min: "minutes", hours: "hours", days: "days" };  // "open" has no number
const UNIT_NAME = { min: "Minutes", hours: "Hours", days: "Days" };
let timer = null, busy = false, active = false, maxMinutes = 1440, maxDays = 30;
const unitMax = () => (S.unit === "days" ? maxDays : S.unit === "hours" ? maxMinutes / 60 : maxMinutes);
const hm = (m) => (m >= 60 && m % 60 === 0 ? `${m / 60} h` : m > 60 ? `${Math.floor(m / 60)} h ${Math.round(m % 60)} min` : `${m} min`);
let cells = new Map();   // token -> {ltp, change, change_pct, day_change, day_change_pct, ref}

const save = () => localStorage.setItem(KEY, JSON.stringify(S));
const pctText = (v) => (v == null ? "-" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`);
const sortOpt = () => (Array.isArray(S.sort) && SORTS.find((o) => o.k === S.sort[0])) || null;  // null: biggest move first

function sortRows(rows) {
  const o = sortOpt();
  if (!o) return rows;
  const of = o.of || ((r) => r[o.k]), dir = S.sort[1] < 0 ? -1 : 1;
  return rows.slice().sort((a, b) => {
    const x = of(a), y = of(b);
    if (x == null || y == null) return (x == null) - (y == null);  // no figure: last, either way
    return dir * (typeof x === "string" ? x.localeCompare(y, undefined, { numeric: true }) : x - y);
  });
}
let order = "";          // the rows on screen: columns, then tokens in order

export async function initMovers() {
  let meta = { universes: { fno: "F&O stocks (NSE)" }, max_minutes: 1440 };
  try { meta = await api("/api/scanner/universes"); } catch { /* defaults */ }
  maxMinutes = meta.max_minutes; maxDays = meta.max_days || maxDays;
  if (!meta.universes[S.universe]) S.universe = Object.keys(meta.universes)[0];

  const uni = document.getElementById("mv-universe");
  uni.replaceChildren(...Object.entries(meta.universes).map(([k, v]) => el("option", { value: k, selected: k === S.universe }, v)));
  uni.addEventListener("change", () => { S.universe = uni.value; save(); refresh(); });

  const pctIn = document.getElementById("mv-pct"), minIn = document.getElementById("mv-minutes");
  pctIn.value = S.pct;
  let t = null;
  const onEdit = () => {
    clearTimeout(t);
    t = setTimeout(() => {
      const p = Number(pctIn.value), m = Number(minIn.value), max = unitMax();
      if (S.unit === "open") {
        if (!(p >= 0)) { setStatus("Percent must be 0 or more.", true); return; }
        S.pct = p; save(); refresh(); return;
      }
      if (!(p >= 0) || !(m >= (S.unit === "hours" ? 0.25 : 1) && m <= max && (S.unit !== "days" || Number.isInteger(m)))) {
        setStatus(`${UNIT_NAME[S.unit]} must be ${S.unit === "hours" ? 0.25 : 1}–${max}; percent 0 or more.`, true); return;
      }
      S.pct = p; S[FIELD[S.unit]] = m; save(); refresh();
    }, 350);
  };
  pctIn.addEventListener("input", onEdit);
  minIn.addEventListener("input", onEdit);
  // minutes or days: the number box and its presets follow the unit
  const presets = document.getElementById("mv-minute-presets");
  const setUnit = (u) => {
    S.unit = FIELD[u] || u === "open" ? u : "min";
    minIn.classList.toggle("hidden", S.unit === "open");
    presets.classList.toggle("hidden", S.unit === "open");
    document.getElementById("mv-span").textContent = S.unit === "open" ? "% or more" : "% or more in the last";
    document.querySelectorAll("#mv-unit button").forEach((b) => b.classList.toggle("on", b.dataset.u === S.unit));
    if (S.unit !== "open") minIn.value = S[FIELD[S.unit]];
    minIn.max = String(unitMax());
    minIn.step = S.unit === "hours" ? "0.25" : "1";
    presets.replaceChildren(...PRESETS[S.unit].map((m) => el("button", { onclick: () => { minIn.value = m; onEdit(); } }, String(m))));
  };
  document.querySelectorAll("#mv-unit button").forEach((b) => b.addEventListener("click", () => { setUnit(b.dataset.u); save(); refresh(); }));
  setUnit(S.unit);

  document.querySelectorAll("#mv-direction button").forEach((b) => {
    b.classList.toggle("on", b.dataset.d === S.direction);
    b.addEventListener("click", () => {
      S.direction = b.dataset.d; save();
      document.querySelectorAll("#mv-direction button").forEach((x) => x.classList.toggle("on", x === b));
      refresh();
    });
  });
  const auto = document.getElementById("mv-auto");
  auto.checked = S.auto;
  auto.addEventListener("change", () => { S.auto = auto.checked; save(); if (S.auto) refresh(); else if (lastData) render(lastData); });
  document.getElementById("mv-refresh").addEventListener("click", refresh);
  document.getElementById("mv-refresh").before(
    sortButton("movers", SORTS, sortOpt() && [S.sort[0], S.sort[1] < 0 ? -1 : 1], "Biggest move", (v) => { S.sort = v; save(); if (lastData) render(lastData); }),
    showButton("movers", COL_OPTS, (v) => { shown = v; if (lastData) render(lastData); }));

  Feed.onTicks((batch) => {
    for (const tk of batch) {
      const c = cells.get(tk.token);
      if (!c || tk.ltp == null) continue;
      c.ltp.textContent = px(tk.ltp);
      const v = { change: tk.ltp - c.ref, change_pct: ((tk.ltp - c.ref) / c.ref) * 100,
        ...(tk.change != null ? { day_change: tk.change, day_change_pct: tk.change_pct } : {}) };
      Object.assign(c.row, { ltp: tk.ltp }, v);  // a sort goes by the figures on screen
      paintCells(c, v);
    }
  });
  timer = setInterval(() => { if (active && S.auto && !busy) refresh(); }, REFRESH_MS);
}

export function setMoversActive(on) {
  active = on;
  if (on) refresh();
}

function setStatus(text, warn = false) {
  const n = document.getElementById("mv-status");
  n.textContent = text;
  n.className = warn ? "warn" : "muted";
}

let again = false;
async function refresh() {
  if (busy) { again = true; return; }  // a setting changed meanwhile: its answer replaces this one
  busy = true;
  try {
    const minutes = S.unit === "hours" ? Math.round(S.hours * 60) : S.minutes;
    const q = new URLSearchParams({ universe: S.universe, minutes, pct: S.pct, direction: S.direction, ...(S.unit === "days" ? { days: S.days } : S.unit === "open" ? { since_open: true } : {}) });
    const d = await api(`/api/scanner?${q}`);
    if (!again) render(d);
  } catch (e) {
    if (!again) {  // no answer: old rows would only look live
      lastData = null; cells = new Map(); order = "";
      document.getElementById("mv-table").replaceChildren();
      setStatus(`No live prices: ${e.message}`, true);
    }
  } finally {
    busy = false;
    if (again) { again = false; refresh(); }
  }
}

// the change cells of one row: rupees or %
function paintCells(c, v) {
  for (const k of ["change", "change_pct", "day_change", "day_change_pct"]) {
    if (!c[k] || !(k in v)) continue;
    c[k].textContent = k.endsWith("pct") ? pctText(v[k]) : signedPx(v[k], px);
    c[k].className = `num ${cls(v[k])}`;
  }
}

function render(d) {
  lastData = d;
  const word = { up: `up ${d.pct}% or more`, down: `down ${d.pct}% or more`, both: `${d.pct}% or more either way` }[d.direction];
  const days = d.days != null, open = !!d.since_open;
  const span = open ? "since the open" : days ? (d.days === 1 ? "since the previous close" : `since the close ${d.days} sessions ago`) : `in the last ${hm(d.minutes)}`;
  const parts = [`${d.matches ?? 0} of ${d.priced} priced (${d.universe_size} in list) moved ${word} ${span}`];
  if (d.as_of) parts.push(`${d.live ? "live" : "prices from REST, updated"} ${new Date(d.as_of * 1000).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })}`);
  let warn = false;
  if (days && d.loading) { warn = true; parts.push(`loading daily history: ${d.universe_size - d.loading} of ${d.universe_size}`); }
  if (!days && d.loading) { warn = true; parts.push(`loading 1-minute history: ${d.priced} of ${d.priced + d.loading}`); }
  if (days && d.too_new) parts.push(`${d.too_new} listed too recently`);
  if (!S.auto) { warn = true; parts.push("auto-refresh is off: the list isn't updating"); }
  if (d.error) { warn = true; parts.push(d.error); }
  setStatus(parts.join(" · "), warn);

  const tbl = document.getElementById("mv-table");
  const rows = sortRows(d.rows);
  const refHead = open ? "Open" : days ? (d.days === 1 ? "Prev close" : `Close ${d.days} sessions ago`) : `${hm(d.minutes)} ago`;
  const opt = [["ref", refHead], ["change", "Change"], ["change_pct", "Change %"], ["day_change", "Day chg"], ["day_change_pct", "Day %"]].filter(([k]) => shown[k]);
  // same rows in the same order, or the pointer on a B / S / + button (it mustn't move away): only the numbers change
  const sig = `${refHead}|${opt.map(([k]) => k)}|`, next = sig + rows.map((r) => r.instrument.token);
  if (cells.size && d.rows.length && order.startsWith(sig) && (next === order || tbl.querySelector("td.acts:hover"))) {
    for (const r of d.rows) {
      const c = cells.get(r.instrument.token);
      if (!c) continue;
      c.ref = r.ref_price;
      c.row = r;
      c.ltp.textContent = px(r.ltp);
      if (c.refCell) c.refCell.textContent = px(r.ref_price);
      paintCells(c, r);
    }
    return;
  }
  order = d.rows.length ? next : "";
  const head = el("tr", {}, ...["Instrument", "LTP", ...opt.map(([, h]) => h), ""].map((h, i) => el("th", { class: i === 0 ? "l" : "" }, h)));
  cells = new Map();
  if (!d.rows.length) {
    tbl.replaceChildren(head, el("tr", {}, el("td", { class: "l muted", colspan: opt.length + 3, style: "padding:24px" },
      d.priced ? "Nothing has moved that much yet." : d.error ? "No live prices." : d.loading ? "Loading price history…" : "No prices yet.")));
    return;
  }
  const tokens = [];
  tbl.replaceChildren(head, ...rows.map((r) => {
    const i = r.instrument;
    const ltp = el("td", { class: "num" }, px(r.ltp));
    const c = { ltp, ref: r.ref_price, row: r };
    for (const [k] of opt) if (k !== "ref") c[k] = el("td", { class: "num" });
    if (shown.ref) c.refCell = el("td", { class: "num", title: r.ref_date ? `Close on ${r.ref_date}` : "" }, px(r.ref_price));
    paintCells(c, r);
    cells.set(i.token, c);
    tokens.push(i.token);
    return el("tr", { class: "click", title: "Open chart", onclick: () => showChart(i) },
      el("td", { class: "l" }, instLabel(i), i.exchange !== "NSE" ? el("span", { class: "muted", style: "margin-left:6px;font-size:11px" }, i.exchange) : null),
      ltp,
      ...opt.map(([k]) => (k === "ref" ? c.refCell : c[k])),
      el("td", { class: "acts" },
        el("button", { class: "act b", title: "Buy", onclick: (e) => { e.stopPropagation(); openTicket(i, "BUY"); } }, "B"),
        el("button", { class: "act s", title: "Sell", onclick: (e) => { e.stopPropagation(); openTicket(i, "SELL"); } }, "S"),
        el("button", { class: "act", title: "Add to the open watchlist", onclick: (e) => { e.stopPropagation(); addToActive(i); } }, "+")));
  }));
  Feed.subscribe(tokens);
}

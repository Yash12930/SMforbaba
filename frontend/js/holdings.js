// Holdings: delivery (demat) stocks with live value and P&L. Read-only in paper mode.
// A full table on the right side; compact rows (like Positions) in the left sidebar.
import { api, Feed } from "./api.js";
import { px, int, cls, signed, el, flash } from "./fmt.js";
import { tradeButtons, rowButtons, sideRow } from "./orders.js";
import { getShown, showButton, signedPx } from "./show.js";

// optional columns of the full table (Show menu)
const COLS = [
  { k: "avg_price", label: "Avg cost", h: "Avg cost", on: true },
  { k: "ltp", label: "LTP", h: "LTP", on: true },
  { k: "invested", label: "Invested", h: "Invested", on: true },
  { k: "current", label: "Current value", h: "Cur. value", on: true },
  { k: "pnl", label: "P&L", h: "P&L", on: true },
  { k: "pnl_pct", label: "Net change %", h: "Net chg", on: true },
  { k: "day_chg", label: "Day change (per share)", h: "Day chg", on: true },
  { k: "day_pct", label: "Day change %", h: "Day chg %", on: true },
  { k: "day", label: "Day P&L", h: "Day P&L", on: true },
];
let shown = getShown("holdings", COLS);

let rows = [];
let cells = new Map();
let source = "";   // where the holdings come from (shown as a note)
let error = "";
let loaded = false;  // fetched at least once

const isWide = () => document.getElementById("view-holdings").closest(".pane-views")?.dataset.pane === "right";

const pctText = (v) => (v == null || !Number.isFinite(v) ? "-" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`);

function calc(h) {
  h.invested = h.avg_price * h.qty;
  h.current = h.ltp * h.qty;
  h.pnl = h.current - h.invested;
  h.pnl_pct = h.invested ? (h.pnl / h.invested) * 100 : null;
  h.day = h.close ? (h.ltp - h.close) * h.qty : 0;
  h.day_pct = h.close ? ((h.ltp - h.close) / h.close) * 100 : null;
  h.day_chg = h.close ? h.ltp - h.close : null;
}

export async function refreshHoldings() {
  let res;
  try { res = await api("/api/holdings"); } catch (e) {
    rows = []; source = ""; error = e.message; loaded = true;
    paint();
    return;
  }
  error = ""; loaded = true;
  rows = res.rows.filter((h) => h.qty);
  rows.forEach(calc);
  source = res.source === "mock" ? "simulated holdings (mock feed)"
    : res.can_sell ? `from ${res.source}` : `your ${res.source} demat account · read-only while paper trading`;
  paint();
}

function paint() {
  const wide = isWide();
  for (const id of ["hold-tools", "hold-body"]) document.getElementById(id).classList.toggle("hidden", wide);
  document.getElementById("hold-wide").classList.toggle("hidden", !wide);
  cells = new Map();
  if (wide) {
    document.getElementById("hold-tools").replaceChildren();
    document.getElementById("hold-body").replaceChildren();
    paintWide();
  } else {
    document.getElementById("hold-table").replaceChildren();
    paintNarrow();
  }
  Feed.subscribe([...cells.keys()]);
}

// ---- left sidebar: one row per stock, like Positions ----
function paintNarrow() {
  const tools = document.getElementById("hold-tools"), body = document.getElementById("hold-body");
  const total = el("span", { class: "num", id: "hold-pnl" });
  tools.replaceChildren(el("span", { title: source }, `${rows.length} stocks`), total, el("span", { class: "spacer" }),
    el("button", { class: "btn small", onclick: refreshHoldings }, "Refresh"));
  if (error || !rows.length) { body.replaceChildren(el("div", { class: "empty" }, error || (loaded ? "No holdings" : "Loading…"))); paintTotal(); return; }
  body.replaceChildren(...rows.map((h) => {
    const tok = Number(h.token) || 0;
    const ltp = el("div", { class: "ltp num" });
    const pnl = el("div", { class: "chg num" });
    const c = { kind: "narrow", ltp, pnl };
    if (tok) cells.set(tok, { h, c });
    paintRow(h, c);
    const sub = el("span", { title: h.t1_qty ? `${h.t1_qty} still in T1 settlement` : "" },
      `${int(h.qty)}${h.t1_qty ? ` (T1 ${int(h.t1_qty)})` : ""} @ ${px(h.avg_price)} · ${h.exchange}`);
    return sideRow(tok, h.symbol, sub, ltp, pnl, tok ? rowButtons(tok, { product: "CNC" }) : []);
  }));
  paintTotal();
}

function paintTotal() {
  const n = document.getElementById("hold-pnl");
  if (!n) return;
  const inv = rows.reduce((a, h) => a + h.invested, 0);
  const pnl = rows.reduce((a, h) => a + h.pnl, 0);
  n.textContent = rows.length ? `P&L ${signed(pnl)} (${pctText(inv ? (pnl / inv) * 100 : null)})` : "";
  n.className = `num ${cls(pnl)}`;
}

// ---- right side: full table with a summary ----
function paintWide() {
  const tbl = document.getElementById("hold-table");
  document.getElementById("hold-src").textContent = source;
  if (error) {
    paintSummary();
    tbl.replaceChildren(el("tr", {}, el("td", { class: "l muted", style: "padding:24px" }, error)));
    return;
  }
  const opt = COLS.filter((c) => shown[c.k]);
  const cols = ["Instrument", "Qty", ...opt.map((c) => c.h), ""];
  const head = el("tr", {}, ...cols.map((h, i) => el("th", { class: i === 0 ? "l" : "" }, h)));
  if (!rows.length) {
    tbl.replaceChildren(head, el("tr", {}, el("td", { class: "l muted", colspan: cols.length }, loaded ? "No holdings" : "Loading…")));
    paintSummary();
    return;
  }
  tbl.replaceChildren(head, ...rows.map((h) => {
    const c = { kind: "wide", td: Object.fromEntries(opt.map((o) => [o.k, el("td", { class: "num" })])) };
    if (h.token) cells.set(Number(h.token), { h, c });
    paintRow(h, c);
    return el("tr", {},
      el("td", { class: "l" }, h.symbol, h.exchange !== "NSE" ? el("span", { class: "muted", style: "margin-left:6px;font-size:11px" }, h.exchange) : null),
      el("td", { class: "num", title: h.t1_qty ? `${h.t1_qty} still in T1 settlement` : "" }, int(h.qty), h.t1_qty ? el("span", { class: "muted", style: "font-size:11px" }, ` (T1 ${int(h.t1_qty)})`) : null),
      ...opt.map((o) => c.td[o.k]),
      el("td", { class: "row-acts" }, ...(h.token ? tradeButtons(h.token, { product: "CNC" }) : [])));
  }));
  paintSummary();
}

function paintRow(h, c) {
  if (c.kind === "narrow") {
    c.ltp.textContent = px(h.ltp);
    c.ltp.className = `ltp num ${cls(h.day_pct)}`;
    c.pnl.textContent = signed(h.pnl);
    c.pnl.className = `chg num ${cls(h.pnl)}`;
    c.pnl.title = `${pctText(h.pnl_pct)} overall · day ${pctText(h.day_pct)}`;
    return;
  }
  for (const [k, td] of Object.entries(c.td)) {
    const v = h[k];
    if (k === "pnl" || k === "day") td.textContent = signed(v);
    else if (k === "day_chg") td.textContent = signedPx(v, px);
    else if (k.endsWith("pct")) td.textContent = pctText(v);
    else td.textContent = px(v);
    if (["pnl", "day", "day_chg", "pnl_pct", "day_pct"].includes(k)) td.className = `num ${cls(v)}`;
  }
}

function paintSummary() {
  const box = document.getElementById("hold-sum");
  if (!rows.length) { box.replaceChildren(); box.style.display = "none"; return; }
  box.style.display = "";
  const inv = rows.reduce((a, h) => a + h.invested, 0);
  const cur = rows.reduce((a, h) => a + h.current, 0);
  const day = rows.reduce((a, h) => a + h.day, 0);
  const prev = cur - day;
  const stat = (k, v, c = "", sub = null) => el("div", {}, el("div", { class: "k" }, k), el("div", { class: `v ${c}` }, v, sub ? el("small", {}, sub) : null));
  box.replaceChildren(
    stat("Invested", px(inv)),
    stat("Current value", px(cur)),
    stat("Total P&L", signed(cur - inv), cls(cur - inv), pctText(inv ? ((cur - inv) / inv) * 100 : null)),
    stat("Day's P&L", signed(day), cls(day), pctText(prev ? (day / prev) * 100 : null)),
    stat("Stocks", String(rows.length)));
}

export function initHoldings() {
  document.getElementById("hold-refresh").addEventListener("click", refreshHoldings);
  document.getElementById("hold-refresh").before(showButton("holdings", COLS, (v) => { shown = v; paint(); }));
  // moved to the other side: redraw in that side's style
  let wide = null;
  window.addEventListener("tablayout", () => { if (isWide() !== wide) { wide = isWide(); paint(); } });
  Feed.onTicks((batch) => {
    let touched = false;
    for (const t of batch) {
      const x = cells.get(t.token);
      if (!x || t.ltp == null) continue;
      const last = x.h.ltp;
      x.h.ltp = t.ltp;
      calc(x.h);
      if (x.c.kind === "narrow" && last != null) flash(x.c.ltp, t.ltp - last);
      paintRow(x.h, x.c);
      touched = true;
    }
    if (touched) { if (isWide()) paintSummary(); else paintTotal(); }
  });
}

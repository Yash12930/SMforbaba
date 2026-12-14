// Holdings: delivery (demat) stocks with live value and P&L. Read-only in paper mode.
import { api, Feed } from "./api.js";
import { px, int, cls, signed, el, toast } from "./fmt.js";
import { openTicket } from "./orders.js";

let rows = [];
let cells = new Map();

const pctText = (v) => (v == null || !Number.isFinite(v) ? "-" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`);

function calc(h) {
  h.invested = h.avg_price * h.qty;
  h.current = h.ltp * h.qty;
  h.pnl = h.current - h.invested;
  h.pnl_pct = h.invested ? (h.pnl / h.invested) * 100 : null;
  h.day = h.close ? (h.ltp - h.close) * h.qty : 0;
  h.day_pct = h.close ? ((h.ltp - h.close) / h.close) * 100 : null;
}

export async function refreshHoldings() {
  const tbl = document.getElementById("hold-table");
  const src = document.getElementById("hold-src");
  let res;
  try { res = await api("/api/holdings"); } catch (e) {
    rows = []; cells = new Map(); paintSummary();
    src.textContent = "";
    tbl.replaceChildren(el("tr", {}, el("td", { class: "l muted", style: "padding:24px" }, e.message)));
    return;
  }
  rows = res.rows.filter((h) => h.qty);
  src.textContent = res.source === "mock" ? "simulated holdings (mock feed)"
    : res.can_sell ? `from ${res.source}` : `your ${res.source} demat account · read-only while paper trading`;
  const cols = ["Instrument", "Qty", "Avg cost", "LTP", "Invested", "Cur. value", "P&L", "Net chg", "Day chg", ""];
  const head = el("tr", {}, ...cols.map((h, i) => el("th", { class: i === 0 ? "l" : "" }, h)));
  cells = new Map();
  if (!rows.length) {
    tbl.replaceChildren(head, el("tr", {}, el("td", { class: "l muted", colspan: cols.length }, "No holdings")));
    paintSummary();
    return;
  }
  tbl.replaceChildren(head, ...rows.map((h) => {
    calc(h);
    const c = {
      ltp: el("td", { class: "num" }), current: el("td", { class: "num" }), pnl: el("td", { class: "num" }),
      pnl_pct: el("td", { class: "num" }), day_pct: el("td", { class: "num" }),
    };
    if (h.token) cells.set(Number(h.token), { h, c });
    paintRow(h, c);
    return el("tr", {},
      el("td", { class: "l" }, h.symbol, h.exchange !== "NSE" ? el("span", { class: "muted", style: "margin-left:6px;font-size:11px" }, h.exchange) : null),
      el("td", { class: "num", title: h.t1_qty ? `${h.t1_qty} still in T1 settlement` : "" }, int(h.qty), h.t1_qty ? el("span", { class: "muted", style: "font-size:11px" }, ` (T1 ${int(h.t1_qty)})`) : null),
      el("td", { class: "num" }, px(h.avg_price)),
      c.ltp, el("td", { class: "num" }, px(h.invested)), c.current, c.pnl, c.pnl_pct, c.day_pct,
      el("td", {}, res.can_sell && h.token ? el("button", { class: "btn small", onclick: () => sell(h) }, "Sell") : null));
  }));
  Feed.subscribe([...cells.keys()]);
  paintSummary();
}

function paintRow(h, c) {
  c.ltp.textContent = px(h.ltp);
  c.current.textContent = px(h.current);
  c.pnl.textContent = signed(h.pnl);
  c.pnl.className = `num ${cls(h.pnl)}`;
  c.pnl_pct.textContent = pctText(h.pnl_pct);
  c.pnl_pct.className = `num ${cls(h.pnl_pct)}`;
  c.day_pct.textContent = pctText(h.day_pct);
  c.day_pct.className = `num ${cls(h.day_pct)}`;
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

async function sell(h) {
  try { openTicket(await api(`/api/instrument/${h.token}`), "SELL", { lots: h.qty }); } catch (e) { toast(e.message, "err"); }
}

export function initHoldings() {
  document.getElementById("hold-refresh").addEventListener("click", refreshHoldings);
  Feed.onTicks((batch) => {
    let touched = false;
    for (const t of batch) {
      const x = cells.get(t.token);
      if (!x || t.ltp == null) continue;
      x.h.ltp = t.ltp;
      calc(x.h);
      paintRow(x.h, x.c);
      touched = true;
    }
    if (touched) paintSummary();
  });
}

// Order ticket, order book and positions.
import { api, Feed } from "./api.js";
import { px, int, cls, signed, el, instLabel, toast } from "./fmt.js";

let mode = { order_mode: "paper", broker: "paper" };
let posCells = new Map();
let positions = [];

export const getOrderMode = () => mode.order_mode;

export function setOrderMode(status) {
  mode = { order_mode: status.order_mode, broker: status.broker.name };
  document.getElementById("paper-reset").classList.toggle("hidden", status.order_mode !== "paper");
}

function modeNote() {
  if (mode.order_mode === "paper") return el("div", { class: "mode-note paper" }, "PAPER TRADING · simulated fill, no real order is sent");
  if (mode.order_mode === "live") return el("div", { class: "mode-note real" }, `LIVE · this sends a real order to ${mode.broker.toUpperCase()}`);
  return el("div", { class: "mode-note real" }, `Live orders are locked (ALLOW_LIVE_ORDERS=false). ${mode.broker} will refuse.`);
}

// ---- order ticket ----
export function openTicket(inst, side = "BUY", opts = {}) {
  if (!inst || !inst.tradable) { toast("Indices are not tradable. Trade the future or options.", "err"); return; }
  document.querySelector(".modal-bg")?.remove();
  Feed.subscribe([inst.token]);
  const isFO = ["NFO", "BFO", "MCX"].includes(inst.exchange);
  const mult = inst.multiplier || 1;
  let s = side;

  const head = el("div", { class: `mh ${s}` });
  const sideBtn = el("button", { class: "btn small", style: "background:rgba(0,0,0,.25);border-color:transparent;color:#fff" });
  const lots = el("input", { class: "field num", type: "number", min: "1", step: "1", value: opts.lots || 1 });
  const otype = el("select", { class: "field" }, ...["MARKET", "LIMIT", "SL", "SL-M"].map((o) => el("option", { value: o }, o)));
  const product = el("select", { class: "field" }, ...(isFO ? ["NRML", "MIS"] : ["CNC", "MIS"]).map((o) => el("option", { value: o, selected: o === opts.product }, o)));
  const price = el("input", { class: "field num", type: "number", step: inst.tick_size, value: opts.price || "" });
  const trig = el("input", { class: "field num", type: "number", step: inst.tick_size });
  const quote = el("div", { class: "quote num" });
  const qtyNote = el("span", { class: "muted", style: "font-size:11px" });
  const err = el("div", { class: "err" });
  const submit = el("button", { class: `btn ${s === "BUY" ? "buy" : "sell"}`, style: "flex:1" });
  if (opts.price) otype.value = "LIMIT";

  const paintHead = () => {
    head.className = `mh ${s}`;
    head.replaceChildren(el("span", { class: "sym" }, instLabel(inst)), sideBtn);
    sideBtn.textContent = s === "BUY" ? "Switch to SELL" : "Switch to BUY";
    submit.className = `btn ${s === "BUY" ? "buy" : "sell"}`;
    submit.textContent = `${s} ${isFO ? `${lots.value || 0} lot(s)` : `${lots.value || 0} qty`}`;
  };
  const sync = () => {
    const t = otype.value;
    price.disabled = !(t === "LIMIT" || t === "SL");
    trig.disabled = !(t === "SL" || t === "SL-M");
    const q = (Number(lots.value) || 0) * (isFO ? inst.lot_size : 1);
    qtyNote.textContent = !isFO ? "" : mult > 1 ? `= ${int(q)} qty · ₹${int(mult)} per point per lot` : `= ${int(q)} qty (lot ${inst.lot_size})`;
    paintHead();
  };
  const paintQuote = () => {
    const t = Feed.get(inst.token);
    quote.innerHTML = t ? `LTP <b class="${cls(t.change)}">${px(t.ltp)}</b> Bid ${px(t.bid)} Ask ${px(t.ask)}` : "waiting for price…";
  };
  sideBtn.addEventListener("click", () => { s = s === "BUY" ? "SELL" : "BUY"; sync(); });
  [lots, otype].forEach((n) => n.addEventListener("input", sync));
  const off = Feed.onTicks((b) => { if (b.some((t) => t.token === inst.token)) paintQuote(); });

  const close = () => { off(); bg.remove(); };
  submit.addEventListener("click", async () => {
    err.textContent = "";
    submit.disabled = true;
    try {
      const body = {
        token: inst.token, side: s, qty: (Number(lots.value) || 0) * (isFO ? inst.lot_size : 1),
        order_type: otype.value, price: Number(price.value) || 0, trigger_price: Number(trig.value) || 0, product: product.value,
      };
      const r = await api("/api/orders", { method: "POST", body });
      toast(`${s} ${instLabel(inst)} placed · #${r.order_id}`, "ok");
      close();
      refreshOrders();
    } catch (e) {
      err.textContent = e.message;
    } finally { submit.disabled = false; }
  });

  const bg = el("div", { class: "modal-bg", onclick: (e) => { if (e.target === bg) close(); } },
    el("div", { class: "modal" }, head,
      el("div", { class: "mb" },
        quote,
        el("div", { class: "row2" },
          el("label", {}, isFO ? "Lots" : "Quantity", lots, qtyNote),
          el("label", {}, "Product", product)),
        el("div", { class: "row2" },
          el("label", {}, "Order type", otype),
          el("label", {}, "Price", price)),
        el("div", { class: "row2" }, el("label", {}, "Trigger price", trig), el("span")),
        modeNote(), err),
      el("div", { class: "mf" }, el("button", { class: "btn", onclick: close }, "Cancel"), submit)));
  document.body.append(bg);
  document.addEventListener("keydown", function esc(e) { if (e.key === "Escape") { close(); document.removeEventListener("keydown", esc); } });
  sync();
  paintQuote();
  lots.focus();
}

// ---- order book ----
export async function refreshOrders() {
  const tbl = document.getElementById("ord-table");
  let rows;
  try { rows = await api("/api/orders"); } catch (e) { tbl.replaceChildren(el("tr", {}, el("td", { class: "l muted" }, e.message))); return; }
  const head = el("tr", {}, ...["Time", "Instrument", "Side", "Type", "Product", "Qty", "Price", "Avg", "Status", ""].map((h, i) => el("th", { class: i < 5 || i === 8 ? "l" : "" }, h)));
  if (!rows.length) { tbl.replaceChildren(head, el("tr", {}, el("td", { class: "l muted", colspan: 10 }, "No orders yet"))); return; }
  tbl.replaceChildren(head, ...rows.map((o) => {
    const open = ["OPEN", "TRIGGER PENDING", "PENDING"].includes(String(o.status).toUpperCase());
    return el("tr", {},
      el("td", { class: "l num muted" }, String(o.time).slice(11, 19) || o.time),
      el("td", { class: "l" }, o.symbol),
      el("td", { class: `l side-${o.side}` }, o.side),
      el("td", { class: "l" }, o.order_type),
      el("td", { class: "l" }, o.product),
      el("td", { class: "num" }, `${int(o.filled_qty)}/${int(o.qty)}`),
      el("td", { class: "num" }, o.price ? px(o.price) : (o.trigger_price ? `trg ${px(o.trigger_price)}` : "MKT")),
      el("td", { class: "num" }, o.avg_price ? px(o.avg_price) : "-"),
      el("td", { class: "l", title: o.message || "" }, el("span", { class: `status ${String(o.status).split(" ")[0]}` }, o.status), o.message ? el("span", { class: "muted", style: "margin-left:6px;font-size:11px" }, o.message) : null),
      el("td", {}, open ? el("button", { class: "btn small", onclick: () => cancel(o.id) }, "Cancel") : null));
  }));
}

async function cancel(id) {
  try { await api(`/api/orders/${id}`, { method: "DELETE" }); toast("Order cancelled", "ok"); refreshOrders(); } catch (e) { toast(e.message, "err"); }
}

// ---- positions ----
export async function refreshPositions() {
  const tbl = document.getElementById("pos-table");
  try { positions = await api("/api/positions"); } catch (e) { tbl.replaceChildren(el("tr", {}, el("td", { class: "l muted" }, e.message))); return; }
  posCells = new Map();
  const head = el("tr", {}, ...["Instrument", "Product", "Qty", "Avg", "LTP", "P&L", ""].map((h, i) => el("th", { class: i < 2 ? "l" : "" }, h)));
  if (!positions.length) { tbl.replaceChildren(head, el("tr", {}, el("td", { class: "l muted", colspan: 7 }, "No positions"))); paintTotal(); return; }
  const toks = [];
  tbl.replaceChildren(head, ...positions.map((p) => {
    const ltp = el("td", { class: "num" }, px(p.ltp));
    const pnl = el("td", { class: `num ${cls(p.pnl)}` }, signed(p.pnl));
    if (p.token) { posCells.set(Number(p.token), { p, ltp, pnl }); toks.push(Number(p.token)); }
    return el("tr", {},
      el("td", { class: "l" }, p.symbol), el("td", { class: "l" }, p.product),
      el("td", { class: `num ${cls(p.qty)}` }, int(p.qty)), el("td", { class: "num" }, px(p.avg_price)),
      ltp, pnl,
      el("td", { class: "row-acts" }, ...(p.token ? tradeButtons(p.token, { product: p.product }) : []),
        p.qty ? el("button", { class: "btn small", onclick: () => exit(p) }, "Exit") : null));
  }));
  Feed.subscribe(toks);
  paintTotal();
}

// B / S buttons that appear when the mouse is over a row (positions, holdings): open the order ticket
// for that instrument, 1 lot (or 1 share) by default.
export function tradeButtons(token, opts = {}) {
  const open = async (side) => {
    try { openTicket(await api(`/api/instrument/${token}`), side, opts); } catch (e) { toast(e.message, "err"); }
  };
  return [el("span", { class: "hover-acts" },
    el("button", { class: "act b", title: "Buy", onclick: () => open("BUY") }, "B"),
    el("button", { class: "act s", title: "Sell", onclick: () => open("SELL") }, "S"))];
}

function paintTotal() {
  const total = positions.reduce((a, p) => a + (p.pnl || 0), 0);
  const n = document.getElementById("pos-pnl");
  n.textContent = positions.length ? `Total P&L ${signed(total)}` : "";
  n.className = `num ${cls(total)}`;
}

async function exit(p) {
  if (!confirm(`Exit ${p.symbol} (${p.qty}) at market?`)) return;
  try {
    await api("/api/orders", { method: "POST", body: { token: Number(p.token), side: p.qty > 0 ? "SELL" : "BUY", qty: Math.abs(p.qty), order_type: "MARKET", product: p.product } });
    toast(`Exit order sent for ${p.symbol}`, "ok");
    refreshAll();
  } catch (e) { toast(e.message, "err"); }
}

export function refreshAll() { refreshOrders(); refreshPositions(); }

export function initOrders() {
  document.getElementById("ord-refresh").addEventListener("click", refreshOrders);
  document.getElementById("pos-refresh").addEventListener("click", refreshPositions);
  document.getElementById("paper-reset").addEventListener("click", async () => {
    if (!confirm("Clear all paper orders and positions?")) return;
    await api("/api/paper/reset", { method: "POST" });
    refreshAll();
  });
  Feed.onEvent((ev) => { if (ev.type === "orders") refreshAll(); });
  Feed.onTicks((batch) => {
    let touched = false;
    for (const t of batch) {
      const c = posCells.get(t.token);
      if (!c) continue;
      // live P&L only for paper (we know realised separately); broker P&L refreshes on order events
      const p = c.p;
      if (p.realised !== undefined) {
        p.ltp = t.ltp;
        p.pnl = p.realised + (t.ltp - p.avg_price) * p.qty * (p.multiplier || 1);
      } else if (p.qty) {
        p.pnl += (t.ltp - p.ltp) * p.qty * (p.multiplier || 1);
        p.ltp = t.ltp;
      }
      c.ltp.textContent = px(p.ltp);
      c.pnl.textContent = signed(p.pnl);
      c.pnl.className = `num ${cls(p.pnl)}`;
      touched = true;
    }
    if (touched) paintTotal();
  });
  refreshAll();
}

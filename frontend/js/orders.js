// Order ticket, and the Positions / Orders tabs of the sidebar.
import { api, Feed, emit, showChart } from "./api.js";
import { px, int, cls, signed, el, instLabel, toast, flash, icon } from "./fmt.js";
import { addToAlgo } from "./algos.js";
import { addToBasket } from "./baskets.js";

let mode = { order_mode: "paper", broker: "paper" };
let posCells = new Map();
let positions = [];
let orders = [];
let shown = null;  // "positions" | "orders" while that sidebar tab is open

export const getOrderMode = () => mode.order_mode;

export function setOrderMode(status) {
  const was = mode.order_mode;
  mode = { order_mode: status.order_mode, broker: status.broker.name };
  if (was !== mode.order_mode && shown === "positions") paintPositions();  // the paper reset button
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
  const orderBody = () => ({
    token: inst.token, side: s, qty: (Number(lots.value) || 0) * (isFO ? inst.lot_size : 1),
    order_type: otype.value, price: Number(price.value) || 0, trigger_price: Number(trig.value) || 0, product: product.value,
  });
  // the same order, kept in a basket instead of sent now
  const toBasket = el("button", { class: "btn", title: "Add this order to a basket instead of placing it",
    onclick: async () => { err.textContent = ""; if (await addToBasket([orderBody()], `${s} ${instLabel(inst)}`)) close(); } }, "Add to basket");
  submit.addEventListener("click", async () => {
    err.textContent = "";
    submit.disabled = true;
    try {
      const body = orderBody();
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
      el("div", { class: "mf" }, el("button", { class: "btn", onclick: close }, "Cancel"), toBasket, submit)));
  document.body.append(bg);
  document.addEventListener("keydown", function esc(e) { if (e.key === "Escape") { close(); document.removeEventListener("keydown", esc); } });
  sync();
  paintQuote();
  lots.focus();
}

// ---- sidebar: positions and orders ----
const inst = (token) => api(`/api/instrument/${token}`);
const withInst = (token, fn) => async (e) => {
  e.stopPropagation();
  try { fn(await inst(token)); } catch (err) { toast(err.message, "err"); }
};

// The buttons shown on hover: B / S open the order ticket, Algo adds it as a leg of the algo being edited.
function rowButtons(token, { product, algo } = {}) {
  const opts = product ? { product } : {};
  return [
    el("button", { class: "act b", title: "Buy", onclick: withInst(token, (i) => openTicket(i, "BUY", opts)) }, "B"),
    el("button", { class: "act s", title: "Sell", onclick: withInst(token, (i) => openTicket(i, "SELL", opts)) }, "S"),
    el("button", { class: "act ico-btn", title: "Open chart", onclick: withInst(token, showChart) }, icon("chart")),
  ];
}
export const basketButton = (onclick) => el("button", { class: "act w", title: "Add to basket", onclick: (e) => { e.stopPropagation(); onclick(e); } }, "Basket");
// one order for a basket: 1 lot (1 share) unless given; product by exchange
export const basketItem = (i, side = "BUY", qty = 0, extra = {}) => ({ token: i.token, side, qty: qty || i.lot_size || 1,
  product: ["NSE", "BSE"].includes(i.exchange) ? "CNC" : "NRML", order_type: "MARKET", ...extra });
export const chartButton = (inst) => el("button", { class: "act ico-btn", title: "Open chart", onclick: (e) => { e.stopPropagation(); showChart(inst); } }, icon("chart"));
export const algoButton = (onclick) => el("button", { class: "act w", title: "Add to algo", onclick: (e) => { e.stopPropagation(); onclick(e); } }, "Algo");

function sideRow(token, label, sub, a, b, actions) {
  return el("div", { class: "wl-row", onclick: token ? withInst(token, (i) => emit("chart", i)) : null },
    el("div", { style: "min-width:0" }, el("div", { class: "sym" }, label), el("div", { class: "sub" }, sub)),
    a, b, el("div", { class: "actions" }, ...actions));
}

// open in the sidebar (kind), or closed (null)
export function showBook(kind) {
  shown = kind;
  if (kind === "positions") { paintPositions(); refreshPositions(); }
  else if (kind === "orders") { paintOrders(); refreshOrders(); }
}

export async function refreshOrders() {
  try { orders = await api("/api/orders"); } catch (e) { if (shown === "orders") document.getElementById("wl-body").replaceChildren(el("div", { class: "empty" }, e.message)); return; }
  if (shown === "orders") paintOrders();
}

function paintOrders() {
  const tools = document.getElementById("wl-tools"), body = document.getElementById("wl-body");
  const open = (o) => ["OPEN", "TRIGGER PENDING", "PENDING"].includes(String(o.status).toUpperCase());
  const nOpen = orders.filter(open).length;
  tools.replaceChildren(el("span", {}, `${orders.length} orders${nOpen ? ` · ${nOpen} open` : ""}`), el("span", { class: "spacer" }),
    el("button", { class: "btn small", onclick: refreshOrders }, "Refresh"));
  if (!orders.length) { body.replaceChildren(el("div", { class: "empty" }, "No orders yet")); return; }
  body.replaceChildren(...orders.map((o) => {
    const time = String(o.time).slice(11, 19) || o.time;
    const price = o.avg_price ? px(o.avg_price) : o.price ? px(o.price) : o.trigger_price ? `trg ${px(o.trigger_price)}` : "MKT";
    const sub = el("span", {}, el("span", { class: `side-${o.side}` }, o.side), ` ${int(o.filled_qty)}/${int(o.qty)} · ${time} · ${o.order_type} · ${o.product}`);
    const status = el("div", { class: "chg", title: o.message || "" }, el("span", { class: `status ${String(o.status).split(" ")[0]}` }, o.status));
    const tok = Number(o.token) || 0;
    return sideRow(tok, o.symbol, sub, el("div", { class: "ltp num", title: o.avg_price ? "Average fill price" : "Order price" }, price), status, [
      ...(tok ? rowButtons(tok, { product: o.product }) : []),
      open(o) ? el("button", { class: "act w", title: "Cancel order", onclick: (e) => { e.stopPropagation(); cancel(o.id); } }, "Cancel") : null,
      tok ? algoButton(withInst(tok, (i) => addToAlgo(i, { side: o.side, qty: o.qty }))) : null,
      tok ? basketButton(withInst(tok, (i) => addToBasket([basketItem(i, o.side, o.qty, { product: o.product, order_type: o.order_type,
        price: o.price || 0, trigger_price: o.trigger_price || 0 })], `${o.side} ${o.symbol}`))) : null,
    ]);
  }));
}

async function cancel(id) {
  try { await api(`/api/orders/${id}`, { method: "DELETE" }); toast("Order cancelled", "ok"); refreshOrders(); } catch (e) { toast(e.message, "err"); }
}

export async function refreshPositions() {
  try { positions = await api("/api/positions"); } catch (e) { if (shown === "positions") document.getElementById("wl-body").replaceChildren(el("div", { class: "empty" }, e.message)); return; }
  if (shown === "positions") paintPositions();
}

function paintPositions() {
  const tools = document.getElementById("wl-tools"), body = document.getElementById("wl-body");
  const total = el("span", { class: "num", id: "pos-pnl" });
  tools.replaceChildren(el("span", {}, `${positions.filter((p) => p.qty).length} open`), total, el("span", { class: "spacer" }),
    mode.order_mode === "paper" ? el("button", { class: "btn small", onclick: resetPaper }, "Reset paper") : null,
    el("button", { class: "btn small", onclick: refreshPositions }, "Refresh"));
  posCells = new Map();
  if (!positions.length) { body.replaceChildren(el("div", { class: "empty" }, "No positions")); paintTotal(); return; }
  const toks = [];
  body.replaceChildren(...positions.map((p) => {
    const ltp = el("div", { class: "ltp num" }, px(p.ltp));
    const pnl = el("div", { class: `chg num ${cls(p.pnl)}` }, signed(p.pnl));
    const tok = Number(p.token) || 0;
    if (tok) { posCells.set(tok, { p, ltp, pnl }); toks.push(tok); }
    const sub = el("span", {}, el("span", { class: cls(p.qty) }, p.qty ? `${p.qty > 0 ? "+" : ""}${int(p.qty)}` : "closed"), ` @ ${px(p.avg_price)} · ${p.product}`);
    return sideRow(tok, p.symbol, sub, ltp, pnl, [
      ...(tok ? rowButtons(tok, { product: p.product }) : []),
      p.qty ? el("button", { class: "act w", title: "Exit at market", onclick: (e) => { e.stopPropagation(); exit(p); } }, "Exit") : null,
      tok && p.qty ? algoButton(withInst(tok, (i) => addToAlgo(i, { held: true, qty: p.qty, avg_price: p.avg_price }))) : null,
      tok && p.qty ? basketButton(withInst(tok, (i) => addToBasket([basketItem(i, p.qty > 0 ? "BUY" : "SELL", Math.abs(p.qty), { product: p.product })],
        `${p.qty > 0 ? "BUY" : "SELL"} ${int(Math.abs(p.qty))} ${p.symbol}`))) : null,
    ]);
  }));
  Feed.subscribe(toks);
  paintTotal();
}

async function resetPaper() {
  if (!confirm("Clear all paper orders and positions?")) return;
  try { await api("/api/paper/reset", { method: "POST" }); } catch (e) { toast(e.message, "err"); }
  refreshAll();
}

// B / S buttons that appear when the mouse is over a table row (holdings): open the order ticket
// for that instrument, 1 lot (or 1 share) by default.
export function tradeButtons(token, opts = {}) {
  const open = async (side) => {
    try { openTicket(await inst(token), side, opts); } catch (e) { toast(e.message, "err"); }
  };
  return [el("span", { class: "hover-acts" },
    el("button", { class: "act b", title: "Buy", onclick: () => open("BUY") }, "B"),
    el("button", { class: "act s", title: "Sell", onclick: () => open("SELL") }, "S"))];
}

function paintTotal() {
  const n = document.getElementById("pos-pnl");
  if (!n) return;
  const total = positions.reduce((a, p) => a + (p.pnl || 0), 0);
  n.textContent = positions.length ? `P&L ${signed(total)}` : "";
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
  Feed.onEvent((ev) => { if (ev.type === "orders") refreshAll(); });
  Feed.onTicks((batch) => {
    if (shown !== "positions") return;
    let touched = false;
    for (const t of batch) {
      const c = posCells.get(t.token);
      if (!c) continue;
      // live P&L only for paper (we know realised separately); broker P&L refreshes on order events
      const p = c.p;
      const last = p.ltp;
      if (p.realised !== undefined) {
        p.ltp = t.ltp;
        p.pnl = p.realised + (t.ltp - p.avg_price) * p.qty * (p.multiplier || 1);
      } else if (p.qty) {
        p.pnl += (t.ltp - p.ltp) * p.qty * (p.multiplier || 1);
        p.ltp = t.ltp;
      }
      if (last != null && c.ltp.isConnected) flash(c.ltp, p.ltp - last);
      c.ltp.textContent = px(p.ltp);
      c.pnl.textContent = signed(p.pnl);
      c.pnl.className = `chg num ${cls(p.pnl)}`;
      touched = true;
    }
    if (touched) paintTotal();
  });
  refreshAll();
}

// Order ticket, and the Positions / Orders tabs.
import { api, Feed, emit, showChart, ltpLimit } from "./api.js";
import { px, int, cls, signed, el, instLabel, toast, flash, icon, isWhole, orderPxProblem, toTick } from "./fmt.js";
import { addToAlgo } from "./algos.js";
import { addToBasket, marginFor, marginShort } from "./baskets.js";
import { getShown, showButton, signedPx } from "./show.js";

let mode = { order_mode: "paper", broker: "paper" };
let posCells = new Map();
let ordCells = new Map();  // token -> LTP cells of open orders (right-side table)
let positions = [];
let orders = [];

export const getOrderMode = () => mode.order_mode;

export function setOrderMode(status) {
  const was = mode.order_mode;
  mode = { order_mode: status.order_mode, broker: status.broker.name };
  if (was !== mode.order_mode) paintPositions();  // the paper reset button
}

function modeNote() {
  if (mode.order_mode === "paper") return el("div", { class: "mode-note paper" }, "PAPER TRADING · simulated fill, no real order is sent");
  if (mode.order_mode === "live") return el("div", { class: "mode-note real" }, `LIVE · this sends a real order to ${mode.broker.toUpperCase()}`);
  return el("div", { class: "mode-note real" }, `Live orders are locked (ALLOW_LIVE_ORDERS=false). ${mode.broker} will refuse.`);
}

// ---- order ticket ----
// Opens as LIMIT at the LTP. Choosing LIMIT again with no price typed takes the LTP then. Once filled, the price stays
// put while the LTP moves.
let closeTicket = null;  // the one on screen
export function openTicket(inst, side = "BUY", opts = {}) {
  if (!inst || !inst.tradable) { toast("Indices are not tradable. Trade the future or options.", "err"); return; }
  closeTicket?.();
  document.querySelector(".modal-bg")?.remove();
  const streamed = Feed.tokens.has(inst.token);  // else the last price here may be old: the next one replaces it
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
  const pxNote = el("span", { class: "muted", style: "font-size:11px" });  // a LIMIT / SL price beside the last price
  const err = el("div", { class: "err" });
  const submit = el("button", { class: `btn ${s === "BUY" ? "buy" : "sell"}`, style: "flex:1" });
  const marginBox = el("div", { class: "tk-margin" });
  otype.value = "LIMIT";
  let typed = !!opts.price, preset = "", settled = streamed;  // typed: the price box is the user's own

  // the price box follows the order type until something is typed in it
  const presetPx = (again = false) => {
    if (typed) return;
    if (otype.value === "SL") { price.value = preset = ""; return; }  // a stop's limit is the user's to give
    const ltp = Feed.get(inst.token)?.ltp;
    if (otype.value !== "LIMIT" || !(ltp > 0) || (preset && !again)) return;
    price.value = preset = String(toTick(ltp, inst.tick_size, s));
  };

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
    lots.classList.toggle("bad", !isWhole(lots.value));
    qtyNote.textContent = !isWhole(lots.value) ? `${isFO ? "lots" : "quantity"}: a whole number, 1 or more`
      : !isFO ? "" : mult > 1 ? `= ${int(q)} qty · ₹${int(mult)} per point per lot` : `= ${int(q)} qty (lot ${inst.lot_size})`;
    presetPx();
    paintHead();
    paintPxNote();
    refreshMargin();
  };
  const paintPxNote = () => {
    const ltp = Feed.get(inst.token)?.ltp, p = Number(price.value);
    if (!["LIMIT", "SL"].includes(otype.value) || !p) { pxNote.textContent = ""; return; }
    const through = otype.value === "LIMIT" && ltp && (s === "BUY" ? p > ltp * 1.1 : p < ltp * 0.9);
    pxNote.textContent = ltp ? `LTP ${px(ltp)}${through ? " ⚠ limit is through the market: fills at about the LTP" : ""}` : "no LTP yet";
    pxNote.className = through ? "down" : "muted";
  };
  // Kite's margin for this order beside the available funds; asked again when the order changes
  let marginTimer = null, marginSeq = 0, marginSig = null;
  const paintMargin = (m, note = "") => {
    const v = (k, text, c = "") => el("div", {}, el("div", { class: "k" }, k), el("div", { class: `v num ${c}` }, text));
    const short = marginShort(m), ok = m && !m.error, wait = !m && !note;
    marginBox.replaceChildren(
      v("Required margin", ok ? `₹${px(m.final)}` : wait ? "…" : "-", short ? "down" : ""),
      v("Available margin", ok && m.available != null ? `₹${px(m.available)}` : wait ? "…" : "-"),
      el("div", { class: `note ${short ? "down" : "muted"}` }, short ? `Not enough margin: short by ₹${px(short)}`
        : note || (m?.error ? m.error : !ok ? "" : m.available != null ? "" : m.live ? "Available margin couldn't be read" : "Paper desk: no funds to compare with")));
  };
  const refreshMargin = () => {
    const body = orderBody();
    const bad = !isWhole(lots.value) || orderPxProblem(body, inst.tick_size);
    const sig = bad ? "" : JSON.stringify(body);
    if (sig === marginSig) return;
    marginSig = sig;
    clearTimeout(marginTimer);
    const seq = ++marginSeq;
    if (bad) { paintMargin(null, "Shown once the order is complete"); return; }
    paintMargin(null);
    marginTimer = setTimeout(async () => {
      const m = await marginFor([body]);
      if (seq === marginSeq) paintMargin(m);
    }, 400);
  };
  const paintQuote = () => {
    const t = Feed.get(inst.token);
    quote.innerHTML = t ? `LTP <b class="${cls(t.change)}">${px(t.ltp)}</b> Bid ${px(t.bid)} Ask ${px(t.ask)}` : "waiting for price…";
  };
  sideBtn.addEventListener("click", () => { s = s === "BUY" ? "SELL" : "BUY"; sync(); });
  lots.addEventListener("input", sync);
  otype.addEventListener("input", () => { if (price.value === "") typed = false; presetPx(true); sync(); });
  price.addEventListener("input", () => { typed = true; paintPxNote(); refreshMargin(); });
  trig.addEventListener("input", () => refreshMargin());
  product.addEventListener("input", () => refreshMargin());
  const off = Feed.onTicks((b) => {
    if (!b.some((t) => t.token === inst.token)) return;
    presetPx(!settled);
    settled = true;
    paintQuote();
    paintPxNote();
    refreshMargin();
  });
  // the live feed has a token limit: an instrument it leaves out is quoted here instead
  const quoteNow = async () => { try { Feed.seed(await api(`/api/quotes?tokens=${inst.token}`)); } catch { /* the next one */ } };
  const poll = setInterval(quoteNow, 3000);

  const esc = (e) => { if (e.key === "Escape") close(); };
  const close = () => {
    off(); clearInterval(poll); clearTimeout(marginTimer); marginSeq++;
    document.removeEventListener("keydown", esc);
    if (closeTicket === close) closeTicket = null;
    bg.remove();
  };
  const orderBody = () => ({
    token: inst.token, side: s, qty: (Number(lots.value) || 0) * (isFO ? inst.lot_size : 1),
    order_type: otype.value, price: price.disabled ? 0 : Number(price.value) || 0, trigger_price: trig.disabled ? 0 : Number(trig.value) || 0, product: product.value,
  });
  // the same order, kept in a basket instead of sent now
  // lots as typed: 2.5 is refused, never rounded
  const lotsOk = () => { if (isWhole(lots.value)) return true; err.textContent = `${isFO ? "Lots" : "Quantity"} must be a whole number, 1 or more`; return false; };
  const toBasket = el("button", { class: "btn", title: "Add this order to a basket instead of placing it",
    onclick: async () => { err.textContent = ""; if (lotsOk() && await addToBasket([orderBody()], `${s} ${instLabel(inst)}`)) close(); } }, "Add to basket");
  submit.addEventListener("click", async () => {
    err.textContent = "";
    if (submit.disabled || !lotsOk()) return;
    submit.disabled = true;
    try {
      const body = orderBody();
      const r = await api("/api/orders", { method: "POST", body });
      toast(`${s} ${instLabel(inst)} placed · #${(r.order_ids || [r.order_id]).join(", #")}`, "ok");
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
          el("label", {}, "Price", price, pxNote)),
        el("div", { class: "row2" }, el("label", {}, "Trigger price", trig), el("span")),
        marginBox, modeNote(), err),
      el("div", { class: "mf" }, el("button", { class: "btn", onclick: close }, "Cancel"), toBasket, submit)));
  document.body.append(bg);
  document.addEventListener("keydown", esc);
  closeTicket = close;
  sync();
  paintQuote();
  quoteNow();
  lots.focus();
}

// ---- sidebar: positions and orders ----
const inst = (token) => api(`/api/instrument/${token}`);
const withInst = (token, fn) => async (e) => {
  e.stopPropagation();
  try { fn(await inst(token)); } catch (err) { toast(err.message, "err"); }
};

// The buttons shown on hover: B / S open the order ticket, Algo adds it as a leg of the algo being edited.
export function rowButtons(token, { product, algo } = {}) {
  const opts = product ? { product } : {};
  return [
    el("button", { class: "act b", title: "Buy", onclick: withInst(token, (i) => openTicket(i, "BUY", opts)) }, "B"),
    el("button", { class: "act s", title: "Sell", onclick: withInst(token, (i) => openTicket(i, "SELL", opts)) }, "S"),
    el("button", { class: "act ico-btn", title: "Open chart", onclick: withInst(token, showChart) }, icon("chart")),
  ];
}
export const basketButton = (onclick) => el("button", { class: "act w", title: "Add to basket", onclick: (e) => { e.stopPropagation(); onclick(e); } }, "Basket");
// one order for a basket: 1 lot (1 share) unless given; product by exchange; LIMIT at the LTP unless given
export async function basketItem(i, side = "BUY", qty = 0, extra = {}) {
  const price = extra.order_type ? 0 : await new Promise((done) => { const p = ltpLimit(i, side, done); if (p) done(p); });
  return { token: i.token, side, qty: qty || i.lot_size || 1, product: ["NSE", "BSE"].includes(i.exchange) ? "CNC" : "NRML",
    order_type: "LIMIT", price, ...extra };
}
export const chartButton = (inst) => el("button", { class: "act ico-btn", title: "Open chart", onclick: (e) => { e.stopPropagation(); showChart(inst); } }, icon("chart"));
export const algoButton = (onclick) => el("button", { class: "act w", title: "Add to algo", onclick: (e) => { e.stopPropagation(); onclick(e); } }, "Algo");

export function sideRow(token, label, sub, a, b, actions) {
  return el("div", { class: "wl-row", onclick: token ? withInst(token, (i) => emit("chart", i)) : null },
    el("div", { style: "min-width:0" }, el("div", { class: "sym" }, label), el("div", { class: "sub" }, sub)),
    a, b, el("div", { class: "actions" }, ...actions));
}

// Positions and Orders are compact rows in the left sidebar and full tables (like Holdings) on the right.
const isWide = (prefix) => document.getElementById(prefix === "pos" ? "view-positions" : "view-orders")
  .closest(".pane-views")?.dataset.pane === "right";
function showWide(prefix, wide) {
  const tools = document.getElementById(`${prefix}-tools`), body = document.getElementById(`${prefix}-body`);
  const box = document.getElementById(`${prefix}-wide`);
  tools.classList.toggle("hidden", wide);
  body.classList.toggle("hidden", wide);
  box.classList.toggle("hidden", !wide);
  if (wide) { tools.replaceChildren(); body.replaceChildren(); } else box.replaceChildren();
  return wide;
}
function bookError(prefix, msg) {
  const wide = showWide(prefix, isWide(prefix));
  document.getElementById(`${prefix}-${wide ? "wide" : "body"}`).replaceChildren(el("div", { class: "empty" }, msg));
}
const stat = (k, v, c = "", sub = null) => el("div", {}, el("div", { class: "k" }, k), el("div", { class: `v ${c}` }, v, sub ? el("small", {}, sub) : null));
const tag = (text, kind = "") => el("span", { class: `tag ${kind}` }, text);
const tableOf = (cols, rows, empty, extra = []) => el("table", { class: "grid book-table" },
  el("tr", {}, ...cols.map(([h, left]) => el("th", { class: left ? "l" : "" }, h))),
  ...(rows.length ? [...rows, ...extra] : [el("tr", {}, el("td", { class: "l muted", colspan: cols.length, style: "padding:18px 14px" }, empty))]));
const actsCell = (btns) => el("td", { class: "row-acts" }, el("span", { class: "hover-acts" }, ...btns.filter(Boolean)));
const bookHead = (title, ...buttons) => el("div", { class: "panel-head" }, el("h3", {}, title),
  el("span", { class: "muted", style: "font-size:12px" }, mode.order_mode === "paper" ? "paper trading" : `from ${mode.broker}`),
  el("div", { class: "spacer" }), ...buttons);
const pctOf = (v) => (v == null || !Number.isFinite(v) ? "-" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`);
const isOpen = (o) => ["OPEN", "TRIGGER PENDING", "PENDING"].includes(String(o.status).toUpperCase());

export async function refreshOrders() {
  try { orders = await api("/api/orders"); } catch (e) { bookError("ord", e.message); return; }
  paintOrders();
}

function orderActions(o, tok) {
  return [
    ...(tok ? rowButtons(tok, { product: o.product }) : []),
    isOpen(o) ? el("button", { class: "act w", title: "Cancel order", onclick: (e) => { e.stopPropagation(); cancel(o.id); } }, "Cancel") : null,
    tok ? algoButton(withInst(tok, (i) => addToAlgo(i, { side: o.side, qty: o.qty }))) : null,
    tok ? basketButton(withInst(tok, async (i) => addToBasket([await basketItem(i, o.side, o.qty, { product: o.product, order_type: o.order_type,
      price: o.price || 0, trigger_price: o.trigger_price || 0 })], `${o.side} ${o.symbol}`))) : null,
  ];
}

function paintOrders() {
  ordCells = new Map();
  if (showWide("ord", isWide("ord"))) { paintOrdersWide(); return; }
  const tools = document.getElementById("ord-tools"), body = document.getElementById("ord-body");
  const open = isOpen;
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
    return sideRow(tok, o.symbol, sub, el("div", { class: "ltp num", title: o.avg_price ? "Average fill price" : "Order price" }, price), status,
      orderActions(o, tok));
  }));
}

function paintOrdersWide() {
  const open = orders.filter(isOpen), done = orders.filter((o) => !isOpen(o));
  const count = (s) => orders.filter((o) => String(o.status).toUpperCase().startsWith(s)).length;
  const rejected = count("REJECTED");
  const time = (o) => el("td", { class: "l muted num" }, String(o.time).slice(11, 19) || o.time);
  const side = (o) => el("td", { class: "l" }, tag(o.side, o.side === "BUY" ? "buy" : "sell"));
  const sym = (o) => el("td", { class: "l" }, o.symbol, o.exchange ? el("span", { class: "muted exch" }, o.exchange) : null);
  const status = (o) => el("td", { class: "l", title: o.message || "" }, el("span", { class: `status ${String(o.status).split(" ")[0]}` }, o.status));
  const qty = (o) => el("td", { class: "num" }, `${int(o.filled_qty)} / ${int(o.qty)}`);
  const openRows = open.map((o) => {
    const tok = Number(o.token) || 0;
    const ltp = el("td", { class: "num" }, "-");
    if (tok) { if (!ordCells.has(tok)) ordCells.set(tok, []); ordCells.get(tok).push(ltp); }
    return el("tr", {}, time(o), side(o), sym(o), el("td", { class: "l" }, tag(o.product)), qty(o),
      el("td", { class: "num" }, o.price ? px(o.price) : "MKT"), el("td", { class: "num" }, o.trigger_price ? px(o.trigger_price) : "-"), ltp,
      el("td", { class: "l" }, o.order_type), status(o), actsCell(orderActions(o, Number(o.token) || 0)));
  });
  const doneRows = done.map((o) => el("tr", {}, time(o), side(o), sym(o), el("td", { class: "l" }, tag(o.product)), qty(o),
    el("td", { class: "num" }, o.avg_price ? px(o.avg_price) : o.price ? px(o.price) : "-"), el("td", { class: "l" }, o.order_type), status(o),
    actsCell(orderActions(o, Number(o.token) || 0))));
  document.getElementById("ord-wide").replaceChildren(
    el("div", { class: "hold-sum" },
      stat("Orders", String(orders.length)),
      stat("Open", String(open.length), open.length ? "warn" : ""),
      stat("Completed", String(count("COMPLETE"))),
      stat("Cancelled", String(count("CANCELLED"))),
      stat("Rejected", String(rejected), rejected ? "down" : "")),
    bookHead("Orders", el("button", { class: "btn small", onclick: refreshOrders }, "Refresh")),
    el("div", { class: "scroll" },
      el("div", { class: "book-sub" }, `Open orders (${open.length})`),
      tableOf([["Time", 1], ["Type", 1], ["Instrument", 1], ["Product", 1], ["Qty"], ["Price"], ["Trigger"], ["LTP"], ["Order type", 1], ["Status", 1], [""]],
        openRows, "No open orders"),
      el("div", { class: "book-sub" }, `Executed orders (${done.length})`),
      tableOf([["Time", 1], ["Type", 1], ["Instrument", 1], ["Product", 1], ["Qty"], ["Avg price"], ["Order type", 1], ["Status", 1], [""]],
        doneRows, "No executed orders")));
  Feed.subscribe([...ordCells.keys()]);
  for (const [tok, tds] of ordCells) { const t = Feed.get(tok); if (t) for (const td of tds) td.textContent = px(t.ltp); }
}

async function cancel(id) {
  try { await api(`/api/orders/${id}`, { method: "DELETE" }); toast("Order cancelled", "ok"); refreshOrders(); } catch (e) { toast(e.message, "err"); }
}

export async function refreshPositions() {
  try { positions = await api("/api/positions"); } catch (e) { bookError("pos", e.message); return; }
  paintPositions();
}

// positions with an exit in flight, or sent and not yet refreshed: their Exit button stays off
const exiting = new Set();
const posKey = (p) => `${p.token}:${String(p.product || "").toUpperCase()}`;

function positionActions(p, tok) {
  return [
    ...(tok ? rowButtons(tok, { product: p.product }) : []),
    p.qty ? el("button", { class: "act w", title: "Exit at market: the open quantity as the broker has it now", disabled: exiting.has(posKey(p)),
      onclick: (e) => { e.stopPropagation(); exit(p); } }, exiting.has(posKey(p)) ? "Exiting…" : "Exit") : null,
    tok && p.qty ? algoButton(withInst(tok, (i) => addToAlgo(i, { held: true, qty: p.qty, avg_price: p.avg_price }))) : null,
    tok && p.qty ? basketButton(withInst(tok, async (i) => addToBasket([await basketItem(i, p.qty > 0 ? "BUY" : "SELL", Math.abs(p.qty), { product: p.product })],
      `${p.qty > 0 ? "BUY" : "SELL"} ${int(Math.abs(p.qty))} ${p.symbol}`))) : null,
  ];
}

function paintPositions() {
  posCells = new Map();
  if (showWide("pos", isWide("pos"))) { paintPositionsWide(); return; }
  const tools = document.getElementById("pos-tools"), body = document.getElementById("pos-body");
  const total = el("span", { class: "num", id: "pos-pnl" });
  tools.replaceChildren(el("span", {}, `${positions.filter((p) => p.qty).length} open`), total, el("span", { class: "spacer" }),
    mode.order_mode === "paper" ? el("button", { class: "btn small", onclick: resetPaper }, "Reset paper") : null,
    el("button", { class: "btn small", onclick: refreshPositions }, "Refresh"));
  if (!positions.length) { body.replaceChildren(el("div", { class: "empty" }, "No positions")); paintTotal(); return; }
  const toks = [];
  body.replaceChildren(...positions.map((p) => {
    const ltp = el("div", { class: "ltp num" }, px(p.ltp));
    const pnl = el("div", { class: `chg num ${cls(p.pnl)}` }, signed(p.pnl));
    const tok = Number(p.token) || 0;
    if (tok) { posCells.set(tok, { p, ltp, pnl, pnlClass: "chg num" }); toks.push(tok); }
    const sub = el("span", {}, el("span", { class: cls(p.qty) }, p.qty ? `${p.qty > 0 ? "+" : ""}${int(p.qty)}` : "closed"), ` @ ${px(p.avg_price)} · ${p.product}`);
    return sideRow(tok, p.symbol, sub, ltp, pnl, positionActions(p, tok));
  }));
  Feed.subscribe(toks);
  paintTotal();
}

// change of the LTP against the average price (open positions): rupees and %
function paintChg(c) {
  const p = c.p;
  const d = p.qty && p.avg_price ? p.ltp - p.avg_price : null;
  const v = d == null ? null : (d / p.avg_price) * 100;
  if (c.chgAbs) {
    c.chgAbs.textContent = signedPx(d, px);
    c.chgAbs.className = `num ${d == null ? "muted" : cls(d)}`;
  }
  if (c.chg) {
    c.chg.textContent = pctOf(v);
    c.chg.className = `num ${v == null ? "muted" : cls(v)}`;
  }
}

const POS_OPTS = [
  { k: "product", label: "Product", on: true },
  { k: "avg", label: "Avg price", on: true },
  { k: "ltp", label: "LTP", on: true },
  { k: "pnl", label: "P&L", on: true },
  { k: "chg", label: "Change (from avg)", on: true },
  { k: "chg_pct", label: "Change % (from avg)", on: true },
];
let posShown = getShown("positions", POS_OPTS);

function paintPositionsWide() {
  const toks = [];
  const sorted = [...positions].sort((a, b) => (b.qty ? 1 : 0) - (a.qty ? 1 : 0));  // open first
  const rows = sorted.map((p) => {
    const tok = Number(p.token) || 0;
    const ltp = el("td", { class: "num" }, px(p.ltp));
    const pnl = el("td", { class: `num ${cls(p.pnl)}` }, signed(p.pnl));
    const c = { p, ltp, pnl, chgAbs: posShown.chg ? el("td") : null, chg: posShown.chg_pct ? el("td") : null, pnlClass: "num" };
    paintChg(c);
    if (tok) { posCells.set(tok, c); toks.push(tok); }
    return el("tr", { class: p.qty ? "" : "closed" },
      el("td", { class: "l" }, p.symbol, p.exchange ? el("span", { class: "muted exch" }, p.exchange) : null),
      posShown.product ? el("td", { class: "l" }, tag(p.product)) : null,
      el("td", { class: `num ${cls(p.qty)}` }, p.qty ? `${p.qty > 0 ? "+" : ""}${int(p.qty)}` : "0"),
      posShown.avg ? el("td", { class: "num" }, p.qty ? px(p.avg_price) : "-") : null,
      posShown.ltp ? ltp : null, posShown.pnl ? pnl : null, c.chgAbs, c.chg,
      actsCell(positionActions(p, tok)));
  });
  const before = 2 + ["product", "avg", "ltp"].filter((k) => posShown[k]).length;  // columns left of P&L
  const after = 1 + ["chg", "chg_pct"].filter((k) => posShown[k]).length;
  const totalRow = el("tr", { class: "total" }, el("td", { class: "l", colspan: before }, "Total"),
    posShown.pnl ? el("td", { class: "num", id: "pos-total" }) : null, el("td", { colspan: after }));
  document.getElementById("pos-wide").replaceChildren(
    el("div", { class: "hold-sum", id: "pos-sum" }),
    bookHead("Positions",
      showButton("positions", POS_OPTS, (v) => { posShown = v; paintPositions(); }),
      mode.order_mode === "paper" ? el("button", { class: "btn small", onclick: resetPaper }, "Reset paper") : null,
      el("button", { class: "btn small", onclick: refreshPositions }, "Refresh")),
    el("div", { class: "scroll" }, tableOf([["Instrument", 1], ["Product", 1, "product"], ["Qty"], ["Avg price", 0, "avg"], ["LTP", 0, "ltp"], ["P&L", 0, "pnl"],
      ["Chg", 0, "chg"], ["Chg %", 0, "chg_pct"], [""]].filter(([, , k]) => !k || posShown[k]),
      rows, "No positions", [totalRow])));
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
  const total = positions.reduce((a, p) => a + (p.pnl || 0), 0);
  const n = document.getElementById("pos-pnl");  // left: in the tools line
  if (n) {
    n.textContent = positions.length ? `P&L ${signed(total)}` : "";
    n.className = `num ${cls(total)}`;
  }
  const t = document.getElementById("pos-total");  // right: total row and summary
  if (t) { t.textContent = signed(total); t.className = `num ${cls(total)}`; }
  const box = document.getElementById("pos-sum");
  if (!box) return;
  if (!positions.length) { box.replaceChildren(); box.style.display = "none"; return; }
  box.style.display = "";
  const open = positions.filter((p) => p.qty).length;
  const paper = positions.some((p) => p.realised !== undefined);
  const realised = positions.reduce((a, p) => a + (p.realised || 0), 0);
  box.replaceChildren(
    stat("Total P&L", signed(total), cls(total)),
    ...(paper ? [stat("Realised", signed(realised), cls(realised)), stat("Unrealised", signed(total - realised), cls(total - realised))] : []),
    stat("Open positions", String(open)),
    stat("Closed", String(positions.length - open)));
}

// The server reads the position fresh and closes exactly what is open now (not the quantity last painted here)
async function exit(p) {
  const key = posKey(p);
  if (exiting.has(key)) return;
  if (!confirm(`Exit ${p.symbol} ${p.product} at market?\n\nCloses the whole open quantity as the broker has it now (last shown ${p.qty > 0 ? "+" : ""}${int(p.qty)}).`)) return;
  if (exiting.has(key)) return;
  exiting.add(key); paintPositions();
  try {
    const r = await api("/api/positions/exit", { method: "POST", body: { token: Number(p.token), product: p.product } });
    toast(`Exit: ${r.side} ${int(r.qty)} ${p.symbol} ${r.product} · #${(r.order_ids || [r.order_id]).join(", #")}`, "ok");
    if (r.open_orders?.length) toast(`${p.symbol}: ${r.open_orders.length} other open order(s) on it are left as they are`, "err");
  } catch (e) { toast(e.message, "err"); }
  await Promise.all([refreshOrders(), refreshPositions()]);  // the button comes back once the positions are fresh
  exiting.delete(key); paintPositions();
}

export function refreshAll() { refreshOrders(); refreshPositions(); }

export function initOrders() {
  Feed.onEvent((ev) => { if (ev.type === "orders") refreshAll(); });
  // moved to the other side: re-render in that side's style
  let wide = { pos: null, ord: null };
  window.addEventListener("tablayout", () => {
    if (isWide("pos") !== wide.pos) { wide.pos = isWide("pos"); paintPositions(); }
    if (isWide("ord") !== wide.ord) { wide.ord = isWide("ord"); paintOrders(); }
  });
  Feed.onTicks((batch) => {
    let touched = false;
    for (const t of batch) {
      const oc = ordCells.get(t.token);
      if (oc && t.ltp != null) for (const td of oc) td.textContent = px(t.ltp);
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
      c.pnl.className = `${c.pnlClass} ${cls(p.pnl)}`;
      if (c.chg || c.chgAbs) paintChg(c);
      touched = true;
    }
    if (touched) paintTotal();
  });
  refreshAll();
}

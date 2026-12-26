// Baskets: named lists of orders placed together. Filled from the order ticket, the Strategy Builder and Algos;
// edited and executed in the Baskets tab; an algo rule can execute one.
import { api, Feed, ltpLimit } from "./api.js";
import { px, int, el, toast, instLabel, isWhole, isLotQty, pxProblem, orderPxProblem } from "./fmt.js";
import { getOrderMode } from "./orders.js";

const B = { list: [], sel: null, form: null, dirty: false, loaded: false, searchQ: "", busy: false };
const TYPES = ["MARKET", "LIMIT", "SL", "SL-M"];

export async function loadBaskets() {
  try { B.list = await api("/api/baskets"); B.loaded = true; } catch (e) { toast(`Baskets: ${e.message}`, "err"); }
  return B.list;
}
export const getBaskets = () => B.list;
// the Baskets tab has unsaved edits to this basket
export const basketDirty = (id) => B.dirty && B.form?.id === id;
// save them before something else (an algo) uses the basket; false if they couldn't be saved
export const saveBasketEdits = async (id) => (basketDirty(id) ? save(true) : true);

// ---------------------------------------------------------------- margin (from Kite)
const rupees = (v) => `₹${px(v)}`;
const bodyOf = (it) => ({ token: Number(it.token ?? it.instrument?.token), side: it.side, qty: Number(it.qty) || 0, product: it.product,
  order_type: it.order_type, price: Number(it.price) || 0, trigger_price: Number(it.trigger_price) || 0 });

// Kite's margin for orders placed together: {initial, final, charges, live, available, segment} or {error}
export async function marginFor(items) {
  try { return await api("/api/margin", { method: "POST", body: { orders: items.map(bodyOf) } }); }
  catch (e) { return { error: e.message }; }
}
export const marginShort = (m) => (m && !m.error && m.available != null && m.final > m.available ? m.final - m.available : 0);

// one line for a confirmation dialog
export function marginText(m) {
  if (!m || m.error) return `Margin: unknown (${m?.error || "not checked"})`;
  const short = marginShort(m);
  return `Margin: ${rupees(m.final)}` + (m.initial > m.final + 1 ? ` (${rupees(m.initial)} without hedge benefit)` : "") +
    (m.available != null ? `, available ${rupees(m.available)}` : m.live ? "" : " (paper: funds not checked)") +
    (short ? `\n⚠ NOT ENOUGH MARGIN: short by ${rupees(short)}` : "");
}

// the margin line (Baskets tab, Strategy Builder); m null = checking
export function paintMargin(m, box = document.getElementById("bk-margin")) {
  if (!box) return;
  if (!m) { box.replaceChildren(el("span", { class: "muted" }, "Margin: checking…")); return; }
  if (m.error) { box.replaceChildren(el("span", { class: "muted" }, `Margin: ${m.error}`)); return; }
  const short = marginShort(m);
  box.replaceChildren(...[
    el("span", {}, "Margin ", el("b", {}, rupees(m.final))),
    m.initial > m.final + 1 ? el("span", { class: "muted" }, `${rupees(m.initial)} without hedge benefit`) : null,
    m.charges ? el("span", { class: "muted" }, `charges ${rupees(m.charges)}`) : null,
    m.available != null ? el("span", {}, `available ${rupees(m.available)}`)
      : el("span", { class: "muted" }, m.live ? "mixed segments: funds not compared" : "paper desk: positions and funds not counted"),
    short ? el("span", { class: "down" }, `not enough margin: short by ${rupees(short)}`) : null].filter(Boolean));
}

let marginTimer = null, marginSeq = 0;
function refreshMargin(delay = 600) {
  clearTimeout(marginTimer);
  const f = B.form;
  if (!f || !f.items.length) { const box = document.getElementById("bk-margin"); if (box) box.replaceChildren(); return; }
  paintMargin(null);
  marginTimer = setTimeout(async () => {
    const seq = ++marginSeq;
    const m = await marginFor(f.items);
    if (seq === marginSeq && B.form === f) paintMargin(m);
  }, delay);
}

// ---------------------------------------------------------------- placing
export const TOGETHER = "Hedges go first; sells wait until the buys fill. If an order fails 3 times or a buy doesn't fill in time, all are cancelled and what filled is reversed at market.";

// send orders together; a note stays up until the server has settled them
export async function sendTogether(path, opts, what) {
  const note = el("div", { class: "toast" }, `${what}: sending the orders…`);
  document.getElementById("toasts").append(note);
  try { return await api(path, { method: "POST", ...opts }); } finally { note.remove(); }
}

const OUTCOME = { filled: "FILLED", "partly filled": "PARTLY FILLED", waiting: "PLACED, not filled yet", failed: "FAILED", cancelled: "CANCELLED",
  reversed: "FILLED, THEN REVERSED", "partly reversed": "PARTLY REVERSED", open: "STILL OPEN", unknown: "UNKNOWN, check Orders", "not sent": "NOT SENT" };
// what placing a basket did: a toast when every order went in, else a dialog with each order's outcome
export function showBasketResult(res, what) {
  const n = res.results.length, count = (s) => res.results.filter((r) => r.status === s).length;
  if (res.outcome === "placed" && count("filled") + count("waiting") === n) {
    toast(`${what}: ${n} order(s) placed` + (count("waiting") ? `, ${count("waiting")} not filled yet` : ", all filled"), "ok");
    return;
  }
  const head = res.outcome === "stuck" ? `${what}: FAILED, and not everything could be taken back. Check Orders and Positions`
    : res.outcome === "undone" ? `${what}: taken back` : `${what}: not every order went in`;
  const lines = res.results.map((r) => `${r.side} ${int(r.qty)} ${r.symbol}: ${OUTCOME[r.status] || r.status}` +
    (r.avg_price ? ` @ ${px(r.avg_price)}` : "") + (r.reversed ? ` → ${px(r.reversed_price)}` : "") + (r.error ? ` · ${r.error}` : ""));
  toast(head, "err");
  alert(`${head}${res.why ? `\n${res.why}` : ""}\n\n${lines.join("\n")}`);
}
// a basket refused before anything was sent lists every problem: shown in a dialog, the rest as a toast
export const showBasketError = (e) => (e.message.startsWith("Nothing sent") ? alert(e.message) : toast(e.message, "err"));

// ---------------------------------------------------------------- adding from elsewhere
// Ask which basket (or a new one), then add the orders: [{token, side, qty, product, order_type, price, trigger_price}].
export async function addToBasket(items, what = "") {
  if (!items.length) { toast("Nothing to add", "err"); return false; }
  const pick = await chooseBasket(`Add ${what || `${items.length} order(s)`} to basket`);
  if (!pick) return false;
  try {
    const b = pick.id
      ? await api(`/api/baskets/${pick.id}/items`, { method: "POST", body: { items } })
      : await api("/api/baskets", { method: "POST", body: { name: pick.name, items } });
    localStorage.setItem("bk-last", b.id);
    upsert(b);
    if (B.sel === b.id && !B.dirty) { B.form = toForm(b); renderDetail(); }
    renderList();
    toast(`Added to basket "${b.name}" (${b.items.length} order(s))`, "ok");
    return true;
  } catch (e) { toast(e.message, "err"); return false; }
}

// a small dialog: existing baskets (last used first), or a new one by name. Resolves {id} / {name} / null.
function chooseBasket(title) {
  return new Promise(async (resolve) => {
    if (!B.loaded) await loadBaskets();
    const last = localStorage.getItem("bk-last");
    const list = [...B.list].sort((a, b) => (b.id === last) - (a.id === last));
    const name = el("input", { class: "field", placeholder: "New basket name", value: `Basket ${B.list.length + 1}` });
    const done = (v) => { bg.remove(); resolve(v); };
    const create = () => done({ name: name.value.trim() || `Basket ${B.list.length + 1}` });
    name.addEventListener("keydown", (e) => { if (e.key === "Enter") create(); });
    const bg = el("div", { class: "modal-bg", onclick: (e) => { if (e.target === bg) done(null); } },
      el("div", { class: "modal" },
        el("div", { class: "mh", style: "background:var(--panel-3)" }, el("span", { class: "sym" }, title)),
        el("div", { class: "mb" },
          el("div", { style: "display:flex; gap:8px" }, name, el("button", { class: "btn primary", onclick: create }, "New basket")),
          list.length ? el("div", { class: "muted", style: "font-size:11px" }, "or add to") : null,
          list.length ? el("div", { class: "bk-pick" }, ...list.map((b) => el("button", { class: "btn", onclick: () => done({ id: b.id }) },
            el("span", {}, b.name), el("span", { class: "muted" }, `${b.items.length} order(s)`)))) : null),
        el("div", { class: "mf" }, el("span", { class: "spacer" }), el("button", { class: "btn", onclick: () => done(null) }, "Cancel"))));
    document.body.append(bg);
    name.focus(); name.select();
  });
}

// ---------------------------------------------------------------- the Baskets tab
export async function initBaskets() {
  document.getElementById("bk-new").addEventListener("click", newBasket);
  Feed.onTicks((batch) => { if (B.form && batch.some((t) => B.form.items.some((i) => i.token === t.token))) paintLtp(); });
  await loadBaskets();
  renderList();
  if (B.list.length) select(B.list[0].id); else renderEmpty();
}

export async function refreshBaskets() {
  if (B.dirty) return;
  await loadBaskets();
  if (B.sel && !B.list.some((b) => b.id === B.sel)) B.sel = null;
  renderList();
  if (B.sel) select(B.sel); else if (B.list.length) select(B.list[0].id); else renderEmpty();
}

const current = () => B.list.find((b) => b.id === B.sel);
function upsert(b) { const i = B.list.findIndex((x) => x.id === b.id); if (i >= 0) B.list[i] = b; else B.list.push(b); }
const toForm = (b) => ({
  id: b.id, name: b.name,
  items: b.items.filter((it) => it.instrument).map((it) => ({ ...it, token: it.instrument.token, inst: it.instrument })),
  missing: b.items.filter((it) => !it.instrument).map((it) => it.key),
});

function renderEmpty() {
  document.getElementById("bk-detail").replaceChildren(el("div", { class: "empty", style: "padding:60px" },
    "No baskets. Add orders from the order ticket (Add to basket), the Strategy Builder or Algos, or click “+ New basket”."));
}

function renderList() {
  const box = document.getElementById("bk-list");
  if (!box) return;
  document.getElementById("bk-summary").textContent = B.list.length ? `${B.list.length} basket(s) · orders: ${getOrderMode().toUpperCase()}` : "";
  if (!B.list.length) { box.replaceChildren(el("div", { class: "empty" }, "No baskets")); return; }
  box.replaceChildren(...B.list.map((b) => el("div", { class: `algo-card ${b.id === B.sel ? "sel" : ""}`, onclick: () => select(b.id) },
    el("div", { class: "row" }, el("span", { class: "nm" }, b.name)),
    el("div", { class: "row" }, el("span", { class: "sub" }, `${b.items.length} order(s)` +
      (b.items.length ? ` · ${b.items.filter((i) => i.side === "BUY").length} buy, ${b.items.filter((i) => i.side === "SELL").length} sell` : ""))))));
}

function select(id) {
  if (B.dirty && id !== B.sel && !confirm("Discard unsaved changes?")) return;
  B.sel = id; B.dirty = false;
  const b = current();
  B.form = b ? toForm(b) : null;
  renderList();
  if (B.form) renderDetail(); else renderEmpty();
}

async function newBasket() {
  if (B.dirty && !confirm("Discard unsaved changes?")) return;
  try {
    const b = await api("/api/baskets", { method: "POST", body: { name: `Basket ${B.list.length + 1}`, items: [] } });
    upsert(b); B.dirty = false; select(b.id);
  } catch (e) { toast(e.message, "err"); }
}

const touch = () => { B.dirty = true; const s = document.getElementById("bk-save"); if (s) s.disabled = false; refreshMargin(); paintProblems(); };
const itemBody = (it) => ({ token: it.token, side: it.side, qty: Number(it.qty), product: it.product, order_type: it.order_type,
  price: Number(it.price) || 0, trigger_price: Number(it.trigger_price) || 0 });

// Boxes as typed, checked as the server checks them; a bad one blocks Save and Execute (never rounded).
function itemProblem(it) {
  const lot = it.inst.lot_size || 1;
  if (it.lotsBad != null) return "lots must be a whole number, 1 or more";
  if (!isLotQty(it.qty, lot)) return `qty must be a positive multiple of the lot size (${lot})`;
  return orderPxProblem(it, it.inst.tick_size);
}
const problems = (f) => f.items.flatMap((it, i) => { const p = itemProblem(it); return p ? [`${i + 1}. ${it.side} ${it.inst.symbol}: ${p}`] : []; });
function paintProblems() {
  const box = document.getElementById("bk-block"), bad = B.form ? problems(B.form) : [];
  if (!box) return;
  box.hidden = !bad.length;
  box.replaceChildren(...(bad.length ? [el("b", {}, "Correct before Save / Execute: "), ...bad.flatMap((b, i) => [i ? el("br") : "", b])] : []));
}

// One click at a time (Save, Execute): a second click while the first is still going does nothing, and the
// basket can't be edited meanwhile, so what the confirmation lists is what is sent.
async function guarded(fn) {
  if (B.busy) return;
  B.busy = true;
  const box = document.getElementById("bk-detail");
  if (box) box.inert = true;
  try { return await fn(); } finally { B.busy = false; if (box) box.inert = false; }
}

async function save(quiet = false) {
  const f = B.form;
  const bad = problems(f);
  if (bad.length) { toast(`Not saved: correct ${bad.join("; ")}`, "err"); paintProblems(); return false; }
  try {
    const b = await api(`/api/baskets/${f.id}`, { method: "PUT", body: { name: f.name, items: f.items.map(itemBody) } });
    upsert(b); B.dirty = false; B.form = toForm(b);
    renderList(); renderDetail();
    if (!quiet) toast("Saved", "ok");
    return true;
  } catch (e) { toast(e.message, "err"); return false; }
}

async function execute() {
  if (B.dirty && !(await save(true))) return;
  const f = B.form;
  if (!f.items.length) { toast("The basket is empty", "err"); return; }
  const bad = problems(f);
  if (bad.length) { toast(`Not executed: correct ${bad.join("; ")}`, "err"); return; }
  const snap = JSON.stringify(current()?.items || []);
  const mode = getOrderMode();
  const where = mode === "live" ? "REAL orders through Kite" : mode === "paper" ? "paper (simulated) orders" : "orders (live orders are locked, so they will be refused)";
  const lines = [...f.items].sort((a, b) => (a.side !== "BUY") - (b.side !== "BUY")).map((it) => `  ${it.side} ${int(it.qty)} ${it.inst.symbol} · ${priceText(it)}${ltpText(it)} · ${it.product}`);
  const m = await marginFor(f.items);
  paintMargin(m);
  if (!confirm(`Execute basket "${f.name}"?\n\n${lines.join("\n")}\n\n${marginText(m)}\n\n${TOGETHER}\n\nUsing ${where}.`)) return;
  // the server executes the saved basket: one changed meanwhile (orders added from elsewhere) isn't what was confirmed
  if (B.sel !== f.id || B.dirty || JSON.stringify(current()?.items || []) !== snap) { toast("Basket changed while confirming: not executed. Press Execute again.", "err"); return; }
  try {
    showBasketResult(await sendTogether(`/api/baskets/${f.id}/execute`, {}, `Basket "${f.name}"`), `Basket "${f.name}"`);
  } catch (e) { showBasketError(e); }
}

// a LIMIT / SL price is shown beside the last price
const ltpText = (it) => (["LIMIT", "SL"].includes(it.order_type) ? ` (LTP ${Feed.get(it.token)?.ltp != null ? px(Feed.get(it.token).ltp) : "-"})` : "");
const priceText = (it) => it.order_type === "MARKET" ? "MKT" : it.order_type === "LIMIT" ? `LMT ${px(it.price)}`
  : it.order_type === "SL" ? `SL ${px(it.price)} trg ${px(it.trigger_price)}` : `SL-M trg ${px(it.trigger_price)}`;

function renderDetail() {
  const f = B.form, box = document.getElementById("bk-detail");
  const name = el("input", { class: "nm", value: f.name, oninput: (e) => { f.name = e.target.value; touch(); } });
  const head = el("div", { class: "ad-head" }, name, el("span", { class: "spacer" }),
    el("button", { class: "btn small", id: "bk-save", disabled: !B.dirty, onclick: () => guarded(() => save()) }, "Save"),
    el("button", { class: "btn small primary", onclick: () => guarded(execute) }, "Execute"),
    el("button", { class: "btn small", onclick: remove }, "Delete"));
  const cols = ["Instrument", "Side", "Lots", "Qty", "Product", "Type", "Price", "Trigger", "LTP", ""];
  const rows = f.items.map((it, i) => itemRow(f, it, i));
  const sec = el("div", { class: "ad-sec" },
    el("h3", {}, "Orders", el("span", { class: "muted", style: "text-transform:none; letter-spacing:0; font-weight:400" }, f.items.length ? `${f.items.length} order(s)` : "")),
    f.missing.length ? el("div", { class: "block-warn" }, `Not listed any more (removed on Save): ${f.missing.join(", ")}`) : null,
    f.items.length ? el("table", { class: "grid legs2", id: "bk-items" },
      el("thead", {}, el("tr", {}, ...cols.map((h) => el("th", { class: ["Instrument", "Side", "Product", "Type"].includes(h) ? "l" : "" }, h)))),
      el("tbody", {}, ...rows)) : el("div", { class: "help" }, "No orders yet."),
    el("div", { class: "block-warn", id: "bk-block", hidden: true }),
    el("div", { class: "bk-margin", id: "bk-margin" }),
    el("div", { class: "help", style: "margin-top:8px" }, `Execute checks every order first and sends nothing if one is invalid. ${TOGETHER} Margin is Kite's, with the hedge benefit; on the live desk it counts your open positions.`),
    searchBox(f));
  box.replaceChildren(head, sec);
  paintProblems();
  Feed.subscribe(f.items.map((i) => i.token));
  paintLtp();
  refreshMargin(0);
}

function itemRow(f, it, i) {
  const lot = it.inst.lot_size || 1;
  const sel = (key, opts, after) => el("select", { onchange: (e) => { it[key] = e.target.value; touch(); if (after) after(); } },
    ...opts.map((o) => el("option", { selected: o === it[key] }, o)));
  const tick = it.inst.tick_size || 0.05;
  const num = (key, attrs = {}) => el("input", { type: "number", value: it[key] || "", ...attrs,
    class: `${attrs.class || ""} ${it[key] && pxProblem(it[key], tick) ? "bad" : ""}`, oninput: (e) => {
      it[key] = e.target.value; e.target.classList.toggle("bad", !!pxProblem(it[key], tick)); touch(); } });
  // lots and qty kept in step, as typed: a bad box turns red and blocks Save / Execute (never rounded)
  const lotsIn = el("input", { type: "number", min: "1", step: "1", class: it.lotsBad != null ? "bad" : "", value: it.lotsBad ?? (isLotQty(it.qty, lot) ? it.qty / lot : ""), oninput: (e) => {
    const ok = isWhole(e.target.value);
    lotsIn.classList.toggle("bad", !ok); qtyIn.classList.toggle("bad", !ok);
    it.lotsBad = ok ? null : e.target.value;
    if (ok) { it.qty = Number(e.target.value) * lot; qtyIn.value = it.qty; } else qtyIn.value = "";
    touch(); } });
  const qtyIn = el("input", { type: "number", class: `qty-in ${isLotQty(it.qty, lot) && it.lotsBad == null ? "" : "bad"}`, min: String(lot), step: String(lot), value: it.qty, oninput: (e) => {
    const ok = isLotQty(e.target.value, lot);
    it.qty = e.target.value; it.lotsBad = null;
    qtyIn.classList.toggle("bad", !ok); lotsIn.classList.toggle("bad", !ok);
    lotsIn.value = ok ? Number(e.target.value) / lot : "";
    touch(); } });
  const needPrice = ["LIMIT", "SL"].includes(it.order_type), needTrig = ["SL", "SL-M"].includes(it.order_type);
  const products = ["NSE", "BSE"].includes(it.inst.exchange) ? ["CNC", "MIS"] : ["NRML", "MIS"];
  if (!products.includes(it.product)) it.product = products[0];
  return el("tr", { dataset: { token: it.token } },
    el("td", { class: "l" }, instLabel(it.inst)),
    el("td", { class: "l" }, sel("side", ["BUY", "SELL"])),
    el("td", {}, lotsIn), el("td", { class: "num q" }, qtyIn),
    el("td", { class: "l" }, sel("product", products)),
    el("td", { class: "l" }, sel("order_type", TYPES, renderDetail)),
    el("td", {}, needPrice ? num("price", { step: tick, class: "w80" }) : el("span", { class: "muted" }, "-")),
    el("td", {}, needTrig ? num("trigger_price", { step: tick, class: "w80" }) : el("span", { class: "muted" }, "-")),
    el("td", { class: "num", "data-c": "ltp" }, "-"),
    el("td", {}, el("button", { class: "act", title: "Remove", onclick: () => { f.items.splice(i, 1); touch(); renderDetail(); } }, "×")));
}

function paintLtp() {
  for (const tr of document.querySelectorAll("#bk-items tbody tr")) {
    const t = Feed.get(Number(tr.dataset.token));
    tr.querySelector('[data-c="ltp"]').textContent = t ? px(t.ltp) : "-";
  }
}

// add instruments right here: search (strike / CE / PE / expiry like 5 JAN), then B or S
function searchBox(f) {
  const out = el("div", { class: "pl" });
  const q = el("input", { type: "text", class: "in", placeholder: "Add: NIFTY 26000 CE · SENSEX 5 JAN · RELIANCE", style: "flex:1", value: B.searchQ || "" });
  let t = null;
  const run = () => {
    B.searchQ = q.value;
    clearTimeout(t);
    t = setTimeout(async () => {
      if (!q.value.trim()) { out.replaceChildren(); return; }
      try {
        const res = (await api(`/api/search?q=${encodeURIComponent(q.value)}&limit=40&options=true`)).filter((i) => i.tradable);
        out.replaceChildren(...(res.length ? res.map((i) => el("div", { class: "pr", style: "grid-template-columns:1fr auto auto" },
          el("span", {}, instLabel(i)),
          el("button", { class: "act b", title: "Add as BUY", onclick: () => add(i, "BUY") }, "B"),
          el("button", { class: "act s", title: "Add as SELL", onclick: () => add(i, "SELL") }, "S"))) : [el("div", { class: "empty" }, "No match")]));
      } catch (e) { out.replaceChildren(el("div", { class: "empty" }, e.message)); }
    }, 150);
  };
  q.addEventListener("input", run);
  if (q.value) run();
  function add(i, side) {
    const it = { token: i.token, inst: i, side, qty: i.lot_size || 1, product: ["NSE", "BSE"].includes(i.exchange) ? "CNC" : "NRML",
      order_type: "LIMIT", price: 0, trigger_price: 0 };
    it.price = ltpLimit(i, side, (p) => {
      if (!p || Number(it.price) || B.form !== f || !f.items.includes(it)) return;
      it.price = p; touch(); renderDetail();
    });
    f.items.push(it);
    touch(); renderDetail();
  }
  return el("div", { class: "picker", style: "margin-top:12px" }, el("div", { class: "ph" }, q), out);
}

async function remove() {
  const f = B.form;
  if (!confirm(`Delete basket "${f.name}"?`)) return;
  try {
    await api(`/api/baskets/${f.id}`, { method: "DELETE" });
    B.list = B.list.filter((b) => b.id !== f.id); B.dirty = false; B.sel = null; B.form = null;
    renderList();
    if (B.list.length) select(B.list[0].id); else renderEmpty();
  } catch (e) { toast(e.message, "err"); }
}

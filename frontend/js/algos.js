// Algos: legs plus entry / exit rules (custom formulas, joined by AND or OR); the server monitors and acts on them.
// Alerts: the same rules and formulas in their own tab, but a TRUE rule only notifies (the server's "watch" mode, which
// never sends an order). Both tabs are a makePanel(): one editor and one list each, with ids al-* / at-*.
import { api, Feed, ltpLimit } from "./api.js";
import { px, int, cls, signed, el, toast, notifyFor, instLabel, expiryLabel, pick, isWhole, isLotQty, toTick, pxProblem, orderPxProblem } from "./fmt.js";
import { addToBasket, getBaskets, loadBaskets, marginFor, marginShort, basketDirty, saveBasketEdits, TOGETHER } from "./baskets.js";
import { argTexts, callAt, callIn, calls } from "./formula.js";
import { getOrderMode } from "./orders.js";
import { play, soundOn, setSoundOn } from "./sound.js";
import { showPanel } from "./layout.js";

const ACTIVE = ["waiting", "entering", "running", "exiting"];
const ORDER_TYPES = ["MARKET", "LIMIT", "SL", "SL-M"];
const needPrice = (t) => t === "LIMIT" || t === "SL", needTrig = (t) => t === "SL" || t === "SL-M";
// a leg's entry order type as short text: MKT, LMT 120.50, SL 120.50 trg 118, SL-M trg 118
const typeText = (l) => !l.order_type || l.order_type === "MARKET" ? "MKT" : l.order_type === "LIMIT" ? (Number(l.price) ? `LMT ${px(l.price)}` : "LMT at LTP")
  : l.order_type === "SL" ? `SL ${px(l.price)} trg ${px(l.trigger_price)}` : `SL-M trg ${px(l.trigger_price)}`;
// a leg as the server wants it: as typed (checkForm refuses a bad box first; nothing is rounded)
const legBody = (l) => ({ token: l.token, side: l.side, lots: Number(l.lots), held: !!l.held, order_type: l.order_type || "MARKET",
  price: l.atm ? 0 : Number(l.price) || 0, trigger_price: l.atm ? 0 : Number(l.trigger_price) || 0, atm: l.atm || null });
// an ATM leg: { name, kind, steps, expiry ("" nearest) }; its contract follows the underlying until entry
const atmKey = (x) => `${x.name}|${x.kind}|${x.steps}|${x.expiry}`;
const atmText = (x) => `${x.name} ATM${x.steps ? `${x.steps > 0 ? "+" : ""}${x.steps}` : ""} ${x.kind}`;
const legText = (l) => (l.atm ? atmText(l.atm) : l.symbol);
const LEG_REF = /\bLEG\(\s*(\d+)\s*\)/gi;

// what can be picked for a name (and an expiry's strikes), kept for the day
const picks = new Map();
function kept(url) {
  const key = `${new Date().toDateString()} ${url}`;
  if (!picks.has(key)) picks.set(key, api(url).catch((e) => { picks.delete(key); throw e; }));
  return picks.get(key);
}
const contracts = (name, expiry = "") => kept(`/api/contracts?name=${encodeURIComponent(name)}${expiry ? `&expiry=${expiry}` : ""}`);
const underlyings = () => kept("/api/underlyings");
const functions = () => kept("/api/expr/functions");
// Square off sets the entry / exit rules TRUE while an Enter algo checks them (as the server's force_options)
const forceOptions = (a) => {
  if (!a || a.mode !== "enter" || !["waiting", "running"].includes(a.state)) return [];
  return [...(a.state === "waiting" && a.entry_rules?.length ? ["entry"] : []), ...(a.rules?.length ? ["exit"] : [])];
};
// ... otherwise it exits at market: entering, or holding open legs (or left some open when it finished)
const canSquare = (a) => a && a.mode === "enter" && a.state !== "exiting" && (forceOptions(a).length > 0
  || a.state === "entering" || a.legs.some((l) => l.status === "open" || l.status === "left"));
// Start on a stopped algo with open legs that had entered resumes it (as the server's start): no entry orders
const sentAny = (ref) => (Array.isArray(ref) ? ref.length > 0 : !!ref);
const resumable = (a) => !!a && a.state === "stopped" && a.legs.some((l) => l.status === "open")
  && a.mode === "enter" && a.legs.some((l) => sentAny(l.entry_order) || sentAny(l.adjust_order));
const STATE_TEXT = { draft: "draft", waiting: "waiting", entering: "entering", running: "running", exiting: "exiting", stopped: "stopped", done: "done" };

// What an algo or alert did, as the server tagged it: a sound for each kind, and a message.
//   condition: a rule / entry condition was met -> chime, message, desktop notification
//   order / fill: an order was sent / filled   -> beep or ping, short message
//   error: an order failed or was refused       -> buzz, error message, desktop notification
function notify(ev) {
  const kind = ev.notify, msg = ev.entry.msg;
  if (!kind) return;
  play(kind);
  if (kind === "condition") toast([el("b", {}, ev.name), el("div", {}, msg)], "alert");
  else toast(`${ev.name}: ${msg}`, kind === "error" ? "err" : "ok");
  if ((kind === "condition" || kind === "error") && (document.hidden || !document.hasFocus()) && "Notification" in window && Notification.permission === "granted") {
    const ms = notifyFor(), n = new Notification(ev.name, { body: msg, requireInteraction: !ms });
    n.onclick = () => { window.focus(); n.close(); };
    if (ms) setTimeout(() => n.close(), ms);
  }
}
const askNotify = () => { if ("Notification" in window && Notification.permission === "default") return Notification.requestPermission(); };

// the Sound button, in both toolbars: one setting
function drawSound() {
  document.querySelectorAll(".snd-btn").forEach((b) => { b.textContent = soundOn() ? "🔔 Sound on" : "🔕 Sound off"; b.classList.toggle("off", !soundOn()); });
}

let algos = null, alerts = null;

export async function initAlgos() {
  let desk = null;
  try { desk = (await api("/api/status")).desk; } catch { /* events then aren't filtered */ }
  algos = makePanel(false); alerts = makePanel(true);
  Feed.onEvent((ev) => {
    if (ev.desk && desk && ev.desk !== desk) return;  // the other desk's (paper vs live)
    if (ev.type === "algos") { algos.update(ev.algos); alerts.update(ev.algos); }
    else if (ev.type === "algo_log") notify(ev);
  });
  document.querySelectorAll(".snd-btn").forEach((b) => b.addEventListener("click", () => { setSoundOn(!soundOn()); drawSound(); if (soundOn()) play("condition", true); }));
  drawSound();
  await loadBaskets();  // for rules that execute a basket
  await Promise.all([algos.init(), alerts.init()]);
}

// From the sidebar (watchlist, positions, orders): add an instrument as a leg of the algo being edited. An index can't
// be traded: it goes to the alert being edited.
export const addToAlgo = (inst, leg = {}) => (inst.tradable ? algos : alerts)?.add(inst, leg);

function makePanel(isAlerts) {
  const A = { list: [], sel: null, form: null, dirty: false, picker: null, busy: false };
  const P = isAlerts ? "at" : "al";
  const $ = (id) => document.getElementById(`${P}-${id}`);
  const MODE = isAlerts ? "watch" : "enter", noun = isAlerts ? "alert" : "algo", Noun = isAlerts ? "Alert" : "Algo", tab = isAlerts ? "Alerts" : "Algos";
  const mine = (list) => list.filter((a) => (a.mode === "watch") === isAlerts);
  const stateText = (a) => (a.sending ? "sending orders" : isAlerts && a.state === "running" ? "active" : STATE_TEXT[a.state] || a.state);

  async function init() {
    $("new").addEventListener("click", newAlgo);
    Feed.onTicks((batch) => {
      if (A.form && batch.some((t) => A.form.legs.some((l) => Number(l.token) === t.token))) paintDraftLegs();
    });
    // the list: a column on the left (side) or a row of tabs above the editor (top); remembered
    const layout = $("layout");
    const setLayout = (l) => {
      localStorage.setItem(`${P}-layout`, l);
      $("list").parentElement.classList.toggle("top", l === "top");
      layout.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.l === l));
    };
    layout.addEventListener("click", (e) => { if (e.target.dataset.l) setLayout(e.target.dataset.l); });
    setLayout(localStorage.getItem(`${P}-layout`) === "top" ? "top" : "side");
    try { A.list = mine(await api("/api/algos")); } catch (e) { toast(`${tab}: ${e.message}`, "err"); }
    renderList();
    if (A.list.length) select(A.list[0].id); else renderEmpty();
  }

  const update = (list) => { A.list = mine(list); renderList(); patchLive(); };

  const current = () => A.list.find((a) => a.id === A.sel);
  const legsEditable = (a) => !a || (["draft", "done", "stopped"].includes(a.state) && !a.legs.some((l) => l.status === "open"));
  // type and product: fixed while it runs or holds legs (its exits go by them)
  const typeLocked = (a) => !!a && (ACTIVE.includes(a.state) || a.legs.some((l) => ["open", "entering", "exiting"].includes(l.status)));
  // of a contract's position rows (one per product): the one in this product, else the largest (as the server adopts)
  const pickRow = (rows, product) => rows.find((p) => String(p.product || "").toUpperCase() === product)
    || rows.reduce((m, p) => (Math.abs(p.qty) > Math.abs(m.qty) ? p : m));

  function renderEmpty() {
    $("detail").replaceChildren(el("div", { class: "empty", style: "padding:60px" },
      `No ${noun}s yet. Click “+ New ${noun}”.`));
  }

  // ---------------------------------------------------------------- list
  function renderList() {
    const box = $("list");
    const active = A.list.filter((a) => ACTIVE.includes(a.state));
    $("summary").textContent = A.list.length ? `${active.length} active · ${A.list.length} total${isAlerts ? "" : ` · orders: ${getOrderMode().toUpperCase()}`}` : "";
    if (!A.list.length && !A.form) { box.replaceChildren(el("div", { class: "empty" }, `No ${noun}s`)); return; }
    const cards = A.list.map((a) => {
      const open = a.legs.filter((l) => l.status === "open").length;
      const sub = a.state === "waiting" ? entryText(a) : a.state === "done" ? (a.exit_reason || "finished") :
        isAlerts ? `${a.rules.length} rule(s)${a.rules.some((r) => r.fired) ? ` · notified ${a.rules.reduce((n, r) => n + r.fired, 0)}` : ""}` :
        `Trading ${a.legs.length} leg(s)${open && open !== a.legs.length ? ` · ${open} open` : ""}`;
      const showPnl = !["draft", "waiting"].includes(a.state) && a.legs.length > 0;
      const sq = canSquare(a) ? el("button", { class: "btn small sell sq", title: forceOptions(a).length ? "Set its entry or exit rules TRUE" : "Exit its open legs at market",
        onclick: (e) => { e.stopPropagation(); guarded(() => squareOff(a)); } }, "Square off") : null;
      return el("div", { class: `algo-card ${a.id === A.sel ? "sel" : ""}`, onclick: () => select(a.id) },
        el("div", { class: "row" }, el("span", { class: "nm" }, a.name), el("span", { class: `st ${a.state}` }, stateText(a))),
        el("div", { class: "row" }, el("span", { class: "sub", style: "flex:1" }, sub),
          showPnl ? el("span", { class: `pnl ${cls(a.pnl)}` }, signed(a.pnl)) : null, sq));
    });
    if (A.form && !A.form.id) cards.unshift(el("div", { class: "algo-card sel" }, el("div", { class: "row" }, el("span", { class: "nm" }, A.form.name || `New ${noun}`), el("span", { class: "st" }, "unsaved"))));
    box.replaceChildren(...cards);
  }

  // how the algo enters, from its entry rules
  function entryText(a) {
    const ers = a.mode === "enter" ? a.entry_rules || [] : [];
    if (!ers.length) return "Enters at Start";
    const join = a.entry_join === "and" ? "all" : "any";
    return ers.length === 1 ? "Waits for its entry rule" : `Waits for ${join} of ${ers.length} entry rules`;
  }

  // What a held leg of an Enter algo does at Start / entry, from your positions right now (null until they load).
  // The leg is the position you want after entry: what you hold is adopted, the difference is ordered.
  function heldPlan(l) {
    if (!A.posQty) return null;
    const held = A.posQty.get(Number(l.token)) || 0;
    const want = (l.side === "SELL" ? -1 : 1) * l.lots * (l.lot_size || 1);
    // every leg's order is sent at entry exactly as typed; what you already hold is adopted alongside
    if (!held) return { held, want, order: want, adopt: 0, after: want };
    return { held, want, order: want, adopt: held, after: held + want };
  }
  const sideQty = (q) => `${q > 0 ? "BUY" : "SELL"} ${int(Math.abs(q))}`;
  // a LIMIT / SL leg's price beside the last price, flagged when it is through the market (fills at market now)
  const vsLtp = (l, side) => {
    const ltp = Feed.get(Number(l.token))?.ltp;
    if (!needPrice(l.order_type) || l.atm || l.leg != null) return "";
    if (!ltp) return " (no LTP yet)";
    const through = l.order_type === "LIMIT" && (side === "BUY" ? l.price > ltp * 1.1 : l.price < ltp * 0.9);
    return ` (LTP ${px(ltp)}${through ? ` ⚠ limit is through the market: fills at about ${px(ltp)}` : ""})`;
  };
  const signedQty = (q) => `${q > 0 ? "+" : ""}${int(q)}`;

  // ---------------------------------------------------------------- selection / form
  const ruleForm = (r) => ({ name: r.name, when: r.when, then: r.then, times: r.times, stop: r.stop, basket: r.basket || "", actions: r.actions.map((x) => ({ ...x })) });

  function toForm(a) {
    return {
      id: a.id, name: a.name, mode: a.mode, product: a.product,
      // srv: its place in the saved algo
      legs: a.legs.map((l, srv) => ({ srv, atm: l.atm ? { ...l.atm } : null, atm_strike: l.atm_strike ?? null, name: l.name, expiry: l.expiry, strike: l.strike, token: l.token, symbol: l.symbol, side: l.side, lots: l.lots, lot_size: l.lot_size, kind: l.kind, exchange: l.exchange, multiplier: l.multiplier || 1, held: !!l.held, max_qty: l.max_qty || null, tick_size: l.tick_size || null,
        order_type: l.order_type || "MARKET", price: l.price || 0, trigger_price: l.trigger_price || 0 })),
      rules: (a.rules || []).map(ruleForm), entry_rules: (a.entry_rules || []).map(ruleForm),
      entry_join: a.entry_join || "or", exit_join: a.exit_join || "or",
    };
  }

  function select(id) {
    if (A.dirty && !confirm("Discard unsaved changes?")) return;
    A.sel = id; A.dirty = false; A.picker = null;
    const a = current();
    A.form = a ? toForm(a) : null;
    renderList();
    if (A.form) renderDetail(); else renderEmpty();
  }

  const newRule = (then) => ({ name: "", when: "", then, times: 1, stop: false, basket: "", actions: [] });

  function newAlgo() {
    if (A.dirty && !confirm("Discard unsaved changes?")) return;
    A.sel = null; A.dirty = true; A.picker = null;
    A.form = { id: null, name: `New ${noun}`, mode: MODE, product: "NRML", legs: [], rules: isAlerts ? [newRule("alert")] : [], entry_rules: [], entry_join: "or", exit_join: "or" };
    renderList();
    renderDetail();
  }

  // Add an instrument as a leg of the algo being edited, or of a new one if the selected one can't take legs now. leg: { side, qty (units; signed for a held position), held, avg_price }
  function add(inst, leg = {}) {
    showPanel(isAlerts ? "alerts" : "algos");
    if (A.busy) { toast(`${tab}: wait for the current action to finish`, "err"); return; }
    if (!A.form || !legsEditable(current())) {
      newAlgo();
      if (!A.form || A.form.id) return;  // kept the unsaved changes instead
    }
    const f = A.form;
    const held = !!leg.held;
    if (f.legs.some((l) => !l.atm && Number(l.token) === inst.token && !!l.held === held)) { toast(`${instLabel(inst)} is already a leg`, "err"); return; }
    const lot = inst.lot_size || 1;
    if (held) {
      (A.posAvg ||= new Map()).set(inst.token, Number(leg.avg_price) || 0);
      (A.posQty ||= new Map()).set(inst.token, Number(leg.qty));
    }
    const side = held ? (leg.qty > 0 ? "BUY" : "SELL") : leg.side || "BUY";
    const lots = Math.max(1, Math.round(Math.abs(Number(leg.qty) || lot) / lot));
    pushLeg(f, inst, { token: inst.token, symbol: inst.symbol, side, lots, lot_size: lot, kind: inst.kind, exchange: inst.exchange,
      name: inst.name, expiry: inst.expiry, strike: inst.strike,
      multiplier: inst.multiplier || 1, tick_size: inst.tick_size || null, ...(held ? { held: true } : {}) });
    touch(); renderDetail();
    toast(`Added ${held ? "held " : ""}${side} ${int(lots * lot)} ${instLabel(inst)} to ${noun} "${f.name}"`, "ok");
  }

  // a new leg of the form f: its entry order is a LIMIT at the LTP (an alert sends nothing)
  function pushLeg(f, inst, l) {
    if (!isAlerts) {
      l.order_type = "LIMIT";
      atLtp(f, l, inst);
    }
    f.legs.push(l);
  }
  function atLtp(f, l, inst) {
    l.price = ltpLimit(inst, l.side, (p) => {
      if (!p || Number(l.price) || l.atm || Number(l.token) !== inst.token || A.form !== f || !f.legs.includes(l)) return;
      l.price = p; touch(); renderDetail();
    });
  }

  const touch = () => { A.dirty = true; const b = $("save"); if (b) b.disabled = false; paintDraftLegs(); };

  // ---------------------------------------------------------------- typed boxes, checked before Save / Start
  // a leg's boxes: lots a whole number, qty a lot multiple, the entry order's price / trigger on the tick (enter only)
  function legProblem(l, mode) {
    if (isAlerts && l.held) return "";  // follows whatever is held
    if (l.qtyBad != null) return `qty must be a positive multiple of the lot size (${l.lot_size || 1})`;
    if (!isWhole(l.lots)) return "lots must be a whole number, 1 or more";
    if (l.err) return l.err;
    if (!l.token) return "pick its instrument";
    return mode === "enter" && !l.atm ? orderPxProblem(l, l.tick_size) : "";
  }
  // two rows for one contract (an ATM leg and a strike that meet are only told apart at entry)
  const twice = (f, l) => !l.held && f.legs.find((x) => x !== l && !x.held && !x.atm === !l.atm && (l.atm ? atmKey(x.atm) === atmKey(l.atm) || Number(x.token) === Number(l.token) : Number(x.token) === Number(l.token)));
  // a rule order's boxes
  function actionProblem(x) {
    if (!x.token) return "pick the instrument";
    if (x.side !== "CLOSE" && !isLotQty(x.qty, x.lot_size)) return `qty must be a positive multiple of the lot size (${x.lot_size || 1})`;
    return x.leg == null ? orderPxProblem(x, x.tick_size) : "";
  }
  // every bad box of the form, naming its leg / rule
  function formProblems(f) {
    const out = [];
    f.legs.forEach((l, i) => {
      const p = legProblem(l, f.mode), same = !p && twice(f, l);
      if (p) out.push(`Leg ${i + 1} ${legText(l)}: ${p}`);
      else if (same && f.legs.indexOf(same) < i) out.push(`Leg ${i + 1} ${legText(l)}: the same as leg ${f.legs.indexOf(same) + 1}`);
    });
    for (const key of f.mode === "enter" ? ["entry_rules", "rules"] : ["rules"]) {
      const label = key === "entry_rules" ? "Entry rule" : f.mode === "watch" ? "Rule" : "Exit rule";
      f[key].forEach((r, n) => {
        if (!isWhole(r.times) || Number(r.times) > 100) out.push(`${label} ${n + 1}: fire 1 to 100 times`);
        if (/\bLEG\(0\)/i.test(r.when)) out.push(`${label} ${n + 1}: LEG(0) is a leg that was removed`);
        if (r.then === "orders") r.actions.forEach((x) => { const p = actionProblem(x); if (p) out.push(`${label} ${n + 1} ${x.symbol || "order"}: ${p}`); });
      });
    }
    return out;
  }
  // true when the form can be sent; else says what to correct
  function checkForm(what) {
    const bad = formProblems(A.form);
    if (!bad.length) return true;
    toast(`${what}: correct ${bad.length > 1 ? "these" : "this"} first. ${bad.join("; ")}`, "err");
    paintDraftLegs();
    return false;
  }

  // One click at a time: a second click (Save, Start, Square off, Add...) while the first is still going, awaits and
  // dialogs included, does nothing. The editor and the list are locked meanwhile, so what is confirmed is what is sent.
  async function guarded(fn) {
    if (A.busy) return;
    A.busy = true; paintBusy();
    try { return await fn(); } finally { A.busy = false; paintBusy(); }
  }
  function paintBusy() {
    for (const id of ["detail", "list"]) { const n = $(id); if (n) n.inert = A.busy; }
    const nb = $("new");
    if (nb) nb.disabled = A.busy;
  }

  function payload() {
    const f = A.form;
    const body = { name: f.name, mode: f.mode, product: f.product };
    if (!ACTIVE.includes(current()?.state)) {
      const out = (r, then) => ({ name: r.name, when: r.when, then, times: Number(r.times), stop: !!r.stop, basket: then === "basket" ? r.basket : "",
        actions: then === "orders" ? r.actions.map((x) => ({ token: Number(x.token), leg: x.leg ?? null, side: x.side, qty: x.side === "CLOSE" ? 0 : Number(x.qty),
          order_type: x.order_type || "MARKET", price: Number(x.price) || 0, trigger_price: Number(x.trigger_price) || 0 })) : [] });
      body.rules = f.rules.map((r) => out(r, r.then));
      body.entry_rules = f.mode === "enter" ? f.entry_rules.map((r) => out(r, r.then)) : [];
      body.entry_join = f.entry_join; body.exit_join = f.exit_join;
    }
    if (legsEditable(current())) body.legs = f.legs.map(legBody);
    return body;
  }

  async function save(quiet = false) {
    if (!checkForm("Not saved")) return false;
    try {
      const body = payload();
      const a = A.form.id
        ? await api(`/api/algos/${A.form.id}`, { method: "PUT", body })
        : await api("/api/algos", { method: "POST", body });
      // the order types as the server kept them: a server still running older code drops them
      const lost = (body.legs || []).flatMap((l, i) => ((a.legs[i]?.order_type || "MARKET") !== l.order_type ? [a.legs[i]?.symbol || `leg ${i + 1}`] : []));
      if ((body.legs || []).some((l, i) => l.atm && !a.legs[i]?.atm)) toast("Saved, but the server didn't keep ATM. Restart the server: it is running older code.", "err");
      if (lost.length) toast(`Saved, but the server didn't keep the order type of ${lost.join(", ")}. Restart the server: it is running older code.`, "err");
      upsert(a);
      A.sel = a.id; A.form = toForm(a); A.dirty = false;
      renderList(); renderDetail();
      if (!quiet) toast("Saved", "ok");
      return true;
    } catch (e) { toast(e.message, "err"); return false; }
  }

  function upsert(a) {
    const i = A.list.findIndex((x) => x.id === a.id);
    if (i >= 0) A.list[i] = a; else A.list.push(a);
  }

  // the algos as the server has them now (after a call failed in a way that may have changed one)
  async function reloadAlgos() {
    try { A.list = mine(await api("/api/algos")); } catch { return; }
    if (A.sel && !A.list.some((a) => a.id === A.sel)) { A.sel = null; A.form = null; A.dirty = false; }
    renderList();
    if (A.sel && !A.dirty) { A.form = toForm(current()); renderDetail(); } else if (!A.form) renderEmpty();
  }

  const where = () => {
    const mode = getOrderMode();
    return mode === "live" ? "REAL orders through Kite" : mode === "paper" ? "paper (simulated) orders" : "orders (live orders are locked, so they will be refused)";
  };

  // Every rule of a list, with what it does and whether it is TRUE now (it then fires as soon as it starts).
  // fired: also how often an orders / basket rule has fired (a resume keeps the counts).
  async function ruleLines(label, rules, fired = null) {
    const out = [];
    for (const [n, r] of rules.entries()) {
      let now = "";
      try { const t = await api("/api/expr/test", { method: "POST", body: testBody(r.when) }); now = t.ok && t.value === true ? "  ⚠ TRUE NOW" : ""; } catch { /* the server checks it too */ }
      const does = r.then === "enter" ? "enter" : r.then === "exit" ? "exit"
        : r.then === "basket" ? `execute basket "${basketName(r.basket)}"` : r.actions.map((x) => actionText(x) + vsLtp(x, x.side)).join(", ");
      // a basket that will really be executed: its margin, as Kite works it out now
      let margin = "";
      const bk = r.then === "basket" ? getBaskets().find((b) => b.id === r.basket) : null;
      if (bk?.items.length) {
        const m = await marginFor(bk.items.filter((it) => it.instrument));
        margin = m.error ? "" : `, margin ₹${px(m.final)}` + (marginShort(m) ? ` ⚠ short by ₹${px(marginShort(m))}` : "");
      }
      const sends = r.then === "orders" || r.then === "basket";
      const times = sends && fired ? ` (fired ${fired[n]?.fired || 0} of ${r.times})` : sends && r.times > 1 ? ` (up to ${r.times} times)` : "";
      out.push(`${label} ${n + 1}: ${r.when} → ${does}${margin}${times}${now}`);
    }
    return out;
  }

  // Start: saves unsaved edits first, then confirms exactly what the server will do with the saved algo, then starts it.
  // The editor is locked from the first click to the end (guarded); an edit that still got in stops the start.
  async function startAlgo() {
    if (!checkForm("Not started")) return;
    if (isAlerts) await askNotify();
    if ((A.dirty || !A.form.id) && !(await save(true))) return;
    const f = A.form, a = current(), id = f.id;
    const snap = JSON.stringify(payload());
    const joinText = (rules, j, what) => rules.length > 1 ? (j === "and" ? `ALL ${what} rules are` : `ANY ${what} rule is`) : `the ${what} rule is`;
    let text = "";
    if (isAlerts) { /* nothing is ever sent: no confirmation */
    } else if (resumable(a)) {
      // the server's resume: the open legs as they are, no entry orders, rule fired counts kept
      const open = a.legs.filter((l) => l.status === "open").map((l) => `${signedQty(l.qty)} ${l.symbol}${l.product ? ` ${l.product}` : ""}`);
      const rules = await ruleLines("Exit rule", f.rules, a.rules);
      const exit = !f.rules.length ? `No exit rules: it finishes at once and leaves the legs open`
        : `Exit rules are checked again (${f.rules.length > 1 ? `${f.exit_join === "and" ? "ALL" : "ANY"} of ${f.rules.length}` : "1 rule"})`;
      text = `Resume "${f.name}"?\n\nMonitoring resumes for its open legs:\n  ${open.join("\n  ")}\n\n`
        + `No entry orders are sent. ${exit}.`
        + (rules.length ? `\n\n${rules.join("\n")}` : "")
        + `\n\nRefused if a rule that exits is TRUE now. Using ${where()}.`;
    } else {
      // every leg's order exactly as typed (all are sent at entry, held or not); held legs: what you hold, read now
      const posOk = f.legs.some((l) => l.held) ? await loadPositionAverages(true) : true;
      const heldProd = (l) => { const rs = A.posRows?.get(Number(l.token)); return rs?.length ? String(pickRow(rs, f.product).product || f.product).toUpperCase() : f.product; };
      // above the exchange freeze quantity an order goes out as several orders
      const sliced = (l, q) => (l.max_qty && q > l.max_qty ? `, as ${Math.ceil(q / l.max_qty)} orders of up to ${int(l.max_qty)}` : "");
      const legLine = (l) => {
        const q = Number(l.lots) * (l.lot_size || 1), what = l.atm ? `${atmText(l.atm)}${l.atm.expiry ? ` ${expiryLabel(l.atm.expiry)}` : ""} (now ${l.symbol})` : l.symbol;
        const base = `${l.side} ${int(q)} ${what} ${typeText(l)}`, ltp = vsLtp(l, l.side);
        if (!l.held) return `${base} ${f.product}${ltp} (new trade${sliced(l, q)})`;
        if (!posOk) return `${base}${ltp} (held leg: positions unavailable${sliced(l, q)})`;
        const held = A.posQty?.get(Number(l.token)) || 0;
        if (!held) return `${base} ${f.product}${ltp} (not held: new trade${sliced(l, q)})`;
        const after = held + (l.side === "SELL" ? -q : q);
        return `${base} ${heldProd(l)}${ltp} (you hold ${signedQty(held)} → ${after ? signedQty(after) : "flat"}${sliced(l, q)})`;
      };
      const orders = [...f.legs].sort((x, y) => (x.side !== "BUY") - (y.side !== "BUY")).map(legLine);  // sent buys first
      const rules = [...await ruleLines("Entry rule", f.entry_rules), ...await ruleLines("Exit rule", f.rules)];
      const lines = [
        `Entry: ${f.entry_rules.length ? `when ${joinText(f.entry_rules, f.entry_join, "entry")} TRUE` : "now, at Start"}`,
        f.legs.length ? `Legs' orders at entry, buys first:\n  ${orders.join("\n  ")}${orders.length > 1 ? `\n${TOGETHER} The algo then stops.` : ""}` : "No legs",
        `Exit: ${f.rules.length ? `when ${joinText(f.rules, f.exit_join, "exit")} TRUE` : "none; done once the orders fill, positions left as they are"}`,
      ];
      text = `Start "${f.name}"?\n\n${lines.join("\n")}${rules.length ? `\n\n${rules.join("\n")}` : ""}\n\nUsing ${where()}.`;
    }
    if (text && !confirm(text)) return;
    // what was confirmed must be what the server has saved: an edit or another algo picked meanwhile stops it here
    if (A.sel !== id || A.dirty || JSON.stringify(payload()) !== snap) { toast("Changed while confirming: not started. Press Start again.", "err"); return; }
    if (!isAlerts) askNotify();
    try {
      const r = await api(`/api/algos/${id}/start`, { method: "POST" });
      upsert(r); A.form = toForm(r); A.dirty = false;
      renderList(); renderDetail();
    } catch (e) { toast(e.message, "err"); await reloadAlgos(); }
  }

  async function action(kind) {
    const a = current();
    if (kind === "delete") {
      if (!confirm(`Delete "${a.name}"?`)) return;
      try { await api(`/api/algos/${a.id}`, { method: "DELETE" }); } catch (e) { toast(e.message, "err"); return; }
      A.list = A.list.filter((x) => x.id !== a.id); A.dirty = false;
      A.list.length ? select(A.list[0].id) : (A.sel = null, A.form = null, renderList(), renderEmpty());
      return;
    }
    try {
      const r = await api(`/api/algos/${a.id}/${kind}`, { method: "POST" });
      upsert(r); A.form = toForm(r); A.dirty = false;
      renderList(); renderDetail();
    } catch (e) { toast(e.message, "err"); await reloadAlgos(); }
  }

  // one algo: set its entry or exit rules TRUE (asks which when both can be); with no rules being checked,
  // cancel its unfilled orders and exit its open legs at market
  async function squareOff(a) {
    a = A.list.find((x) => x.id === a.id) || a;  // as the server last sent it, not as the button was drawn
    const opts = forceOptions(a);
    if (opts.length) {
      const join = (rules, j) => rules.length > 1 ? `${rules.length} rules, ${j === "and" ? "ALL" : "ANY"}` : "1 rule";
      const which = opts.length === 1 ? opts[0] : await pick(`Square off "${a.name}": set which rules TRUE?`, [
        { value: "entry", label: "Entry rules", note: join(a.entry_rules, a.entry_join) },
        { value: "exit", label: "Exit rules", note: join(a.rules, a.exit_join) }]);
      if (!which) return;
      const rules = which === "entry" ? a.entry_rules : a.rules;
      const does = rules.map((r, n) => `${which === "entry" ? "Entry" : "Exit"} rule ${n + 1}: ${r.then === "enter" ? "enter" : r.then === "exit" ? "exit (square off every leg)"
        : r.then === "basket" ? `execute basket "${basketName(r.basket)}"` : r.actions.map((x) => actionText(x) + vsLtp(x, x.side)).join(", ")}`);
      if (which === "entry" && !rules.some((r) => r.then === "enter") && a.legs.length) does.push("then enter: place the legs' orders");
      if (!confirm(`Set the ${which} rules of "${a.name}" TRUE now?\n\n${does.join("\n")}`)) return;
      try {
        const r = await api(`/api/algos/${a.id}/exit`, { method: "POST", body: { which } });
        upsert(r);
        if (A.sel === r.id && !A.dirty) A.form = toForm(r);
        renderList(); if (A.sel === r.id && !A.dirty) renderDetail();
        toast(`"${a.name}": ${which} rules set TRUE`, "ok");
      } catch (e) { toast(e.message, "err"); await reloadAlgos(); }
      return;
    }
    const open = a.legs.filter((l) => l.status === "open" || l.status === "left");
    const legs = open.map((l) => `${l.qty > 0 ? "SELL" : "BUY"} ${int(Math.abs(l.qty))} ${l.symbol}`).join("\n  ");
    const msg = a.state === "entering"
      ? `Square off "${a.name}"?\n\nIts unfilled entry orders are cancelled, and whatever filled is exited at market.`
      : `Square off "${a.name}" at market now?\n\n  ${legs}` + (a.state === "done" ? "\n\n(Positions it left open when it finished.)" : "");
    if (!confirm(msg)) return;
    try {
      const r = await api(`/api/algos/${a.id}/exit`, { method: "POST" });
      upsert(r);
      if (A.sel === r.id && !A.dirty) A.form = toForm(r);
      renderList(); if (A.sel === r.id && !A.dirty) renderDetail();
      toast(`Squaring off "${a.name}"`, "ok");
    } catch (e) { toast(e.message, "err"); await reloadAlgos(); }
  }

  // ---------------------------------------------------------------- detail
  function renderDetail() {
    const f = A.form, a = current();
    const box = $("detail");
    const state = a ? a.state : "draft";
    const busy = ["entering", "exiting"].includes(state);

    const name = el("input", { class: "nm", value: f.name, oninput: (e) => { f.name = e.target.value; touch(); } });
    const btns = [];
    btns.push(el("button", { class: "btn small", id: `${P}-save`, disabled: !A.dirty || busy, onclick: () => guarded(() => save()) }, "Save"));
    if (!a || ["draft", "done", "stopped"].includes(state))
      btns.push(el("button", { class: "btn small primary", onclick: () => guarded(startAlgo), title: resumable(a) ? "Monitor the open legs again; no entry orders" : "" },
        resumable(a) ? "Resume" : "Start"));
    if (ACTIVE.includes(state)) btns.push(el("button", { class: "btn small", title: busy ? "Cancel its unfilled orders and stop; legs are left as they are" : "",
      onclick: () => guarded(() => action("stop")) }, state === "running" && !isAlerts ? "Stop monitoring" : "Stop"));
    if (canSquare(a)) btns.push(el("button", { class: "btn small sell", onclick: () => guarded(() => squareOff(a)),
      title: forceOptions(a).length ? "Set its entry or exit rules TRUE" : "Cancel its unfilled orders and exit its open legs at market" }, "Square off"));
    if (a && !ACTIVE.includes(state)) btns.push(el("button", { class: "btn small", onclick: () => guarded(() => action("delete")) }, "Delete"));

    const parts = [
      el("div", { class: "ad-head" }, name, el("span", { class: `st ${state}`, "data-live": "state" }, a ? stateText(a) : "unsaved"), el("div", { class: "spacer" }), ...btns),
    ];
    if (a && state !== "draft") parts.push(el("div", { class: "live", id: `${P}-live` }));
    if (isAlerts) parts.push(secLegs(f, a), secRules(f, "rules"));
    else parts.push(secMode(f, a), secLegs(f, a), secRules(f, "entry_rules"), secRules(f, "rules"));
    if (a) parts.push(el("div", { class: "ad-sec" }, el("h3", {}, "Activity"), el("div", { class: "alog", id: `${P}-log` })));
    box.replaceChildren(...parts);
    // rule orders' prices are shown beside their LTP at Start / Square off
    const ruleToks = [...f.entry_rules, ...f.rules].flatMap((r) => (r.then === "orders" ? r.actions.map((x) => Number(x.token)).filter(Boolean) : []));
    if (ruleToks.length) Feed.subscribe(ruleToks);
    if (f.legs.length) {
      Feed.subscribe(f.legs.map((l) => Number(l.token)));
      if (f.legs.some((l) => l.held)) loadPositionAverages();
    }
    paintDraftLegs();
    patchLive();
  }

  function seg(options, value, onpick, disabled = false) {
    return el("div", { class: "seg" }, ...options.map(([v, label]) =>
      el("button", { class: v === value ? "on" : "", disabled, onclick: () => { if (!disabled) onpick(v); } }, label)));
  }

  function secMode(f, a) {
    const locked = typeLocked(a);
    return el("div", { class: "ad-sec" },
      el("h3", {}, "Orders"),
      el("label", { class: "muted", style: "font-size:12px" }, "Product ",
        el("select", { disabled: locked, title: locked ? "Fixed while it runs or holds legs" : "", onchange: (e) => { f.product = e.target.value; touch(); } },
          ...["NRML", "MIS", "CNC"].map((p) => el("option", { selected: p === f.product }, p)))),
      el("div", { class: "help", style: "margin:8px 0 0" },
        "Sends the legs' orders at entry, then exits by the exit rules. Every leg's order is sent exactly as typed; an ATM leg's strike is worked out at entry. Held legs (+ From my positions) also count what you hold."));
  }

  function secLegs(f, a) {
    const editable = legsEditable(a);
    const typed = !isAlerts;  // an alert sends no orders: no order type
    const cols = ["Instrument", "Side", ...(typed ? ["Type"] : []), "Lots", "Qty", "Entry", "LTP", "P&L", "Status", ""];
    const head = el("tr", {}, ...cols.map((h) => el("th", { class: ["Instrument", "Side", "Type", "Status"].includes(h) ? "l" : "",
      title: h === "Type" ? "Entry order type. Exits are at market." : "" }, h)));
    const rows = f.legs.map((l, i) => {
      const lot = l.lot_size || 1;
      const own = editable && !(isAlerts && l.held);  // an alert's held leg follows whatever is held: nothing to type
      const side = own
        ? el("select", { onchange: (e) => { l.side = e.target.value; touch(); paintDraftLegs(); } }, ...["BUY", "SELL"].map((s) => el("option", { selected: s === l.side }, s)))
        : el("span", { class: `side-${l.side}` }, l.side);
      // lots and total quantity are both editable and kept in step: type 100 with a lot of 20 and lots becomes 5.
      // Kept as typed: a bad box (lots 2.5, qty off a lot multiple) turns red and blocks Save / Start; never rounded.
      let lotsIn = null, qtyIn = null;
      if (own) {
        lotsIn = el("input", { type: "number", min: "1", step: "1", value: l.lots, class: isWhole(l.lots) ? "" : "bad", oninput: (e) => {
          l.lots = e.target.value; l.qtyBad = null;
          const ok = isWhole(l.lots);
          lotsIn.classList.toggle("bad", !ok); qtyIn.classList.remove("bad");
          qtyIn.value = ok ? Number(l.lots) * lot : "";
          touch(); } });
        qtyIn = el("input", { type: "number", class: `qty-in ${l.qtyBad != null ? "bad" : ""}`, min: String(lot), step: String(lot),
          value: l.qtyBad != null ? l.qtyBad : isWhole(l.lots) ? Number(l.lots) * lot : "",
          title: lot > 1 ? `Multiple of ${lot}` : "", oninput: (e) => {
            const ok = isLotQty(e.target.value, lot);
            qtyIn.classList.toggle("bad", !ok);
            qtyIn.title = ok ? `${Number(e.target.value) / lot} lot(s)` : `Must be a multiple of the lot size (${lot})`;
            if (ok) { l.lots = Number(e.target.value) / lot; l.qtyBad = null; lotsIn.value = l.lots; lotsIn.classList.remove("bad"); }
            else l.qtyBad = e.target.value;
            touch();
          } });
      }
      const row = el("tr", { dataset: { i } },
        el("td", { class: "l" }, el("div", { class: "lg-what" }, el("span", { class: "muted" }, String(i + 1)),
          editable && !l.held ? whatCell(f, l) : el("div", {}, el("span", { class: "lg-sym" }, l.symbol), l.atm ? el("div", { class: "muted lg-atm" }, atmText(l.atm)) : null))),
        el("td", { class: "l" }, side),
        typed ? el("td", { class: "l" }, editable ? typeCell(l) : el("span", { class: "muted" }, typeText(l))) : null,
        el("td", {}, own ? lotsIn : String(l.lots)),
        el("td", { class: "num q" }, own ? qtyIn : int(Number(l.lots) * lot)),
        el("td", { class: "num", "data-c": "entry" }, "-"),
        el("td", { class: "num", "data-c": "ltp" }, "-"),
        el("td", { class: "num", "data-c": "pnl" }, "-"),
        el("td", { class: "l lst", "data-c": "status" }, "-"),
        el("td", {}, editable ? el("button", { class: "act", title: "Remove", onclick: () => removeLeg(f, i) }, "×") : null));
      return row;
    });
    const tools = editable ? el("div", { style: "display:flex; gap:8px; margin-top:10px" },
      el("button", { class: "btn small", onclick: () => guarded(() => addLeg(f)) }, "+ Add leg"),
      el("button", { class: "btn small", onclick: () => openPicker("positions") }, "+ From my positions"),
      el("button", { class: "btn small", onclick: () => openPicker("basket") }, "+ From basket"),
      el("span", { class: "spacer" }),
      f.legs.length ? el("button", { class: "btn small", title: "Every leg as written, as orders in a basket", onclick: () => guarded(() => legsToBasket(f)) }, "Save to basket") : null) : null;
    const sec = el("div", { class: "ad-sec" },
      el("h3", {}, isAlerts ? "Legs (optional)" : "Legs", el("span", { class: "muted", style: "text-transform:none; letter-spacing:0; font-weight:400" }, f.legs.length ? `${f.legs.length} leg(s)` : "")),
      f.legs.length ? el("table", { class: "grid legs2 lg", id: `${P}-legs` }, el("thead", {}, head), el("tbody", {}, ...rows))
        : el("div", { class: "help" }, isAlerts ? "For ALGOPNL() / ALGOPEAK(): the P&L of positions you hold, or of any instruments from their price at Start." : "No legs: optional when a rule sends orders or executes a basket."),
      el("div", { class: "block-warn", id: `${P}-block`, hidden: true }),  // why Start would be refused (paintDraftLegs)
      tools);
    if (A.picker && editable) sec.append(A.picker === "positions" ? positionsPicker(f) : basketPicker(f));
    return sec;
  }

  // ---------------------------------------------------------------- a leg's instrument, chosen in its row
  const KINDS = { CE: "CE", PE: "PE", FUT: "FUT", EQ: "Stock", IDX: "Index" };

  // where a leg is as saved on the server, if it is still that leg
  function serverLeg(l, a) {
    const s = a && A.form?.id === a.id && l.srv != null ? a.legs[l.srv] : null;
    if (!s || !!s.held !== !!l.held || !s.atm !== !l.atm) return null;
    return (l.atm ? atmKey(s.atm) === atmKey(l.atm) : Number(s.token) === Number(l.token)) ? s : null;
  }

  // the leg (and the rule orders on it) is on this contract now
  function putContract(f, l, i) {
    Object.assign(l, { token: i.token, symbol: i.symbol, name: i.name, kind: i.kind, exchange: i.exchange, expiry: i.expiry, strike: i.strike,
      lot_size: i.lot_size || 1, multiplier: i.multiplier || 1, tick_size: i.tick_size || null, max_qty: i.max_qty || null, atm_strike: i.atm_strike ?? null });
    l.qtyBad = null;
    const n = f.legs.indexOf(l);
    for (const r of [...f.rules, ...f.entry_rules]) for (const x of r.actions) if (x.leg === n) Object.assign(x, { token: i.token, symbol: i.symbol, lot_size: l.lot_size, tick_size: l.tick_size });
    Feed.subscribe([Number(l.token)]);
  }

  function setExact(f, l, i) {
    if (f.legs.some((x) => x !== l && !x.held && !x.atm && Number(x.token) === i.token)) { toast(`${instLabel(i)} is already a leg`, "err"); renderDetail(); return; }
    l.atm = null; l.err = ""; delete l.srv;
    putContract(f, l, i);
    const n = f.legs.indexOf(l);
    for (const r of [...f.rules, ...f.entry_rules]) for (const x of r.actions) if (x.leg === n) x.leg = null;
    l.price = 0; l.trigger_price = 0;
    if (l.order_type === "LIMIT") atLtp(f, l, i);
    touch(); renderDetail();
  }

  // ATM: the server says which contract that is now (and works it out again at entry)
  function setAtm(f, l, atm) {
    const was = l.token, n = f.legs.indexOf(l);
    if (!l.atm && was) for (const r of f.rules) for (const x of r.actions) if (x.leg == null && Number(x.token) === Number(was)) x.leg = n;
    Object.assign(l, { atm, name: atm.name, kind: atm.kind }); delete l.srv;
    for (const x of [l, ...f.rules.flatMap((r) => r.actions.filter((y) => y.leg === n))]) {
      if (needTrig(x.order_type)) x.order_type = "LIMIT";
      x.price = 0; x.trigger_price = 0;
    }
    touch(); renderDetail();
    return refreshAtm(f, l, true);
  }

  async function refreshAtm(f, l, redraw = false) {
    const key = atmKey(l.atm), q = new URLSearchParams(l.atm);
    let i = null, err = "";
    try { i = await api(`/api/atm?${q}`); } catch (e) { err = e.message; }
    if (!l.atm || atmKey(l.atm) !== key || A.form !== f || !f.legs.includes(l)) return;
    const lot = l.lot_size, moved = i && Number(i.token) !== Number(l.token);
    l.err = err;
    if (i) putContract(f, l, i);
    if (redraw || lot !== l.lot_size) renderDetail();
    else { if (moved) paintContract(f, l); paintDraftLegs(); }
  }

  const contractText = (l) => (l.err ? "-" : `${l.symbol || "-"}${l.kind === "EQ" && l.exchange === "BSE" ? " · BSE" : ""}`);
  function paintContract(f, l) {
    const s = $("legs")?.querySelector(`tr[data-i="${f.legs.indexOf(l)}"] .lg-sym`);
    if (s) s.textContent = contractText(l);
  }

  // ATM legs follow the underlying: the server sends a saved one's contract; an edited one is asked for
  function followAtm(a) {
    const f = A.form;
    if (!f?.legs.some((l) => l.atm)) return;
    const ask = !ACTIVE.includes(a?.state) && $("detail").offsetParent && Date.now() - (A.atmAt || 0) > 3000;
    if (ask) A.atmAt = Date.now();
    for (const l of f.legs.filter((x) => x.atm)) {
      const s = serverLeg(l, a);
      if (!s) { if (ask) refreshAtm(f, l); continue; }
      if (Number(s.token) === Number(l.token)) continue;
      putContract(f, l, s);
      paintContract(f, l);
    }
  }

  // take a leg out; rules that name legs by number keep naming the same ones
  function removeLeg(f, i) {
    f.legs.splice(i, 1);
    for (const r of [...f.rules, ...f.entry_rules]) {
      r.when = r.when.replace(LEG_REF, (m, n) => (Number(n) === i + 1 ? "LEG(0)" : Number(n) > i + 1 ? `LEG(${n - 1})` : m));
      for (const x of r.actions) {
        if (x.leg === i) Object.assign(x, { leg: null, token: 0, symbol: "" });
        else if (x.leg > i) x.leg -= 1;
      }
    }
    touch(); renderDetail();
  }

  // a new row: the last leg's name and expiry (else the first underlying), at the first ATM strike not taken yet
  async function addLeg(f) {
    const last = [...f.legs].reverse().find((l) => !l.held && l.name && ["CE", "PE"].includes(l.kind));
    let name = last?.name;
    try { name ||= (await underlyings())[0]; } catch (e) { toast(e.message, "err"); return; }
    if (!name) { toast("No options listed", "err"); return; }
    const expiry = last ? (last.atm ? last.atm.expiry : last.expiry) : "";
    const taken = new Set(f.legs.filter((l) => l.atm).map((l) => atmKey(l.atm)));
    let atm = null;
    for (let s = 0; !atm; s++) atm = [{ name, kind: "CE", steps: s, expiry }, { name, kind: "PE", steps: -s || 0, expiry }].find((x) => !taken.has(atmKey(x)));
    const l = { token: 0, symbol: "", side: "BUY", lots: 1, lot_size: 1, held: false, order_type: isAlerts ? "MARKET" : "LIMIT", price: 0, trigger_price: 0 };
    f.legs.push(l);
    await setAtm(f, l, atm);
  }

  // instrument · CE / PE / FUT / Stock · ATM or a strike · steps; below: the expiry, and the contract it comes to
  function whatCell(f, l) {
    const box = el("div", { class: "lg-pick" }, nameIn(f, l)), more = el("div", { class: "lg-pick lg-more" });
    const opt = l.kind === "CE" || l.kind === "PE";
    const kind = l.atm ? l.atm.kind : l.kind, expiry = l.atm ? l.atm.expiry : l.expiry;
    const sel = (cls, title, list, value, onpick) => el("select", { class: cls, title, onchange: (e) => onpick(e.target.value) },
      ...list.map(([v, text]) => el("option", { value: v, selected: String(v) === String(value) }, text)));
    const failed = (e) => toast(e.message, "err");
    const exact = async (token) => setExact(f, l, await api(`/api/instrument/${token}`));
    // the strike's contract in that expiry, or the closest one listed there
    const strikeAt = async (exp, strike, k) => {
      const rows = ((await contracts(l.name, exp)).strikes || []).filter((r) => r[k === "CE" ? 1 : 2]);
      if (!rows.length) throw new Error(`no ${l.name} ${k} for ${expiryLabel(exp)}`);
      const r = rows.reduce((m, x) => (Math.abs(x[0] - strike) < Math.abs(m[0] - strike) ? x : m));
      await exact(r[k === "CE" ? 1 : 2]);
    };
    const draw = async () => {
      const c = await contracts(l.name);
      const kinds = [...(c.expiries.length ? ["CE", "PE"] : []), ...(c.futures.length ? ["FUT"] : []), ...(c.spot && (isAlerts || c.spot.tradable) ? [c.spot.kind] : [])];
      if (kind && !kinds.includes(kind)) kinds.push(kind);
      const onKind = (k) => {
        if (k === "FUT") setExact(f, l, c.futures[0]);
        else if (k === "EQ" || k === "IDX") setExact(f, l, c.spot);
        else if (l.atm) setAtm(f, l, { ...l.atm, kind: k });
        else if (opt) strikeAt(l.expiry, l.strike, k).catch(failed);
        else setAtm(f, l, { name: l.name, kind: k, steps: 0, expiry: "" });
      };
      const out = [sel("", "CE / PE, future or stock", kinds.map((k) => [k, KINDS[k]]), kind, onKind)];
      if (kind === "FUT") {
        out.push(sel("", "Expiry", c.futures.map((i) => [i.token, expiryLabel(i.expiry)]), l.token,
          (t) => setExact(f, l, c.futures.find((i) => String(i.token) === t))));
      } else if (kind === "CE" || kind === "PE") {
        const exps = c.expiries.map((d) => [d, expiryLabel(d)]);
        if (expiry && !c.expiries.includes(expiry)) exps.unshift([expiry, `${expiryLabel(expiry)} (over)`]);
        if (l.atm) exps.unshift(["", "Nearest"]);
        more.prepend(sel("", l.atm ? "Expiry; Nearest: the nearest one at entry" : "Expiry", exps, expiry,
          (v) => (l.atm ? setAtm(f, l, { ...l.atm, expiry: v }) : strikeAt(v, l.strike, kind).catch(failed))));
        const on = l.expiry || expiry || c.expiries[0];
        const rows = on ? ((await contracts(l.name, on)).strikes || []).filter((r) => r[kind === "CE" ? 1 : 2]) : [];
        const strikes = rows.map((r) => [r[0], String(r[0])]);
        if (!l.atm && !strikes.some(([k]) => k === l.strike)) strikes.unshift([l.strike, String(l.strike)]);
        // ATM is listed at its place among the strikes, so the list opens there
        const at = l.atm ? strikes.findIndex(([k]) => k >= l.atm_strike) : 0;
        strikes.splice(Math.max(at, 0), 0, ["ATM", "ATM"]);
        out.push(sel("", "ATM: follows the price until entry. A strike: that contract", strikes, l.atm ? "ATM" : l.strike, (v) => {
          if (v === "ATM") { setAtm(f, l, { name: l.name, kind, steps: 0, expiry: l.expiry || "" }); return; }
          const r = rows.find((x) => String(x[0]) === v);
          if (r) exact(r[kind === "CE" ? 1 : 2]).catch(failed);
        }));
        if (l.atm) {
          const steps = [];
          for (let s = Math.max(20, l.atm.steps); s >= Math.min(-20, l.atm.steps); s--)
            steps.push([s, s ? `${s > 0 ? "+" : ""}${s} ${(s > 0) === (kind === "CE") ? "OTM" : "ITM"}` : "0 steps"]);
          out.push(sel("", "Strikes above (+) or below (-) ATM", steps, l.atm.steps, (v) => setAtm(f, l, { ...l.atm, steps: Number(v) })));
        }
      }
      box.append(...out);
    };
    if (l.name) draw().catch((e) => box.append(el("span", { class: "down", style: "font-size:11px" }, e.message)));
    more.append(el("span", { class: "lg-sym muted" }, contractText(l)));
    return el("div", {}, box, more);
  }

  // the instrument box: type a name, or a whole contract (NIFTY 26000 CE, 5 JAN, a trading symbol), and pick it
  function nameIn(f, l) {
    const shown = l.name || l.symbol || "";
    const input = el("input", { type: "text", class: "lg-name", value: shown, placeholder: "Instrument", title: "Name, or a whole contract: name, strike, CE / PE, expiry", spellcheck: "false" });
    const list = el("div", { class: "xp-results hidden" });
    let t = null, hits = [], at = 0, seq = 0;
    const close = () => { clearTimeout(t); seq++; list.classList.add("hidden"); };
    const take = (h) => {
      close();
      if (h.inst) setExact(f, l, h.inst);
      else setAtm(f, l, { name: h.name, kind: l.kind === "PE" ? "PE" : "CE", steps: l.atm ? l.atm.steps : 0, expiry: "" });
    };
    const mark = () => [...list.children].forEach((n, k) => { n.classList.toggle("on", k === at); if (k === at) n.scrollIntoView({ block: "nearest" }); });
    const run = async () => {
      const q = input.value.trim().toUpperCase(), me = ++seq;
      if (!q) { close(); return; }
      let names = [], res = [];
      try { [names, res] = await Promise.all([underlyings(), api(`/api/search?q=${encodeURIComponent(q)}&limit=60&options=true`)]); } catch (e) { toast(e.message, "err"); return; }
      if (me !== seq) return;
      const one = !/\s/.test(q);
      const opts = one ? names.filter((n) => n.includes(q)).sort((x, y) => (x !== q) - (y !== q) || !x.startsWith(q) - !y.startsWith(q)) : [];
      // a bare name: its options are picked in the row, so only what isn't an option is listed beside it
      hits = [...opts.map((name) => ({ name, text: name, note: "options" })),
        ...res.filter((i) => (isAlerts || i.tradable) && !(one && opts.includes(i.name) && (i.kind === "CE" || i.kind === "PE")))
          .map((i) => ({ inst: i, text: instLabel(i), note: `${KINDS[i.kind]} · ${i.exchange}` }))].slice(0, 60);
      at = 0;
      list.replaceChildren(...(hits.length ? hits.map((h) => el("div", { class: "xp-hit", onmousedown: (e) => { e.preventDefault(); take(h); } },
        el("span", {}, h.text), el("span", { class: "muted" }, h.note))) : [el("div", { class: "muted", style: "padding:6px 10px" }, "No match")]));
      mark();
      list.classList.remove("hidden");
    };
    input.addEventListener("focus", () => input.select());
    input.addEventListener("input", () => { clearTimeout(t); t = setTimeout(run, 150); });
    input.addEventListener("blur", () => { close(); input.value = shown; });
    input.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { input.blur(); return; }
      if (list.classList.contains("hidden") || !hits.length) return;
      if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); at = (at + (e.key === "ArrowDown" ? 1 : hits.length - 1)) % hits.length; mark(); }
      else if (e.key === "Enter") { e.preventDefault(); take(hits[at]); }
    });
    return el("div", { class: "lg-namebox" }, input, list);
  }

  // a leg's entry order type, and its price / trigger when the type needs them
  function typeCell(l) {
    l.order_type ||= "MARKET";
    const floats = l.atm || l.leg != null;  // an ATM leg's order: at the LTP when it goes out
    const tick = l.tick_size || 0.05;
    const bad = (key) => !!pxProblem(l[key], tick);
    const num = (key, title) => el("input", { type: "number", class: `px-in ${l[key] && bad(key) ? "bad" : ""}`, min: "0", step: String(tick),
      placeholder: title === "Trigger price" ? "trg" : "price", title: `${title} (tick ${tick})`,
      value: l[key] || "", oninput: (e) => { l[key] = e.target.value === "" ? 0 : Number(e.target.value); e.target.classList.toggle("bad", bad(key)); touch(); } });
    return el("span", { class: "otype" },
      el("select", { onchange: (e) => { l.order_type = e.target.value; touch(); renderDetail(); } },
        ...(floats ? ["MARKET", "LIMIT"] : ORDER_TYPES).map((t) => el("option", { selected: t === l.order_type }, t))),
      floats ? (l.order_type === "LIMIT" ? el("span", { class: "muted", title: "At the contract's LTP when the order is sent" }, "at LTP") : null)
        : needPrice(l.order_type) ? num("price", "Limit price") : null,
      !floats && needTrig(l.order_type) ? num("trigger_price", "Trigger price") : null);
  }

  const basketName = (id) => getBaskets().find((b) => b.id === id)?.name || "?";

  // every leg as written (side, lots, order type), held or not, as orders in a basket
  async function legsToBasket(f) {
    const bad = f.legs.map((l, i) => [l, i, legProblem(l, f.mode)]).filter(([, , p]) => p);
    if (bad.length) { toast(`Not added: ${bad.map(([l, i, p]) => `Leg ${i + 1} ${l.symbol}: ${p}`).join("; ")}`, "err"); return; }
    // a basket holds contracts: an ATM leg goes in as the one it is on now, its LIMIT at the LTP
    const price = (l) => (l.atm && l.order_type === "LIMIT" ? toTick(Feed.get(Number(l.token))?.ltp || 0, l.tick_size, l.side) : Number(l.price) || 0);
    const none = f.legs.find((l) => l.atm && l.order_type === "LIMIT" && !price(l));
    if (none && f.mode === "enter") { toast(`Not added: no price for ${none.symbol} yet`, "err"); return; }
    const items = f.legs.map((l) => ({ token: Number(l.token), side: l.side, qty: l.lots * (l.lot_size || 1), product: f.product,
      order_type: f.mode === "enter" ? l.order_type || "MARKET" : "MARKET", price: price(l), trigger_price: Number(l.trigger_price) || 0 }));
    await addToBasket(items, `${items.length} leg(s)`);
  }

  function openPicker(kind) {
    A.picker = A.picker === kind ? null : kind;
    renderDetail();
  }

  // "2 MKT, 1 LMT": a basket's order types
  const typeCounts = (items) => Object.entries(items.reduce((m, it) => ({ ...m, [it.order_type]: (m[it.order_type] || 0) + 1 }), {}))
    .map(([t, n]) => `${n} ${typeText({ order_type: t }).split(" ")[0]}`).join(", ");

  // a basket's orders as legs (side, quantity and order type; in the algo's product)
  function basketPicker(f) {
    const bks = getBaskets();
    const add = async (b) => {
      // edits still unsaved in the Baskets tab are saved first, so the legs match what that tab shows
      if (!(await saveBasketEdits(b.id))) return;
      b = getBaskets().find((x) => x.id === b.id) || b;
      let n = 0;
      for (const it of b.items) {
        const i = it.instrument;
        if (!i) continue;
        const lot = i.lot_size || 1;
        if (it.qty % lot) { toast(`${i.symbol}: ${it.qty} isn't a whole number of lots; skipped`, "err"); continue; }
        f.legs.push({ token: i.token, symbol: i.symbol, side: it.side, lots: it.qty / lot, lot_size: lot, kind: i.kind, exchange: i.exchange, name: i.name, expiry: i.expiry, strike: i.strike, multiplier: i.multiplier || 1,
          tick_size: i.tick_size || null, order_type: it.order_type || "MARKET", price: it.price || 0, trigger_price: it.trigger_price || 0 });
        n++;
      }
      A.picker = null; touch(); renderDetail();
      toast(`Added ${n} leg(s) from basket "${b.name}"`, n ? "ok" : "err");
    };
    return el("div", { class: "picker" },
      el("div", { class: "ph" }, el("b", {}, "Add a basket's orders as legs"), el("span", { class: "spacer" }),
        el("button", { class: "btn small", onclick: () => openPicker(null) }, "Close")),
      el("div", { class: "pl" }, ...(bks.length ? bks.map((b) => el("div", { class: "pr", style: "grid-template-columns:1fr auto auto" },
        el("span", {}, b.name, basketDirty(b.id) ? el("span", { class: "muted", title: "Saved when you add it" }, " · unsaved edits") : null),
        el("span", { class: "muted" }, `${b.items.length} order(s)` + (b.items.length ? ` · ${typeCounts(b.items)}` : "")),
        el("button", { class: "btn small", disabled: !b.items.length, onclick: () => guarded(() => add(b)) }, "Add"))) : [el("div", { class: "empty" }, "No baskets yet: make one in the Baskets tab.")])));
  }

  function positionsPicker(f) {
    const list = el("div", { class: "pl" }, el("div", { class: "empty" }, "Loading positions…"));
    const box = el("div", { class: "picker" },
      el("div", { class: "ph" }, el("b", {}, "Your open positions"), el("span", { class: "spacer" }),
        el("button", { class: "btn small primary", onclick: () => guarded(addChecked) }, "Add selected"),
        el("button", { class: "btn small", onclick: () => openPicker(null) }, "Close")), list);
    let rows = [];
    api("/api/positions").then((pos) => {
      rows = pos.filter((p) => p.qty && p.token && !f.legs.some((l) => l.token === Number(p.token) && (l.held)));
      if (!rows.length) { list.replaceChildren(el("div", { class: "empty" }, "No open positions to add.")); return; }
      list.replaceChildren(...rows.map((p, i) => el("label", { class: "pr" },
        el("input", { type: "checkbox", dataset: { i } }), el("span", {}, p.symbol),
        el("span", { class: `num ${cls(p.qty)}` }, `${p.qty > 0 ? "+" : ""}${int(p.qty)}`),
        el("span", { class: `num ${cls(p.pnl)}` }, signed(p.pnl)))));
    }).catch((e) => list.replaceChildren(el("div", { class: "empty" }, e.message)));

    async function addChecked() {
      const picked = [...list.querySelectorAll("input:checked")].map((c) => rows[Number(c.dataset.i)]);
      if (!picked.length) { toast("Tick the positions to add", "err"); return; }
      // already a held leg (added since the list was drawn, or another product's row of it): one held leg per contract
      const isLeg = (p) => f.legs.some((l) => l.held && Number(l.token) === Number(p.token));
      const skipped = [];
      for (const p of picked) {
        if (isLeg(p)) { skipped.push(p.symbol); continue; }
        let inst;
        try { inst = await api(`/api/instrument/${p.token}`); } catch (e) { toast(`${p.symbol}: ${e.message}`, "err"); continue; }
        if (isLeg(p)) { skipped.push(p.symbol); continue; }  // checked again after the wait
        (A.posAvg ||= new Map()).set(Number(p.token), Number(p.avg_price));
        (A.posQty ||= new Map()).set(Number(p.token), Number(p.qty));
        pushLeg(f, inst, { token: inst.token, symbol: inst.symbol, side: p.qty > 0 ? "BUY" : "SELL",
          lots: Math.max(1, Math.round(Math.abs(p.qty) / inst.lot_size)), lot_size: inst.lot_size, kind: inst.kind, exchange: inst.exchange,
          name: inst.name, expiry: inst.expiry, strike: inst.strike, multiplier: inst.multiplier || 1, tick_size: inst.tick_size || null, held: true });
      }
      if (skipped.length) toast(`Already a leg: ${[...new Set(skipped)].join(", ")}`, "err");
      A.picker = null; touch(); renderDetail();
    }
    return box;
  }

  function numIn(obj, key, attrs = {}) {
    return el("input", { type: "number", value: obj[key] ?? "", ...attrs, oninput: (e) => { obj[key] = e.target.value === "" ? null : Number(e.target.value); touch(); } });
  }
  function textIn(obj, key, attrs = {}) {
    return el("input", { type: "text", value: obj[key] ?? "", ...attrs, oninput: (e) => { obj[key] = e.target.value; touch(); } });
  }

  // what an instrument is called inside a formula: indices and NSE stocks by name, everything else exchange-qualified
  function instRef(i) {
    const ref = i.kind === "IDX" ? i.name || i.symbol : i.exchange && !(i.kind === "EQ" && i.exchange === "NSE") ? `${i.exchange}:${i.symbol}` : i.symbol;
    return /[(),"]/.test(ref) ? `"${ref}"` : ref;
  }

  const INSERT_FNS = [
    ["LTP", "LTP · last price"], ["CHGPCT", "CHGPCT · day change %"], ["CHG", "CHG · day change"],
    ["OPEN", "OPEN · today's open"], ["HIGH", "HIGH · today's high"], ["LOW", "LOW · today's low"],
    ["CLOSE", "CLOSE · previous close"], ["BID", "BID"], ["ASK", "ASK"], ["VOLUME", "VOLUME"], ["OI", "OI · open interest"],
    ["IV", "IV · implied vol (options)"], ["DELTA", "DELTA (options)"], ["THETA", "THETA (options)"],
    ["POS", "POS · position qty"], ["AVGPRICE", "AVGPRICE · position avg"], ["PNL", "PNL · position P&L"],
    ["", "name only"],
  ];
  const ALGO_FNS = [
    ["ALGOPNL()", `This ${noun}'s combined P&L`],
    ["ALGOPEAK()", `Highest ALGOPNL() since ${isAlerts ? "Start" : "entry"}`],
    ...(isAlerts ? [["PNL()", "P&L of all your positions"]] : []),
    ["TIME()", "IST time; compared with H:MM (24-hour)"],
  ];
  // a formula test in the algo being edited: ALGOPNL() / ALGOPEAK() of this algo, or (not started) from these legs
  const testBody = (expr) => {
    const f = A.form;
    return f ? { expr, algo: f.id || null, mode: f.mode, legs: f.legs.map((l) => ({ token: Number(l.token), held: !!l.held })) } : { expr };
  };
  const OPERATORS = ["+", "-", "*", "/", ">", "<", ">=", "<=", "=", "(", ")", "AND(", "OR(", ","];

  // what the boxes call a function's inputs, and what an empty one means
  const INPUTS = { symbol: ["instrument"], option_symbol: ["option"], underlying: ["underlying"], expiry_n: ["expiry", "0 = nearest"], n: ["number"],
    "CE|PE": ["CE / PE"], "open|high|low|close|volume": ["value"], back: ["candles back", "0 = current"], steps: ["strikes from ATM", "0"], period: ["period (candles)"] };
  const UNITS = [["m", "minutes"], ["h", "hours"], ["D", "days"], ["W", "weeks"], ["mo", "months"]];
  const intervalText = (n, u) => `${n} ${UNITS.find((x) => x[0] === u)[1].slice(0, Number(n) === 1 ? -1 : undefined)}`;

  // what can go in for a name, an interval or a choice, as typed so far: [{ ref, label, note, fn }]
  async function inputHits(p, typed, legs) {
    const w = typed.trim().toUpperCase();
    if (p.kind === "choice") return p.choices.filter((x) => x.toUpperCase().startsWith(w)).map((x) => ({ ref: x, label: x }));
    if (p.kind === "interval") {
      const m = /^(\d+)\s*([a-z]*)$/i.exec(typed.trim());
      const list = !w ? ["1m", "5m", "15m", "30m", "1h", "1D", "1W", "1mo"] : m ? UNITS.filter(([u]) => u.toLowerCase().startsWith(m[2].toLowerCase())).map(([u]) => m[1] + u) : [];
      return list.map((x) => ({ ref: x, label: x, note: intervalText(...x.match(/^(\d+)(.*)$/).slice(1)) }));
    }
    if (p.kind === "underlying") return (await underlyings()).filter((x) => x.toUpperCase().startsWith(w)).slice(0, 30).map((x) => ({ ref: x, label: x }));
    const mine = legs.map((l, n) => ({ ref: l.atm ? `LEG(${n + 1})` : instRef(l), label: `Leg ${n + 1}`, note: legText(l) }))
      .filter((h) => !w || h.label.toUpperCase().replace(" ", "").startsWith(w.replace(" ", "")) || h.note.includes(w));
    if (!w) return mine;
    const fns = (A.fns || []).filter((f) => ["LEG", "OPT", "FUT"].includes(f.name) && f.name.startsWith(w)).map((f) => ({ fn: f, label: f.sig, note: f.desc }));
    const found = await api(`/api/search?q=${encodeURIComponent(typed.trim())}&limit=20&options=true`);
    return [...found.map((i) => ({ ref: instRef(i), label: instLabel(i), note: `${i.exchange} · ${i.symbol}` })), ...mine, ...fns];
  }
  const TEXT_KINDS = ["inst", "underlying", "interval", "choice"];

  function exprBox(obj, key, legs = []) {
    const out = el("span", { class: "test-out muted" });
    const input = textIn(obj, key, { class: "expr", placeholder: "Formula" });
    const edited = () => { out.textContent = ""; touch(); };  // a tested value is of the formula as it was
    // like clicking a cell in Excel: pick an instrument and it is written into the formula at the cursor
    let caret = null;
    const remember = () => { caret = [input.selectionStart, input.selectionEnd]; };
    ["keyup", "click", "select", "input", "blur"].forEach((ev) => input.addEventListener(ev, remember));
    const insert = (text) => {
      const v = input.value;
      const [s, e] = caret || [v.length, v.length];
      const before = v.slice(0, s), after = v.slice(e);
      const pad = before && !/[\s(,]$/.test(before) && !/^[),]/.test(text) ? " " : "";
      input.value = before + pad + text + after;
      obj[key] = input.value;
      edited();
      const pos = (before + pad + text).length;
      input.focus();
      input.setSelectionRange(pos, pos);
      caret = [pos, pos];
    };
    const fnSel = el("select", { title: "What to insert for the instrument you pick" },
      ...INSERT_FNS.map(([v, label]) => el("option", { value: v }, label)));
    const wrap = (ref) => (fnSel.value ? `${fnSel.value}(${ref})` : ref);

    // an instrument goes in as it is where a function takes one, and the cursor moves past it; elsewhere, wrapped
    const insertInst = (ref) => {
      const pos = caret ? caret[0] : input.value.length, t = inText(pos);
      if (!t || !["inst", "underlying"].includes(t.p.kind) || input.value.slice(t.s, t.e).trim()) { insert(wrap(ref)); return; }
      insert(ref);
      const n = callIn(input.value, caret[0]);
      if (n?.shut && n.close === caret[0] && t.fn.params.length === 1) go(caret[0] + 1);
    };
    const go = (pos) => { input.focus(); input.setSelectionRange(pos, pos); caret = [pos, pos]; hint(); };
    const fnOf = (c) => c && A.fns?.find((x) => x.name === c.name);
    // a function, in place of the n letters typed before the cursor; click: its first box is next
    const insertFn = (fn, typed = 0, click = false) => {
      const [s, e] = caret || [input.value.length, input.value.length];
      caret = [s - typed, e];
      const open = input.value[e] === "(";
      insert(fn.name + (open ? "" : "()"));
      go(caret[0] + (open ? 1 : fn.params.length ? -1 : 0));
      if (click) boxes.querySelector(".fb input, .fb select")?.focus(); else suggest();
    };

    // the inputs of the function the cursor is on, each in a box of its own
    const boxes = el("div", { class: "fn-boxes", hidden: true });
    let drawn = "";
    const hint = () => {
      if (document.activeElement !== input) return;
      const c = callAt(input.value, input.selectionStart), fn = fnOf(c), key2 = `${c?.at} ${input.value}`;
      if (key2 === drawn) return;
      drawn = key2;
      if (fn?.params.length) drawBoxes(c, fn); else { boxes.hidden = true; boxes.replaceChildren(); }
    };
    function drawBoxes(c, fn) {
      const at0 = c.at, args = argTexts(input.value, c);
      let end = c.shut ? c.close + 1 : c.close;
      const after = (n) => { let p = at0 + c.name.length + 1; for (let k = 0; k < n; k++) p += args[k].length + 2; return p + args[n].length; };
      // write the boxes back into the formula; the cursor goes after the function, or (inner) after that input
      const write = (inner = -1) => {
        const t = `${c.name}(${args.join(", ")})`, v = input.value.slice(0, at0) + t + input.value.slice(end);
        end = at0 + t.length;
        if (v !== input.value) { input.value = v; obj[key] = v; edited(); }
        const pos = inner >= 0 ? after(inner) : end;
        caret = [pos, pos];
        drawn = "";
      };
      const param = (n) => fn.params[n] || fn.params[fn.params.length - 1];
      const fill = (n) => { while (args.length <= n) args.push(args.length < n ? param(args.length).default : ""); };
      const set = (n, v) => {
        fill(n);
        args[n] = v.trim();
        while (args.length && !args[args.length - 1]) args.pop();
        write(param(n).kind === "formula" && args[n] ? n : -1);
        if (fn.params[0].repeats && n === rows.length - 1 && v.trim()) addRow(n + 1);
      };
      const rows = [];
      const next = (n) => { const f = rows[n + 1]?.querySelector("input, select"); if (f) f.focus(); else go(end); };
      const addRow = (n) => { const b = box(n, param(n)); rows.push(b); boxes.insertBefore(b, desc); };
      const onKey = (n) => (e) => { if (e.key === "Enter" && !e.defaultPrevented) { e.preventDefault(); next(n); } };
      function box(n, p) {
        const val = args[n] || "", [label, empty] = INPUTS[p.name] || [p.name];
        let ctl;
        const m = /^(\d*)\s*(m|h|D|W|mo)?$/.exec(val);
        if (p.kind === "interval" && m) {
          const num = el("input", { type: "number", min: "1", step: "1", value: m[1] || (val ? 1 : ""), style: "width:60px" });
          const unit = el("select", {}, ...UNITS.map(([u, t]) => el("option", { value: u, selected: u === (m[2] || "m") }, t)));
          const put = () => set(n, num.value ? `${num.value}${unit.value}` : "");
          num.addEventListener("input", put); unit.addEventListener("change", put);
          num.addEventListener("keydown", onKey(n)); unit.addEventListener("keydown", onKey(n));
          ctl = [num, unit];
        } else if (p.kind === "choice") {
          ctl = [el("select", { onchange: (e) => set(n, e.target.value), onkeydown: onKey(n) },
            ...["", ...p.choices].map((x) => el("option", { value: x, selected: x.toUpperCase() === val.replace(/"/g, "").toUpperCase() }, x || "-")))];
        } else if (p.kind === "inst" || p.kind === "underlying") {
          const f = el("input", { type: "text", value: val.replace(/^"(.*)"$/, "$1"), spellcheck: "false", placeholder: p.kind === "inst" ? "NIFTY, RELIANCE, NIFTY FUT…" : "NIFTY" });
          const list = hitList(f, p, () => f.value, (h) => {
            if (h.fn) { set(n, ""); fill(n); write(n); insertFn(h.fn, 0, true); return; }
            f.value = h.ref; set(n, h.ref); next(n);
          });
          f.addEventListener("input", () => { set(n, f.value); list.show(); });
          f.addEventListener("focus", () => { if (!f.value) list.show(); });
          f.addEventListener("keydown", onKey(n));
          ctl = [f, list.node];
        } else {
          const f = el("input", { type: "text", value: val, spellcheck: "false", placeholder: empty || p.default || "", class: p.kind === "formula" ? "wide" : "", oninput: (e) => set(n, e.target.value) });
          f.addEventListener("keydown", onKey(n));
          // what is picked below goes into this input
          if (p.kind === "formula") f.addEventListener("focus", () => { fill(n); write(n); });
          ctl = [f];
        }
        return el("label", { class: "fb" }, el("span", {}, label + (p.optional ? " (optional)" : "")), el("span", { class: "fb-in" }, ...ctl));
      }
      const desc = el("div", { class: "fb-desc muted" }, fn.desc);
      boxes.replaceChildren(el("code", {}, fn.name), desc);
      boxes.hidden = false;
      const count = fn.params[0].repeats ? Math.max(2, args.length + 1) : fn.params.length;
      for (let n = 0; n < count; n++) addRow(n);
    }

    // a list under an input box: what matches as it is typed; Enter, Tab or a click takes one
    function hitList(box, p, typed, take) {
      const node = el("div", { class: "xp-results fn-menu hidden" });
      let hits = [], on = -1, seq = 0, timer = null;
      const shut = () => { seq++; clearTimeout(timer); hits = []; node.classList.add("hidden"); };
      const mark = () => [...node.children].forEach((x, k) => { x.classList.toggle("on", k === on); if (k === on) x.scrollIntoView({ block: "nearest" }); });
      const show = () => {
        const mine = ++seq, w = typed();
        clearTimeout(timer);
        timer = setTimeout(async () => {
          let found = [];
          try { found = await inputHits(p, w, legs); } catch { /* it can still be typed */ }
          if (mine !== seq || document.activeElement !== box) return;
          hits = found; on = w.trim() ? 0 : -1;
          node.classList.toggle("hidden", !hits.length);
          node.replaceChildren(...hits.map((h) => el("div", { class: "xp-hit", onmousedown: (e) => { e.preventDefault(); shut(); take(h); } },
            el("code", {}, h.label), el("span", { class: "muted" }, h.note || ""))));
          mark();
        }, w.trim() && p.kind === "inst" ? 150 : 0);
      };
      box.addEventListener("blur", shut);
      box.addEventListener("keydown", (e) => {
        if (!hits.length) return;
        if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); on = e.key === "ArrowDown" ? (on + 1) % hits.length : (Math.max(on, 0) + hits.length - 1) % hits.length; mark(); }
        else if ((e.key === "Enter" || e.key === "Tab") && on >= 0) { e.preventDefault(); const h = hits[on]; shut(); take(h); }
        else if (e.key === "Escape") { e.preventDefault(); shut(); }
        else if (e.key === "ArrowLeft" || e.key === "ArrowRight") shut();
      });
      return { node, show, shut };
    }

    // typing: the functions that match the word at the cursor or, in a name, interval or choice, what can go there
    const menu = el("div", { class: "xp-results fn-menu hidden" });
    let found = [], at = 0, word = "";
    const shut = () => { found = []; menu.classList.add("hidden"); };
    const mark = () => [...menu.children].forEach((n, k) => { n.classList.toggle("on", k === at); if (k === at) n.scrollIntoView({ block: "nearest" }); });
    // the input the cursor is in, when it takes a name, an interval or a choice
    const inText = (pos = input.selectionStart) => {
      const c = callIn(input.value, pos), fn = fnOf(c);
      const n = c ? c.args.findIndex((x) => x.s <= pos && pos <= x.e) : -1, p = fn?.params[n];
      return p && TEXT_KINDS.includes(p.kind) ? { c, fn, n, p, s: c.args[n].s, e: c.args[n].e } : null;
    };
    const lists = new Map();
    const listFor = (p) => {
      if (!lists.has(p.kind + p.name)) {
        const l = hitList(input, p, () => { const t = inText(); return t ? input.value.slice(t.s, input.selectionStart) : ""; }, (h) => takeText(h));
        lists.set(p.kind + p.name, l); menuBox.append(l.node);
      }
      return lists.get(p.kind + p.name);
    };
    const takeText = (h) => {
      const t = inText();
      if (!t) return;
      const lead = /^\s*/.exec(input.value.slice(t.s, t.e))[0].length;
      caret = [t.s + lead, t.e];
      if (h.fn) { insertFn(h.fn); return; }
      const nextP = t.fn.params[t.n + 1], more = nextP && !nextP.optional && t.c.args.length === t.n + 1;
      insert(h.ref + (more ? ", " : t.c.shut || t.c.args.length > t.n + 1 ? "" : ")"));
      if (more) suggest();
      else if (t.c.shut && t.c.args.length === t.n + 1) go(caret[0] + 1);
      hint();
    };
    const suggest = () => {
      for (const l of lists.values()) l.shut();
      const pos = input.selectionStart, before = input.value.slice(0, pos), t = inText();
      if (t) {
        shut();
        const typed = input.value.slice(t.s, pos).trim();
        if (!/^["(]/.test(typed)) listFor(t.p).show();
        return;
      }
      word = (before.split('"').length % 2 ? /[A-Za-z][A-Za-z0-9]*$/.exec(before)?.[0] : "") || "";
      const w = word.toUpperCase(), rank = (f) => (f.name === w ? 0 : f.name.startsWith(w) ? 1 : f.name.includes(w) ? 2 : f.desc.toUpperCase().includes(w) && w.length > 2 ? 3 : 9);
      found = w && A.fns ? A.fns.filter((f) => rank(f) < 9).sort((x, y) => rank(x) - rank(y) || x.name.length - y.name.length).slice(0, 12) : [];
      if (!found.length) { shut(); return; }
      at = 0;
      menu.replaceChildren(...found.map((f) => el("div", { class: "xp-hit", onmousedown: (e) => { e.preventDefault(); accept(f); } },
        el("code", {}, f.sig), el("span", { class: "muted" }, f.desc))));
      menu.classList.remove("hidden"); mark();
    };
    const accept = (f) => { const n = word.length; remember(); shut(); insertFn(f, n); };
    input.addEventListener("input", () => { out.textContent = ""; suggest(); hint(); });
    ["keyup", "click", "focus"].forEach((ev) => input.addEventListener(ev, () => hint()));
    input.addEventListener("blur", shut);
    input.addEventListener("keydown", (e) => {
      const pos = input.selectionStart;
      if (e.key === ")" && input.value[pos] === ")" && pos === input.selectionEnd && calls(input.value).every((c) => c.shut)) { e.preventDefault(); go(pos + 1); return; }  // already closed
      if (!found.length) return;
      if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); at = (at + (e.key === "ArrowDown" ? 1 : found.length - 1)) % found.length; mark(); }
      else if (e.key === "Enter" || e.key === "Tab") { e.preventDefault(); accept(found[at]); }
      else if (e.key === "Escape") { e.preventDefault(); shut(); }
      else if (e.key === "ArrowLeft" || e.key === "ArrowRight") shut();
    });
    const menuBox = el("div", { class: "xp-search" }, input, menu);

    // every function by group, inserted by a click
    const groups = el("div", { class: "xp-row fn-groups" }), chips = el("div", { class: "xp-row fn-chips" });
    const drawFns = () => {
      const cats = [...new Set(A.fns.map((f) => f.cat))];
      if (!cats.includes(A.fnCat)) A.fnCat = cats[0];
      groups.replaceChildren(el("span", { class: "muted" }, "Functions"), ...cats.map((c) => el("button", { class: `fn-cat ${c === A.fnCat ? "on" : ""}`, onclick: () => { A.fnCat = c; drawFns(); } }, c)));
      chips.replaceChildren(...A.fns.filter((f) => f.cat === A.fnCat).map((f) => el("button", { class: "chip", title: `${f.sig}\n${f.desc}`, onclick: () => insertFn(f, 0, true) }, f.name)));
    };
    functions().then((list) => { A.fns = list; drawFns(); }).catch((e) => groups.replaceChildren(el("span", { class: "down" }, e.message)));

    // an ATM leg goes in as LEG(n), whatever its contract is by then
    const legChips = legs.map((l, n) => el("button", { class: "chip", title: l.atm ? "Its contract at that moment" : l.symbol,
      onclick: () => insertInst(l.atm ? `LEG(${n + 1})` : instRef(l)) }, `Leg ${n + 1}`, el("span", { class: "muted" }, legText(l))));
    const algoChips = ALGO_FNS.map(([fn, title]) => el("button", { class: "chip", title, onclick: () => insert(fn) }, fn));

    const results = el("div", { class: "xp-results hidden" });
    const search = el("input", { type: "text", class: "in", placeholder: "Search any instrument: SENSEX 85000 CE, CRUDEOIL FUT, RELIANCE…", style: "flex:1; min-width:220px" });
    let t = null;
    search.addEventListener("input", () => {
      clearTimeout(t);
      t = setTimeout(async () => {
        if (!search.value.trim()) { results.classList.add("hidden"); return; }
        try {
          const res = await api(`/api/search?q=${encodeURIComponent(search.value)}&limit=30&options=true`);
          results.replaceChildren(...(res.length ? res.map((i) => el("div", { class: "xp-hit", onclick: () => { insertInst(instRef(i)); search.value = ""; results.classList.add("hidden"); } },
            el("span", {}, instLabel(i)), el("span", { class: "muted" }, `${i.exchange} · ${i.symbol}`))) : [el("div", { class: "muted", style: "padding:6px 10px" }, "No match")]));
          results.classList.remove("hidden");
        } catch (e) { results.replaceChildren(el("div", { class: "muted" }, e.message)); }
      }, 150);
    });
    search.addEventListener("keydown", (e) => { if (e.key === "Escape") { search.value = ""; results.classList.add("hidden"); } });
    const ops = el("div", { class: "xp-ops" }, ...OPERATORS.map((o) => el("button", { class: "chip op", onclick: () => insert(o) }, o)),
      el("button", { class: "chip op", title: "Clear the formula", onclick: () => { input.value = ""; obj[key] = ""; edited(); caret = null; input.focus(); hint(); } }, "clear"));
    const tools = el("div", { class: "xp-tools" },
      groups, chips,
      el("div", { class: "xp-row" }, el("span", { class: "muted" }, "Insert"), fnSel, el("span", { class: "muted" }, "of"),
        el("div", { class: "xp-search" }, search, results)),
      el("div", { class: "xp-row" }, el("span", { class: "muted" }, `This ${noun}`), ...algoChips, ...legChips),
      ops);
    const test = async () => {
      const src = obj[key];
      try {
        const r = await api("/api/expr/test", { method: "POST", body: testBody(src || "") });
        if (obj[key] !== src) return;
        out.className = `test-out ${r.ok ? (r.value === true ? "up" : "muted") : "down"}`;
        out.textContent = r.ok ? `now: ${typeof r.value === "number" ? r.value.toFixed(2) : String(r.value).toUpperCase()}` : `${r.error} ${r.message}`;
      } catch (e) { if (obj[key] === src) out.textContent = e.message; }
    };
    return el("div", { style: "display:grid; gap:6px; width:100%" },
      el("div", { style: "display:flex; gap:8px; align-items:center" }, menuBox, el("button", { class: "btn small", onclick: test }, "Test"), out), boxes, tools);
  }

  // ---------------------------------------------------------------- custom rules: when <formula> is TRUE, then <what you choose>
  const actionText = (x) => (x.side === "CLOSE" ? "close" : `${x.side} ${int(x.qty || 0)}`)
    + ` ${x.leg != null ? `leg ${x.leg + 1} (now ${x.symbol})` : x.symbol || "?"}`
    + (x.order_type && x.order_type !== "MARKET" ? ` ${typeText(x)}` : "");

  // One rule list as a section: key "entry_rules" (an Enter algo's entry) or "rules" (exit). Joined by OR: each rule
  // acts when it is TRUE; by AND: they act together when every one is TRUE.
  function secRules(f, key) {
    const a = current();
    const editable = !ACTIVE.includes(a?.state);
    const entry = key === "entry_rules";
    const act = isAlerts ? "alert" : entry ? "enter" : "exit", label = isAlerts ? "Rule" : entry ? "Entry rule" : "Exit rule";
    const join = entry ? "entry_join" : "exit_join";
    const rules = f[key];
    const live = a && a.id === f.id ? a[key] || [] : [];
    // legs a rule's order can be on; before entry an ATM leg has no contract of its own yet
    const legInsts = f.legs.map((l, n) => ({ l, n })).filter(({ l }) => l.token && !(entry && l.atm));
    const onLeg = ({ l, n }) => ({ leg: l.atm ? n : null, token: l.token, symbol: l.symbol, lot_size: l.lot_size, tick_size: l.tick_size });
    const cards = rules.map((r, n) => {
      const thenSel = el("select", { onchange: (e) => {
        r.then = e.target.value;
        if (r.then === "basket" && !r.basket) r.basket = getBaskets()[0]?.id || "";
        if (r.then === "orders" && !r.actions.length && legInsts[0]) r.actions.push({ ...onLeg(legInsts[0]), side: "BUY", qty: legInsts[0].l.lot_size });
        touch(); renderDetail();
      } },
        el("option", { value: act, selected: r.then === act }, isAlerts ? "notify" : entry ? "enter: place the legs' orders" : "exit: square off every leg"),
        el("option", { value: "orders", selected: r.then === "orders" }, isAlerts ? "notify, naming these orders (not sent)" : "send these orders"),
        el("option", { value: "basket", selected: r.then === "basket" }, isAlerts ? "notify, naming a basket (not executed)" : "execute a basket"));
      const body = [];
      if (r.then === "basket") {
        const bks = getBaskets();
        const gone = !bks.some((b) => b.id === r.basket);  // deleted since: never switch to another one silently
        body.push(bks.length
          ? el("select", { class: "bk-sel", onchange: (e) => { r.basket = e.target.value; touch(); renderDetail(); } },
            gone ? el("option", { value: "", selected: true }, r.basket ? "its basket was deleted: pick one" : "pick a basket") : null,
            ...bks.map((b) => el("option", { value: b.id, selected: b.id === r.basket }, `${b.name} (${b.items.length} order(s))`)))
          : el("div", { class: "help" }, "No baskets yet: make one in the Baskets tab."));
      }
      if (isAlerts || r.then === "orders" || r.then === "basket") {
        if (r.then === "orders") body.push(...r.actions.map((x, k) => actionRow(r, x, k, legInsts, onLeg)));
        body.push(el("div", { class: "rc-opts" },
          r.then === "orders" ? el("button", { class: "btn small", onclick: () => { const i = legInsts[0]; r.actions.push(i ? { ...onLeg(i), side: "BUY", qty: i.l.lot_size } : { token: 0, side: "BUY", qty: 0 }); touch(); renderDetail(); } }, "+ Add order") : null,
          el("span", { class: "spacer" }),
          el("label", { title: "Re-arms after the condition goes FALSE" }, isAlerts ? "notify up to " : "fire up to ", numIn(r, "times", { min: "1", max: "100", step: "1", class: "w60" }), " time(s)"),
          el("label", { title: isAlerts ? "Ends the alert, other rules included" : "Stops the algo after its orders are sent" },
            el("input", { type: "checkbox", checked: !!r.stop, onchange: (e) => { r.stop = e.target.checked; touch(); } }), ` then stop the ${noun}`)));
      }
      const lr = live[n];
      return el("div", { class: "rule-card" },
        el("div", { class: "rc-head" }, el("b", {}, `${label} ${n + 1}`),
          textIn(r, "name", { placeholder: "name (optional)", class: "rc-name" }),
          el("span", { class: "rstat", "data-rule": `${key}:${n}` }, lr ? ruleStateText(lr, a) : ""), el("span", { class: "spacer" }),
          el("button", { class: "act", title: "Delete this rule", onclick: () => { rules.splice(n, 1); touch(); renderDetail(); } }, "×")),
        el("div", { class: "rc-lbl" }, "When this is TRUE"),
        exprBox(r, "when", f.legs),
        el("div", { class: "rc-lbl" }, "Then"),
        thenSel, ...body);
    });
    const help = entry
      ? "Checked until entry. TRUE: enter (the legs' orders), send orders, or execute a basket. None: enters at Start."
      : isAlerts
        ? "TRUE: notifies. No order is ever sent."
        : "Checked after entry. TRUE: square off every leg, send orders, or execute a basket. None: done once the orders fill.";
    return el("div", { class: "ad-sec" },
      el("h3", {}, isAlerts ? "Rules" : entry ? "Entry rules" : "Exit rules"),
      el("div", { class: "help" }, help),
      rules.length > 1 ? el("div", { class: "rule-join" }, el("span", { class: "muted" }, isAlerts ? "Notify when" : "Act when"),
        seg([["or", "ANY is TRUE (OR)"], ["and", "ALL are TRUE (AND)"]], f[join], (v) => { f[join] = v; touch(); renderDetail(); }, !editable)) : null,
      el("fieldset", { class: "plain", disabled: !editable }, ...cards,
        el("button", { class: "btn small", style: "margin-top:8px", onclick: () => { rules.push(newRule(act)); touch(); renderDetail(); } }, `+ Add ${label.toLowerCase()}`)));
  }

  // one order of a custom rule: instrument (a leg, or any other), BUY / SELL / close, quantity in units
  function actionRow(r, x, k, legInsts, onLeg) {
    const hint = el("span", { class: "muted", style: "font-size:11px" });
    // as typed: a quantity off a lot multiple stays red and blocks Save / Start
    const qty = el("input", { type: "number", class: "qty-in", min: "1", value: x.qty || "", placeholder: "qty", oninput: (e) => { x.qty = e.target.value; check(); touch(); } });
    const check = () => {
      const lot = x.lot_size || 1;
      const ok = x.side === "CLOSE" || isLotQty(x.qty, lot);
      qty.hidden = x.side === "CLOSE";
      qty.classList.toggle("bad", !ok && !!x.qty);
      hint.textContent = x.side === "CLOSE" ? "all held at that moment" : !x.qty ? "" : ok ? (lot > 1 ? `= ${x.qty / lot} lot(s)` : "") : `multiple of ${lot}`;
    };
    const isOn = ({ l, n }) => (l.atm ? x.leg === n : x.leg == null && Number(l.token) === Number(x.token));
    const mine = legInsts.find(isOn), others = x.token && !mine ? [x] : [];
    const search = el("div", { class: "xp-search", hidden: true });
    const inst = el("select", { onchange: (e) => {
      if (e.target.value === "other") { search.hidden = false; search.querySelector("input").focus(); return; }
      if (e.target.value === "same") return;
      const i = onLeg(legInsts.find(({ n }) => String(n) === e.target.value));
      Object.assign(x, i);
      if (i.leg != null) { x.price = 0; x.trigger_price = 0; if (needTrig(x.order_type)) x.order_type = "LIMIT"; }
      if (!x.qty) { x.qty = i.lot_size; qty.value = x.qty; }  // a typed quantity is kept (red if not a lot multiple)
      check(); touch(); renderDetail();
    } },
      ...legInsts.map((i) => el("option", { value: i.n, selected: i === mine }, `Leg ${i.n + 1} · ${legText(i.l)}`)),
      ...others.map((o) => el("option", { value: "same", selected: true }, o.symbol)),
      el("option", { value: "other", selected: !x.token }, "other instrument…"));
    // search any tradable instrument
    const q = el("input", { type: "text", class: "in", placeholder: "Search: NIFTY 26000 CE, RELIANCE…", style: "width:260px" });
    const res = el("div", { class: "xp-results hidden" });
    let t = null;
    q.addEventListener("input", () => {
      clearTimeout(t);
      t = setTimeout(async () => {
        if (!q.value.trim()) { res.classList.add("hidden"); return; }
        const hits = (await api(`/api/search?q=${encodeURIComponent(q.value)}&limit=30&options=true`)).filter((i) => i.tradable);
        res.replaceChildren(...(hits.length ? hits.map((i) => el("div", { class: "xp-hit", onclick: () => {
          Object.assign(x, { leg: null, token: i.token, symbol: i.symbol, lot_size: i.lot_size, tick_size: i.tick_size }); if (!x.qty) x.qty = i.lot_size; touch(); renderDetail();
        } }, el("span", {}, instLabel(i)), el("span", { class: "muted" }, `${i.exchange} · ${i.symbol}`))) : [el("div", { class: "muted", style: "padding:6px 10px" }, "No match")]));
        res.classList.remove("hidden");
      }, 150);
    });
    search.append(q, res);
    if (!x.token) search.hidden = false;
    const row = el("div", { class: "act-row" }, inst, search,
      el("select", { onchange: (e) => { x.side = e.target.value; check(); touch(); } },
        ...[["BUY", "BUY"], ["SELL", "SELL"], ["CLOSE", "close position"]].map(([v, l]) => el("option", { value: v, selected: x.side === v }, l))),
      typeCell(x), qty, hint,
      el("button", { class: "act", title: "Remove this order", onclick: () => { r.actions.splice(k, 1); touch(); renderDetail(); } }, "×"));
    check();
    return row;
  }

  function ruleStateText(r, a) {
    if (!ACTIVE.includes(a.state) && !r.fired) return "";
    const now = r.error ? `⚠ ${r.error}` : r.now === true ? "TRUE now" : r.now === false ? "FALSE now" : "";
    if (!isAlerts && r.then !== "orders" && r.then !== "basket") return ACTIVE.includes(a.state) ? now : "";
    const left = r.fired >= r.times ? "done" : ACTIVE.includes(a.state) ? (r.armed ? "armed" : "waits for FALSE to re-arm") : "";
    return [`${isAlerts ? "notified" : "fired"} ${r.fired}/${r.times}`, left, now].filter(Boolean).join(" · ");
  }

  // ---------------------------------------------------------------- live patching
  function patchLive() {
    const a = current();
    if (!a || !A.form || A.form.id !== a.id) { followAtm(null); return; }
    const stEl = $("detail").querySelector('[data-live="state"]');
    if (stEl && stEl.textContent !== stateText(a)) {
      // state changed under us (fill, exit, stop): rebuild so buttons match, unless the user is mid-edit
      if (!A.dirty) { A.form = toForm(a); renderDetail(); return; }
      stEl.textContent = stateText(a); stEl.className = `st ${a.state}`;
    }
    followAtm(a);
    const live = $("live");
    if (live) paintLive(live, a);
    for (const key of ["rules", "entry_rules"])
      (a[key] || []).forEach((r, n) => { const s = $("detail").querySelector(`.rstat[data-rule="${key}:${n}"]`); if (s) s.textContent = ruleStateText(r, a); });
    const legs = $("legs");
    if (legs) for (const [i, fl] of A.form.legs.entries()) {
      const l = serverLeg(fl, a), tr = legs.querySelector(`tr[data-i="${i}"]`);
      if (!l || !tr || l.status === "pending") continue;  // not started: paintDraftLegs shows live prices
      tr.querySelector('[data-c="entry"]').textContent = l.entry_price != null ? px(l.entry_price) : "-";
      tr.querySelector('[data-c="ltp"]').textContent = px(l.status === "closed" ? l.exit_price : l.ltp);
      const p = tr.querySelector('[data-c="pnl"]');
      p.textContent = l.pnl != null ? signed(l.pnl) : "-";
      p.className = `num ${cls(l.pnl)}`;
      const s = tr.querySelector('[data-c="status"]');
      let [label, why, tone] = legStatus(l.status);
      if (l.held && a.mode === "enter" && a.state === "waiting" && l.status === "open") {
        label = l.adjust ? `held ${signedQty(l.qty)} · ${sideQty(l.adjust)} at entry` : "held · waiting";
        why = l.adjust ? `${sideQty(l.adjust)} at entry → ${signedQty(l.qty + l.adjust)}` : "Held; no order";
      }
      if (l.held && a.mode === "enter" && a.state === "waiting" && l.status === "pending") { label = "not held · waiting"; why = "Not held; ordered in full at entry"; }
      if (l.adjusting) { label = "ordering"; why = `${sideQty(l.adjust)} sent`; }
      if (l.adjusted && l.status === "open") { label = `open · now ${signedQty(l.qty)}`; why = `${signedQty(l.qty)} @ ${px(l.entry_price)}`; }
      s.textContent = label;
      s.title = why + (l.note ? `\n${l.note}` : "");
      s.className = `l lst ${tone}`;
    }
    const log = $("log");
    if (log) log.replaceChildren(...(a.log.length ? a.log.map((e) => el("div", { class: `e ${e.level}` }, el("span", { class: "muted" }, e.time), el("span", {}, e.msg)))
      : [el("div", { class: "muted" }, "Nothing yet")]));
  }

  // Legs that aren't running yet (just added, unsaved, or a saved draft) still show live numbers:
  // LTP from the browser's own price feed; for held legs also the entry (your position's average
  // price) and P&L. Other legs get theirs when they fill (an algo) / when you press Start (an alert).
  // force: read them now (Start's confirmation), not a copy up to 15 s old. Returns whether this read worked.
  async function loadPositionAverages(force = false) {
    if (!force && A.posAt && Date.now() - A.posAt < 15000) return A.posOk;
    A.posAt = Date.now();
    const seq = A.posSeq = (A.posSeq || 0) + 1;
    let ok = false;
    try {
      const pos = await api("/api/positions");
      ok = true;
      if (seq < (A.posDone || 0)) return ok;  // a later read already landed: never paint an older one over it
      A.posDone = seq;
      A.posRows = new Map();
      for (const p of pos.filter((p) => p.qty && p.token)) A.posRows.set(Number(p.token), [...(A.posRows.get(Number(p.token)) || []), p]);
      const picked = [...A.posRows].map(([t, rows]) => [t, pickRow(rows, A.form?.product || "NRML")]);
      A.posAvg = new Map(picked.map(([t, p]) => [t, Number(p.avg_price)]));
      A.posQty = new Map(picked.map(([t, p]) => [t, Number(p.qty)]));
      A.posRow = new Map(picked);
    } catch { A.posAvg = A.posAvg || new Map(); }
    if (seq === A.posSeq) A.posOk = ok;
    paintDraftLegs();
    return ok;
  }

  function paintDraftLegs() {
    const f = A.form, box = $("legs");
    if (!f) return;
    const a = current();
    // boxes that can't go out as typed: Save and Start refuse them
    const problems = ACTIVE.includes(a?.state) ? [] : formProblems(f);
    const blocked = [];
    for (const [i, l] of (box ? f.legs : []).entries()) {
      const sv = serverLeg(l, a);
      if (sv && sv.status !== "pending") continue;  // running: the server's numbers win (patchLive)
      const tr = box.querySelector(`tr[data-i="${i}"]`);
      if (!tr) continue;
      const ltp = Feed.get(l.token)?.ltp;
      const fromPosition = l.held;
      const entry = fromPosition && A.posAvg ? A.posAvg.get(Number(l.token)) : undefined;
      const qty = (l.side === "SELL" ? -1 : 1) * l.lots * (l.lot_size || 1);
      const plan = l.held ? heldPlan(l) : null;
      const pnlQty = plan ? plan.adopt : qty;  // an Enter held leg: P&L of what you hold now, not of the target
      // a held leg: Kite's P&L column for the contract, moved on with the live price
      const row = fromPosition && A.posRow ? A.posRow.get(Number(l.token)) : undefined;
      const pnl = row ? Number(row.pnl) + (ltp != null && row.ltp ? (ltp - row.ltp) * row.qty * (row.multiplier || 1) : 0)
        : entry != null && ltp != null && pnlQty ? (ltp - entry) * pnlQty * (l.multiplier || 1) : null;
      tr.querySelector('[data-c="entry"]').textContent = entry != null ? px(entry) : "-";
      tr.querySelector('[data-c="entry"]').title = entry != null ? "Your position's average price" : `Set at ${isAlerts ? "Start" : "entry"}`;
      tr.querySelector('[data-c="ltp"]').textContent = ltp != null ? px(ltp) : "-";
      const p = tr.querySelector('[data-c="pnl"]');
      p.textContent = pnl != null ? signed(pnl) : "-";
      p.className = `num ${cls(pnl)}`;
      const bad = legProblem(l, f.mode);
      const [label, why, tone] = bad ? ["correct it", bad, "down"] : draftStatus(l);
      const st = tr.querySelector('[data-c="status"]');
      st.textContent = label; st.title = why; st.className = `l lst ${tone}`;
      if (tone === "down" && !bad) blocked.push(`${l.symbol}: ${why}`);
    }
    if (!ACTIVE.includes(a?.state)) {
      const anyRules = f.entry_rules.length || f.rules.length;
      const ruleSends = [...f.entry_rules, ...f.rules].some((r) => r.then === "orders" || r.then === "basket");
      const legSends = f.legs.some((l) => !l.held || heldPlan(l)?.order);
      const known = !f.legs.some((l) => l.held) || A.posQty;  // held legs: wait for the positions
      if (isAlerts) {
        if (!f.rules.length) blocked.push("No rules: add one");
        else if (!f.legs.length && f.rules.some((r) => /\bALGO(PNL|PEAK)\b/i.test(r.when))) blocked.push("ALGOPNL() / ALGOPEAK() need legs. For your positions without legs: PNL()");
      }
      else if (!f.legs.length) { if (anyRules && !ruleSends) blocked.push("No legs: add legs, or a rule that sends orders or executes a basket"); }
      else if (known && !legSends && !anyRules) blocked.push("Nothing to do: no orders to send and no rules");
    }
    // say it in plain sight, not just on hover: these legs stop the algo from starting
    const warn = $("block");
    if (warn) {
      const list = (head, items) => (items.length ? [el("div", {}, el("b", {}, head), ...items.flatMap((b, i) => [i ? el("br") : "", b]))] : []);
      warn.hidden = !blocked.length && !problems.length;
      warn.replaceChildren(...list("Correct before Save / Start: ", problems), ...list("Can't start yet: ", blocked));
    }
  }

  // Status of a leg, with what it means (shown on hover) and a colour.
  const LEG_STATUS = {
    pending: ["waiting", "No order yet", "muted"],
    entering: ["entering", "Entry order sent", "warn"],
    open: ["open", "In position; exit rules checked every second", "up"],
    exiting: ["exiting", "Exit order sent", "warn"],
    closed: ["closed", "Exited", "muted"],
    left: ["left open", "Algo done; position left as is", "muted"],
    error: ["error", "Order failed; see the log", "down"],
    unsent: ["not sent", "Order not sent; see the log", "muted"],
  };
  function legStatus(status) {
    if (isAlerts && status === "open") return ["followed", "Its P&L counts in ALGOPNL()", "up"];
    if (isAlerts && status === "closed") return ["ended", "Followed until the alert ended", "muted"];
    return LEG_STATUS[status] || [status || "-", "", ""];
  }

  // Before the start: what will happen to this leg when you press Start.
  function draftStatus(l) {
    if (!l.held) return isAlerts ? ["from Start", "P&L counts from its price at Start", "muted"] : ["new", l.atm ? "ATM is worked out again at entry, then ordered" : "Ordered when the entry condition is met", "muted"];
    if (!A.posQty) return ["checking…", "Looking up your positions", "muted"];
    const held = A.posQty.get(Number(l.token)) || 0;
    if (isAlerts) return held ? [`held ${signedQty(held)}`, "Kite's P&L for this contract", "up"] : ["not held", "P&L counts from its price at Start", "warn"];
    // a held leg: its order is sent at entry as typed, on top of what you hold
    const p = heldPlan(l);
    if (!held) return [`not held · ${sideQty(p.order)} at entry`, `Not held. ${sideQty(p.order)} at entry`, "warn"];
    return [`held ${signedQty(held)} · ${sideQty(p.order)} at entry`, `Holding ${signedQty(held)}. ${sideQty(p.order)} at entry → ${p.after ? signedQty(p.after) : "flat"}`, "warn"];
  }

  function paintLive(box, a) {
    const stat = (k, v, c = "", big = false) => el("div", {}, el("div", { class: "k" }, k), el("div", { class: `v ${big ? "big" : ""} ${c}` }, v));
    const listText = (rules, join) => !rules.length ? "none" : rules.length === 1 ? "1 rule" : `${join === "and" ? "ALL" : "ANY"} of ${rules.length}`;
    const kids = [
      ...(isAlerts && !a.legs.length ? [] : [a.state === "waiting" && !a.legs.some((l) => l.status === "open") ? stat("Combined P&L", "not entered", "muted", true)
        : a.state === "waiting" ? stat("Held P&L (waiting)", signed(a.pnl), cls(a.pnl), true)
        : stat(a.state === "done" && !isAlerts ? "Realised P&L" : "Combined P&L", signed(a.pnl), cls(a.pnl), true),
      stat("Peak", a.peak != null ? signed(a.peak) : "-"),
      // 0: it was never in loss
      stat("Max loss", a.low == null ? "-" : a.low < 0 ? signed(a.low) : "0", a.low < 0 ? "down" : "")]),
      isAlerts ? null : stat("Entry", listText(a.entry_rules || [], a.entry_join), "muted"),
      stat(isAlerts ? "Rules" : "Exit", listText(a.rules || [], a.exit_join), "muted"),
    ].filter(Boolean);
    const notes = [];
    if (a.state === "waiting") notes.push(entryText(a));
    if (a.exit_reason && ["exiting", "done", "stopped"].includes(a.state)) notes.push(isAlerts ? `Ended: ${a.exit_reason}` : `Exit reason: ${a.exit_reason}`);
    if (notes.length) kids.push(el("div", { class: "reason" }, notes.join(" · ")));
    box.replaceChildren(...kids);
  }

  return { init, update, add };
}

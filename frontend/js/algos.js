// Algos: build groups of legs with entry / exit rules; the server monitors and acts on them.
import { api, Feed } from "./api.js";
import { px, int, cls, signed, el, toast, instLabel, expiryLabel } from "./fmt.js";
import { addToBasket, getBaskets, loadBaskets } from "./baskets.js";
import { getOrderMode } from "./orders.js";
import { play, soundOn, setSoundOn } from "./sound.js";

const A = { list: [], sel: null, form: null, dirty: false, picker: null, functions: null, desk: null };

const ACTIVE = ["waiting", "entering", "running", "exiting"];
const STATE_TEXT = { draft: "draft", waiting: "waiting", entering: "entering", running: "running", exiting: "exiting", stopped: "stopped", done: "done" };

const blankExits = () => ({
  target: { on: false, value: 1000 },
  stoploss: { on: false, value: 1000 },
  floor: { on: false, value: 1500 },
  trail: { on: false, activate: 1000, trail: 300 },
  time: { on: false, at: "15:15" },
  spot: { on: false, symbol: "NIFTY", above: null, below: null },
  leg_sl: { on: false, pct: 50 },
  expr: { on: false, expr: "" },
  compare: { on: false, op: "above", margin: 0, action: "A" },
});

export async function initAlgos() {
  document.getElementById("al-new").addEventListener("click", newAlgo);
  document.getElementById("al-panic").addEventListener("click", panic);
  try { A.desk = (await api("/api/status")).desk; } catch { /* events then aren't filtered */ }
  Feed.onEvent((ev) => {
    if (ev.desk && A.desk && ev.desk !== A.desk) return;  // the other desk's algos (paper vs live)
    if (ev.type === "algos") { A.list = ev.algos; renderList(); patchLive(); }
    else if (ev.type === "algo_log") notify(ev);
  });
  Feed.onTicks((batch) => {
    if (A.form && batch.some((t) => A.form.legs.some((l) => Number(l.token) === t.token))) paintDraftLegs();
  });
  const snd = document.getElementById("al-sound");
  const drawSound = () => { snd.textContent = soundOn() ? "🔔 Sound on" : "🔕 Sound off"; snd.classList.toggle("off", !soundOn()); };
  snd.addEventListener("click", () => { setSoundOn(!soundOn()); drawSound(); if (soundOn()) play("condition", true); });
  drawSound();
  // the algo list: a column on the left (side) or a row of tabs above the editor (top); remembered
  const layout = document.getElementById("al-layout");
  const setLayout = (l) => {
    localStorage.setItem("al-layout", l);
    document.querySelector(".algo-split").classList.toggle("top", l === "top");
    layout.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.l === l));
  };
  layout.addEventListener("click", (e) => { if (e.target.dataset.l) setLayout(e.target.dataset.l); });
  setLayout(localStorage.getItem("al-layout") === "top" ? "top" : "side");
  await loadBaskets();  // for rules that execute a basket
  try { A.list = await api("/api/algos"); } catch (e) { toast(`Algos: ${e.message}`, "err"); }
  renderList();
  if (A.list.length) select(A.list[0].id); else renderEmpty();
}

// What an algo did, as the server tagged it: a sound for each kind, and a message.
//   condition: a rule / entry condition was met -> chime, message that stays until clicked, desktop notification
//   order / fill: an order was sent / filled   -> beep or ping, short message
//   error: an order failed or was refused       -> buzz, error message, desktop notification
function notify(ev) {
  const kind = ev.notify, msg = ev.entry.msg;
  if (!kind) return;
  play(kind);
  if (kind === "condition") {
    const t = el("div", { class: "toast alert", title: "Click to dismiss", onclick: () => t.remove() }, el("b", {}, ev.name), el("div", {}, msg));
    document.getElementById("toasts").append(t);
  } else toast(`${ev.name}: ${msg}`, kind === "error" ? "err" : "ok");
  if ((kind === "condition" || kind === "error") && document.hidden && "Notification" in window && Notification.permission === "granted")
    new Notification(ev.name, { body: msg });
}

const current = () => A.list.find((a) => a.id === A.sel);
const legKey = (l) => `${l.token}:${l.held ? "h" : "n"}`;
const legsEditable = (a) => !a || (["draft", "done", "stopped"].includes(a.state) && !a.legs.some((l) => l.status === "open"));

function renderEmpty() {
  document.getElementById("al-detail").replaceChildren(el("div", { class: "empty", style: "padding:60px" },
    "No algos yet. Click “+ New algo” to group some legs and give them exit rules."));
}

// ---------------------------------------------------------------- list
function renderList() {
  const box = document.getElementById("al-list");
  const active = A.list.filter((a) => ACTIVE.includes(a.state));
  document.getElementById("al-summary").textContent = A.list.length ? `${active.length} active · ${A.list.length} total · orders: ${getOrderMode().toUpperCase()}` : "";
  if (!A.list.length && !A.form) { box.replaceChildren(el("div", { class: "empty" }, "No algos")); return; }
  const cards = A.list.map((a) => {
    const open = a.legs.filter((l) => l.status === "open").length;
    const sub = a.state === "waiting" ? entryText(a.entry) : a.state === "done" ? (a.exit_reason || "finished") :
      `${a.mode === "watch" ? "Watching" : "Trading"} ${a.legs.length} leg(s)${open && open !== a.legs.length ? ` · ${open} open` : ""}`;
    const showPnl = !["draft", "waiting"].includes(a.state);
    return el("div", { class: `algo-card ${a.id === A.sel ? "sel" : ""}`, onclick: () => select(a.id) },
      el("div", { class: "row" }, el("span", { class: "nm" }, a.name), el("span", { class: `st ${a.state}` }, STATE_TEXT[a.state] || a.state)),
      el("div", { class: "row" }, el("span", { class: "sub", style: "flex:1" }, sub),
        showPnl ? el("span", { class: `pnl ${cls(a.pnl)}` }, signed(a.pnl, 0)) : null));
  });
  if (A.form && !A.form.id) cards.unshift(el("div", { class: "algo-card sel" }, el("div", { class: "row" }, el("span", { class: "nm" }, A.form.name || "New algo"), el("span", { class: "st" }, "unsaved"))));
  box.replaceChildren(...cards);
}

function entryText(e) {
  if (!e) return "";
  if (e.type === "now") return "Enters immediately";
  if (e.type === "time") return `Enters at ${e.time}`;
  if (e.type === "cross_above") return `Enters when ${e.symbol} crosses above ${e.level}`;
  if (e.type === "cross_below") return `Enters when ${e.symbol} crosses below ${e.level}`;
  if (e.type === "pnl_above" || e.type === "pnl_below")
    return `Enters when ${pnlScopeText(e.scope)} P&L ${e.type === "pnl_above" ? "rises above" : "falls below"} ₹${int(e.pnl || 0)}`;
  if (e.type === "custom") return "Enters when an entry rule says enter";
  return `Enters when ${e.expr} turns TRUE`;
}

const pnlScopeText = (scope) => (scope === "A" || scope === "B" ? `group ${scope}'s held` : "the held legs'");
const pnlEntryGroup = (f) => f.entry.type.startsWith("pnl") && (f.entry.scope === "A" || f.entry.scope === "B");

// What a held leg of an Enter algo does at Start / entry, from your positions right now (null until they load).
// The leg is the position you want after entry: what you hold is adopted, the difference is ordered.
function heldPlan(l) {
  if (!A.posQty) return null;
  const held = A.posQty.get(Number(l.token)) || 0;
  const want = (l.side === "SELL" ? -1 : 1) * l.lots * (l.lot_size || 1);
  // left exactly as your position: tracked only; anything else is the order sent at entry, as typed
  if (!held) return { held, want, order: want, adopt: 0, after: want };
  if (want === held) return { held, want, order: 0, adopt: held, after: held };
  return { held, want, order: want, adopt: held, after: held + want };
}
const sideQty = (q) => `${q > 0 ? "BUY" : "SELL"} ${int(Math.abs(q))}`;
const signedQty = (q) => `${q > 0 ? "+" : ""}${int(q)}`;

// ---------------------------------------------------------------- selection / form
const ruleForm = (r) => ({ name: r.name, when: r.when, then: r.then, times: r.times, stop: r.stop, basket: r.basket || "", actions: r.actions.map((x) => ({ ...x })) });

function toForm(a) {
  return {
    id: a.id, name: a.name, mode: a.mode, product: a.product,
    legs: a.legs.map((l) => ({ token: l.token, symbol: l.symbol, side: l.side, lots: l.lots, lot_size: l.lot_size, kind: l.kind, exchange: l.exchange, group: l.group || "A", multiplier: l.multiplier || 1, held: !!l.held })),
    entry: { ...a.entry }, exits: JSON.parse(JSON.stringify(a.exits)),
    rules: (a.rules || []).map(ruleForm), entry_rules: (a.entry_rules || []).map(ruleForm),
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

function newAlgo() {
  if (A.dirty && !confirm("Discard unsaved changes?")) return;
  A.sel = null; A.dirty = true; A.picker = null;
  A.form = { id: null, name: "New algo", mode: "enter", product: "NRML", legs: [],
    entry: { type: "now", time: "09:20", symbol: "NIFTY", level: null, expr: "" }, exits: blankExits(), rules: [], entry_rules: [] };
  renderList();
  renderDetail();
}

// From the sidebar (watchlist, positions, orders): add an instrument as a leg of the algo being edited, or of a
// new one if the selected algo can't take legs now. leg: { side, qty (units; signed for a held position), held, avg_price }
export function addToAlgo(inst, leg = {}) {
  document.querySelector('#main-tabs [data-view="algos"]')?.click();
  if (!A.form || !legsEditable(current())) {
    newAlgo();
    if (!A.form || A.form.id) return;  // kept the unsaved changes instead
  }
  const f = A.form;
  if (!inst.tradable && f.mode !== "watch") { toast(`${instLabel(inst)}: not tradable; only a Watch-only algo can take it`, "err"); return; }
  const held = !!leg.held;
  if (f.legs.some((l) => Number(l.token) === inst.token && !!l.held === held)) { toast(`${instLabel(inst)} is already a leg`, "err"); return; }
  const lot = inst.lot_size || 1;
  if (held) {
    (A.posAvg ||= new Map()).set(inst.token, Number(leg.avg_price) || 0);
    (A.posQty ||= new Map()).set(inst.token, Number(leg.qty));
  }
  const side = held ? (leg.qty > 0 ? "BUY" : "SELL") : leg.side || "BUY";
  const lots = Math.max(1, Math.round(Math.abs(Number(leg.qty) || lot) / lot));
  f.legs.push({ token: inst.token, symbol: inst.symbol, side, lots, lot_size: lot, kind: inst.kind, exchange: inst.exchange,
    group: "A", multiplier: inst.multiplier || 1, ...(held ? { held: true } : {}) });
  touch(); renderDetail();
  toast(`Added ${held ? "held " : ""}${side} ${int(lots * lot)} ${instLabel(inst)} to "${f.name}"`, "ok");
}

const touch = () => { A.dirty = true; const b = document.getElementById("al-save"); if (b) b.disabled = false; paintDraftLegs(); };

function payload() {
  const f = A.form;
  const body = { name: f.name, mode: f.mode, product: f.product, entry: f.entry, exits: f.exits };
  if (!ACTIVE.includes(current()?.state)) {
    const out = (r, then) => ({ name: r.name, when: r.when, then, times: Number(r.times) || 1, stop: !!r.stop, basket: then === "basket" ? r.basket : "",
      actions: then === "orders" ? r.actions.map((x) => ({ token: Number(x.token), side: x.side, qty: Number(x.qty) || 0 })) : [] });
    body.rules = f.rules.map((r) => out(r, f.mode === "watch" ? "exit" : r.then));
    body.entry_rules = f.mode === "enter" ? f.entry_rules.map((r) => out(r, r.then)) : [];
  }
  if (legsEditable(current())) body.legs = f.legs.map((l) => ({ token: l.token, side: l.side, lots: Number(l.lots) || 1, group: l.group || "A", held: !!l.held }));
  return body;
}

async function save(quiet = false) {
  try {
    const a = A.form.id
      ? await api(`/api/algos/${A.form.id}`, { method: "PUT", body: payload() })
      : await api("/api/algos", { method: "POST", body: payload() });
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

async function action(kind) {
  if (kind === "start" && (A.dirty || !A.form.id) && !(await save(true))) return;
  const a = current();
  if (kind === "start") {
    const mode = getOrderMode();
    const f = A.form;
    if (f.mode === "watch") {
      if (!confirm(`Start watching "${f.name}"?\n\nIt tracks ${f.legs.length} leg(s) from their prices right now and alerts you when a rule is met. No orders are sent.`)) return;
    } else {
      let what = (() => {
          // spell out every order it will send, so nothing comes as a surprise
          const orders = [];
          for (const l of f.legs) {
            if (!l.held) { orders.push(`${l.side} ${int(l.lots * (l.lot_size || 1))} ${l.symbol} (new trade)`); continue; }
            const p = heldPlan(l);
            if (p && p.order) orders.push(`${sideQty(p.order)} ${l.symbol} (you hold ${signedQty(p.held)} → ${p.after ? signedQty(p.after) : "flat"})`);
          }
          const keep = f.legs.filter((l) => l.held && heldPlan(l)?.order === 0).length;
          const exits = Object.values(f.exits).some((r) => r.on);
          const when = entryText(f.entry).replace(/^Enters /, "");
          return `${when[0].toUpperCase()}${when.slice(1)}, it sends:\n  ${orders.join("\n  ") || "nothing"}\n` +
            (keep ? `${keep} held position(s) are only tracked (no order).\n` : "") +
            (exits ? "Then it exits everything by the exit rules" : "Then it stops: no exit rules are ticked, so your positions are left alone");
        })();
      const where = mode === "live" ? "REAL orders through Kite" : mode === "paper" ? "paper (simulated) orders" : "orders (live orders are locked, so they will be refused)";
      const ruleLines = [];
      const sets = [["Entry rule", f.mode === "enter" ? f.entry_rules : []], ["Custom rule", f.rules]];
      for (const [label, rules] of sets) for (const [n, r] of rules.entries()) {
        if (!["orders", "basket", "enter"].includes(r.then)) continue;
        let now = "";
        try { const t = await api("/api/expr/test", { method: "POST", body: { expr: r.when } }); now = t.ok && t.value === true ? "\n    ⚠ TRUE NOW: fires as soon as it starts" : ""; } catch { /* the server checks it too */ }
        const does = r.then === "enter" ? "enter" : r.then === "basket" ? `execute basket "${basketName(r.basket)}"` : r.actions.map(actionText).join(", ");
        ruleLines.push(`${label} ${n + 1}: when ${r.when} → ${does}${r.then !== "enter" && r.times > 1 ? ` (up to ${r.times} times)` : ""}${now}`);
      }
      if (ruleLines.length) what += `\n\nCustom rules:\n${ruleLines.join("\n")}`;
      if (!confirm(`Start "${f.name}"?\n\n${what}.\n\nUsing ${where}.`)) return;
    }
  }
  if (kind === "start" && "Notification" in window && Notification.permission === "default") Notification.requestPermission();
  if (kind === "exit" && !confirm(a.mode === "watch" ? `Stop watching "${a.name}" and mark its legs closed at the last price? No orders are sent.` : `Square off all open legs of "${a.name}" at market now?`)) return;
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
  } catch (e) { toast(e.message, "err"); }
}

async function panic() {
  const n = A.list.filter((a) => ACTIVE.includes(a.state)).length;
  if (!n) { toast("No active algos"); return; }
  if (!confirm(`Square off the open legs of every algo and stop the waiting ones (${n} active)?`)) return;
  try { const r = await api("/api/algos/panic", { method: "POST" }); toast(`Exiting ${r.exiting} algo(s)`, "ok"); } catch (e) { toast(e.message, "err"); }
}

// ---------------------------------------------------------------- detail
function renderDetail() {
  const f = A.form, a = current();
  const box = document.getElementById("al-detail");
  const state = a ? a.state : "draft";
  const busy = ["entering", "exiting"].includes(state);
  const hasOpen = a && a.legs.some((l) => l.status === "open");

  const name = el("input", { class: "nm", value: f.name, oninput: (e) => { f.name = e.target.value; touch(); } });
  const btns = [];
  btns.push(el("button", { class: "btn small", id: "al-save", disabled: !A.dirty || busy, onclick: () => save() }, "Save"));
  if (!a || ["draft", "done", "stopped"].includes(state))
    btns.push(el("button", { class: "btn small primary", onclick: () => action("start") }, state === "stopped" && hasOpen ? "Resume" : "Start"));
  if (["waiting", "running"].includes(state)) btns.push(el("button", { class: "btn small", onclick: () => action("stop") }, state === "running" ? "Stop monitoring" : "Stop"));
  if (hasOpen && !busy) btns.push(el("button", { class: "btn small sell", onclick: () => action("exit") }, f.mode === "watch" ? "Close now" : "Exit now"));
  if (a && !ACTIVE.includes(state)) btns.push(el("button", { class: "btn small", onclick: () => action("delete") }, "Delete"));

  const parts = [
    el("div", { class: "ad-head" }, name, el("span", { class: `st ${state}`, "data-live": "state" }, a ? STATE_TEXT[state] : "unsaved"), el("div", { class: "spacer" }), ...btns),
  ];
  if (a && state !== "draft") parts.push(el("div", { class: "live", id: "al-live" }));
  parts.push(secMode(f, a), secLegs(f, a));
  if (f.mode === "enter") parts.push(secEntry(f));
  parts.push(secExits(f));
  if (a) parts.push(el("div", { class: "ad-sec" }, el("h3", {}, "Activity"), el("div", { class: "alog", id: "al-log" })));
  box.replaceChildren(...parts);
  if (f.legs.length) {
    Feed.subscribe(f.legs.map((l) => Number(l.token)));
    if (f.mode === "enter" && f.legs.some((l) => l.held)) loadPositionAverages();
  }
  paintDraftLegs();
  patchLive();
}

function seg(options, value, onpick, disabled = false) {
  return el("div", { class: "seg" }, ...options.map(([v, label]) =>
    el("button", { class: v === value ? "on" : "", disabled, onclick: () => { if (!disabled) onpick(v); } }, label)));
}

function secMode(f, a) {
  const locked = !legsEditable(a);
  return el("div", { class: "ad-sec" },
    el("h3", {}, "Type"),
    el("div", { style: "display:flex; gap:14px; align-items:center; flex-wrap:wrap" },
      seg([["enter", "Enter new trades"], ["watch", "Watch only (no orders)"]], f.mode, (v) => { f.mode = v; touch(); renderDetail(); }, locked),
      el("label", { class: "muted", style: "font-size:12px" }, "Product ",
        el("select", { onchange: (e) => { f.product = e.target.value; touch(); } }, ...["NRML", "MIS", "CNC"].map((p) => el("option", { selected: p === f.product }, p))))),
    el("div", { class: "help", style: "margin:8px 0 0" }, f.mode === "watch"
      ? "No orders. P&L from the prices at Start; a met rule alerts and marks the legs closed."
      : "Sends the legs' orders when the entry condition is met, then exits by the rules. Held legs (+ From my positions): unchanged = monitored, no order; changed side / quantity = that order at entry."));
}

function secLegs(f, a) {
  const editable = legsEditable(a);
  const live = new Map((a ? a.legs : []).map((l) => [legKey(l), l]));
  const grouped = f.exits.compare.on || pnlEntryGroup(f) || f.legs.some((l) => l.group === "B");
  const cols = ["Instrument", "Side", ...(grouped ? ["Group"] : []), "Lots", "Qty", "Entry", "LTP", "P&L", "Status", ""];
  const head = el("tr", {}, ...cols.map((h) => el("th", { class: ["Instrument", "Side", "Group", "Status"].includes(h) ? "l" : "" }, h)));
  const rows = f.legs.map((l, i) => {
    const lot = l.lot_size || 1;
    const side = editable
      ? el("select", { onchange: (e) => { l.side = e.target.value; touch(); paintDraftLegs(); } }, ...["BUY", "SELL"].map((s) => el("option", { selected: s === l.side }, s)))
      : el("span", { class: `side-${l.side}` }, l.side);
    // lots and total quantity are both editable and kept in step: type 100 with a lot of 20 and lots becomes 5
    let lotsIn = null, qtyIn = null;
    if (editable) {
      lotsIn = el("input", { type: "number", min: "1", value: l.lots, oninput: (e) => {
        l.lots = Math.max(1, Math.round(Number(e.target.value) || 1)); qtyIn.value = l.lots * lot; qtyIn.classList.remove("bad"); touch(); paintDraftLegs(); } });
      qtyIn = el("input", { type: "number", class: "qty-in", min: String(lot), step: String(lot), value: l.lots * lot,
        title: lot > 1 ? `Multiple of ${lot}` : "", oninput: (e) => {
          const q = Number(e.target.value) || 0;
          const ok = q >= lot && q % lot === 0;
          qtyIn.classList.toggle("bad", !ok);
          qtyIn.title = ok ? `${q / lot} lot(s)` : `Must be a multiple of the lot size (${lot})`;
          if (ok) { l.lots = q / lot; lotsIn.value = l.lots; touch(); paintDraftLegs(); }
        } });
    }
    const group = editable
      ? el("select", { class: `grp g${l.group || "A"}`, onchange: (e) => { l.group = e.target.value; e.target.className = `grp g${l.group}`; touch(); } },
        ...["A", "B"].map((g) => el("option", { selected: g === (l.group || "A") }, g)))
      : el("span", { class: `grp g${l.group || "A"}` }, l.group || "A");
    const row = el("tr", { dataset: { token: l.token, key: legKey(l) } },
      el("td", { class: "l" }, l.symbol), el("td", { class: "l" }, side), grouped ? el("td", { class: "l" }, group) : null,
      el("td", {}, editable ? lotsIn : String(l.lots)),
      el("td", { class: "num q" }, editable ? qtyIn : int(l.lots * lot)),
      el("td", { class: "num", "data-c": "entry" }, "-"),
      el("td", { class: "num", "data-c": "ltp" }, "-"),
      el("td", { class: "num", "data-c": "pnl" }, "-"),
      el("td", { class: "l lst", "data-c": "status" }, "-"),
      el("td", {}, editable ? el("button", { class: "act", title: "Remove", onclick: () => { f.legs.splice(i, 1); touch(); renderDetail(); } }, "×") : null));
    return row;
  });
  const tools = editable ? el("div", { style: "display:flex; gap:8px; margin-top:10px" },
    el("button", { class: "btn small", onclick: () => openPicker("positions") }, "+ From my positions"),
    el("button", { class: "btn small", onclick: () => openPicker("search") }, "+ Add instrument"),
    el("span", { class: "spacer" }),
    f.mode === "enter" && f.legs.length ? el("button", { class: "btn small", title: "The legs' orders, as a basket", onclick: () => legsToBasket(f) }, "Save to basket") : null) : null;
  const sec = el("div", { class: "ad-sec" },
    el("h3", {}, "Legs", el("span", { class: "muted", style: "text-transform:none; letter-spacing:0; font-weight:400" }, f.legs.length ? `${f.legs.length} leg(s)` : "")),
    grouped && editable ? el("div", { class: "help" }, "Each added batch goes to the next group: A, then B.") : null,
    f.legs.length ? el("table", { class: "grid legs2", id: "al-legs" }, el("thead", {}, head), el("tbody", {}, ...rows))
      : el("div", { class: "help" }, "No legs yet."),
    el("div", { class: "block-warn", id: "al-block", hidden: true }),  // why Start would be refused (paintDraftLegs)
    tools);
  if (A.picker && editable) sec.append(A.picker === "positions" ? positionsPicker(f) : searchPicker(f));
  return sec;
}

const basketName = (id) => getBaskets().find((b) => b.id === id)?.name || "?";

// the orders this algo would send at entry, saved as a basket (unchanged held legs send nothing, so they're left out)
async function legsToBasket(f) {
  const items = [];
  for (const l of f.legs) {
    const q = l.held ? heldPlan(l)?.order ?? (l.side === "SELL" ? -1 : 1) * l.lots * (l.lot_size || 1) : (l.side === "SELL" ? -1 : 1) * l.lots * (l.lot_size || 1);
    if (!q) continue;
    items.push({ token: Number(l.token), side: q > 0 ? "BUY" : "SELL", qty: Math.abs(q), product: f.product, order_type: "MARKET" });
  }
  const skipped = f.legs.length - items.length;
  if (await addToBasket(items, `${items.length} leg order(s)`) && skipped) toast(`${skipped} unchanged held leg(s) left out: they send no order`, "ok");
}

function openPicker(kind) {
  A.picker = A.picker === kind ? null : kind;
  A.searchQ = ""; A.searchExp = "";
  // with the group rule on, the first batch of legs is group A and every later batch group B
  const f = A.form;
  A.batchGroup = f && (f.exits.compare.on || pnlEntryGroup(f)) && f.legs.some((l) => (l.group || "A") === "A") ? "B" : "A";
  renderDetail();
}

function positionsPicker(f) {
  const list = el("div", { class: "pl" }, el("div", { class: "empty" }, "Loading positions…"));
  const box = el("div", { class: "picker" },
    el("div", { class: "ph" }, el("b", {}, "Your open positions"), el("span", { class: "spacer" }),
      el("button", { class: "btn small primary", onclick: addChecked }, "Add selected"),
      el("button", { class: "btn small", onclick: () => openPicker(null) }, "Close")), list);
  let rows = [];
  api("/api/positions").then((pos) => {
    rows = pos.filter((p) => p.qty && p.token && !f.legs.some((l) => l.token === Number(p.token) && (l.held || f.mode !== "enter")));
    if (!rows.length) { list.replaceChildren(el("div", { class: "empty" }, "No open positions to add.")); return; }
    list.replaceChildren(...rows.map((p, i) => el("label", { class: "pr" },
      el("input", { type: "checkbox", dataset: { i } }), el("span", {}, p.symbol),
      el("span", { class: `num ${cls(p.qty)}` }, `${p.qty > 0 ? "+" : ""}${int(p.qty)}`),
      el("span", { class: `num ${cls(p.pnl)}` }, signed(p.pnl, 0)))));
  }).catch((e) => list.replaceChildren(el("div", { class: "empty" }, e.message)));

  async function addChecked() {
    const picked = [...list.querySelectorAll("input:checked")].map((c) => rows[Number(c.dataset.i)]);
    if (!picked.length) { toast("Tick the positions to add", "err"); return; }
    for (const p of picked) {
      (A.posAvg ||= new Map()).set(Number(p.token), Number(p.avg_price));
      (A.posQty ||= new Map()).set(Number(p.token), Number(p.qty));
      try {
        const inst = await api(`/api/instrument/${p.token}`);
        f.legs.push({ token: inst.token, symbol: inst.symbol, side: p.qty > 0 ? "BUY" : "SELL",
          lots: Math.max(1, Math.round(Math.abs(p.qty) / inst.lot_size)), lot_size: inst.lot_size, kind: inst.kind, exchange: inst.exchange, group: A.batchGroup || "A", multiplier: inst.multiplier || 1, held: true });
      } catch (e) { toast(`${p.symbol}: ${e.message}`, "err"); }
    }
    A.picker = null; touch(); renderDetail();
  }
  return box;
}

function searchPicker(f) {
  const out = el("div", { class: "pl" });
  const q = el("input", { type: "text", class: "in", placeholder: "NIFTY 26000 CE · SENSEX 5 JAN · RELIANCE", style: "flex:1", value: A.searchQ || "" });
  // the typed name's expiries; picking one lists that expiry's contracts (default: nearest first)
  const exp = el("select", { class: "in", style: "width:auto", title: "Expiry", onchange: () => { A.searchExp = exp.value; run(); } },
    el("option", { value: "" }, "Nearest expiry"));
  let t = null, expFor = null;
  const loadExpiries = async (name) => {
    if (name === expFor) return;
    expFor = name;
    let list = [];
    try { if (name) list = await api(`/api/expiries?underlying=${encodeURIComponent(name)}`); } catch { /* not an F&O name */ }
    if (expFor !== name) return;
    if (!list.includes(A.searchExp)) A.searchExp = "";
    exp.replaceChildren(el("option", { value: "" }, list.length ? "Nearest expiry" : "No expiries"),
      ...list.map((d) => el("option", { value: d, selected: d === A.searchExp }, expiryLabel(d))));
    exp.disabled = !list.length;
  };
  const run = () => {
    A.searchQ = q.value;
    clearTimeout(t);
    t = setTimeout(async () => {
      if (!q.value.trim()) { out.replaceChildren(); loadExpiries(""); return; }
      await loadExpiries(q.value.trim().split(/\s+/)[0].toUpperCase());
      try {
        const e = A.searchExp ? `&expiry=${A.searchExp}` : "";
        const res = (await api(`/api/search?q=${encodeURIComponent(q.value)}&limit=60&options=true${e}`)).filter((i) => f.mode === "watch" || i.tradable);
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
    f.legs.push({ token: i.token, symbol: i.symbol, side, lots: 1, lot_size: i.lot_size, kind: i.kind, exchange: i.exchange, group: A.batchGroup || "A", multiplier: i.multiplier || 1 });
    touch(); renderDetail(); toast(`Added ${side} ${instLabel(i)}`, "ok");
  }
  setTimeout(() => q.focus(), 0);
  return el("div", { class: "picker" }, el("div", { class: "ph" }, q, exp, el("button", { class: "btn small", onclick: () => openPicker(null) }, "Close")),
    el("div", { class: "help", style: "margin:6px 10px 0" }, "Name: futures, then options near the money for the chosen expiry. Add strike / CE / PE to narrow, or type the expiry (5 JAN)."),
    out);
}

function numIn(obj, key, attrs = {}) {
  return el("input", { type: "number", value: obj[key] ?? "", ...attrs, oninput: (e) => { obj[key] = e.target.value === "" ? null : Number(e.target.value); touch(); } });
}
function selIn(obj, key, options) {
  return el("select", { onchange: (e) => { obj[key] = e.target.value; touch(); } },
    ...options.map(([v, label]) => el("option", { value: v, selected: obj[key] === v }, label)));
}
function textIn(obj, key, attrs = {}) {
  return el("input", { type: "text", value: obj[key] ?? "", ...attrs, oninput: (e) => { obj[key] = e.target.value; touch(); } });
}
function timeIn(obj, key) {
  return el("input", { type: "time", value: obj[key] || "", oninput: (e) => { obj[key] = e.target.value; touch(); } });
}

// what an instrument is called inside a formula: indices by name, everything else exchange-qualified
function instRef(i) {
  if (i.kind === "IDX") return `"${i.name || i.symbol}"`;
  return i.exchange ? `"${i.exchange}:${i.symbol}"` : `"${i.symbol}"`;
}

const INSERT_FNS = [
  ["LTP", "LTP · last price"], ["CHGPCT", "CHGPCT · day change %"], ["CHG", "CHG · day change"],
  ["OPEN", "OPEN · today's open"], ["HIGH", "HIGH · today's high"], ["LOW", "LOW · today's low"],
  ["CLOSE", "CLOSE · previous close"], ["BID", "BID"], ["ASK", "ASK"], ["VOLUME", "VOLUME"], ["OI", "OI · open interest"],
  ["IV", "IV · implied vol (options)"], ["DELTA", "DELTA (options)"], ["THETA", "THETA (options)"],
  ["POS", "POS · position qty"], ["AVGPRICE", "AVGPRICE · position avg"], ["PNL", "PNL · position P&L"],
  ["", "name only"],
];
const OPERATORS = ["+", "-", "*", "/", ">", "<", ">=", "<=", "=", "(", ")", "AND(", "OR(", ","];

function exprBox(obj, key, legs = []) {
  const out = el("span", { class: "test-out muted" });
  const input = textIn(obj, key, { class: "expr", placeholder: "Formula" });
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
    touch();
    const pos = (before + pad + text).length;
    input.focus();
    input.setSelectionRange(pos, pos);
    caret = [pos, pos];
  };
  const fnSel = el("select", { title: "What to insert for the instrument you pick" },
    ...INSERT_FNS.map(([v, label]) => el("option", { value: v }, label)));
  const wrap = (ref) => (fnSel.value ? `${fnSel.value}(${ref})` : ref);

  const legChips = legs.map((l, n) => el("button", { class: "chip", title: `${l.symbol}: inserts ${fnSel.value || "the name"}`,
    onclick: () => insert(wrap(instRef(l))) }, `Leg ${n + 1}`, l.group && legs.some((x) => x.group === "B") ? el("span", { class: `grp g${l.group}` }, l.group) : null,
    el("span", { class: "muted" }, l.symbol)));
  const groupChips = ["A", "B"].map((g) => {
    const gl = legs.filter((l) => (l.group || "A") === g);
    if (!gl.length || !legs.some((l) => l.group === "B")) return null;
    return el("button", { class: "chip", title: `Group ${g}'s combined premium: sum of price × lots`,
      onclick: () => insert(`(${gl.map((l) => `LTP(${instRef(l)})${Number(l.lots) > 1 ? ` * ${l.lots}` : ""}`).join(" + ")})`) },
      el("span", { class: `grp g${g}` }, g), "premium");
  }).filter(Boolean);

  const results = el("div", { class: "xp-results hidden" });
  const search = el("input", { type: "text", class: "in", placeholder: "Search any instrument: SENSEX 85000 CE, CRUDEOIL FUT, RELIANCE…", style: "flex:1; min-width:220px" });
  let t = null;
  search.addEventListener("input", () => {
    clearTimeout(t);
    t = setTimeout(async () => {
      if (!search.value.trim()) { results.classList.add("hidden"); return; }
      try {
        const res = await api(`/api/search?q=${encodeURIComponent(search.value)}&limit=30&options=true`);
        results.replaceChildren(...(res.length ? res.map((i) => el("div", { class: "xp-hit", onclick: () => { insert(wrap(instRef(i))); search.value = ""; results.classList.add("hidden"); } },
          el("span", {}, instLabel(i)), el("span", { class: "muted" }, `${i.exchange} · ${i.symbol}`))) : [el("div", { class: "muted", style: "padding:6px 10px" }, "No match")]));
        results.classList.remove("hidden");
      } catch (e) { results.replaceChildren(el("div", { class: "muted" }, e.message)); }
    }, 150);
  });
  search.addEventListener("keydown", (e) => { if (e.key === "Escape") { search.value = ""; results.classList.add("hidden"); } });
  const ops = el("div", { class: "xp-ops" }, ...OPERATORS.map((o) => el("button", { class: "chip op", onclick: () => insert(o) }, o)),
    el("button", { class: "chip op", title: "Clear the formula", onclick: () => { input.value = ""; obj[key] = ""; touch(); caret = null; input.focus(); } }, "clear"));
  const tools = el("div", { class: "xp-tools" },
    el("div", { class: "xp-row" }, el("span", { class: "muted" }, "Insert"), fnSel, el("span", { class: "muted" }, "of"),
      el("div", { class: "xp-search" }, search, results)),
    legChips.length ? el("div", { class: "xp-row" }, el("span", { class: "muted" }, "This algo's legs"), ...legChips, ...groupChips) : null,
    ops);
  const test = async () => {
    try {
      const r = await api("/api/expr/test", { method: "POST", body: { expr: obj[key] || "" } });
      out.className = `test-out ${r.ok ? (r.value === true ? "up" : "muted") : "down"}`;
      out.textContent = r.ok ? `now: ${typeof r.value === "number" ? r.value.toFixed(2) : String(r.value).toUpperCase()}` : `${r.error} ${r.message}`;
    } catch (e) { out.textContent = e.message; }
  };
  const ref = el("details", { class: "fn-ref" }, el("summary", {}, "Available functions"));
  ref.addEventListener("toggle", async () => {
    if (!ref.open || ref.dataset.loaded) return;
    ref.dataset.loaded = "1";
    A.functions = A.functions || await api("/api/expr/functions");
    ref.append(...A.functions.map((fn) => el("div", {}, el("code", {}, fn.sig), ` · ${fn.desc}`)));
  });
  return el("div", { style: "display:grid; gap:6px; width:100%" },
    el("div", { style: "display:flex; gap:8px; align-items:center" }, input, el("button", { class: "btn small", onclick: test }, "Test"), out), tools, ref);
}

function secEntry(f) {
  const e = f.entry;
  const body = el("div", { style: "display:flex; gap:10px; align-items:center; flex-wrap:wrap" },
    el("select", { onchange: (ev) => { e.type = ev.target.value; touch(); renderDetail(); } },
      ...[["now", "Immediately when started"], ["time", "At a time"], ["cross_above", "When price crosses above"],
        ["cross_below", "When price crosses below"], ["pnl_above", "When held P&L rises above"], ["pnl_below", "When held P&L falls below"],
        ["custom", "Only by an entry rule below"]].map(([v, l]) => el("option", { value: v, selected: e.type === v }, l))));
  if (e.type === "time") body.append(timeIn(e, "time"), el("span", { class: "muted" }, "IST"));
  if (e.type === "cross_above" || e.type === "cross_below")
    body.append(textIn(e, "symbol", { style: "width:150px", placeholder: "NIFTY" }), el("span", { class: "muted" }, "level"), numIn(e, "level", { step: "0.05" }));
  if (e.type === "pnl_above" || e.type === "pnl_below") {
    if (!e.scope) e.scope = "all";
    body.append(el("span", { class: "muted" }, "₹"), numIn(e, "pnl", { step: "100", style: "width:110px" }), el("span", { class: "muted" }, "counting"),
      el("select", { onchange: (ev) => { e.scope = ev.target.value; touch(); renderDetail(); } },
        ...[["all", "all held legs"], ["A", "group A's held legs"], ["B", "group B's held legs"]].map(([v, t]) => el("option", { value: v, selected: e.scope === v }, t))));
  }
  const sec = el("div", { class: "ad-sec" }, el("h3", {}, "Entry"), body);
  if (e.type === "pnl_above" || e.type === "pnl_below")
    sec.append(el("div", { class: "help", style: "margin:8px 0 0" },
      "P&L of the held legs from your average price. Refused at Start if already met."));
  sec.append(el("div", { style: "margin-top:10px" }, secCustomRules(f, "entry_rules")));
  if (e.type.startsWith("cross"))
    sec.append(el("div", { class: "help", style: "margin:8px 0 0" }, "Fires on a change from FALSE to TRUE."));
  return sec;
}

function rule(f, key, title, body, onToggle = null) {
  const r = f.exits[key];
  const row = el("div", { class: `rule-row ${r.on ? "" : "off"}` },
    el("input", { type: "checkbox", checked: r.on, onchange: (e) => { r.on = e.target.checked; row.classList.toggle("off", !r.on); touch(); if (onToggle) onToggle(); } }),
    el("span", { class: "t" }, title), el("div", { class: "body" }, ...body));
  return row;
}

// ---------------------------------------------------------------- custom rules: when <formula> is TRUE, then <what you choose>
const actionText = (x) => (x.side === "CLOSE" ? `close ${x.symbol || "?"}` : `${x.side} ${int(x.qty || 0)} ${x.symbol || "?"}`);

// key: "rules" (exit rules: then exit / orders) or "entry_rules" (an Enter algo's entry: then enter / orders)
function secCustomRules(f, key = "rules") {
  const a = current();
  const editable = !ACTIVE.includes(a?.state);
  const entry = key === "entry_rules";
  const act = entry ? "enter" : "exit", label = entry ? "Entry rule" : "Custom rule";
  const rules = f[key];
  const live = a && a.id === f.id ? a[key] || [] : [];
  const legInsts = [...new Map(f.legs.map((l) => [Number(l.token), l])).values()];
  const cards = rules.map((r, n) => {
    const thenSel = el("select", { onchange: (e) => {
      r.then = e.target.value;
      if (r.then === "basket" && !r.basket) r.basket = getBaskets()[0]?.id || "";
      if (r.then === "orders" && !r.actions.length && legInsts[0]) r.actions.push({ token: legInsts[0].token, symbol: legInsts[0].symbol, lot_size: legInsts[0].lot_size, side: "BUY", qty: legInsts[0].lot_size });
      touch(); renderDetail();
    } },
      el("option", { value: act, selected: r.then !== "orders" }, entry ? "enter: place the legs' orders" : f.mode === "watch" ? "alert, and close every leg" : "exit: square off every leg"),
      f.mode === "watch" ? null : el("option", { value: "orders", selected: r.then === "orders" }, "send these orders"),
      f.mode === "watch" ? null : el("option", { value: "basket", selected: r.then === "basket" }, "execute a basket"));
    const body = [];
    if (r.then === "basket" && f.mode !== "watch") {
      const bks = getBaskets();
      const gone = !bks.some((b) => b.id === r.basket);  // deleted since: never switch to another one silently
      body.push(bks.length
        ? el("select", { class: "bk-sel", onchange: (e) => { r.basket = e.target.value; touch(); renderDetail(); } },
          gone ? el("option", { value: "", selected: true }, r.basket ? "its basket was deleted: pick one" : "pick a basket") : null,
          ...bks.map((b) => el("option", { value: b.id, selected: b.id === r.basket }, `${b.name} (${b.items.length} order(s))`)))
        : el("div", { class: "help" }, "No baskets yet: make one in the Baskets tab."));
    }
    if ((r.then === "orders" || r.then === "basket") && f.mode !== "watch") {
      if (r.then === "orders") body.push(...r.actions.map((x, k) => actionRow(r, x, k, legInsts)));
      body.push(el("div", { class: "rc-opts" },
        r.then === "orders" ? el("button", { class: "btn small", onclick: () => { const i = legInsts[0]; r.actions.push(i ? { token: i.token, symbol: i.symbol, lot_size: i.lot_size, side: "BUY", qty: i.lot_size } : { token: 0, side: "BUY", qty: 0 }); touch(); renderDetail(); } }, "+ Add order") : null,
        el("span", { class: "spacer" }),
        el("label", { title: "Re-arms after the condition goes FALSE" }, "fire up to ", numIn(r, "times", { min: "1", max: "100", step: "1", class: "w60" }), " time(s)"),
        el("label", { title: "Stops the algo after its orders are sent" },
          el("input", { type: "checkbox", checked: !!r.stop, onchange: (e) => { r.stop = e.target.checked; touch(); } }), " then stop the algo")));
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
  return el("div", { class: "rule-row custom-rules" },
    el("span"),  // no on/off box: a custom rule is on while it exists
    el("span", { class: "t" }, "Custom"),
    el("div", { class: "body", style: "display:block" },
      el("div", { class: "muted", style: "font-size:12px" }, entry
        ? "Checked while waiting for entry. TRUE: enter, send the listed orders, or execute a basket. Each rule acts on its own (OR); combine conditions with AND() in one rule."
        : f.mode === "watch"
          ? "TRUE: alert and mark the legs closed."
          : "TRUE: square off every leg, send the listed orders, or execute a basket. Each rule acts on its own (OR); combine conditions with AND() in one rule."),
      el("fieldset", { class: "plain", disabled: !editable }, ...cards,
        el("button", { class: "btn small", style: "margin-top:8px", onclick: () => { rules.push({ name: "", when: "", then: act, times: 1, stop: false, actions: [] }); touch(); renderDetail(); } }, `+ Add ${label.toLowerCase()}`))));
}

// one order of a custom rule: instrument (a leg, or any other), BUY / SELL / close, quantity in units
function actionRow(r, x, k, legInsts) {
  const hint = el("span", { class: "muted", style: "font-size:11px" });
  const qty = el("input", { type: "number", class: "qty-in", min: "1", value: x.qty || "", placeholder: "qty", oninput: (e) => { x.qty = Number(e.target.value) || 0; check(); touch(); } });
  const check = () => {
    const lot = x.lot_size || 1;
    const ok = x.side === "CLOSE" || (x.qty > 0 && x.qty % lot === 0);
    qty.hidden = x.side === "CLOSE";
    qty.classList.toggle("bad", !ok && !!x.qty);
    hint.textContent = x.side === "CLOSE" ? "all held at that moment" : !x.qty ? "" : ok ? (lot > 1 ? `= ${x.qty / lot} lot(s)` : "") : `multiple of ${lot}`;
  };
  const others = x.token && !legInsts.some((l) => Number(l.token) === Number(x.token)) ? [x] : [];
  const search = el("div", { class: "xp-search", hidden: true });
  const inst = el("select", { onchange: (e) => {
    if (e.target.value === "other") { search.hidden = false; search.querySelector("input").focus(); return; }
    const i = [...legInsts, ...others].find((y) => String(y.token) === e.target.value);
    Object.assign(x, { token: i.token, symbol: i.symbol, lot_size: i.lot_size });
    if (!x.qty || x.qty % (i.lot_size || 1)) { x.qty = i.lot_size; qty.value = x.qty; }  // keep it a whole number of lots
    check(); touch();
  } },
    ...legInsts.map((l, n) => el("option", { value: l.token, selected: Number(l.token) === Number(x.token) }, `Leg ${n + 1} · ${l.symbol}`)),
    ...others.map((o) => el("option", { value: o.token, selected: true }, o.symbol)),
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
        Object.assign(x, { token: i.token, symbol: i.symbol, lot_size: i.lot_size }); if (!x.qty || x.qty % (i.lot_size || 1)) x.qty = i.lot_size; touch(); renderDetail();
      } }, el("span", {}, instLabel(i)), el("span", { class: "muted" }, `${i.exchange} · ${i.symbol}`))) : [el("div", { class: "muted", style: "padding:6px 10px" }, "No match")]));
      res.classList.remove("hidden");
    }, 150);
  });
  search.append(q, res);
  if (!x.token) search.hidden = false;
  const row = el("div", { class: "act-row" }, inst, search,
    el("select", { onchange: (e) => { x.side = e.target.value; check(); touch(); } },
      ...[["BUY", "BUY"], ["SELL", "SELL"], ["CLOSE", "close position"]].map(([v, l]) => el("option", { value: v, selected: x.side === v }, l))),
    qty, hint,
    el("button", { class: "act", title: "Remove this order", onclick: () => { r.actions.splice(k, 1); touch(); renderDetail(); } }, "×"));
  check();
  return row;
}

function ruleStateText(r, a) {
  if (!ACTIVE.includes(a.state) && !r.fired) return "";
  const now = r.error ? `⚠ ${r.error}` : r.now === true ? "TRUE now" : r.now === false ? "FALSE now" : "";
  if (r.then !== "orders" && r.then !== "basket") return ACTIVE.includes(a.state) ? now : "";
  const left = r.fired >= r.times ? "done" : ACTIVE.includes(a.state) ? (r.armed ? "armed" : "waits for FALSE to fire again") : "";
  return [`fired ${r.fired}/${r.times}`, left, now].filter(Boolean).join(" · ");
}

function secExits(f) {
  const x = f.exits;
  return el("div", { class: "ad-sec" },
    el("h3", {}, "Exit rules"),
    el("div", { class: "help" }, f.mode === "watch"
      ? "A met rule alerts and marks the legs closed at the last price. No orders."
      : "A met rule squares off every open leg at market, shorts first." +
        (f.mode === "enter" ? " Optional: with none, the algo stops once its orders fill." : "")),
    secCustomRules(f),
    rule(f, "target", "Target", ["combined profit reaches ₹", numIn(x.target, "value", { min: "0", step: "100" })]),
    rule(f, "stoploss", "Stop loss", ["combined loss reaches ₹", numIn(x.stoploss, "value", { min: "0", step: "100" })]),
    rule(f, "floor", "P&L floor", ["exit if the combined P&L falls below ₹", numIn(x.floor, "value", { step: "100" }),
    ]),
    rule(f, "trail", "Trailing stop", ["once profit reaches ₹", numIn(x.trail, "activate", { step: "100" }), "exit if it falls ₹", numIn(x.trail, "trail", { min: "0", step: "50" }), "from its peak"]),
    rule(f, "time", "Time", ["exit at", timeIn(x.time, "at"), "IST"]),
    rule(f, "spot", "Price level", ["exit if", textIn(x.spot, "symbol", { style: "width:130px", placeholder: "NIFTY" }), "goes above", numIn(x.spot, "above", { step: "0.05" }), "or below", numIn(x.spot, "below", { step: "0.05" })]),
    rule(f, "leg_sl", "Per-leg stop", ["exit a single leg if it loses", numIn(x.leg_sl, "pct", { min: "1", step: "5", class: "w60" }), "% of its entry premium (other legs keep running)"]),
    rule(f, "compare", "Group A vs B", ["when group A's combined premium goes",
      selIn(x.compare, "op", [["above", "above"], ["below", "below"]]), "group B's",
      el("span", {}, "by more than"), numIn(x.compare, "margin", { min: "0", step: "0.5", class: "w60" }), f.mode === "watch" ? "points, alert and close" : "points, sell",
      selIn(x.compare, "action", [["A", "group A"], ["B", "group B"], ["all", "all legs"]]),
      el("div", { style: "flex-basis:100%; font-size:11px" }, "Combined premium = sum of each leg's price × lots. Selling one group keeps the algo running for the other."),
    ], () => renderDetail()));
}

// ---------------------------------------------------------------- live patching
function patchLive() {
  const a = current();
  if (!a || !A.form || A.form.id !== a.id) return;
  const stEl = document.querySelector('[data-live="state"]');
  if (stEl && stEl.textContent !== STATE_TEXT[a.state]) {
    // state changed under us (fill, exit, stop): rebuild so buttons match, unless the user is mid-edit
    if (!A.dirty) { A.form = toForm(a); renderDetail(); return; }
    stEl.textContent = STATE_TEXT[a.state]; stEl.className = `st ${a.state}`;
  }
  const live = document.getElementById("al-live");
  if (live) paintLive(live, a);
  for (const key of ["rules", "entry_rules"])
    (a[key] || []).forEach((r, n) => { const s = document.querySelector(`.rstat[data-rule="${key}:${n}"]`); if (s) s.textContent = ruleStateText(r, a); });
  const legs = document.getElementById("al-legs");
  if (legs) for (const l of a.legs) {
    const tr = legs.querySelector(`tr[data-key="${legKey(l)}"]`);
    if (!tr || l.status === "pending") continue;  // not started: paintDraftLegs shows live prices
    tr.querySelector('[data-c="entry"]').textContent = l.entry_price != null ? px(l.entry_price) : "-";
    tr.querySelector('[data-c="ltp"]').textContent = px(l.status === "closed" ? l.exit_price : l.ltp);
    const p = tr.querySelector('[data-c="pnl"]');
    p.textContent = l.pnl != null ? signed(l.pnl, 0) : "-";
    p.className = `num ${cls(l.pnl)}`;
    const s = tr.querySelector('[data-c="status"]');
    let [label, why, tone] = legStatus(l.status, a.mode);
    if (l.held && a.mode === "enter" && a.state === "waiting" && l.status === "open") {
      label = l.adjust ? `held ${signedQty(l.qty)} · ${sideQty(l.adjust)} at entry` : "held · waiting";
      why = l.adjust ? `${sideQty(l.adjust)} at entry → ${signedQty(l.qty + l.adjust)}` : "Held; no order";
    }
    if (l.held && a.mode === "enter" && a.state === "waiting" && l.status === "pending") { label = "not held · waiting"; why = "Not held; ordered in full at entry"; }
    if (l.adjusting) { label = "ordering"; why = `${sideQty(l.adjust)} sent`; }
    if (l.adjusted && l.status === "open") { label = `open · now ${signedQty(l.qty)}`; why = `${signedQty(l.qty)} @ ${px(l.entry_price)}`; }
    s.textContent = label + (l.loss_pct != null && A.form.exits.leg_sl.on ? ` (${l.loss_pct >= 0 ? "-" : "+"}${Math.abs(l.loss_pct).toFixed(0)}%)` : "");
    s.title = why + (l.note ? `\n${l.note}` : "");
    s.className = `l lst ${tone}`;
  }
  const log = document.getElementById("al-log");
  if (log) log.replaceChildren(...(a.log.length ? a.log.map((e) => el("div", { class: `e ${e.level}` }, el("span", { class: "muted" }, e.time), el("span", {}, e.msg)))
    : [el("div", { class: "muted" }, "Nothing yet")]));
}

// Legs that aren't running yet (just added, unsaved, or a saved draft) still show live numbers:
// LTP from the browser's own price feed; for held legs also the entry (your position's average
// price) and P&L. Enter / watch-only legs get their entry price when they fill / when you press Start.
async function loadPositionAverages() {
  if (A.posAt && Date.now() - A.posAt < 15000) return;
  A.posAt = Date.now();
  try {
    const pos = await api("/api/positions");
    A.posAvg = new Map(pos.filter((p) => p.qty && p.token).map((p) => [Number(p.token), Number(p.avg_price)]));
    A.posQty = new Map(pos.filter((p) => p.qty && p.token).map((p) => [Number(p.token), Number(p.qty)]));
  } catch { A.posAvg = A.posAvg || new Map(); }
  paintDraftLegs();
}

function paintDraftLegs() {
  const f = A.form, box = document.getElementById("al-legs");
  if (!f || !box) return;
  const a = current();
  const server = new Map((a && A.form.id === a.id ? a.legs : []).map((l) => [legKey(l), l]));
  const blocked = [];
  for (const l of f.legs) {
    const sv = server.get(legKey(l));
    if (sv && sv.status !== "pending") continue;  // running: the server's numbers win (patchLive)
    const tr = box.querySelector(`tr[data-key="${legKey(l)}"]`);
    if (!tr) continue;
    const ltp = Feed.get(l.token)?.ltp;
    const fromPosition = f.mode === "enter" && l.held;
    const entry = fromPosition && A.posAvg ? A.posAvg.get(Number(l.token)) : undefined;
    const qty = (l.side === "SELL" ? -1 : 1) * l.lots * (l.lot_size || 1);
    const plan = f.mode === "enter" && l.held ? heldPlan(l) : null;
    const pnlQty = plan ? plan.adopt : qty;  // an Enter held leg: P&L of what you hold now, not of the target
    const pnl = entry != null && ltp != null && pnlQty ? (ltp - entry) * pnlQty * (l.multiplier || 1) : null;
    tr.querySelector('[data-c="entry"]').textContent = entry != null ? px(entry) : "-";
    tr.querySelector('[data-c="entry"]').title = entry != null ? "Your position's average price" : "Set at entry (watch-only: at Start)";
    tr.querySelector('[data-c="ltp"]').textContent = ltp != null ? px(ltp) : "-";
    const p = tr.querySelector('[data-c="pnl"]');
    p.textContent = pnl != null ? signed(pnl, 0) : "-";
    p.className = `num ${cls(pnl)}`;
    const [label, why, tone] = draftStatus(f.mode, l, qty);
    const st = tr.querySelector('[data-c="status"]');
    st.textContent = label; st.title = why; st.className = `l lst ${tone}`;
    if (tone === "down") blocked.push(`${l.symbol}: ${why}`);
  }
  if (f.mode === "enter" && f.legs.length && !ACTIVE.includes(a?.state) && A.posQty) {
    const sends = f.legs.some((l) => !l.held || heldPlan(l).order) ||
      [...(f.entry_rules || []), ...(f.rules || [])].some((r) => r.then === "orders" || r.then === "basket");
    const exits = Object.values(f.exits).some((r) => r.on) || (f.rules || []).length;
    if (!sends && !exits) blocked.push("Nothing to do: no orders to send and no exit rules");
  }
  // say it in plain sight, not just on hover: these legs stop the algo from starting
  const warn = document.getElementById("al-block");
  if (warn) {
    warn.hidden = !blocked.length;
    warn.replaceChildren(...(blocked.length ? [el("b", {}, "Can't start yet: "), ...blocked.flatMap((b, i) => [i ? el("br") : "", b])] : []));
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
};
function legStatus(status, mode) {
  if (mode === "watch" && status === "open") return ["watching", "Being tracked from its price at Start; no orders are ever sent", "up"];
  if (mode === "watch" && status === "closed") return ["closed", "A rule was met; marked closed at the last price (no order sent)", "muted"];
  return LEG_STATUS[status] || [status || "-", "", ""];
}

// Before the algo starts: what will happen to this leg when you press Start.
function draftStatus(mode, l, qty) {
  if (mode === "enter" && !l.held) return ["new · not entered", "Ordered when the entry condition is met", "muted"];
  if (mode === "watch") return ["not started", "Tracked from its price at Start", "muted"];
  if (!A.posQty) return ["checking…", "Looking up your positions", "muted"];
  const held = A.posQty.get(Number(l.token)) || 0;
  // a held leg: unchanged = monitored, no order; changed = that order at entry
  const p = heldPlan(l);
  if (!p.order) return ["held ✓", `Holding ${signedQty(held)}. No order`, "up"];
  if (!held) return [`not held · ${sideQty(p.order)} at entry`, `Not held. ${sideQty(p.order)} at entry`, "warn"];
  return [`held ${signedQty(held)} · ${sideQty(p.order)} at entry`, `Holding ${signedQty(held)}. ${sideQty(p.order)} at entry → ${p.after ? signedQty(p.after) : "flat"}`, "warn"];
}

function paintLive(box, a) {
  const x = a.exits;
  const stat = (k, v, c = "", big = false) => el("div", {}, el("div", { class: "k" }, k), el("div", { class: `v ${big ? "big" : ""} ${c}` }, v));
  const kids = [
    a.state === "waiting" && !a.legs.some((l) => l.status === "open") ? stat("Combined P&L", "not entered", "muted", true)
      : a.state === "waiting" && a.entry_pnl != null ? stat(`${pnlScopeText(a.entry.scope).replace(/^the /, "").replace(/'$/, "")} P&L · enters ${a.entry.type === "pnl_above" ? ">" : "<"} ₹${int(a.entry.pnl)}`, signed(a.entry_pnl, 0), cls(a.entry_pnl), true)
      : a.state === "waiting" ? stat("Held P&L (waiting)", signed(a.pnl, 0), cls(a.pnl), true)
      : stat(a.state === "done" ? "Realised P&L" : "Combined P&L", signed(a.pnl, 0), cls(a.pnl), true),
    stat("Peak", a.peak != null ? signed(a.peak, 0) : "-"),
    stat("Target", x.target.on ? `₹${int(x.target.value)}` : "off", x.target.on ? "up" : "muted"),
    stat("Stop loss", x.stoploss.on ? `-₹${int(x.stoploss.value)}` : "off", x.stoploss.on ? "down" : "muted"),
    stat("Trailing stop", a.trail_stop != null ? signed(a.trail_stop, 0) : x.trail.on ? `starts at ₹${int(x.trail.activate)}` : "off", a.trail_stop != null ? "" : "muted"),
    x.floor?.on ? stat("P&L floor", `below ${signed(x.floor.value, 0)}`, "down") : el("div"),
  ];
  // meter from -SL to +target (or a symmetric range around the P&L when those are off)
  const span = Math.max(Math.abs(a.pnl || 0) * 1.4, Math.abs(a.peak || 0) * 1.2, 1000);
  const lo = x.stoploss.on ? -x.stoploss.value : -span, hi = x.target.on ? x.target.value : span;
  const pos = (v) => `${Math.min(Math.max((v - lo) / (hi - lo), 0), 1) * 100}%`;
  const meter = el("div", { class: "meter" }, el("div", { class: "track" }),
    el("span", { class: "lbl", style: "left:0; transform:none" }, x.stoploss.on ? `SL -₹${int(x.stoploss.value)}` : ""),
    el("span", { class: "lbl", style: "right:0; left:auto; transform:none" }, x.target.on ? `Target ₹${int(x.target.value)}` : ""));
  if (a.peak != null && a.state !== "waiting") meter.append(el("div", { class: "mk peak", style: `left:${pos(a.peak)}`, title: "peak" }));
  if (a.trail_stop != null) meter.append(el("div", { class: "mk trail", style: `left:${pos(a.trail_stop)}`, title: "trailing stop" }));
  if (a.state !== "waiting") meter.append(el("div", { class: "mk", style: `left:${pos(a.pnl || 0)}`, title: "now" }));
  kids.push(meter);
  const cv = a.compare_values;
  if (x.compare.on && cv) {
    const f2 = (v) => (v == null ? "-" : px(v));
    kids.splice(5, 1, el("div", {}, el("div", { class: "k" }, "Group A vs B premium"),
      el("div", { class: "v" }, el("span", { class: "grp gA" }, "A"), ` ${f2(cv.A)}  `, el("span", { class: "grp gB" }, "B"), ` ${f2(cv.B)}`)));
  }
  const notes = [];
  if (a.state === "waiting") notes.push(entryText(a.entry));
  if (a.exit_reason && ["exiting", "done", "stopped"].includes(a.state)) notes.push(`Exit reason: ${a.exit_reason}`);
  if (a.cond_error) notes.push(`⚠ ${a.cond_error}`);
  if (notes.length) kids.push(el("div", { class: "reason" }, notes.join(" · ")));
  box.replaceChildren(...kids);
}

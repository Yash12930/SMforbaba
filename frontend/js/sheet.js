// Algo sheet: Excel-style grid recalculated on the server from live data, plus order rules.
import { api, Feed } from "./api.js";
import { el, toast } from "./fmt.js";
import { getOrderMode } from "./orders.js";

const S = {
  cols: "ABCDEFGHIJKL", rows: 50,
  raw: {}, values: {}, rules: [], engine: { enabled: false }, log: [], functions: [],
  sel: "A1", editing: false, tds: new Map(), editingRule: null,
};

const inr2 = new Intl.NumberFormat("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const inr0 = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 0 });

const colOf = (a) => S.cols.indexOf(a.match(/^[A-Z]+/)[0]);
const rowOf = (a) => Number(a.match(/\d+$/)[0]) - 1;
const addr = (c, r) => `${S.cols[c]}${r + 1}`;

export async function initSheet() {
  buildGrid();
  bindGrid();
  bindToolbar();
  bindRuleForm();
  Feed.onEvent((ev) => {
    if (ev.type === "sheet") applySnapshot(ev);
    else if (ev.type === "sheet_log") { S.log.unshift(ev.entry); S.log = S.log.slice(0, 200); renderLog(); }
  });
  try {
    applySnapshot(await api("/api/sheet"));
  } catch (e) { toast(`Algo sheet: ${e.message}`, "err"); }
  select("A1");
}

function applySnapshot(s) {
  if (s.cells) S.raw = s.cells;
  if (s.functions) { S.functions = s.functions; renderHelp(); }
  if (s.log) { S.log = s.log; renderLog(); }
  S.values = s.values || {};
  S.rules = s.rules || [];
  S.engine = s.engine || S.engine;
  paintCells();
  renderRules();
  renderEngine();
}

// ---------- grid ----------
function buildGrid() {
  const tbl = document.getElementById("sh-grid");
  const head = el("tr", {}, el("th", { class: "corner" }), ...[...S.cols].map((c) => el("th", { dataset: { col: c } }, c)));
  const body = [];
  for (let r = 0; r < S.rows; r++) {
    const tr = el("tr", {}, el("th", { class: "rh", dataset: { row: r + 1 } }, String(r + 1)));
    for (let c = 0; c < S.cols.length; c++) {
      const a = addr(c, r);
      const td = el("td", { dataset: { a } });
      S.tds.set(a, td);
      tr.append(td);
    }
    body.push(tr);
  }
  tbl.replaceChildren(el("thead", {}, head), el("tbody", {}, ...body));
}

function fmtNum(v) {
  if (Number.isInteger(v) && Math.abs(v) < 1e15) return inr0.format(v);
  const a = Math.abs(v);
  if (a >= 100) return inr2.format(v);
  if (a >= 1) return v.toFixed(2);
  if (a === 0) return "0";
  return v.toPrecision(4).replace(/\.?0+$/, "");
}

function paintCells() {
  for (const [a, td] of S.tds) {
    const raw = S.raw[a];
    const v = S.values[a];
    let text = "", cls = "", title = "";
    if (raw == null || raw === "") {
      text = "";
    } else if (v && typeof v === "object" && v.err) {
      text = v.err; title = v.msg; cls = v.err === "#LOADING" ? "loading" : "err";
    } else if (typeof v === "boolean") {
      text = v ? "TRUE" : "FALSE"; cls = v ? "t" : "f";
    } else if (typeof v === "number") {
      text = fmtNum(v); cls = "n"; title = String(v);
    } else if (v == null) {
      text = "";
    } else {
      text = String(v); cls = raw.startsWith("=") ? "" : "label";
      title = text;
      // like Excel, long text runs into the next cell when that cell is empty
      const c = colOf(a);
      const next = c + 1 < S.cols.length ? S.raw[addr(c + 1, rowOf(a))] : "x";
      if (!next) cls += " spill";
    }
    if (a === S.sel) cls += " sel";
    if (td.textContent !== text) td.textContent = text;
    td.className = cls;
    td.title = raw && raw.startsWith("=") ? `${raw}${title ? `\n= ${title}` : ""}` : title;
  }
  highlightRefs();
}

function select(a) {
  S.tds.get(S.sel)?.classList.remove("sel");
  document.querySelectorAll(".sheet-grid th.sel-h").forEach((h) => h.classList.remove("sel-h"));
  S.sel = a;
  const td = S.tds.get(a);
  td.classList.add("sel");
  document.querySelector(`.sheet-grid th[data-col="${S.cols[colOf(a)]}"]`)?.classList.add("sel-h");
  document.querySelector(`.sheet-grid th[data-row="${rowOf(a) + 1}"]`)?.classList.add("sel-h");
  document.getElementById("sh-addr").textContent = a;
  if (!S.editing) document.getElementById("sh-input").value = S.raw[a] || "";
  td.scrollIntoView({ block: "nearest", inline: "nearest" });
  highlightRefs();
}

// shade the cells the selected formula reads, so dependencies are visible
function highlightRefs() {
  S.tds.forEach((td) => td.classList.remove("ref"));
  const raw = S.editing ? document.getElementById("sh-input").value : S.raw[S.sel];
  if (!raw || !raw.startsWith("=")) return;
  const src = raw.replace(/"(?:[^"]|"")*"/g, "");
  for (const m of src.toUpperCase().matchAll(/\b([A-L])(\d{1,2})(?::([A-L])(\d{1,2}))?\b/g)) {
    const c1 = S.cols.indexOf(m[1]), r1 = Number(m[2]) - 1;
    const c2 = m[3] ? S.cols.indexOf(m[3]) : c1, r2 = m[4] ? Number(m[4]) - 1 : r1;
    for (let r = Math.min(r1, r2); r <= Math.max(r1, r2); r++)
      for (let c = Math.min(c1, c2); c <= Math.max(c1, c2); c++)
        S.tds.get(addr(c, r))?.classList.add("ref");
  }
}

function move(dc, dr) {
  const c = Math.min(Math.max(colOf(S.sel) + dc, 0), S.cols.length - 1);
  const r = Math.min(Math.max(rowOf(S.sel) + dr, 0), S.rows - 1);
  select(addr(c, r));
}

async function commit(updates) {
  try {
    applySnapshot(await api("/api/sheet/cells", { method: "PUT", body: { cells: updates } }));
  } catch (e) { toast(e.message, "err"); }
}

function startEdit(initial) {
  const input = document.getElementById("sh-input");
  S.editing = true;
  if (initial !== undefined) input.value = initial;
  input.focus();
  const n = input.value.length;
  input.setSelectionRange(n, n);
}

function stopEdit() {
  S.editing = false;
  document.getElementById("sh-wrap").focus({ preventScroll: true });
}

function bindGrid() {
  const wrap = document.getElementById("sh-wrap");
  const input = document.getElementById("sh-input");

  wrap.addEventListener("mousedown", (e) => {
    const td = e.target.closest("td[data-a]");
    if (!td) return;
    // while typing a formula, clicking a cell inserts its reference (like Excel)
    if (S.editing && input.value.startsWith("=") && /[=(,+\-*/^&<>:]\s*$/.test(input.value.slice(0, input.selectionStart))) {
      e.preventDefault();
      const pos = input.selectionStart;
      input.value = input.value.slice(0, pos) + td.dataset.a + input.value.slice(input.selectionEnd);
      input.setSelectionRange(pos + td.dataset.a.length, pos + td.dataset.a.length);
      input.focus();
      highlightRefs();
      return;
    }
    if (S.editing) { S.editing = false; }
    select(td.dataset.a);
  });
  wrap.addEventListener("dblclick", (e) => { if (e.target.closest("td[data-a]")) startEdit(); });

  wrap.addEventListener("keydown", (e) => {
    if (S.editing) return;
    const k = e.key;
    if (k === "ArrowUp") { move(0, -1); e.preventDefault(); }
    else if (k === "ArrowDown") { move(0, 1); e.preventDefault(); }
    else if (k === "ArrowLeft") { move(-1, 0); e.preventDefault(); }
    else if (k === "ArrowRight" || k === "Tab") { move(e.shiftKey && k === "Tab" ? -1 : 1, 0); e.preventDefault(); }
    else if (k === "Enter" || k === "F2") { startEdit(); e.preventDefault(); }
    else if (k === "Delete" || k === "Backspace") { commit({ [S.sel]: "" }); e.preventDefault(); }
    else if ((e.ctrlKey || e.metaKey) && k.toLowerCase() === "c") { navigator.clipboard?.writeText(S.raw[S.sel] || ""); e.preventDefault(); }
    else if (k.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) { startEdit(k); e.preventDefault(); }
  });

  // paste a block copied from Excel / Google Sheets (tab separated rows)
  wrap.addEventListener("paste", (e) => {
    if (S.editing) return;
    const text = (e.clipboardData || window.clipboardData).getData("text");
    if (!text) return;
    e.preventDefault();
    const c0 = colOf(S.sel), r0 = rowOf(S.sel), updates = {};
    text.replace(/\r/g, "").replace(/\n$/, "").split("\n").forEach((line, dr) =>
      line.split("\t").forEach((v, dc) => {
        if (c0 + dc < S.cols.length && r0 + dr < S.rows) updates[addr(c0 + dc, r0 + dr)] = v;
      }));
    commit(updates);
  });

  input.addEventListener("focus", () => { S.editing = true; });
  input.addEventListener("input", highlightRefs);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === "Tab") {
      e.preventDefault();
      const a = S.sel;
      if ((S.raw[a] || "") !== input.value) commit({ [a]: input.value });
      stopEdit();
      if (e.key === "Enter") move(0, e.shiftKey ? -1 : 1); else move(e.shiftKey ? -1 : 1, 0);
    } else if (e.key === "Escape") {
      input.value = S.raw[S.sel] || "";
      stopEdit();
      highlightRefs();
    }
  });
  input.addEventListener("blur", () => { setTimeout(() => { if (document.activeElement !== input) S.editing = false; }, 0); });
}

// ---------- toolbar ----------
function renderEngine() {
  const b = document.getElementById("sh-engine");
  const live = getOrderMode() === "live";
  b.classList.toggle("on", !!S.engine.enabled);
  b.classList.toggle("live", live);
  b.querySelector(".lbl").textContent = S.engine.enabled ? `Auto-trading ON${live ? " · LIVE" : " · paper"}` : "Auto-trading OFF";
  const ago = S.engine.last_eval ? Math.max(0, Date.now() / 1000 - S.engine.last_eval) : null;
  document.getElementById("sh-stats").textContent = ago == null ? "" :
    `recalc every ${S.engine.interval}s · last ${ago < 2 ? "now" : Math.round(ago) + "s ago"} · ${S.engine.eval_ms} ms`;
}

function bindToolbar() {
  document.getElementById("sh-engine").addEventListener("click", async () => {
    const turnOn = !S.engine.enabled;
    if (turnOn) {
      const mode = getOrderMode();
      const armed = S.rules.filter((r) => r.armed).length;
      const what = mode === "live" ? "send REAL orders to Kite" : mode === "paper" ? "place PAPER (simulated) orders" : "try to place orders (live orders are locked, so they will be refused)";
      if (!confirm(`Turn auto-trading ON?\n\n${armed} armed rule(s) will ${what} when their condition turns TRUE.`)) return;
    }
    try { applySnapshot(await api("/api/sheet/engine", { method: "POST", body: { enabled: turnOn } })); }
    catch (e) { toast(e.message, "err"); }
  });
  setInterval(renderEngine, 1000);

  const help = document.getElementById("sh-help");
  document.getElementById("sh-help-btn").addEventListener("click", () => help.classList.toggle("hidden"));
  document.getElementById("sh-help-close").addEventListener("click", () => help.classList.add("hidden"));
  document.getElementById("sh-help-q").addEventListener("input", renderHelp);

  document.getElementById("sh-export-btn").addEventListener("click", () => download("algo-sheet-formulas.csv", toCsv((a) => S.raw[a] ?? "")));
  document.getElementById("sh-export-values").addEventListener("click", () => download("algo-sheet-values.csv", toCsv((a) => {
    const v = S.values[a];
    if (v && typeof v === "object") return v.err || "";
    return v == null ? "" : typeof v === "boolean" ? (v ? "TRUE" : "FALSE") : String(v);
  })));
  const file = document.getElementById("sh-import");
  document.getElementById("sh-import-btn").addEventListener("click", () => file.click());
  file.addEventListener("change", async () => {
    const f = file.files[0];
    file.value = "";
    if (!f) return;
    const rows = parseCsv(await f.text());
    if (!confirm(`Replace the sheet with ${f.name} (${rows.length} rows)? Rules are kept.`)) return;
    const updates = {};
    for (const a of S.tds.keys()) updates[a] = "";
    rows.forEach((row, r) => row.forEach((v, c) => { if (c < S.cols.length && r < S.rows) updates[addr(c, r)] = v; }));
    commit(updates);
  });
}

function toCsv(get) {
  let lastRow = -1, lastCol = -1;
  for (const a of S.tds.keys()) if ((S.raw[a] ?? "") !== "") { lastRow = Math.max(lastRow, rowOf(a)); lastCol = Math.max(lastCol, colOf(a)); }
  const lines = [];
  for (let r = 0; r <= lastRow; r++) {
    const cells = [];
    for (let c = 0; c <= lastCol; c++) {
      const v = String(get(addr(c, r)));
      cells.push(/[",\n]/.test(v) ? `"${v.replace(/"/g, '""')}"` : v);
    }
    lines.push(cells.join(","));
  }
  return lines.join("\r\n");
}

function parseCsv(text) {
  const rows = [[]];
  let cur = "", q = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (q) {
      if (ch === '"' && text[i + 1] === '"') { cur += '"'; i++; }
      else if (ch === '"') q = false;
      else cur += ch;
    } else if (ch === '"') q = true;
    else if (ch === ",") { rows[rows.length - 1].push(cur); cur = ""; }
    else if (ch === "\n") { rows[rows.length - 1].push(cur); cur = ""; rows.push([]); }
    else if (ch !== "\r") cur += ch;
  }
  rows[rows.length - 1].push(cur);
  if (rows.length && rows[rows.length - 1].every((v) => v === "")) rows.pop();
  return rows;
}

function download(name, text) {
  const a = el("a", { href: URL.createObjectURL(new Blob([text], { type: "text/csv" })), download: name });
  document.body.append(a);
  a.click();
  a.remove();
}

function renderHelp() {
  const q = (document.getElementById("sh-help-q").value || "").toUpperCase();
  const list = document.getElementById("sh-help-list");
  const rows = S.functions.filter((f) => !q || f.name.includes(q) || f.desc.toUpperCase().includes(q));
  const out = [];
  let cat = null;
  for (const f of rows) {
    if (f.cat !== cat) { cat = f.cat; out.push(el("div", { class: "cat" }, cat)); }
    out.push(el("div", { class: "fn", title: "Click to insert", onclick: () => insertFn(f.name) }, el("code", {}, f.sig), el("div", {}, f.desc)));
  }
  list.replaceChildren(...out);
}

function insertFn(name) {
  const input = document.getElementById("sh-input");
  if (!input.value.startsWith("=")) input.value = "=";
  const pos = input.selectionStart ?? input.value.length;
  input.value = input.value.slice(0, pos) + `${name}(` + input.value.slice(pos);
  startEdit();
  input.setSelectionRange(pos + name.length + 1, pos + name.length + 1);
}

// ---------- rules ----------
function badge(r) {
  if (r.error) return el("span", { class: "vbadge e", title: r.error }, r.error.split(" ")[0]);
  if (r.value === true) return el("span", { class: "vbadge t" }, "TRUE");
  if (r.value === false) return el("span", { class: "vbadge f" }, "FALSE");
  return el("span", { class: "vbadge f" }, "…");
}

function renderRules() {
  const box = document.getElementById("sh-rules");
  if (!S.rules.length) {
    box.replaceChildren(el("div", { class: "empty" }, "No rules. A rule places an order when its condition turns TRUE."));
    return;
  }
  box.replaceChildren(...S.rules.map((r) => el("div", { class: `rule ${r.armed ? "armed" : ""}` },
    el("div", { class: "top" },
      el("button", { class: `arm ${r.armed ? "on" : ""}`, title: r.armed ? "Disarm" : "Arm (fires only while auto-trading is ON)", onclick: () => arm(r, !r.armed) }, r.armed ? "ARMED" : "ARM"),
      el("span", { class: "name", title: r.name }, r.name),
      badge(r)),
    el("div", { class: "desc" }, `when ${r.condition} → ${r.side} ${r.lots} lot(s) ${r.symbol} ${r.order_type}${r.order_type === "LIMIT" ? ` @ ${r.price}` : ""} ${r.product}`),
    el("div", { class: "meta" },
      el("span", {}, `fired ${r.fired}/${r.max_fires}`),
      r.cooldown ? el("span", {}, `· cooldown ${r.cooldown}s`) : null,
      el("span", { class: "spacer" }),
      r.fired ? el("button", { class: "btn small", title: "Reset fire count", onclick: () => arm(r, r.armed, true) }, "Reset") : null,
      el("button", { class: "btn small", onclick: () => openRuleForm(r) }, "Edit"),
      el("button", { class: "btn small", onclick: () => deleteRule(r) }, "Delete")))));
}

async function arm(r, armed, reset = false) {
  try {
    await api(`/api/sheet/rules/${r.id}/arm`, { method: "POST", body: { armed, reset } });
    if (armed && !S.engine.enabled) toast("Armed. It fires only while Auto-trading is ON.", "");
  } catch (e) { toast(e.message, "err"); }
}

async function deleteRule(r) {
  if (!confirm(`Delete rule "${r.name}"?`)) return;
  try { await api(`/api/sheet/rules/${r.id}`, { method: "DELETE" }); } catch (e) { toast(e.message, "err"); }
}

function bindRuleForm() {
  document.getElementById("sh-new-rule").addEventListener("click", () => openRuleForm(null));
}

function openRuleForm(rule) {
  const r = rule || { name: "", condition: `=${S.sel}`, side: "BUY", symbol: "", lots: "1", order_type: "MARKET", price: "", product: "NRML", max_fires: 1, cooldown: 60 };
  const box = document.getElementById("sh-rule-form");
  const f = {};
  const inp = (k, attrs = {}) => (f[k] = el("input", { value: r[k] ?? "", ...attrs }));
  const sel = (k, opts) => (f[k] = el("select", {}, ...opts.map((o) => el("option", { value: o, selected: String(r[k]) === o }, o))));
  const save = async () => {
    const body = {
      name: f.name.value || "Rule", condition: f.condition.value, side: f.side.value, symbol: f.symbol.value,
      lots: f.lots.value || "1", order_type: f.order_type.value, price: f.price.value, product: f.product.value,
      max_fires: Number(f.max_fires.value) || 1, cooldown: Number(f.cooldown.value) || 0,
    };
    if (!body.condition.trim() || !body.symbol.trim()) { toast("Condition and symbol are required", "err"); return; }
    try {
      if (rule) await api(`/api/sheet/rules/${rule.id}`, { method: "PUT", body });
      else await api("/api/sheet/rules", { method: "POST", body });
      box.classList.add("hidden");
      toast(rule ? "Rule saved (disarmed; arm it again when ready)" : "Rule created (disarmed)", "ok");
    } catch (e) { toast(e.message, "err"); }
  };
  box.replaceChildren(
    el("label", {}, "Name", inp("name", { placeholder: "e.g. Buy ATM CE on EMA cross" })),
    el("label", {}, "Condition: fires when this turns TRUE", inp("condition", { placeholder: "=B17  or  =AND(B13, B16=0)" })),
    el("div", { class: "row2" }, el("label", {}, "Side", sel("side", ["BUY", "SELL"])), el("label", {}, "Lots (shares for equity)", inp("lots"))),
    el("label", {}, "Instrument", inp("symbol", { placeholder: '=B8   or   NIFTY FUT   or   NIFTY 26000 CE' })),
    el("div", { class: "row3" },
      el("label", {}, "Order type", sel("order_type", ["MARKET", "LIMIT"])),
      el("label", {}, "Limit price", inp("price", { placeholder: "=B9" })),
      el("label", {}, "Product", sel("product", ["NRML", "MIS", "CNC"]))),
    el("div", { class: "row2" },
      el("label", {}, "Max fires (then disarms)", inp("max_fires", { type: "number", min: "1", max: "100" })),
      el("label", {}, "Cooldown (seconds)", inp("cooldown", { type: "number", min: "0" }))),
    el("div", { class: "hint" }, "Fields starting with = are formulas and can point at cells. Saving a rule disarms it."),
    el("div", { style: "display:flex; gap:8px" },
      el("button", { class: "btn", onclick: () => box.classList.add("hidden") }, "Cancel"),
      el("span", { class: "spacer" }),
      el("button", { class: "btn primary", onclick: save }, rule ? "Save rule" : "Create rule")));
  box.classList.remove("hidden");
  f.name.focus();
}

function renderLog() {
  const box = document.getElementById("sh-log");
  if (!S.log.length) { box.replaceChildren(el("div", { class: "empty" }, "Rule activity shows up here.")); return; }
  box.replaceChildren(...S.log.slice(0, 100).map((e) => el("div", { class: `ent ${e.status}` },
    el("span", { class: "muted" }, e.time),
    el("span", {}, el("b", { class: "s" }, `${e.status.toUpperCase()} `), e.rule !== "-" ? `${e.rule}: ` : "", e.msg))));
}

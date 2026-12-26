// Analytics tab: OI by strike and its change, OI / PCR / max pain through the session, IV smile and term structure,
// futures long / short buildup.
import { api } from "./api.js";
import { px, el, expiryLabel, toast, fixed } from "./fmt.js";
import { Chart, PALETTE, compactNum } from "./charts.js";
import { getShown, showButton, signedPx } from "./show.js";

const BU_OPTS = [
  { k: "ltp", label: "LTP", on: true },
  { k: "change", label: "Change", on: true },
  { k: "change_pct", label: "Change %", on: true },
  { k: "oi", label: "OI", on: true },
  { k: "oi_change", label: "OI change", on: true },
  { k: "oi_change_pct", label: "OI change %", on: true },
];
let buShown = getShown("buildup", BU_OPTS);

const CE = PALETTE[0], PE = PALETTE[1];
const A = {
  mode: "oi", underlying: null, expiry: null, strikes: 15, active: false, busy: false, last: {},
  oiView: "oi", oi: null, track: [],          // track: [{token, label, kind, slot}]
  smile: [], vol: null,                        // smile: [{expiry, slot}]
  segment: "stocks", filter: "", sort: ["oi_change_pct", -1], buildup: null,
};
const charts = {};
const REFRESH = { oi: 30000, vol: 20000, buildup: 30000 };

const $ = (id) => document.getElementById(id);
const signedPct = (v) => (v == null ? "-" : `${v > 0 ? "+" : ""}${v.toFixed(2)}%`);
const signedNum = (v) => (v == null ? "-" : `${v > 0 ? "+" : ""}${compactNum(v)}`);

// the panels of each view, which can be hidden (×) and brought back (Panels menu); remembered
const PANELS = {
  oi: [["oiBars", "Open interest by strike"], ["pcr", "PCR through the session"], ["pain", "Max pain and spot"], ["track", "OI through the session"]],
  vol: [["smile", "IV smile"], ["term", "ATM IV term structure"]],
};
const hidden = new Set(JSON.parse(localStorage.getItem("an-hidden") || "[]"));
const panelTitle = (id) => Object.values(PANELS).flat().find(([k]) => k === id)[1];

// how the panels are shown; remembered. layout: in a grid, or one per row; tables: the panels showing numbers instead
// of their chart; solo: per view, the one panel over the whole area
const V = { layout: "grid", tables: [], solo: {} };
try { Object.assign(V, JSON.parse(localStorage.getItem("an-view") || "{}")); } catch { /* as at first */ }
const tables = new Set(V.tables);
const cards = {};  // id: { card, table, grow }: its box and buttons
let backTo = 0;    // where the page was scrolled to when a panel was enlarged

const shownIds = () => (PANELS[A.mode] || []).map(([k]) => k).filter((k) => !hidden.has(k));
const soloId = () => (shownIds().includes(V.solo[A.mode]) ? V.solo[A.mode] : null);
function saveView() {
  V.tables = [...tables];
  localStorage.setItem("an-view", JSON.stringify(V));
  paintPanels();
}
function setSolo(id) {
  const body = $("an-body"), was = soloId();
  if (id && !was) backTo = body.scrollTop;
  V.solo[A.mode] = id;
  saveView();
  if (was && !id) body.scrollTop = backTo;
}
function setTables(ids, on) {
  for (const id of ids) if (on) tables.add(id); else tables.delete(id);
  saveView();
}

function setHidden(id, on) {
  if (on) hidden.add(id); else hidden.delete(id);
  localStorage.setItem("an-hidden", JSON.stringify([...hidden]));
  paintPanels();
}

// cards shown or hidden as chosen; the Panels menu lists the current view's panels; a note when all are hidden
function paintPanels() {
  document.querySelectorAll(".an-card[data-panel]").forEach((c) => c.classList.toggle("hidden", hidden.has(c.dataset.panel)));
  for (const [mode, list] of Object.entries(PANELS)) {
    const none = $(`an-${mode}-none`);
    if (none) none.classList.toggle("hidden", !list.every(([k]) => hidden.has(k)));
  }
  const list = PANELS[A.mode] || [], shown = shownIds(), solo = soloId();
  $("an-body").classList.toggle("solo", !!solo);
  $("an-body").classList.toggle("rows", V.layout === "scroll");
  for (const [id, b] of Object.entries(cards)) {
    b.card.classList.toggle("on", id === solo);
    b.table.textContent = tables.has(id) ? "Chart" : "Table";
    b.table.title = tables.has(id) ? "Show the chart" : "Show the numbers";
    b.grow.textContent = id === solo ? "⤡" : "⤢";
    b.grow.title = id === solo ? "Show all panels" : "Enlarge";
    charts[id]?.setTable(tables.has(id));
  }
  $("an-view").classList.toggle("hidden", !shown.length);
  $("an-solo").replaceChildren(el("option", { value: "", selected: !solo }, "All panels"),
    ...shown.map((k) => el("option", { value: k, selected: k === solo }, panelTitle(k))));
  $("an-layout").querySelectorAll("button").forEach((b) => b.classList.toggle("on", !solo && b.dataset.v === V.layout));
  const asked = solo ? [solo] : shown;
  $("an-format").querySelectorAll("button").forEach((b) => b.classList.toggle("on", asked.every((k) => tables.has(k) === (b.dataset.v === "table"))));
  $("an-panels").classList.toggle("hidden", !list.length);
  $("an-panels-menu").replaceChildren(...list.map(([k, title]) => el("label", {},
    el("input", { type: "checkbox", checked: !hidden.has(k), onchange: (e) => setHidden(k, !e.target.checked) }), ` ${title}`)));
}

const noPanels = (mode) => el("div", { class: "empty hidden", id: `an-${mode}-none`, style: "padding:40px" }, "Every panel is hidden. Add them back from Panels.");

function card(id, ...controls) {
  const body = el("div", { class: "an-chart" });
  const tbl = el("button", { class: "btn small", onclick: () => setTables([id], !tables.has(id)) });
  const grow = el("button", { class: "act", onclick: () => setSolo(soloId() === id ? null : id) });
  const close = el("button", { class: "act an-hide", title: "Hide this panel", onclick: () => setHidden(id, true) }, "×");
  const c = el("div", { class: "an-card", dataset: { panel: id } },
    el("div", { class: "an-head" }, el("h3", {}, panelTitle(id)), ...controls, el("span", { class: "spacer" }), tbl, grow, close), body);
  const chart = new Chart(body);
  cards[id] = { card: c, table: tbl, grow };
  return [c, chart];
}

function seg(items, cur, onPick) {
  const box = el("div", { class: "seg" });
  const paint = (v) => [...box.children].forEach((b) => b.classList.toggle("on", b.dataset.v === v));
  for (const [v, label] of items) box.append(el("button", { dataset: { v }, onclick: () => { paint(v); onPick(v); } }, label));
  paint(cur);
  return box;
}

// the lowest colour slot not taken, so a series keeps its colour while others come and go
const freeSlot = (used) => [0, 1, 2, 3].find((i) => !used.includes(i));

export async function initAnalytics() {
  const uSel = $("an-underlying"), eSel = $("an-expiry"), kSel = $("an-strikes");
  try {
    const names = await api("/api/underlyings");
    A.underlying = names[0];
    uSel.replaceChildren(...names.map((n) => el("option", { value: n }, n)));
  } catch { /* not ready yet: filled on first show */ }
  uSel.addEventListener("change", () => { A.underlying = uSel.value; A.expiry = null; A.track = []; A.smile = []; loadExpiries().then(() => refresh(true)); });
  eSel.addEventListener("change", () => { A.expiry = eSel.value; A.track = []; refresh(true); });
  kSel.addEventListener("change", () => { A.strikes = Number(kSel.value); refresh(true); });
  $("an-mode").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
    A.mode = b.dataset.m;
    $("an-mode").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
    for (const m of ["oi", "vol", "buildup"]) $(`an-${m}`).classList.toggle("hidden", m !== A.mode);
    $("an-chain-ctl").classList.toggle("hidden", A.mode === "buildup");
    eSel.classList.toggle("hidden", A.mode !== "oi");
    kSel.classList.toggle("hidden", A.mode === "buildup");
    paintPanels();
    refresh(true);
  }));
  // a layout shows every panel in it; a format goes to the enlarged panel, or to all
  $("an-layout").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => { V.layout = b.dataset.v; setSolo(null); }));
  $("an-format").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => setTables(soloId() ? [soloId()] : shownIds(), b.dataset.v === "table")));
  $("an-solo").addEventListener("change", (e) => setSolo(e.target.value || null));
  buildOi();
  buildVol();
  buildBuildup();
  paintPanels();
  document.addEventListener("click", (e) => { const d = $("an-panels"); if (d.open && !d.contains(e.target)) d.open = false; });
  setInterval(() => { if (A.active) refresh(false); }, 5000);
}

export function setAnalyticsActive(on) {
  A.active = on;
  if (on) {
    if (!A.underlying) initUnderlyings().then(() => refresh(true));
    else refresh(!A.last[A.mode]);
  }
}

async function initUnderlyings() {
  try {
    const names = await api("/api/underlyings");
    A.underlying = names[0];
    $("an-underlying").replaceChildren(...names.map((n) => el("option", { value: n }, n)));
  } catch (e) { toast(`Analytics: ${e.message}`, "err"); }
}

async function loadExpiries() {
  if (!A.underlying) return;
  const exps = await api(`/api/expiries?underlying=${encodeURIComponent(A.underlying)}`);
  A.expiries = exps;
  if (!A.expiry || !exps.includes(A.expiry)) A.expiry = exps[0];
  $("an-expiry").replaceChildren(...exps.map((e) => el("option", { value: e, selected: e === A.expiry }, expiryLabel(e))));
  A.smile = A.smile.filter((s) => exps.includes(s.expiry));
  if (!A.smile.length) A.smile = exps.slice(0, 3).map((e, i) => ({ expiry: e, slot: i }));
  renderSmilePicker();
}

async function refresh(force) {
  if (!A.underlying || (A.busy && !force)) return;
  const due = force || Date.now() - (A.last[A.mode] || 0) > (A.loading ? 4000 : REFRESH[A.mode]);
  if (!due) return;
  A.busy = true;
  A.last[A.mode] = Date.now();
  try {
    if (!A.expiries) await loadExpiries();
    if (A.mode === "oi") await loadOi();
    else if (A.mode === "vol") await loadVol();
    else await loadBuildup();
  } catch (e) {
    $("an-status").textContent = e.message;
  } finally { A.busy = false; }
}

function status(d, what) {
  A.loading = d.loading > 0;
  $("an-status").textContent = d.error ? d.error
    : d.loading ? `Loading ${what}: ${d.total - d.loading} / ${d.total}`
    : d.session ? `Session ${new Date(d.session).toLocaleDateString("en-IN", { day: "2-digit", month: "short" })}` : "";
}

// ---------------------------------------------------------------- OI
function buildOi() {
  const box = $("an-oi");
  const [c1, ch1] = card("oiBars", seg([["oi", "OI"], ["chg", "Change in OI"]], A.oiView, (v) => { A.oiView = v; renderOi(); }));
  const [c2, ch2] = card("pcr");
  const [c3, ch3] = card("pain");
  const strikeSel = el("select", { class: "field", id: "an-track-strike" });
  const kindSel = el("select", { class: "field" }, el("option", { value: "CE" }, "CE"), el("option", { value: "PE" }, "PE"));
  const add = el("button", { class: "btn small", onclick: () => addTrack(Number(strikeSel.value), kindSel.value) }, "Add");
  const [c4, ch4] = card("track", strikeSel, kindSel, add, el("div", { class: "an-chips", id: "an-track" }));
  Object.assign(charts, { oiBars: ch1, pcr: ch2, pain: ch3, track: ch4 });
  box.append(el("div", { class: "an-stats", id: "an-oi-stats" }), el("div", { class: "an-cards" }, c1, c2, c3, c4), noPanels("oi"));
}

function addTrack(strike, kind) {
  const d = A.oi;
  if (!d) return;
  const row = d.rows.find((r) => r.strike === strike);
  const leg = row && row[kind.toLowerCase()];
  if (!leg) { toast("Not listed", "err"); return; }
  if (A.track.some((t) => t.token === leg.token)) return;
  if (A.track.length >= 4) { toast("At most 4 contracts", "err"); return; }
  A.track.push({ token: leg.token, label: `${strike} ${kind}`, kind, slot: freeSlot(A.track.map((t) => t.slot)) });
  refresh(true);
}

async function loadOi() {
  const q = new URLSearchParams({ underlying: A.underlying, expiry: A.expiry, strikes: A.strikes, track: A.track.map((t) => t.token).join(",") });
  const d = await api(`/api/analytics/oi?${q}`);
  if (d.underlying !== A.underlying || d.expiry !== A.expiry) return;
  A.oi = d;
  status(d, "OI history");
  // first view of an expiry: track the ATM pair
  if (!A.track.length && d.rows.length) {
    const atm = d.rows.find((r) => r.strike === d.atm);
    if (atm?.ce) A.track.push({ token: atm.ce.token, label: `${d.atm} CE`, kind: "CE", slot: 0 });
    if (atm?.pe) A.track.push({ token: atm.pe.token, label: `${d.atm} PE`, kind: "PE", slot: 1 });
    if (A.track.length) A.last.oi = 0; // fetch their series on the next tick
  }
  renderOi();
}

function livePainPcr(rows) {
  let ce = 0, pe = 0;
  for (const r of rows) { ce += r.ce?.oi || 0; pe += r.pe?.oi || 0; }
  let best = null, bestLoss = Infinity;
  for (const at of rows) {
    let loss = 0;
    for (const r of rows) loss += (r.ce?.oi || 0) * Math.max(at.strike - r.strike, 0) + (r.pe?.oi || 0) * Math.max(r.strike - at.strike, 0);
    if (loss < bestLoss) { bestLoss = loss; best = at.strike; }
  }
  return { ce, pe, pcr: ce ? pe / ce : null, pain: ce || pe ? best : null };
}

function renderOi() {
  const d = A.oi;
  if (!d) return;
  const rows = d.rows, live = livePainPcr(rows);
  const chg = (leg) => (leg && leg.oi != null && leg.prev_oi != null ? leg.oi - leg.prev_oi : null);
  const sum = (k) => rows.reduce((a, r) => (chg(r[k]) == null ? a : a + chg(r[k])), 0);
  const known = rows.some((r) => chg(r.ce) != null || chg(r.pe) != null);
  const stat = (k, v, cls = "") => el("div", { class: "stat" }, el("div", { class: "k" }, k), el("div", { class: `v num ${cls}` }, v));
  $("an-oi-stats").replaceChildren(
    stat("Spot", px(d.spot)),
    stat(`PCR (±${d.strikes})`, live.pcr == null ? "-" : live.pcr.toFixed(3)),
    stat(`Max pain (±${d.strikes})`, live.pain ?? "-"),
    stat("CE OI", compactNum(live.ce)), stat("PE OI", compactNum(live.pe)),
    stat("CE OI change", known ? signedNum(sum("ce")) : "-", known ? (sum("ce") >= 0 ? "up" : "down") : ""),
    stat("PE OI change", known ? signedNum(sum("pe")) : "-", known ? (sum("pe") >= 0 ? "up" : "down") : ""),
  );

  const byChg = A.oiView === "chg";
  charts.oiBars.set({
    kind: "bar", categories: rows.map((r) => r.strike), xName: "Strike",
    series: [
      { name: byChg ? "CE OI change" : "CE OI", color: CE, values: rows.map((r) => (byChg ? chg(r.ce) : r.ce?.oi ?? null)) },
      { name: byChg ? "PE OI change" : "PE OI", color: PE, values: rows.map((r) => (byChg ? chg(r.pe) : r.pe?.oi ?? null)) },
    ],
    yFmt: byChg ? signedNum : compactNum, yAxisFmt: compactNum,
    marks: [{ x: d.spot, label: `Spot ${fixed(d.spot)}` }],
    empty: byChg ? "Loading the previous session's OI…" : "No OI",
  });

  const it = d.intraday;
  const wait = d.error || (d.loading ? `Loading OI history: ${d.total - d.loading} / ${d.total}` : "No session data");
  charts.pcr.set({ kind: "line", xTime: true, xName: "Time", series: [{ name: "PCR", color: CE, points: it ? it.times.map((t, i) => [t, it.pcr[i]]) : [] }],
    yFmt: (v) => v.toFixed(3), empty: wait });
  charts.pain.set({ kind: "line", xTime: true, xName: "Time",
    series: [
      { name: "Max pain", color: CE, step: true, points: it ? it.times.map((t, i) => [t, it.max_pain[i]]) : [] },
      { name: "Spot", color: PE, points: it ? it.spot : [] },
    ], yFmt: (v) => fixed(v, 2), yAxisFmt: (v) => +v.toFixed(2), empty: wait });

  // the tracked contracts (PE dashed)
  const strikeSel = $("an-track-strike");
  const keep = Number(strikeSel.value) || d.atm;
  strikeSel.replaceChildren(...rows.map((r) => el("option", { value: r.strike, selected: r.strike === keep }, r.strike)));
  $("an-track").replaceChildren(...A.track.map((t) => el("span", { class: "chip" },
    el("i", { style: t.kind === "PE" ? `border-top:2px dashed ${PALETTE[t.slot]}` : `background:${PALETTE[t.slot]}` }), t.label,
    el("button", { class: "act", title: "Remove", onclick: () => { A.track = A.track.filter((x) => x !== t); renderOi(); } }, "×"))));
  charts.track.set({
    kind: "line", xTime: true, xName: "Time",
    series: A.track.map((t) => ({ name: t.label, color: PALETTE[t.slot], dash: t.kind === "PE", points: d.track[t.token]?.points || [] })),
    yFmt: compactNum, empty: A.track.length ? wait : "Add a contract",
  });
}

// ---------------------------------------------------------------- volatility
function buildVol() {
  const [c1, ch1] = card("smile", el("div", { class: "an-chips", id: "an-smile-pick" }));
  const [c2, ch2] = card("term");
  Object.assign(charts, { smile: ch1, term: ch2 });
  $("an-vol").append(el("div", { class: "an-cards" }, c1, c2), noPanels("vol"));
}

function renderSmilePicker() {
  const box = $("an-smile-pick");
  if (!box || !A.expiries) return;
  box.replaceChildren(...A.expiries.map((e) => {
    const s = A.smile.find((x) => x.expiry === e);
    return el("label", { class: "chip" + (s ? " on" : "") },
      el("input", { type: "checkbox", checked: !!s, onchange: (ev) => {
        if (ev.target.checked) {
          if (A.smile.length >= 4) { ev.target.checked = false; toast("At most 4 expiries", "err"); return; }
          A.smile.push({ expiry: e, slot: freeSlot(A.smile.map((x) => x.slot)) });
        } else A.smile = A.smile.filter((x) => x.expiry !== e);
        renderSmilePicker();
        refresh(true);
      } }),
      s ? el("i", { style: `background:${PALETTE[s.slot]}` }) : null, expiryLabel(e));
  }));
}

async function loadVol() {
  const q = new URLSearchParams({ underlying: A.underlying, strikes: A.strikes, smile: A.smile.map((s) => s.expiry).join(",") });
  const d = await api(`/api/analytics/vol?${q}`);
  if (d.underlying !== A.underlying) return;
  A.vol = d;
  A.loading = false;
  $("an-status").textContent = "";
  const iv = (v) => `${v.toFixed(2)}%`;
  charts.smile.set({
    kind: "line", xName: "Strike", xFmt: (v) => v,
    series: A.smile.map((s) => {
      const sm = d.smile.find((x) => x.expiry === s.expiry);
      return { name: expiryLabel(s.expiry), color: PALETTE[s.slot], points: sm ? sm.points.map((p) => [p.strike, p.iv]) : [] };
    }),
    yFmt: iv, yAxisFmt: (v) => `${+v.toFixed(2)}%`, marks: d.spot ? [{ x: d.spot, label: `Spot ${fixed(d.spot)}` }] : [],
    empty: "Pick an expiry",
  });
  const byDte = new Map(d.term.map((t) => [t.dte, t]));
  charts.term.set({
    kind: "line", xName: "Days to expiry",
    series: [{ name: "ATM IV", color: CE, dots: true, points: d.term.filter((t) => t.iv != null).map((t) => [t.dte, t.iv]) }],
    xFmt: (v) => { const t = byDte.get(v); return t ? `${expiryLabel(t.expiry)} · ${v.toFixed(2)}d` : `${v.toFixed(2)}d`; },
    xTickFmt: (v) => `${+v.toFixed(2)}d`, yFmt: iv, yAxisFmt: (v) => `${+v.toFixed(2)}%`, empty: "No IVs",
  });
}

// ---------------------------------------------------------------- futures buildup
const KINDS = ["Long buildup", "Short buildup", "Short covering", "Long unwinding"];

function buildBuildup() {
  $("an-buildup").append(
    el("div", { class: "an-head" },
      seg([["stocks", "Stocks"], ["indices", "Indices"], ["all", "All"]], A.segment, (v) => { A.segment = v; refresh(true); }),
      el("div", { class: "seg", id: "an-bu-filter" }),
      el("span", { class: "muted", style: "font-size:12px" }, "Near-month futures, against the previous session"),
      el("span", { class: "spacer" }),
      showButton("buildup", BU_OPTS, (v) => { buShown = v; renderBuildup(); })),
    el("div", { class: "an-table" }, el("table", { class: "grid", id: "an-bu-table" })));
}

async function loadBuildup() {
  const d = await api(`/api/analytics/buildup?segment=${A.segment}`);
  A.buildup = d;
  status(d, "previous OI");
  renderBuildup();
}

function renderBuildup() {
  const d = A.buildup;
  if (!d) return;
  const counts = Object.fromEntries(KINDS.map((k) => [k, d.rows.filter((r) => r.buildup === k).length]));
  $("an-bu-filter").replaceChildren(...[["", `All ${d.rows.length}`], ...KINDS.map((k) => [k, `${k} ${counts[k]}`])].map(([v, label]) =>
    el("button", { class: A.filter === v ? "on" : "", onclick: () => { A.filter = v; renderBuildup(); } }, label)));
  const cols = [["name", "Symbol", "l"], ["ltp", "LTP"], ["change", "Chg"], ["change_pct", "Chg %"], ["oi", "OI"], ["oi_change", "OI chg"],
    ["oi_change_pct", "OI chg %"], ["buildup", "Buildup", "l"]].filter(([k]) => !(k in buShown) || buShown[k]);
  const [key, dir] = A.sort;
  const rows = d.rows.filter((r) => !A.filter || r.buildup === A.filter).sort((a, b) => {
    const x = a[key], y = b[key];
    if (x == null) return 1;
    if (y == null) return -1;
    return (typeof x === "string" ? x.localeCompare(y) : x - y) * dir;
  });
  const head = el("tr", {}, ...cols.map(([k, label, cls]) => el("th", {
    class: `${cls || ""} sortable`, title: "Sort", onclick: () => { A.sort = [k, A.sort[0] === k ? -A.sort[1] : -1]; renderBuildup(); },
  }, label + (k === key ? (dir > 0 ? " ▲" : " ▼") : ""))));
  const cls = (v) => (v == null ? "" : v >= 0 ? "up" : "down");
  const waiting = (r) => (r.prev_oi == null ? (d.loading ? "…" : "-") : null);
  const td = {
    name: (r) => el("td", { class: "l", title: r.symbol }, r.name),
    ltp: (r) => el("td", { class: "num" }, px(r.ltp)),
    change: (r) => el("td", { class: `num ${cls(r.change)}` }, signedPx(r.change, px)),
    change_pct: (r) => el("td", { class: `num ${cls(r.change_pct)}` }, signedPct(r.change_pct)),
    oi: (r) => el("td", { class: "num" }, r.oi == null ? "-" : compactNum(r.oi)),
    oi_change: (r) => el("td", { class: `num ${cls(r.oi_change)}` }, waiting(r) ?? signedNum(r.oi_change)),
    oi_change_pct: (r) => el("td", { class: `num ${cls(r.oi_change_pct)}` }, waiting(r) ?? signedPct(r.oi_change_pct)),
    buildup: (r) => el("td", { class: "l" }, r.buildup || "-"),
  };
  $("an-bu-table").replaceChildren(head, ...rows.map((r) => el("tr", {}, ...cols.map(([k]) => td[k](r)))));
}


// Watchlists (user lists + the F&O universe) and instrument search.
import { api, Feed, emit, showChart } from "./api.js";
import { px, pct, cls, el, instLabel, toast, flash, expiryLabel, icon, compact } from "./fmt.js";
import { getShown, showButton, signedPx } from "./show.js";
import { openTicket, algoButton, basketButton, basketItem, chartButton } from "./orders.js";
import { addToBasket } from "./baskets.js";
import { addToAlgo } from "./algos.js";

let lists = [];
let active = localStorage.getItem("wl-active") || "indices";
let fnoRows = null;
let fnoFilter = "";
let cells = new Map(); // token -> [{ltp, chg, extra, row, last}]
const BUILTIN = ["fno"];

// what a row shows (Show menu, shared by every list and F&O)
const SHOW_OPTS = [
  { k: "chg", label: "Change", on: true },
  { k: "pct", label: "Change %", on: true },
  { k: "arrow", label: "Direction arrow", on: false },
  { k: "from", label: "Change from", choices: [["close", "Previous close"], ["open", "Today's open"]], def: "close" },
  { k: "ohlc", label: "Open, high, low", on: false },
  { k: "close", label: "Previous close", on: false },
  { k: "volume", label: "Volume", on: false },
  { k: "oi", label: "Open interest", on: false },
  { k: "depth", label: "Bid / ask", on: false },
  { k: "fut", label: "F&O: future price", on: true },
  { k: "lot", label: "F&O: lot size", on: true },
];
let show = getShown("watchlist", SHOW_OPTS);
const showBtn = () => showButton("watchlist", SHOW_OPTS, (v) => { show = v; render(); });

export async function initWatchlists() {
  Feed.onTicks(onTicks);
  initSearch();
  await reload();
}

async function reload() {
  try {
    lists = await api("/api/watchlists");
  } catch (e) {
    toast(`Watchlists: ${e.message}`, "err");
  }
  if (!BUILTIN.includes(active) && !lists.find((l) => l.id === active)) active = lists[0] ? lists[0].id : "fno";
  render();
}

function setActive(id) {
  active = id;
  localStorage.setItem("wl-active", id);
  render();
}

function render() {
  const tabs = document.getElementById("wl-tabs");
  tabs.replaceChildren(
    ...lists.map((l) => el("button", { class: `tab ${l.id === active ? "active" : ""}`, onclick: () => setActive(l.id) }, l.name)),
    el("button", { class: `tab ${active === "fno" ? "active" : ""}`, onclick: () => setActive("fno"), title: "All F&O underlyings" }, "F&O"),
    el("button", { class: "tab add", title: "New watchlist", onclick: createList }, "+"),
  );
  if (active === "fno") renderFno();
  else renderList(lists.find((l) => l.id === active));
}

async function createList() {
  const name = prompt("Watchlist name");
  if (!name) return;
  try {
    const w = await api("/api/watchlists", { method: "POST", body: { name } });
    lists.push(w);
    setActive(w.id);
  } catch (e) { toast(e.message, "err"); }
}

function renderList(w) {
  const tools = document.getElementById("wl-tools");
  const body = document.getElementById("wl-body");
  cells = new Map();
  if (!w) { tools.replaceChildren(); body.replaceChildren(); return; }
  tools.replaceChildren(
    el("span", {}, `${w.items.length} instruments`),
    el("span", { class: "spacer" }),
    showBtn(),
    el("button", { class: "btn small", onclick: () => renameList(w) }, "Rename"),
    el("button", { class: "btn small", onclick: () => deleteList(w) }, "Delete"),
  );
  if (!w.items.length) {
    body.replaceChildren(el("div", { class: "empty" }, "Empty. Use the search box above to add instruments."));
    return;
  }
  const tokens = [];
  body.replaceChildren(...w.items.map((it) => {
    const i = it.instrument;
    if (!i) {
      return el("div", { class: "wl-row" }, el("div", {}, el("div", { class: "sym muted" }, it.key), el("div", { class: "sub" }, "not listed by this provider")),
        el("span"), el("button", { class: "act", title: "Remove", onclick: () => removeItem(w, it.key) }, "×"));
    }
    tokens.push(i.token);
    const sub = i.kind === "IDX" ? "INDEX" : i.kind === "EQ" ? i.exchange : `${i.exchange} · lot ${i.lot_size}`;
    return row(i, instLabel(i), sub, [
      ...(i.tradable ? [el("button", { class: "act b", title: "Buy", onclick: (e) => { e.stopPropagation(); openTicket(i, "BUY"); } }, "B"),
        el("button", { class: "act s", title: "Sell", onclick: (e) => { e.stopPropagation(); openTicket(i, "SELL"); } }, "S")] : []),
      chartButton(i),
      algoButton(() => addToAlgo(i)),
      ...(i.tradable ? [basketButton(() => addToBasket([basketItem(i)], instLabel(i)))] : []),
      el("button", { class: "act", title: "Remove", onclick: (e) => { e.stopPropagation(); removeItem(w, it.key); } }, "×"),
    ]);
  }));
  Feed.subscribe(tokens);
  paintAll();
}

function row(inst, label, sub, actions, tokenForPrice = inst.token) {
  const ltp = el("div", { class: "ltp num" }, "-");
  const chg = el("div", { class: "chg num" }, "");
  const extra = el("div", { class: "extra num hidden" });
  const r = el("div", { class: "wl-row", onclick: () => emit("chart", inst) },
    el("div", { style: "min-width:0" }, el("div", { class: "sym" }, label), el("div", { class: "sub" }, sub)),
    ltp, chg, extra, el("div", { class: "actions" }, ...actions));
  if (!cells.has(tokenForPrice)) cells.set(tokenForPrice, []);
  cells.get(tokenForPrice).push({ ltp, chg, extra, row: r, last: null });
  return r;
}

async function renameList(w) {
  const name = prompt("Rename watchlist", w.name);
  if (!name) return;
  try {
    const nw = await api(`/api/watchlists/${w.id}`, { method: "PATCH", body: { name } });
    lists = lists.map((l) => (l.id === w.id ? nw : l));
    render();
  } catch (e) { toast(e.message, "err"); }
}

async function deleteList(w) {
  if (!confirm(`Delete watchlist "${w.name}"?`)) return;
  try {
    await api(`/api/watchlists/${w.id}`, { method: "DELETE" });
    lists = lists.filter((l) => l.id !== w.id);
    setActive(lists[0] ? lists[0].id : "fno");
  } catch (e) { toast(e.message, "err"); }
}

async function removeItem(w, key) {
  try {
    const nw = await api(`/api/watchlists/${w.id}/items?key=${encodeURIComponent(key)}`, { method: "DELETE" });
    lists = lists.map((l) => (l.id === w.id ? nw : l));
    render();
  } catch (e) { toast(e.message, "err"); }
}

export async function addToActive(inst) {
  const w = lists.find((l) => l.id === active);
  if (!w) { toast("Pick one of your watchlists first", "err"); return; }
  try {
    const nw = await api(`/api/watchlists/${w.id}/items`, { method: "POST", body: { token: inst.token } });
    lists = lists.map((l) => (l.id === w.id ? nw : l));
    render();
    toast(`Added ${instLabel(inst)} to ${w.name}`, "ok");
  } catch (e) { toast(e.message, "err"); }
}

// ---- F&O universe ----
async function renderFno() {
  const tools = document.getElementById("wl-tools");
  const body = document.getElementById("wl-body");
  cells = new Map();
  const filter = el("input", { class: "field", placeholder: "Filter F&O underlyings", value: fnoFilter, style: "padding:4px 8px" });
  filter.addEventListener("input", () => { fnoFilter = filter.value.toUpperCase(); paintFno(); });
  tools.replaceChildren(filter, showBtn());
  if (!fnoRows) {
    body.replaceChildren(el("div", { class: "empty" }, "Loading F&O list…"));
    try { fnoRows = await api("/api/fno"); } catch (e) { body.replaceChildren(el("div", { class: "empty" }, e.message)); return; }
    if (active !== "fno") return;
  }
  paintFno();
}

function paintFno() {
  const body = document.getElementById("wl-body");
  cells = new Map();
  const rows = fnoRows.filter((r) => !fnoFilter || r.name.includes(fnoFilter));
  const tokens = [];
  body.replaceChildren(...rows.map((r) => {
    const spot = r.spot, fut = r.future;
    const und = spot || fut;
    tokens.push(und.token);
    if (fut) tokens.push(fut.token);
    const futCell = el("span", { class: "num", dataset: { fut: fut ? fut.token : "" } }, "-");
    const bits = [fut && show.fut ? ["FUT ", futCell] : null, show.lot ? `lot ${r.lot_size ?? "-"}` : null].filter(Boolean);
    const sub = el("span", { title: fut ? `${fut.symbol} · expiry ${expiryLabel(fut.expiry)}` : "" },
      ...bits.flatMap((b, i) => (i ? [" · ", b] : [b])).flat());
    const node = row(und, r.name, sub, [chartButton(und), ...(fut ? [
      el("button", { class: "act b", title: `Buy ${fut.symbol}`, onclick: (e) => { e.stopPropagation(); openTicket(fut, "BUY"); } }, "B"),
      el("button", { class: "act s", title: `Sell ${fut.symbol}`, onclick: (e) => { e.stopPropagation(); openTicket(fut, "SELL"); } }, "S"),
      algoButton(() => addToAlgo(fut)),
      basketButton(() => addToBasket([basketItem(fut)], fut.symbol)),
      el("button", { class: "act", title: "Add to watchlist", onclick: (e) => { e.stopPropagation(); pickListAndAdd(und); } }, "+"),
    ] : [])]);
    if (fut && und !== fut) cells.get(und.token).at(-1).futTok = fut.token;  // OI / volume come from the future
    if (fut && show.fut) {
      if (!cells.has(fut.token)) cells.set(fut.token, []);
      cells.get(fut.token).push({ ltp: futCell, chg: null, row: null, last: null });
    }
    return node;
  }));
  if (!rows.length) body.replaceChildren(el("div", { class: "empty" }, "No match"));
  Feed.subscribe(tokens);
  paintAll();
}

async function pickListAndAdd(inst) {
  if (!lists.length) return;
  const names = lists.map((l, i) => `${i + 1}. ${l.name}`).join("\n");
  const pick = prompt(`Add ${instLabel(inst)} to which watchlist?\n${names}`, "1");
  const w = lists[Number(pick) - 1];
  if (!w) return;
  try {
    const nw = await api(`/api/watchlists/${w.id}/items`, { method: "POST", body: { token: inst.token } });
    lists = lists.map((l) => (l.id === w.id ? nw : l));
    toast(`Added to ${w.name}`, "ok");
  } catch (e) { toast(e.message, "err"); }
}

// ---- live prices ----
function paintAll() {
  for (const tok of cells.keys()) { const t = Feed.get(tok); if (t) paint(t, false); }
}

// change against the previous close or today's open (Show menu)
function changeOf(t) {
  const base = show.from === "open" ? t.open : t.close;
  if (!base || t.ltp == null) return [null, null];
  const d = t.ltp - base;
  return [d, (d / base) * 100];
}

function extraText(t, futTok) {
  const f = futTok ? Feed.get(futTok) || {} : null;
  const out = [];
  if (show.ohlc && t.open != null) out.push(`O ${px(t.open)} H ${px(t.high)} L ${px(t.low)}`);
  if (show.close && t.close != null) out.push(`C ${px(t.close)}`);
  const vol = f ? f.volume : t.volume, oi = f ? f.oi : t.oi;
  if (show.volume && vol != null) out.push(`${f ? "FUT vol" : "Vol"} ${compact(vol)}`);
  if (show.oi && oi != null) out.push(`${f ? "FUT OI" : "OI"} ${compact(oi)}`);
  if (show.depth && (t.bid != null || t.ask != null)) out.push(`${px(t.bid)} / ${px(t.ask)}`);
  return out.join(" · ");
}

function paint(t, animate = true) {
  const list = cells.get(t.token);
  if (!list) return;
  for (const c of list) {
    if (c.last != null && animate && c.row) flash(c.ltp, t.ltp - c.last);
    c.last = t.ltp;
    c.ltp.textContent = px(t.ltp);
    if (c.chg) {
      const [d, p] = changeOf(t);
      const parts = [];
      if (show.chg) parts.push(signedPx(d, px));
      if (show.pct) parts.push(pct(p));
      if (show.arrow && d) parts.push(d > 0 ? "▲" : "▼");
      c.chg.textContent = parts.join(" ");
      c.chg.className = `chg num ${cls(d)}`;
      c.ltp.className = `ltp num ${cls(d)}`;
    }
    if (c.extra) {
      const x = extraText(t, c.futTok);
      c.extra.textContent = x;
      c.extra.classList.toggle("hidden", !x);
    }
  }
}

function onTicks(batch) { for (const t of batch) paint(t); }

// ---- search ----
function initSearch() {
  const input = document.getElementById("search");
  const box = document.getElementById("search-results");
  let timer = null, results = [], sel = 0;

  const close = () => { box.classList.add("hidden"); results = []; };
  const draw = () => {
    if (!results.length) { box.replaceChildren(el("div", { class: "empty" }, "No results")); box.classList.remove("hidden"); return; }
    box.replaceChildren(...results.map((i, idx) => el("div", {
      class: `res ${idx === sel ? "sel" : ""}`,
      onmousedown: (e) => { e.preventDefault(); emit("chart", i); close(); input.value = ""; },
    },
    el("span", { class: "kind" }, i.kind), el("span", { class: "sym" }, instLabel(i)),
    el("button", { class: "act ico-btn", title: "Open chart", onmousedown: (e) => { e.preventDefault(); e.stopPropagation(); close(); input.value = ""; showChart(i); } }, icon("chart")),
    i.tradable ? el("button", { class: "act b", onmousedown: (e) => { e.preventDefault(); e.stopPropagation(); close(); openTicket(i, "BUY"); } }, "B") : null,
    i.tradable ? el("button", { class: "act s", onmousedown: (e) => { e.preventDefault(); e.stopPropagation(); close(); openTicket(i, "SELL"); } }, "S") : null,
    el("button", { class: "act w", title: "Add to algo", onmousedown: (e) => { e.preventDefault(); e.stopPropagation(); close(); input.value = ""; addToAlgo(i); } }, "Algo"),
    i.tradable ? el("button", { class: "act w", title: "Add to basket", onmousedown: (e) => { e.preventDefault(); e.stopPropagation(); close(); input.value = ""; addToBasket([basketItem(i)], instLabel(i)); } }, "Basket") : null,
    el("button", { class: "act", title: "Add to current watchlist", onmousedown: (e) => { e.preventDefault(); e.stopPropagation(); addToActive(i); } }, "+"),
    )));
    box.classList.remove("hidden");
  };

  input.addEventListener("input", () => {
    clearTimeout(timer);
    const q = input.value.trim();
    if (!q) { close(); return; }
    timer = setTimeout(async () => {
      try { results = await api(`/api/search?q=${encodeURIComponent(q)}&limit=25`); sel = 0; draw(); } catch (e) { toast(e.message, "err"); }
    }, 150);
  });
  input.addEventListener("keydown", (e) => {
    if (!results.length) return;
    if (e.key === "ArrowDown") { sel = Math.min(sel + 1, results.length - 1); draw(); e.preventDefault(); }
    else if (e.key === "ArrowUp") { sel = Math.max(sel - 1, 0); draw(); e.preventDefault(); }
    else if (e.key === "Enter") { addToActive(results[sel]); }
    else if (e.key === "Escape") { close(); }
  });
  input.addEventListener("blur", () => setTimeout(close, 150));
}

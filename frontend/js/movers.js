// Movers: instruments that moved X% or more within the last N minutes (both chosen by you).
import { api, Feed, emit } from "./api.js";
import { px, el, toast, instLabel, cls } from "./fmt.js";
import { openTicket } from "./orders.js";
import { addToActive } from "./watchlist.js";

const KEY = "movers-settings";
const S = Object.assign({ universe: "fno", minutes: 5, pct: 2, direction: "up", auto: true }, JSON.parse(localStorage.getItem(KEY) || "{}"));
let timer = null, busy = false, active = false, maxMinutes = 60;
let cells = new Map();   // token -> {ltp, chg, pct, ref}

const save = () => localStorage.setItem(KEY, JSON.stringify(S));
const pctText = (v) => (v == null ? "-" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`);
const mins = (s) => (s >= 60 ? `${(s / 60).toFixed(s < 600 ? 1 : 0)} min` : `${Math.round(s)} s`);

export async function initMovers() {
  let meta = { universes: { fno: "F&O stocks (NSE)" }, max_minutes: 60 };
  try { meta = await api("/api/scanner/universes"); } catch { /* defaults */ }
  maxMinutes = meta.max_minutes;
  if (!meta.universes[S.universe]) S.universe = Object.keys(meta.universes)[0];

  const uni = document.getElementById("mv-universe");
  uni.replaceChildren(...Object.entries(meta.universes).map(([k, v]) => el("option", { value: k, selected: k === S.universe }, v)));
  uni.addEventListener("change", () => { S.universe = uni.value; save(); refresh(); });

  const pctIn = document.getElementById("mv-pct"), minIn = document.getElementById("mv-minutes");
  pctIn.value = S.pct; minIn.value = S.minutes; minIn.max = String(maxMinutes);
  let t = null;
  const onEdit = () => {
    clearTimeout(t);
    t = setTimeout(() => {
      const p = Number(pctIn.value), m = Number(minIn.value);
      if (!(p >= 0) || !(m >= 1 && m <= maxMinutes)) { setStatus(`Minutes must be 1–${maxMinutes}; percent 0 or more.`, true); return; }
      S.pct = p; S.minutes = m; save(); refresh();
    }, 350);
  };
  pctIn.addEventListener("input", onEdit);
  minIn.addEventListener("input", onEdit);
  document.querySelectorAll("#mv-minute-presets button").forEach((b) => b.addEventListener("click", () => { minIn.value = b.dataset.m; onEdit(); }));

  document.querySelectorAll("#mv-direction button").forEach((b) => {
    b.classList.toggle("on", b.dataset.d === S.direction);
    b.addEventListener("click", () => {
      S.direction = b.dataset.d; save();
      document.querySelectorAll("#mv-direction button").forEach((x) => x.classList.toggle("on", x === b));
      refresh();
    });
  });
  const auto = document.getElementById("mv-auto");
  auto.checked = S.auto;
  auto.addEventListener("change", () => { S.auto = auto.checked; save(); });
  document.getElementById("mv-refresh").addEventListener("click", refresh);

  Feed.onTicks((batch) => {
    for (const tk of batch) {
      const c = cells.get(tk.token);
      if (!c || tk.ltp == null) continue;
      const chg = (tk.ltp - c.ref) / c.ref * 100;
      c.ltp.textContent = px(tk.ltp);
      c.pct.textContent = pctText(chg);
      c.pct.className = `num ${cls(chg)}`;
    }
  });
  timer = setInterval(() => { if (active && S.auto) refresh(); }, 5000);
}

export function setMoversActive(on) {
  active = on;
  if (on) refresh();
}

function setStatus(text, warn = false) {
  const n = document.getElementById("mv-status");
  n.textContent = text;
  n.className = warn ? "warn" : "muted";
}

async function refresh() {
  if (busy) return;
  busy = true;
  try {
    const q = new URLSearchParams({ universe: S.universe, minutes: S.minutes, pct: S.pct, direction: S.direction });
    render(await api(`/api/scanner?${q}`));
  } catch (e) {
    setStatus(e.message, true);
  } finally { busy = false; }
}

function render(d) {
  const word = { up: `up ${d.pct}% or more`, down: `down ${d.pct}% or more`, both: `${d.pct}% or more either way` }[d.direction];
  const parts = [`${d.matches ?? 0} of ${d.priced} priced (${d.universe_size} in list) moved ${word} in the last ${d.minutes} min`];
  if (d.as_of) parts.push(`updated ${new Date(d.as_of * 1000).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })}`);
  let warn = false;
  if (d.partial) {
    warn = true;
    parts.push(d.history_seconds ? `only ${mins(d.history_seconds)} of price history so far (it builds up from server start), so this compares against ${mins(d.history_seconds)} ago` : "collecting the first price samples…");
  }
  if (d.error) { warn = true; parts.push(`last sample failed: ${d.error}`); }
  setStatus(parts.join(" · "), warn);

  const tbl = document.getElementById("mv-table");
  const head = el("tr", {}, ...["Instrument", "LTP", `${d.minutes} min ago`, "Change", "Change %", "Day %", ""].map((h, i) => el("th", { class: i === 0 ? "l" : "" }, h)));
  cells = new Map();
  if (!d.rows.length) {
    tbl.replaceChildren(head, el("tr", {}, el("td", { class: "l muted", colspan: 7, style: "padding:24px" }, d.priced ? "Nothing has moved that much yet." : "No prices yet.")));
    return;
  }
  const tokens = [];
  tbl.replaceChildren(head, ...d.rows.map((r) => {
    const i = r.instrument;
    const ltp = el("td", { class: "num" }, px(r.ltp));
    const pctCell = el("td", { class: `num ${cls(r.change_pct)}` }, pctText(r.change_pct));
    cells.set(i.token, { ltp, pct: pctCell, ref: r.ref_price });
    tokens.push(i.token);
    return el("tr", { class: "click", title: "Open chart", onclick: () => { emit("chart", i); document.querySelector('[data-view="chart"]').click(); } },
      el("td", { class: "l" }, instLabel(i), i.exchange !== "NSE" ? el("span", { class: "muted", style: "margin-left:6px;font-size:11px" }, i.exchange) : null),
      ltp,
      el("td", { class: "num" }, px(r.ref_price)),
      el("td", { class: `num ${cls(r.change)}` }, `${r.change >= 0 ? "+" : ""}${px(r.change)}`),
      pctCell,
      el("td", { class: `num ${cls(r.day_change_pct)}` }, pctText(r.day_change_pct)),
      el("td", { class: "acts" },
        el("button", { class: "act b", title: "Buy", onclick: (e) => { e.stopPropagation(); openTicket(i, "BUY"); } }, "B"),
        el("button", { class: "act s", title: "Sell", onclick: (e) => { e.stopPropagation(); openTicket(i, "SELL"); } }, "S"),
        el("button", { class: "act", title: "Add to the open watchlist", onclick: (e) => { e.stopPropagation(); addToActive(i); } }, "+")));
  }));
  Feed.subscribe(tokens);
}

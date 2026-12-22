// Option chain with Greeks, OI bars, PCR and max pain.
import { api, emit } from "./api.js";
import { px, pct, cls, compact, fixed, el, expiryLabel, toast } from "./fmt.js";
import { openTicket } from "./orders.js";
import { getShown, showButton, signedPx } from "./show.js";

const state = { underlying: null, expiry: null, strikes: 20, clickMode: "ticket", data: null, sig: "", rows: new Map(), timer: null, busy: false, active: false, seq: 0 };

// CE columns from the outside in toward the strike, PE mirrored
const COLS = [
  { k: "oi", h: "OI", cls: "oi" },
  { k: "volume", h: "Volume" },
  { k: "iv", h: "IV" },
  { k: "delta", h: "Delta", greek: true },
  { k: "gamma", h: "Gamma", greek: true },
  { k: "theta", h: "Theta", greek: true },
  { k: "vega", h: "Vega", greek: true },
  { k: "change", h: "Chg" },
  { k: "change_pct", h: "Chg%" },
  { k: "ltp", h: "LTP", cls: "ltp" },
];
// every column but LTP can be hidden (Columns menu)
const COL_OPTS = COLS.filter((c) => c.k !== "ltp").map((c) => ({ k: c.k, label: { oi: "OI", volume: "Volume", iv: "IV", change: "Change", change_pct: "Change %" }[c.k] || c.h, on: true }));
let shownCols = getShown("chain", COL_OPTS);
const cols = () => COLS.filter((c) => c.k === "ltp" || shownCols[c.k]);

export function getChain() { return state.data; }

export async function initChain() {
  const uSel = document.getElementById("oc-underlying");
  const eSel = document.getElementById("oc-expiry");
  const sSel = document.getElementById("oc-strikes");
  try {
    const names = await api("/api/underlyings");
    uSel.replaceChildren(...names.map((n) => el("option", { value: n }, n)));
    state.underlying = state.underlying || names[0];
    uSel.value = state.underlying;
  } catch (e) { toast(`Option chain: ${e.message}`, "err"); return; }
  uSel.addEventListener("change", () => { state.underlying = uSel.value; state.expiry = null; state.sig = ""; load(true); });
  eSel.addEventListener("change", () => { state.expiry = eSel.value; state.sig = ""; load(true); });
  sSel.addEventListener("change", () => { state.strikes = Number(sSel.value); state.sig = ""; load(true); });
  document.getElementById("oc-greeks").replaceWith(showButton("chain", COL_OPTS, (v) => {
    shownCols = v;
    state.sig = "";
    if (state.data) render(state.data);
  }, "Columns"));
  document.querySelectorAll("#oc-click button").forEach((b) => b.addEventListener("click", () => {
    state.clickMode = b.dataset.mode;
    document.querySelectorAll("#oc-click button").forEach((x) => x.classList.toggle("on", x === b));
  }));
  await load(true);
  state.timer = setInterval(() => { if (state.active) load(false); }, 1500);
}

// show this underlying's chain, at an expiry or (null) the nearest; one already open keeps its expiry
export function openChain(name, expiry = null) {
  if (name === state.underlying && (!expiry || expiry === state.expiry)) return;
  state.underlying = name;
  state.expiry = expiry;
  state.sig = "";
  document.getElementById("oc-underlying").value = name;
  load(true);
}

export function setChainActive(on) {
  state.active = on;
  if (on) load(false);
}

// load a specific expiry's chain without touching the visible selection (used by the strategy builder)
export async function fetchChain(underlying, expiry) {
  const q = new URLSearchParams({ underlying, strikes: 40 });
  if (expiry) q.set("expiry", expiry);
  return api(`/api/optionchain?${q}`);
}

async function load(force) {
  // a forced load (new underlying / expiry / strikes) supersedes one in flight; a background refresh never does
  if (!state.underlying || (state.busy && !force)) return;
  const seq = ++state.seq;
  state.busy = true;
  try {
    const q = new URLSearchParams({ underlying: state.underlying, strikes: state.strikes });
    if (state.expiry) q.set("expiry", state.expiry);
    const d = await api(`/api/optionchain?${q}`);
    if (seq !== state.seq) return; // stale: the selection changed while this was loading
    state.data = d;
    if (!state.expiry || force) {
      state.expiry = d.expiry;
      const eSel = document.getElementById("oc-expiry");
      eSel.replaceChildren(...d.expiries.map((e) => el("option", { value: e, selected: e === d.expiry }, expiryLabel(e))));
    }
    render(d);
    emit("chain", d);
  } catch (e) {
    if (force && seq === state.seq) toast(`Option chain: ${e.message}`, "err");
  } finally { if (seq === state.seq) state.busy = false; }
}

// IV and Greeks are priced off this forward
const FWD_SRC = {
  synthetic: "Put-call parity at the strikes nearest the forward. IV and Greeks are priced off it.",
  future: "This expiry's future. IV and Greeks are priced off it.",
  spot: "Spot grown at the rate (no quotes for parity or a future). IV and Greeks are priced off it.",
};

function stat(k, v, c = "", title = "") {
  return el("div", { class: "stat", title }, el("div", { class: "k" }, k), el("div", { class: `v num ${c}` }, v));
}

function render(d) {
  document.getElementById("oc-stats").replaceChildren(
    ...(d.underlying_is_future ? [stat("Underlying future", px(d.spot))] : [stat("Spot", px(d.spot)),
      stat("Future", d.future && d.future.ltp ? px(d.future.ltp) : "-"),
      stat("Forward", d.forward ? px(d.forward) : "-", "",
        `${FWD_SRC[d.forward_source] || ""}\nRate ${(d.rate * 100).toFixed(2)}%: ${d.rate_source || ""}`)]),
    stat("ATM", d.atm),
    stat("ATM IV", d.atm_iv ? `${d.atm_iv.toFixed(2)}%` : "-"),
    stat("PCR (OI)", d.pcr ?? "-", d.pcr == null ? "" : d.pcr >= 1 ? "up" : "down"),
    stat("Max pain", d.max_pain ?? "-"),
    stat("Days to expiry", d.dte.toFixed(1)),
    stat("Lot size", d.multiplier > 1 ? `${d.lot_size} × ${d.multiplier}` : d.lot_size),
  );

  const spotAfter = d.spot >= d.atm; // spot marker goes just below the ATM row when spot is above it
  const sig = `${d.underlying}|${d.expiry}|${d.rows.map((r) => r.strike).join(",")}|${d.atm}|${spotAfter}`;
  if (sig !== state.sig) build(d, spotAfter);
  state.sig = sig;
  update(d);
}

function build(d, spotAfter) {
  const tbl = document.getElementById("oc-table");
  state.rows = new Map();
  const COLS = cols();
  const sideSpan = COLS.length;
  const head1 = el("tr", {},
    el("th", { class: "side", colspan: sideSpan, style: "color:var(--down)" }, "CALLS"),
    el("th", { class: "side" }, ""),
    el("th", { class: "side", colspan: sideSpan, style: "color:var(--up)" }, "PUTS"));
  const head2 = el("tr", {},
    ...COLS.map((c) => el("th", { class: c.greek ? "greek" : "" }, c.h)),
    el("th", { style: "text-align:center" }, "Strike"),
    ...[...COLS].reverse().map((c) => el("th", { class: c.greek ? "greek" : "" }, c.h)));
  const thead = el("thead", {}, head1, head2);
  const tbody = el("tbody");
  for (const r of d.rows) {
    const tr = el("tr", { class: r.strike === d.atm ? "atm" : "" });
    const cells = { ce: {}, pe: {}, tr };
    for (const c of COLS) cells.ce[c.k] = cell("ce", c, r, d);
    const strike = el("td", { class: "strike num" }, r.strike);
    for (const c of [...COLS].reverse()) cells.pe[c.k] = cell("pe", c, r, d);
    tr.append(...COLS.map((c) => cells.ce[c.k]), strike, ...[...COLS].reverse().map((c) => cells.pe[c.k]));
    const spotRow = el("tr", { class: "spot-line" }, el("td", { colspan: sideSpan * 2 + 1, style: "text-align:center" }, el("span", { class: "num" }, `${d.underlying} ${px(d.spot)}`)));
    if (r.strike === d.atm && !spotAfter) tbody.append(spotRow);
    tbody.append(tr);
    if (r.strike === d.atm && spotAfter) tbody.append(spotRow);
    if (r.strike === d.atm) state.spotLabel = spotRow.querySelector("span");
    state.rows.set(r.strike, cells);
  }
  tbl.replaceChildren(thead, tbody);
  // keep ATM in view the first time a chain renders
  requestAnimationFrame(() => {
    const atm = tbl.querySelector("tr.atm");
    if (atm) atm.scrollIntoView({ block: "center" });
  });
}

function cell(side, c, r, d) {
  const td = el("td", { class: `num ${c.cls || ""} ${side} ${c.greek ? "greek" : ""}` });
  if (c.k === "oi") {
    td.append(el("div", { class: "bar" }), el("span", {}));
  } else if (c.k === "ltp") {
    const leg = r[side];
    td.append(el("span", { class: "v" }));
    if (leg) {
      const kind = side === "ce" ? "CE" : "PE";
      const mk = (s) => el("button", { class: `act ${s === "BUY" ? "b" : "s"}`, onclick: (e) => { e.stopPropagation(); act(s, kind, r.strike); } }, s[0]);
      td.append(el("span", { class: "acts" }, mk("BUY"), mk("SELL")));
    }
  }
  return td;
}

function act(side, kind, strike) {
  const d = state.data;
  const row = d.rows.find((r) => r.strike === strike);
  const leg = row && row[kind.toLowerCase()];
  if (!leg) return;
  const inst = { token: leg.token, symbol: leg.symbol, exchange: d.exchange || "NFO", name: d.underlying, kind, strike, expiry: d.expiry, lot_size: d.lot_size, multiplier: d.multiplier || 1, tick_size: d.tick_size || 0.05, tradable: true };
  if (state.clickMode === "strategy") {
    emit("strategy:add", { side, kind, strike, expiry: d.expiry, chain: d });
    toast(`${side} ${strike} ${kind} added to strategy`, "ok");
  } else {
    openTicket(inst, side);
  }
}

function update(d) {
  const COLS = cols();
  const maxOi = Math.max(1, ...d.rows.flatMap((r) => [r.ce?.oi || 0, r.pe?.oi || 0]));
  if (state.spotLabel) state.spotLabel.textContent = `${d.underlying} ${px(d.spot)}`;
  for (const r of d.rows) {
    const cells = state.rows.get(r.strike);
    if (!cells) continue;
    for (const side of ["ce", "pe"]) {
      const leg = r[side] || {};
      const itm = side === "ce" ? r.strike < d.spot : r.strike > d.spot;
      for (const c of COLS) {
        const td = cells[side][c.k];
        td.classList.toggle("itm", itm);
        const v = leg[c.k];
        if (c.k === "oi") {
          td.querySelector(".bar").style.width = `${((v || 0) / maxOi) * 100}%`;
          td.querySelector("span").textContent = compact(v);
        } else if (c.k === "ltp") {
          const span = td.querySelector(".v");
          span.textContent = px(v);
          span.className = `v ${cls(leg.change)}`;
        } else if (c.k === "change") {
          td.textContent = signedPx(v, px);
          td.classList.toggle("up", v > 0);
          td.classList.toggle("down", v < 0);
        } else if (c.k === "change_pct") {
          td.textContent = v == null ? "-" : pct(v);
          td.classList.toggle("up", v > 0);
          td.classList.toggle("down", v < 0);
        } else if (c.k === "volume") {
          td.textContent = compact(v);
        } else if (c.k === "iv") {
          td.textContent = v == null ? "-" : v.toFixed(1);
        } else if (c.k === "gamma") {
          td.textContent = v == null ? "-" : v.toFixed(4);
        } else {
          td.textContent = fixed(v, 2);
        }
      }
    }
  }
}

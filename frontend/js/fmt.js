const inr = new Intl.NumberFormat("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const inr0 = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 0 });

export const px = (v) => (v == null || Number.isNaN(v) ? "-" : inr.format(v));
export const int = (v) => (v == null ? "-" : inr0.format(v));
export const pct = (v) => (v == null ? "-" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`);
export const signed = (v) => (v == null ? "-" : `${v >= 0 ? "+" : ""}${inr.format(+v.toFixed(2))}`);
export const cls = (v) => (v == null || v === 0 ? "" : v > 0 ? "up" : "down");
export const fixed = (v, d = 2) => (v == null ? "-" : Number(v).toFixed(d));

// 12,34,567 -> 12.35L ; 1.16Cr ; 4.20K
export function compact(v) {
  if (v == null) return "-";
  const a = Math.abs(v);
  if (a >= 1e7) return (v / 1e7).toFixed(2) + "Cr";
  if (a >= 1e5) return (v / 1e5).toFixed(2) + "L";
  if (a >= 1e3) return (v / 1e3).toFixed(2) + "K";
  return String(Math.round(v));
}

export function money(v) {
  if (v == null || !Number.isFinite(v)) return v > 0 ? "Unlimited" : v < 0 ? "Unlimited" : "-";
  return `₹${inr.format(v)}`;
}

export function expiryLabel(iso) {
  const d = new Date(iso + "T00:00:00");
  return d.toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "2-digit" });
}

export function instLabel(i) {
  if (!i) return "?";
  if (i.kind === "CE" || i.kind === "PE") return `${i.name} ${expiryLabel(i.expiry)} ${i.strike} ${i.kind}`;
  if (i.kind === "FUT") return `${i.name} ${expiryLabel(i.expiry)} FUT`;
  if (i.kind === "EQ" && i.exchange === "BSE") return `${i.name} (BSE)`;
  return i.kind === "IDX" ? i.symbol : i.name;
}

export function el(tag, attrs = {}, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v;
    else if (k === "dataset") Object.assign(n.dataset, v);
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) n.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) if (c != null) n.append(c.nodeType ? c : document.createTextNode(c));
  return n;
}

// NOTIFY_SECONDS in .env: how long a notification stays; 0 = until it is clicked
let notifyMs = 7000;
export const notifyFor = () => notifyMs;
export function setNotifySeconds(s) { if (Number.isFinite(s) && s >= 0) notifyMs = s * 1000; }

export function toast(msg, kind = "") {
  const t = el("div", { class: `toast ${kind}`, title: "Click to dismiss", onclick: () => t.remove() }, msg);
  document.getElementById("toasts").append(t);
  if (!notifyMs) return;
  // the time counts from when the page is in view, so nothing goes unseen while another tab is open
  const start = () => {
    if (document.hidden) return;
    document.removeEventListener("visibilitychange", start);
    setTimeout(() => t.remove(), notifyMs);
  };
  document.addEventListener("visibilitychange", start);
  start();
}

export function flash(node, dir) {
  if (!node || !dir) return;
  node.classList.remove("flash-up", "flash-down");
  void node.offsetWidth;
  node.classList.add(dir > 0 ? "flash-up" : "flash-down");
}

// Typed order boxes, checked as the server checks them. What was typed is never rounded: a bad box blocks the order.
// lots: a whole number, 1 or more (1.9 is refused, not cut to 1)
export const isWhole = (v) => String(v ?? "").trim() !== "" && Number.isInteger(Number(v)) && Number(v) >= 1;
// quantity: a positive multiple of the lot size
export const isLotQty = (v, lot = 1) => isWhole(v) && Number(v) % (lot || 1) === 0;
const offTick = (v, tick) => Math.abs(v - Math.round(v / tick) * tick) > 1e-6;
// why one price box can't go out as typed ("" if it can): required, > 0, on the instrument's tick
export function pxProblem(v, tick, what = "price") {
  const n = Number(v);
  if (String(v ?? "").trim() === "" || !Number.isFinite(n) || n <= 0) return `${what} required`;
  return offTick(n, tick || 0.05) ? `${what} must be a multiple of ${tick || 0.05}` : "";
}
// an order's price / trigger, by its type: {order_type, price, trigger_price}
export function orderPxProblem(x, tick) {
  const t = x.order_type || "MARKET";
  return (t === "LIMIT" || t === "SL" ? pxProblem(x.price, tick, "price") : "")
    || (t === "SL" || t === "SL-M" ? pxProblem(x.trigger_price, tick, "trigger") : "");
}
// a computed price (not typed) onto the tick, on the side that never pays more: BUY down, SELL up
export const toTick = (v, tick, side) => {
  const t = tick || 0.05, n = (side === "SELL" ? Math.ceil : Math.floor)(v / t - 1e-9 * (side === "SELL" ? 1 : -1));
  return Number((n * t).toFixed(4));
};

// a small dialog listing choices; resolves the value picked or null
export function pick(title, items) {
  return new Promise((resolve) => {
    const done = (v) => { bg.remove(); resolve(v); };
    const bg = el("div", { class: "modal-bg", onclick: (e) => { if (e.target === bg) done(null); } },
      el("div", { class: "modal" },
        el("div", { class: "mh", style: "background:var(--panel-3)" }, el("span", { class: "sym" }, title)),
        el("div", { class: "mb" }, el("div", { class: "bk-pick" }, ...items.map((it) => el("button", { class: "btn", onclick: () => done(it.value) },
          el("span", {}, it.label), el("span", { class: "muted" }, it.note || ""))))),
        el("div", { class: "mf" }, el("span", { class: "spacer" }), el("button", { class: "btn", onclick: () => done(null) }, "Cancel"))));
    document.body.append(bg);
  });
}

// small inline icons, drawn in the text colour
const ICONS = {
  pane: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"><rect x="1.8" y="2.5" width="12.4" height="11" rx="1.5"/><path d="M6.3 2.5v11"/></svg>',
  chart: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M2 2.5v11h12"/><path d="M4.5 10.5 7.5 7l2 2 4-4.5"/></svg>',
  sun: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1 1M11.6 11.6l1 1M3.4 12.6l1-1M11.6 4.4l1-1"/></svg>',
  moon: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"><path d="M13.5 10.2A5.8 5.8 0 0 1 5.8 2.5a5.8 5.8 0 1 0 7.7 7.7Z"/></svg>',
};
export function icon(name) {
  const s = document.createElement("span");
  s.className = "ico";
  s.innerHTML = ICONS[name] || "";
  return s;
}

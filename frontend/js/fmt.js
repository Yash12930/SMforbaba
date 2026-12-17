const inr = new Intl.NumberFormat("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const inr0 = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 0 });

export const px = (v) => (v == null || Number.isNaN(v) ? "-" : inr.format(v));
export const int = (v) => (v == null ? "-" : inr0.format(v));
export const pct = (v) => (v == null ? "-" : `${v >= 0 ? "+" : ""}${v.toFixed(2)}%`);
export const signed = (v, d = 2) => (v == null ? "-" : `${v >= 0 ? "+" : ""}${inr.format(+v.toFixed(d))}`);
export const cls = (v) => (v == null || v === 0 ? "" : v > 0 ? "up" : "down");
export const fixed = (v, d = 2) => (v == null ? "-" : Number(v).toFixed(d));

// 12,34,567 -> 12.35L ; 1.2Cr
export function compact(v) {
  if (v == null) return "-";
  const a = Math.abs(v);
  if (a >= 1e7) return (v / 1e7).toFixed(2) + "Cr";
  if (a >= 1e5) return (v / 1e5).toFixed(2) + "L";
  if (a >= 1e3) return (v / 1e3).toFixed(1) + "K";
  return String(Math.round(v));
}

export function money(v) {
  if (v == null || !Number.isFinite(v)) return v > 0 ? "Unlimited" : v < 0 ? "Unlimited" : "-";
  return `₹${inr0.format(Math.round(v))}`;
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

export function toast(msg, kind = "") {
  const t = el("div", { class: `toast ${kind}` }, msg);
  document.getElementById("toasts").append(t);
  setTimeout(() => t.remove(), kind === "err" ? 7000 : 3500);
}

export function flash(node, dir) {
  if (!node || !dir) return;
  node.classList.remove("flash-up", "flash-down");
  void node.offsetWidth;
  node.classList.add(dir > 0 ? "flash-up" : "flash-down");
}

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

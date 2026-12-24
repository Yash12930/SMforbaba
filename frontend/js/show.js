// "Show" and "Sort" menus. Show: which optional columns / fields a list or table shows. Remembered per list in localStorage.
// opts: [{k, label, on}] (a checkbox; on = default) or {k, label, choices: [[value, label]], def} (a choice).
import { el } from "./fmt.js";

const store = (key) => `show:${key}`;

export function getShown(key, opts) {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(store(key))) || {}; } catch { /* bad value: defaults */ }
  const out = {};
  for (const o of opts) {
    if (o.choices) out[o.k] = o.choices.some(([v]) => v === saved[o.k]) ? saved[o.k] : o.def;
    else out[o.k] = o.k in saved ? !!saved[o.k] : o.on !== false;
  }
  return out;
}

let open = null;  // the menu on screen
function close() { open?.remove(); open = null; }
document.addEventListener("mousedown", (e) => { if (open && !open.contains(e.target)) close(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });

function popup(btn, key, ...nodes) {
  open = el("div", { class: "tab-menu show-menu", dataset: { key } }, ...nodes);
  open.addEventListener("click", (ev) => ev.stopPropagation());
  document.body.append(open);
  const r = btn.getBoundingClientRect(), m = open.getBoundingClientRect();
  open.style.left = `${Math.max(4, Math.min(r.left, innerWidth - m.width - 4))}px`;
  open.style.top = `${Math.max(4, Math.min(r.bottom + 4, innerHeight - m.height - 4))}px`;
}

// a button opening a menu of sort orders. opts: [{k, label, asc}] (asc: it starts lowest / A first); cur: [k, 1 | -1]
// or null for the list's own order (named by own). Picking the current one again turns it round.
export function sortButton(key, opts, cur, own, onPick) {
  const btn = el("button", { class: "btn small" });
  const paint = () => {
    const o = cur && opts.find((x) => x.k === cur[0]);
    btn.textContent = o ? `Sort ${cur[1] > 0 ? "▲" : "▼"}` : "Sort ▾";
    btn.title = o ? `Sorted by ${o.label}` : "Sort the list";
    btn.classList.toggle("on", !!o);
  };
  const items = () => [null, ...opts].map((o) => {
    const on = o ? cur?.[0] === o.k : !cur;
    return el("button", { class: on ? "on" : "", onclick: () => {
      cur = !o ? null : on ? [o.k, -cur[1]] : [o.k, o.asc ? 1 : -1];
      paint();
      open?.replaceChildren(...items());
      onPick(cur);
    } }, el("span", {}, o ? o.label : own), el("span", {}, !on ? "" : !o ? "✓" : cur[1] > 0 ? "▲" : "▼"));
  });
  btn.addEventListener("mousedown", (e) => e.stopPropagation());
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    const again = open?.dataset.key === `sort-${key}`;
    close();
    if (!again) popup(btn, `sort-${key}`, ...items());
  });
  paint();
  return btn;
}

// a button opening the menu; onChange(shown) after every change
export function showButton(key, opts, onChange, label = "Show") {
  const btn = el("button", { class: "btn small", title: "Choose what to show" }, `${label} ▾`);
  btn.addEventListener("mousedown", (e) => e.stopPropagation());
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (open && open.dataset.key === key) { close(); return; }
    close();
    const cur = getShown(key, opts);
    const save = () => {
      localStorage.setItem(store(key), JSON.stringify(cur));
      onChange({ ...cur });
    };
    popup(btn, key, ...opts.map((o) => o.choices
      ? el("label", { class: "show-choice" }, el("span", {}, o.label),
        el("select", { class: "field", onchange: (ev) => { cur[o.k] = ev.target.value; save(); } },
          ...o.choices.map(([v, l]) => el("option", { value: v, selected: v === cur[o.k] }, l))))
      : el("label", {}, el("input", { type: "checkbox", checked: cur[o.k], onchange: (ev) => { cur[o.k] = ev.target.checked; save(); } }), o.label)));
  });
  return btn;
}

// signed rupee / point change: +12.30
export const signedPx = (v, px) => (v == null ? "-" : `${v > 0 ? "+" : ""}${px(v)}`);

// Two tab panes: the left sidebar and the right main area. Every tab (a <section class="view" id="view-NAME">)
// can be dragged to a new place in its bar or onto the other side's bar; right-click a tab to move it across or to
// reset. Pinned tabs (Chart, Strategy Builder, Analytics) stay on their side and only reorder there. The arrangement and each side's
// open tab are remembered in localStorage, and so is whether the left side is hidden (the button in the header).
import { icon } from "./fmt.js";

const KEY = "tab-layout", HIDE = "left-hidden";
const NAMES = {
  watchlist: "Watchlist", positions: "Positions", holdings: "Holdings", orders: "Orders",
  chart: "Chart", chain: "Option Chain", movers: "Movers", pairs: "Pairs", strategy: "Strategy Builder",
  analytics: "Analytics", algos: "Algos", alerts: "Alerts", baskets: "Baskets",
};
const DEFAULT = {
  left: ["watchlist", "positions", "holdings", "orders"],
  right: ["chart", "chain", "movers", "pairs", "strategy", "analytics", "algos", "alerts", "baskets"],
  active: { left: "watchlist", right: "chart" },
};
const PINNED = { chart: "right", strategy: "right", analytics: "right" };  // these only reorder within their side
const SIDES = ["left", "right"];
const OTHER = { left: "right", right: "left" };

let L = null;            // {left: [ids], right: [ids], active: {left, right}}
let onChange = () => {};
let hidden = localStorage.getItem(HIDE) === "1";  // the left side
let dragging = null;     // id of the tab being dragged
let menu = null;

const bar = (side) => document.querySelector(`.pane-tabs[data-pane="${side}"]`);
const views = (side) => document.querySelector(`.pane-views[data-pane="${side}"]`);
const sideOf = (id) => SIDES.find((s) => L[s].includes(id));

function load() {
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem(KEY)); } catch { /* bad value: defaults */ }
  const out = { left: [], right: [], active: { ...DEFAULT.active } };
  const seen = new Set();
  for (const s of SIDES) {
    for (const id of saved?.[s] || []) {
      if (NAMES[id] && !seen.has(id) && (!PINNED[id] || PINNED[id] === s)) { out[s].push(id); seen.add(id); }
    }
  }
  // tabs added in a later version (or missing from a damaged value) go to their default side
  for (const s of SIDES) for (const id of DEFAULT[s]) if (!seen.has(id)) out[s].push(id);
  for (const s of SIDES) {
    const a = saved?.active?.[s];
    out.active[s] = out[s].includes(a) ? a : out[s][0] || null;
  }
  return out;
}

const save = () => localStorage.setItem(KEY, JSON.stringify(L));

// the tabs open on screen right now (one per side)
export const visiblePanels = () => new Set(SIDES.map((s) => (s === "left" && hidden ? null : L.active[s])).filter(Boolean));

export function initLayout(changed) {
  onChange = changed;
  L = load();
  for (const s of SIDES) {
    for (const target of [bar(s), views(s)]) {
      target.addEventListener("dragover", (e) => dragOver(e, s));
      target.addEventListener("dragleave", (e) => { if (!target.contains(e.relatedTarget)) clearMarks(); });
      target.addEventListener("drop", (e) => drop(e, s));
    }
  }
  const btn = document.getElementById("left-toggle");
  btn.append(icon("pane"));
  btn.addEventListener("click", () => { hide(!hidden); render(); });
  document.addEventListener("click", closeMenu);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeMenu(); });
  window.addEventListener("blur", closeMenu);
  render();
}

function hide(on) {
  hidden = on;
  localStorage.setItem(HIDE, on ? "1" : "0");
}

// open a tab, on whichever side it is
export function showPanel(id) {
  const s = sideOf(id);
  if (!s) return;
  if (s === "left" && hidden) hide(false);
  L.active[s] = id;
  save();
  render();
}

function render() {
  document.querySelector(".layout").classList.toggle("no-left", hidden);
  document.getElementById("left-toggle").title = hidden ? "Show the left pane" : "Hide the left pane";
  for (const s of SIDES) {
    const b = bar(s), box = views(s);
    b.replaceChildren(...L[s].map((id) => {
      const t = document.createElement("button");
      t.className = `tab${L.active[s] === id ? " active" : ""}`;
      t.textContent = NAMES[id];
      t.dataset.view = id;
      t.draggable = true;
      t.title = PINNED[id] ? "Drag to reorder · right-click for options" : "Drag to reorder or move to the other side · right-click for options";
      t.addEventListener("click", () => showPanel(id));
      t.addEventListener("contextmenu", (e) => { e.preventDefault(); openMenu(e, id); });
      t.addEventListener("dragstart", (e) => {
        dragging = id;
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", id);
        document.body.classList.add("tab-dragging");
      });
      t.addEventListener("dragend", () => { dragging = null; clearMarks(); document.body.classList.remove("tab-dragging"); });
      return t;
    }));
    // a view is only moved when it changes side, so scroll positions and state are kept
    for (const id of L[s]) {
      const v = document.getElementById(`view-${id}`);
      if (v.parentElement !== box) box.append(v);
      v.classList.toggle("active", L.active[s] === id);
    }
    let empty = box.querySelector(":scope > .pane-empty");
    if (!L[s].length && !empty) {
      empty = document.createElement("div");
      empty.className = "pane-empty";
      empty.textContent = "Drag a tab here";
      box.append(empty);
    } else if (L[s].length && empty) empty.remove();
  }
  window.dispatchEvent(new Event("tablayout"));  // views that look different per side re-render
  onChange(visiblePanels());
}

// ---- moving ----
function move(id, side, index = L[side].length) {
  if (PINNED[id] && PINNED[id] !== side) return;
  if (side === "left" && hidden) hide(false);
  const from = sideOf(id);
  const at = L[from].indexOf(id);
  L[from].splice(at, 1);
  if (from === side && at < index) index -= 1;
  L[side].splice(Math.max(0, Math.min(index, L[side].length)), 0, id);
  if (from !== side) {
    // the moved tab opens on its new side; the old side opens its neighbour
    L.active[side] = id;
    if (L.active[from] === id) L.active[from] = L[from][Math.min(at, L[from].length - 1)] || null;
  }
  save();
  render();
}

// where a drop at clientX lands in a side's bar: the index before which the tab goes
function dropIndex(side, x) {
  const tabs = [...bar(side).querySelectorAll(".tab")];
  for (let i = 0; i < tabs.length; i++) {
    const r = tabs[i].getBoundingClientRect();
    if (x < r.left + r.width / 2) return i;
  }
  return tabs.length;
}

function clearMarks() {
  document.querySelectorAll(".pane-tabs .drop-before, .pane-tabs.drop-end, .pane-views.drop-into")
    .forEach((n) => n.classList.remove("drop-before", "drop-end", "drop-into"));
}

function dragOver(e, side) {
  if (!dragging || (PINNED[dragging] && PINNED[dragging] !== side)) return;  // no drop: the cursor shows it
  e.preventDefault();
  e.dataTransfer.dropEffect = "move";
  clearMarks();
  if (views(side).contains(e.target)) { views(side).classList.add("drop-into"); return; }
  const i = dropIndex(side, e.clientX);
  const tabs = bar(side).querySelectorAll(".tab");
  if (tabs[i]) tabs[i].classList.add("drop-before");
  else bar(side).classList.add("drop-end");
}

function drop(e, side) {
  if (!dragging || (PINNED[dragging] && PINNED[dragging] !== side)) return;
  e.preventDefault();
  const id = dragging;
  const index = views(side).contains(e.target) ? L[side].length : dropIndex(side, e.clientX);
  dragging = null;
  clearMarks();
  move(id, side, index);
}

// ---- right-click menu ----
function openMenu(e, id) {
  closeMenu();
  const s = sideOf(id);
  const item = (text, fn) => {
    const b = document.createElement("button");
    b.textContent = text;
    b.addEventListener("click", (ev) => { ev.stopPropagation(); closeMenu(); fn(); });
    return b;
  };
  const i = L[s].indexOf(id);
  menu = document.createElement("div");
  menu.className = "tab-menu";
  menu.append(
    ...(PINNED[id] ? [] : [item(`Move to ${OTHER[s]} side`, () => move(id, OTHER[s]))]),
    ...(i > 0 ? [item("Move left", () => move(id, s, i - 1))] : []),
    ...(i < L[s].length - 1 ? [item("Move right", () => move(id, s, i + 2))] : []),
    item("Reset tabs", () => { L = structuredClone(DEFAULT); save(); render(); }),
  );
  document.body.append(menu);
  const r = menu.getBoundingClientRect();
  menu.style.left = `${Math.min(e.clientX, innerWidth - r.width - 4)}px`;
  menu.style.top = `${Math.min(e.clientY, innerHeight - r.height - 4)}px`;
}

function closeMenu() { menu?.remove(); menu = null; }

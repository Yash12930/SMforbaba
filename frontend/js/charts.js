// Small canvas charts (Analytics tab, strategy compare): lines over a numeric or time x, and grouped bars per
// category. One y axis, a legend for two or more series, a hover tooltip, and a table view of the same numbers.
import { el } from "./fmt.js";
import { css, onTheme } from "./theme.js";

export const PALETTE = ["#338ced", "#e76624", "#00a888", "#d28e05"]; // fixed order; checked against the dark panel
let INK, MUTED, GRID, AXIS, SURFACE, HOVER;  // from the theme's CSS variables
function readTheme() {
  INK = css("--text"); MUTED = css("--muted"); GRID = css("--line"); AXIS = css("--faint");
  SURFACE = css("--panel"); HOVER = css("--row-hover");
}
readTheme();
onTheme(() => {  // repaint every chart on the page in the new colours
  readTheme();
  for (const c of document.querySelectorAll(".ch-wrap canvas")) c._chart?.draw();
});
const PAD = { l: 64, r: 14, t: 12, b: 28 };

export function niceTicks(lo, hi, n) {
  const span = hi - lo;
  if (!(span > 0)) return [lo];
  const step0 = span / n;
  const mag = 10 ** Math.floor(Math.log10(step0));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= step0) || step0;
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + step * 1e-9; v += step) out.push(+v.toFixed(8));
  return out;
}

function timeTicks(lo, hi, n) {
  const steps = [300, 900, 1800, 3600, 7200, 14400, 86400];
  const step = steps.find((s) => (hi - lo) / s <= n) || 86400;
  const out = [];
  for (let v = Math.ceil((lo + 19800) / step) * step - 19800; v <= hi; v += step) out.push(v); // IST boundaries
  return out;
}

export const istTime = (ts) => new Date(ts * 1000).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false });

export function compactNum(v) {
  const a = Math.abs(v);
  if (a >= 1e7) return `${(v / 1e7).toFixed(2)}Cr`;
  if (a >= 1e5) return `${(v / 1e5).toFixed(2)}L`;
  if (a >= 1e3) return `${(v / 1e3).toFixed(2)}K`;
  return `${+v.toFixed(2)}`;
}

export class Chart {
  constructor(host) {
    this.host = host;
    this.legend = el("div", { class: "ch-legend" });
    this.canvas = el("canvas");
    this.canvas._chart = this;
    this.tip = el("div", { class: "tooltip hidden" });
    this.wrap = el("div", { class: "ch-wrap" }, this.canvas, this.tip);
    this.tableBox = el("div", { class: "ch-table hidden" });
    host.append(this.legend, this.wrap, this.tableBox);
    this.o = null;
    new ResizeObserver(() => this.draw()).observe(this.wrap);
    this.canvas.addEventListener("mousemove", (e) => this.hover(e));
    this.canvas.addEventListener("mouseleave", () => { this.tip.classList.add("hidden"); this.draw(); });
  }

  // o: {kind: "line"|"bar", series: [{name, color, dash, step, dots, points: [[x, y]]}] (line) or
  //     [{name, color, values: []}] with categories: [] (bar), xTime, xFmt, yFmt, yZero, marks: [{x, label}], empty}
  set(o) {
    this.o = o;
    const many = o.series.length > 1;
    this.legend.replaceChildren(...(many ? o.series.map((s) => el("span", {},
      el("i", { style: s.dash ? `border-top:2px dashed ${s.color}` : `background:${s.color}` }), s.name)) : []));
    if (!this.tableBox.classList.contains("hidden")) this.renderTable();
    this.draw();
  }

  // the numbers in place of the chart, or the chart again
  setTable(on) {
    if (on === !this.tableBox.classList.contains("hidden")) return;
    this.tableBox.classList.toggle("hidden", !on);
    this.wrap.classList.toggle("hidden", on);
    this.legend.classList.toggle("hidden", on);
    if (on) this.renderTable();
  }

  renderTable() {
    const o = this.o;
    if (!o) return;
    if (!this.hasData()) { this.tableBox.replaceChildren(el("div", { class: "empty" }, o.empty || "No data")); return; }
    const xf = o.xTime ? istTime : o.xFmt || ((x) => x), yf = o.yFmt || compactNum;
    let xs, cell;
    if (o.kind === "bar") {
      xs = o.categories;
      cell = (s, i) => s.values[i];
    } else {
      xs = [...new Set(o.series.flatMap((s) => s.points.map((p) => p[0])))].sort((a, b) => a - b);
      const maps = o.series.map((s) => new Map(s.points));
      cell = (s, i, si) => maps[si].get(xs[i]);
    }
    const head = el("tr", {}, el("th", { class: "l" }, o.xName || ""), ...o.series.map((s) => el("th", {}, s.name)));
    this.tableBox.replaceChildren(el("table", { class: "grid" }, head, ...xs.map((x, i) => el("tr", {},
      el("td", { class: "l num" }, xf(x)), ...o.series.map((s, si) => {
        const v = cell(s, i, si);
        return el("td", { class: "num" }, v == null ? "-" : yf(v));
      })))));
  }

  // value range and scales
  layout(W, H) {
    const o = this.o;
    let x0, x1, ys = [];
    if (o.kind === "bar") {
      x0 = 0; x1 = o.categories.length;
      for (const s of o.series) ys.push(...s.values.filter((v) => v != null));
    } else {
      const xs = o.series.flatMap((s) => s.points.map((p) => p[0]));
      x0 = Math.min(...xs); x1 = Math.max(...xs);
      if (x0 === x1) { x0 -= 1; x1 += 1; }
      for (const s of o.series) ys.push(...s.points.map((p) => p[1]).filter((v) => v != null));
    }
    let y0 = Math.min(...ys), y1 = Math.max(...ys);
    if (o.yZero || o.kind === "bar") { y0 = Math.min(y0, 0); y1 = Math.max(y1, 0); }
    const pad = (y1 - y0) * 0.08 || Math.abs(y1) * 0.05 || 1;
    if (!(o.yZero || o.kind === "bar") || y0 < 0) y0 -= pad;
    y1 += pad;
    const X = (v) => PAD.l + ((v - x0) / (x1 - x0)) * (W - PAD.l - PAD.r);
    const Y = (v) => PAD.t + ((y1 - v) / (y1 - y0)) * (H - PAD.t - PAD.b);
    return { x0, x1, y0, y1, X, Y };
  }

  hasData() {
    const o = this.o;
    if (!o) return false;
    return o.kind === "bar" ? o.categories.length && o.series.some((s) => s.values.some((v) => v != null))
      : o.series.some((s) => s.points.some((p) => p[1] != null));
  }

  draw(hx = null) {
    const box = this.wrap.getBoundingClientRect();
    if (!box.width) { this.L = null; return; }  // not on screen; drawn when it is
    const dpr = window.devicePixelRatio || 1;
    this.canvas.width = Math.max(1, box.width * dpr);
    this.canvas.height = Math.max(1, box.height * dpr);
    const ctx = this.canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const W = box.width, H = box.height;
    ctx.clearRect(0, 0, W, H);
    ctx.font = "11px Segoe UI, system-ui";
    this.L = null;
    if (!this.hasData()) {
      ctx.fillStyle = MUTED; ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.fillText(this.o?.empty || "No data", W / 2, H / 2);
      return;
    }
    const o = this.o, L = this.layout(W, H);
    this.L = { ...L, W, H };
    const { X, Y } = L;
    const yf = o.yAxisFmt || o.yFmt || compactNum;

    // grid, y ticks
    ctx.strokeStyle = GRID; ctx.fillStyle = MUTED; ctx.lineWidth = 1; ctx.textAlign = "right"; ctx.textBaseline = "middle";
    for (const v of niceTicks(L.y0, L.y1, 5)) {
      ctx.beginPath(); ctx.moveTo(PAD.l, Y(v)); ctx.lineTo(W - PAD.r, Y(v)); ctx.stroke();
      ctx.fillText(yf(v), PAD.l - 8, Y(v));
    }
    // x ticks
    ctx.textAlign = "center"; ctx.textBaseline = "top";
    if (o.kind === "bar") {
      const n = o.categories.length, every = Math.max(1, Math.ceil(n / ((W - PAD.l) / 56)));
      o.categories.forEach((c, i) => { if (i % every === 0) ctx.fillText(o.xFmt ? o.xFmt(c) : c, X(i + 0.5), H - PAD.b + 8); });
    } else {
      const ticks = o.xTime ? timeTicks(L.x0, L.x1, Math.max(2, (W - PAD.l) / 70)) : niceTicks(L.x0, L.x1, Math.max(2, Math.floor((W - PAD.l) / 80)));
      for (const v of ticks) {
        ctx.beginPath(); ctx.moveTo(X(v), PAD.t); ctx.lineTo(X(v), H - PAD.b); ctx.stroke();
        ctx.fillText(o.xTime ? istTime(v) : (o.xTickFmt || o.xFmt || compactNum)(v), X(v), H - PAD.b + 8);
      }
    }
    if (L.y0 < 0 && L.y1 > 0) { ctx.strokeStyle = AXIS; ctx.beginPath(); ctx.moveTo(PAD.l, Y(0)); ctx.lineTo(W - PAD.r, Y(0)); ctx.stroke(); }

    if (o.kind === "bar") this.drawBars(ctx, L, hx);
    else this.drawLines(ctx, L);

    // marks (spot, ...): dashed, labelled in text ink
    for (const m of o.marks || []) {
      const mx = o.kind === "bar" ? this.catX(m.x) : X(m.x);
      if (mx == null || mx < PAD.l || mx > W - PAD.r) continue;
      ctx.strokeStyle = MUTED; ctx.setLineDash([4, 4]); ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(mx, PAD.t); ctx.lineTo(mx, H - PAD.b); ctx.stroke(); ctx.setLineDash([]);
      ctx.fillStyle = INK; ctx.textAlign = "center"; ctx.textBaseline = "top";
      ctx.fillText(m.label, mx, PAD.t);
    }
    if (hx != null && o.kind !== "bar") {
      ctx.strokeStyle = MUTED; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(hx, PAD.t); ctx.lineTo(hx, H - PAD.b); ctx.stroke();
    }
  }

  // a category chart's x pixel for a value between categories (e.g. spot between strikes)
  catX(v) {
    const c = this.o.categories, { X } = this.L;
    if (!c.length) return null;
    if (v <= c[0]) return X(0.5);
    for (let i = 1; i < c.length; i++) if (v <= c[i]) return X(i - 0.5 + (v - c[i - 1]) / (c[i] - c[i - 1]));
    return X(c.length - 0.5);
  }

  drawBars(ctx, L, hx) {
    const o = this.o, { X, Y } = L, n = o.series.length;
    const slot = X(1) - X(0), gap = 2, inner = Math.max(slot * 0.8, 1);
    const bw = Math.max((inner - gap * (n - 1)) / n, 1);
    const hi = hx != null ? Math.floor((hx - PAD.l) / slot) : -1;
    o.categories.forEach((_, i) => {
      if (i === hi) { ctx.fillStyle = HOVER; ctx.fillRect(X(i), PAD.t, slot, L.H - PAD.t - PAD.b); }
      o.series.forEach((s, si) => {
        const v = s.values[i];
        if (v == null || v === 0) return;
        const x = X(i) + (slot - inner) / 2 + si * (bw + gap);
        const top = Math.min(Y(v), Y(0)), h = Math.max(Math.abs(Y(v) - Y(0)), 1);
        const r = Math.max(0, Math.min(4, bw / 2, h / 2));
        ctx.fillStyle = s.color;
        ctx.beginPath();
        ctx.roundRect(x, top, bw, h, v > 0 ? [r, r, 0, 0] : [0, 0, r, r]);  // rounded at the data end
        ctx.fill();
      });
    });
  }

  drawLines(ctx, L) {
    const o = this.o, { X, Y } = L;
    for (const s of o.series) {
      ctx.strokeStyle = s.color; ctx.lineWidth = 2; ctx.setLineDash(s.dash ? [6, 4] : []);
      ctx.beginPath();
      let pen = false, prevY = null;
      for (const [x, y] of s.points) {
        if (y == null) { pen = false; continue; }
        if (!pen) { ctx.moveTo(X(x), Y(y)); pen = true; }
        else {
          if (s.step) ctx.lineTo(X(x), Y(prevY));
          ctx.lineTo(X(x), Y(y));
        }
        prevY = y;
      }
      ctx.stroke(); ctx.setLineDash([]);
      if (s.dots) for (const [x, y] of s.points) {
        if (y == null) continue;
        ctx.fillStyle = SURFACE; ctx.beginPath(); ctx.arc(X(x), Y(y), 6, 0, Math.PI * 2); ctx.fill();
        ctx.fillStyle = s.color; ctx.beginPath(); ctx.arc(X(x), Y(y), 4, 0, Math.PI * 2); ctx.fill();
      }
    }
  }

  hover(e) {
    const o = this.o, L = this.L;
    if (!o || !L) return;
    const rect = this.canvas.getBoundingClientRect();
    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
    if (mx < PAD.l || mx > L.W - PAD.r) { this.tip.classList.add("hidden"); this.draw(); return; }
    const yf = o.yFmt || compactNum, xf = o.xFmt || ((x) => x);
    const row = (s, v) => `<div class="num"><i class="sw" style="${s.dash ? `border-top:2px dashed ${s.color}` : `background:${s.color}`}"></i>${o.series.length > 1 ? `${s.name} ` : ""}<b>${v == null ? "-" : yf(v)}</b></div>`;
    let head, rows;
    if (o.kind === "bar") {
      const i = Math.floor((mx - PAD.l) / (L.X(1) - L.X(0)));
      if (i < 0 || i >= o.categories.length) return;
      head = xf(o.categories[i]);
      rows = o.series.map((s) => row(s, s.values[i]));
      if (o.extraTip) rows.push(o.extraTip(i));
      this.draw(mx);
    } else {
      const x = L.x0 + ((mx - PAD.l) / (L.W - PAD.l - PAD.r)) * (L.x1 - L.x0);
      // the nearest point of each series
      let snap = null;
      rows = o.series.map((s) => {
        let best = null;
        for (const p of s.points) if (p[1] != null && (!best || Math.abs(p[0] - x) < Math.abs(best[0] - x))) best = p;
        if (best && (!snap || Math.abs(best[0] - x) < Math.abs(snap - x))) snap = best[0];
        return { s, best };
      }).map(({ s, best }) => row(s, best && (o.series.length === 1 || Math.abs(best[0] - snap) < 1e-9 || !o.exactX) ? best[1] : null));
      head = snap == null ? "" : o.xTime ? istTime(snap) : xf(snap);
      this.draw(snap == null ? mx : L.X(snap));
    }
    this.tip.innerHTML = `<div class="num"><b>${head}</b></div>` + rows.join("");
    this.tip.classList.remove("hidden");
    const tw = this.tip.offsetWidth || 160;
    this.tip.style.left = `${mx + 14 + tw > L.W ? mx - tw - 10 : mx + 14}px`;
    this.tip.style.top = `${Math.max(PAD.t, Math.min(my - 20, L.H - this.tip.offsetHeight - 4))}px`;
  }
}

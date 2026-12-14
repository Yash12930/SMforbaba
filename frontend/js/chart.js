// Live candlestick chart (TradingView lightweight-charts v4).
import { api, Feed, on } from "./api.js";
import { px, pct, cls, instLabel, toast } from "./fmt.js";
import { openTicket } from "./orders.js";

const IST = 19800; // seconds; lightweight-charts renders UTC, so shift times to show IST
const STEP = { "1m": 60, "5m": 300, "15m": 900, "1h": 3600, "1D": 86400 };
const SESSION_OPEN = 9 * 3600 + 15 * 60;
const UP = "#1fb94a", DOWN = "#eb6263";

let chart, candleSeries, volSeries;
let current = null;   // instrument
let interval = "5m";
let lastBar = null;
let lastCumVol = null;
let defaultInst = null;
let loadSeq = 0;

export function initChart(niftyInst, sensexInst = null) {
  defaultInst = niftyInst;
  const sx = document.getElementById("chart-sensex");
  if (sensexInst) { sx.classList.remove("hidden"); sx.addEventListener("click", () => showInstrument(sensexInst)); }
  const box = document.getElementById("chart");
  chart = LightweightCharts.createChart(box, {
    autoSize: true,
    layout: { background: { type: "solid", color: "#0d0f12" }, textColor: "#8d95a1", fontFamily: "Segoe UI, system-ui" },
    grid: { vertLines: { color: "#171a20" }, horzLines: { color: "#171a20" } },
    rightPriceScale: { borderColor: "#262b34" },
    timeScale: { borderColor: "#262b34", timeVisible: true, secondsVisible: false, rightOffset: 6 },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
  });
  candleSeries = chart.addCandlestickSeries({
    upColor: UP, downColor: DOWN, borderVisible: false, wickUpColor: UP, wickDownColor: DOWN,
  });
  candleSeries.priceScale().applyOptions({ scaleMargins: { top: 0.06, bottom: 0.22 } });
  volSeries = chart.addHistogramSeries({ priceFormat: { type: "volume" }, priceScaleId: "vol", lastValueVisible: false, priceLineVisible: false });
  chart.priceScale("vol").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });

  chart.subscribeCrosshairMove((p) => {
    const bar = p && p.seriesData ? p.seriesData.get(candleSeries) : null;
    renderLegend(bar || lastBar);
  });

  document.querySelectorAll("#chart-intervals button").forEach((b) =>
    b.addEventListener("click", () => {
      document.querySelectorAll("#chart-intervals button").forEach((x) => x.classList.toggle("on", x === b));
      interval = b.dataset.iv;
      load();
    }));
  document.getElementById("chart-nifty").addEventListener("click", () => showInstrument(defaultInst));
  document.getElementById("chart-buy").addEventListener("click", () => current && openTicket(current, "BUY"));
  document.getElementById("chart-sell").addEventListener("click", () => current && openTicket(current, "SELL"));

  Feed.onTicks(onTicks);
  on("chart", (inst) => showInstrument(inst));
  showInstrument(niftyInst);
}

export function showInstrument(inst) {
  if (!inst) return;
  current = inst;
  document.getElementById("chart-title").textContent = instLabel(inst);
  document.getElementById("chart-buy").classList.toggle("hidden", !inst.tradable);
  document.getElementById("chart-sell").classList.toggle("hidden", !inst.tradable);
  Feed.subscribe([inst.token]);
  load();
}

async function load() {
  if (!current) return;
  const seq = ++loadSeq;
  try {
    const res = await api(`/api/candles?token=${current.token}&interval=${interval}`);
    if (seq !== loadSeq) return; // a newer request superseded this one
    const rows = res.candles.map((c) => ({ ...c, time: c.time + IST }));
    candleSeries.setData(rows.map(({ time, open, high, low, close }) => ({ time, open, high, low, close })));
    const hasVol = rows.some((r) => r.volume);
    volSeries.setData(hasVol ? rows.map((r) => ({ time: r.time, value: r.volume, color: r.close >= r.open ? "rgba(31,185,74,.35)" : "rgba(235,98,99,.35)" })) : []);
    lastBar = rows.length ? { ...rows[rows.length - 1] } : null;
    lastCumVol = null;
    chart.timeScale().fitContent();
    if (rows.length > 150) chart.timeScale().setVisibleLogicalRange({ from: rows.length - 150, to: rows.length + 5 });
    renderLegend(lastBar);
    const t = Feed.get(current.token);
    if (t) onTicks([t]);
  } catch (e) {
    candleSeries.setData([]);
    volSeries.setData([]);
    lastBar = null;
    toast(`Chart: ${e.message}`, "err");
  }
}

function bucketFor(tsShifted) {
  const step = STEP[interval];
  const dayStart = Math.floor(tsShifted / 86400) * 86400;
  if (interval === "1D") return dayStart + SESSION_OPEN;
  const tod = tsShifted - dayStart;
  return dayStart + SESSION_OPEN + Math.floor((tod - SESSION_OPEN) / step) * step;
}

function onTicks(batch) {
  if (!current) return;
  const t = batch.find((x) => x.token === current.token);
  if (!t) return;
  const ltpEl = document.getElementById("chart-ltp");
  ltpEl.innerHTML = `${px(t.ltp)} <span class="${cls(t.change)}">${pct(t.change_pct)}</span>`;
  if (!lastBar) return;
  const now = Math.floor((t.ts || Date.now() / 1000)) + IST;
  let time = bucketFor(now);
  if (interval === "1D") {
    // daily bars from the API sit at the session open; keep their stamp for today's bar
    if (Math.floor(lastBar.time / 86400) === Math.floor(now / 86400)) time = lastBar.time;
  }
  if (time < lastBar.time) return;
  const dv = lastCumVol != null && t.volume != null ? Math.max(t.volume - lastCumVol, 0) : 0;
  if (t.volume != null) lastCumVol = t.volume;
  if (time === lastBar.time) {
    lastBar.close = t.ltp;
    lastBar.high = Math.max(lastBar.high, t.ltp);
    lastBar.low = Math.min(lastBar.low, t.ltp);
    lastBar.volume = (lastBar.volume || 0) + dv;
  } else {
    lastBar = { time, open: t.ltp, high: t.ltp, low: t.ltp, close: t.ltp, volume: dv };
  }
  candleSeries.update({ time: lastBar.time, open: lastBar.open, high: lastBar.high, low: lastBar.low, close: lastBar.close });
  if (lastBar.volume) volSeries.update({ time: lastBar.time, value: lastBar.volume, color: lastBar.close >= lastBar.open ? "rgba(31,185,74,.35)" : "rgba(235,98,99,.35)" });
  renderLegend(lastBar);
}

function renderLegend(b) {
  const box = document.getElementById("chart-legend");
  if (!b) { box.textContent = ""; return; }
  const c = b.close >= b.open ? "up" : "down";
  box.innerHTML = `O <b class="num">${px(b.open)}</b> &nbsp;H <b class="num">${px(b.high)}</b> &nbsp;L <b class="num">${px(b.low)}</b> &nbsp;C <b class="num ${c}">${px(b.close)}</b>`;
}

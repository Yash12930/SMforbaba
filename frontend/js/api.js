// REST helpers and the live tick feed.
import { showPanel } from "./layout.js";
import { toTick } from "./fmt.js";

export async function api(path, opts = {}) {
  const init = { ...opts, headers: { "Content-Type": "application/json", ...(opts.headers || {}) } };
  if (init.body && typeof init.body !== "string") init.body = JSON.stringify(init.body);
  const r = await fetch(path, init);
  let data = null;
  try { data = await r.json(); } catch { /* empty body */ }
  if (!r.ok) {
    const msg = data && data.detail ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : r.statusText;
    throw new Error(msg);
  }
  return data;
}

// Live feed: one websocket, token subscriptions, latest tick per token, listeners on every batch.
class FeedClient {
  constructor() {
    this.ticks = new Map();
    this.tokens = new Set();
    this.listeners = new Set();
    this.eventListeners = new Set();
    this.connected = false;
    this.connect();
  }

  connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    this.ws = new WebSocket(`${proto}://${location.host}/ws`);
    this.ws.onopen = () => {
      this.connected = true;
      if (this.tokens.size) this._send({ op: "subscribe", tokens: [...this.tokens] });
      this._emitEvent({ type: "feed", connected: true });
    };
    this.ws.onclose = () => {
      this.connected = false;
      this._emitEvent({ type: "feed", connected: false });
      setTimeout(() => this.connect(), 1500);
    };
    this.ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === "ticks") {
        for (const t of msg.data) this.ticks.set(t.token, t);
        for (const fn of this.listeners) fn(msg.data);
      } else {
        this._emitEvent(msg);
      }
    };
  }

  _send(obj) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(obj));
  }

  _emitEvent(ev) { for (const fn of this.eventListeners) fn(ev); }

  subscribe(tokens) {
    const fresh = tokens.filter((t) => t != null && !this.tokens.has(t));
    fresh.forEach((t) => this.tokens.add(t));
    if (fresh.length) this._send({ op: "subscribe", tokens: fresh });
  }

  // seed ticks from REST responses so screens render before the first websocket batch
  seed(map) {
    const batch = [];
    for (const t of Object.values(map || {})) if (t) { this.ticks.set(t.token, t); batch.push(t); }
    if (batch.length) for (const fn of this.listeners) fn(batch);
  }

  get(token) { return this.ticks.get(token); }
  onTicks(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); }
  onEvent(fn) { this.eventListeners.add(fn); return () => this.eventListeners.delete(fn); }
}

export const Feed = new FeedClient();

// The LTP on the tick, as a new order's limit price. 0 when the feed isn't streaming the instrument yet: the price is
// then fetched and handed to late(price), 0 again if there is none (the order needs a price before it can go out).
export function ltpLimit(inst, side, late) {
  const at = () => { const v = Feed.get(inst.token)?.ltp; return v > 0 ? toTick(v, inst.tick_size, side) : 0; };
  const now = Feed.tokens.has(inst.token) ? at() : 0;
  Feed.subscribe([inst.token]);
  if (!now) api(`/api/quotes?tokens=${inst.token}`).then((q) => Feed.seed(q)).catch(() => {}).then(() => late(at()));
  return now;
}

// tiny pub/sub for cross-module UI events
const bus = new EventTarget();
export const emit = (name, detail) => bus.dispatchEvent(new CustomEvent(name, { detail }));
export const on = (name, fn) => bus.addEventListener(name, (e) => fn(e.detail));
// open an instrument's chart and switch to the Chart tab
export const showChart = (inst) => { emit("chart", inst); showPanel("chart"); };

// Algo sounds, synthesised with Web Audio (no sound files). One tone pattern per kind of event:
//   condition: a rule or entry condition was met (rising three-note chime, repeated once)
//   order:     an order was sent (two short beeps)
//   fill:      an order filled (one high ping)
//   error:     an order failed or was refused (low buzz)
// Browsers only allow audio after the page has been clicked or typed in once. The audio engine is opened
// when the first sound plays (opening it can freeze the page for a moment, so not on a click), and resumed
// on a click or key press if the browser suspended it. The on/off switch is remembered in localStorage.
const KEY = "algo-sound";
let ctx = null;
const last = {};

const PATTERNS = {
  // [frequency Hz, start s, length s, waveform]
  condition: [[660, 0, 0.14, "sine"], [880, 0.16, 0.14, "sine"], [1175, 0.32, 0.26, "sine"],
              [660, 0.8, 0.14, "sine"], [880, 0.96, 0.14, "sine"], [1175, 1.12, 0.26, "sine"]],
  order: [[988, 0, 0.09, "triangle"], [988, 0.14, 0.09, "triangle"]],
  fill: [[1319, 0, 0.22, "sine"]],
  error: [[196, 0, 0.28, "square"], [165, 0.32, 0.36, "square"]],
};

function audio(open = true) {
  if (!ctx && open) {
    try { ctx = new (window.AudioContext || window.webkitAudioContext)(); } catch { return null; }
  }
  if (ctx && ctx.state === "suspended") ctx.resume().catch(() => {});
  return ctx;
}
for (const ev of ["pointerdown", "keydown"]) window.addEventListener(ev, () => audio(false), { passive: true });

export const soundOn = () => localStorage.getItem(KEY) !== "off";
export function setSoundOn(on) { localStorage.setItem(KEY, on ? "on" : "off"); }

export function play(kind, force = false) {
  const pattern = PATTERNS[kind];
  if (!pattern || (!soundOn() && !force)) return;
  const now = Date.now();
  if (last[kind] && now - last[kind] < 900) return;  // a batch of orders makes one sound, not five
  last[kind] = now;
  const ac = audio();
  if (!ac) return;
  const t0 = ac.currentTime + 0.02;
  for (const [freq, at, len, type] of pattern) {
    const o = ac.createOscillator(), g = ac.createGain();
    o.type = type;
    o.frequency.value = freq;
    const vol = type === "square" ? 0.08 : 0.22;
    g.gain.setValueAtTime(0, t0 + at);
    g.gain.linearRampToValueAtTime(vol, t0 + at + 0.01);
    g.gain.exponentialRampToValueAtTime(0.0001, t0 + at + len);
    o.connect(g).connect(ac.destination);
    o.start(t0 + at);
    o.stop(t0 + at + len + 0.02);
  }
}

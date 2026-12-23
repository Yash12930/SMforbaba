// Drag handles between panels (<div class="splitter" data-split="name" data-var="--x">).
// Dragging sizes the panel just before the handle by setting a CSS variable on the parent grid; the size is
// remembered per handle in localStorage as a share of the space ("32.5%"), so it holds at any zoom and on any screen.
// The CSS caps each panel at data-cap. Double-click a handle to go back to the default size.
const KEY = (name) => `split-${name}`;

export function initSplitters(root = document) {
  root.querySelectorAll(".splitter").forEach(setup);
}

function setup(h) {
  if (h.dataset.ready) return;
  h.dataset.ready = "1";
  const box = h.parentElement;
  const cssVar = h.dataset.var;
  const vertical = h.classList.contains("h");  // h = horizontal bar, drags up/down
  const min = Number(h.dataset.min) || 120;
  const minAfter = Number(h.dataset.minAfter) || min;
  h.title = "Drag to resize · double-click to reset";

  const cap = Number(h.dataset.cap) || 1;
  const saved = localStorage.getItem(KEY(h.dataset.split));  // a bare number is from before: pixels at some other zoom
  if (/^[\d.]+%$/.test(saved || "")) box.style.setProperty(cssVar, saved);
  else localStorage.removeItem(KEY(h.dataset.split));

  h.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    let panel = h.previousElementSibling;
    while (panel.classList.contains("splitter")) panel = panel.previousElementSibling;  // two handles, one shown at a time
    const start = vertical ? e.clientY : e.clientX;
    const size0 = vertical ? panel.getBoundingClientRect().height : panel.getBoundingClientRect().width;
    const total = vertical ? box.clientHeight : box.clientWidth;
    let size = size0;
    try { h.setPointerCapture(e.pointerId); } catch { /* synthetic event */ }
    h.classList.add("drag");
    document.body.classList.add(vertical ? "resizing-y" : "resizing-x");
    const move = (ev) => {
      const d = (vertical ? ev.clientY : ev.clientX) - start;
      size = Math.round(Math.max(min, Math.min(size0 + d, total - minAfter, total * cap)));
      box.style.setProperty(cssVar, `${size}px`);
    };
    const up = () => {
      h.removeEventListener("pointermove", move);
      h.removeEventListener("pointerup", up);
      h.removeEventListener("pointercancel", up);
      h.classList.remove("drag");
      document.body.classList.remove("resizing-x", "resizing-y");
      const share = `${((size / total) * 100).toFixed(2)}%`;
      box.style.setProperty(cssVar, share);
      localStorage.setItem(KEY(h.dataset.split), share);
      window.dispatchEvent(new Event("resize"));
    };
    h.addEventListener("pointermove", move);
    h.addEventListener("pointerup", up);
    h.addEventListener("pointercancel", up);
  });

  h.addEventListener("dblclick", () => {
    box.style.removeProperty(cssVar);
    localStorage.removeItem(KEY(h.dataset.split));
    window.dispatchEvent(new Event("resize"));
  });
}

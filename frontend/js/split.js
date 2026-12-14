// Drag handles between panels (<div class="splitter" data-split="name" data-var="--x">).
// Dragging sizes the panel just before the handle by setting a CSS variable on the parent grid; the size is
// remembered per handle in localStorage. Double-click a handle to go back to the default size.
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

  const saved = Number(localStorage.getItem(KEY(h.dataset.split)));
  if (saved) box.style.setProperty(cssVar, `${saved}px`);

  h.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const panel = h.previousElementSibling;
    const start = vertical ? e.clientY : e.clientX;
    const size0 = vertical ? panel.getBoundingClientRect().height : panel.getBoundingClientRect().width;
    const total = vertical ? box.clientHeight : box.clientWidth;
    let size = size0;
    try { h.setPointerCapture(e.pointerId); } catch { /* synthetic event */ }
    h.classList.add("drag");
    document.body.classList.add(vertical ? "resizing-y" : "resizing-x");
    const move = (ev) => {
      const d = (vertical ? ev.clientY : ev.clientX) - start;
      size = Math.round(Math.max(min, Math.min(size0 + d, total - minAfter)));
      box.style.setProperty(cssVar, `${size}px`);
    };
    const up = () => {
      h.removeEventListener("pointermove", move);
      h.removeEventListener("pointerup", up);
      h.removeEventListener("pointercancel", up);
      h.classList.remove("drag");
      document.body.classList.remove("resizing-x", "resizing-y");
      localStorage.setItem(KEY(h.dataset.split), String(size));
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

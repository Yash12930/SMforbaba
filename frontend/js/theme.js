// Dark or light theme, picked in the header and remembered. The page's colours come from CSS variables
// (app.css); canvas charts read them when they draw and redraw on a "themechange" event.
const KEY = "theme";

export const getTheme = () => (document.documentElement.dataset.theme === "light" ? "light" : "dark");

export function setTheme(t) {
  const theme = t === "light" ? "light" : "dark";
  localStorage.setItem(KEY, theme);
  if (theme === "light") document.documentElement.dataset.theme = "light";
  else delete document.documentElement.dataset.theme;
  window.dispatchEvent(new CustomEvent("themechange", { detail: theme }));
}

// "#rrggbb" -> "rgba(r,g,b,a)" (canvas libraries don't all take color-mix)
export function alpha(hex, a) {
  const n = parseInt(String(hex).replace("#", ""), 16);
  return `rgba(${n >> 16 & 255},${n >> 8 & 255},${n & 255},${a})`;
}

// a theme colour (a CSS variable of :root), e.g. css("--muted")
export const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

export function onTheme(fn) { window.addEventListener("themechange", () => fn(getTheme())); }

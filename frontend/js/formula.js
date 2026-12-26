// The text of a formula: where its functions and their inputs are. Quoted text counts as text, brackets in it too.

// every function in it: {name, at (its name), open, close (its brackets; close = the end while it is open), args: [{s, e}], shut}
export function calls(text) {
  const out = [], stack = [];
  let quoted = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i], top = stack[stack.length - 1];
    if (ch === '"') quoted = !quoted;
    if (quoted) continue;
    if (ch === "(") {
      const name = /[A-Za-z][A-Za-z0-9]*$/.exec(text.slice(0, i))?.[0] || "";
      const c = { name: name.toUpperCase(), at: i - name.length, open: i, close: text.length, args: [{ s: i + 1, e: text.length }], shut: false };
      stack.push(c); out.push(c);
    } else if (ch === "," && top) {
      top.args[top.args.length - 1].e = i;
      top.args.push({ s: i + 1, e: text.length });
    } else if (ch === ")" && top) {
      top.args[top.args.length - 1].e = top.close = i;
      top.shut = true;
      stack.pop();
    }
  }
  return out;
}

// the function whose brackets position pos is in (the innermost)
export const callIn = (text, pos) => calls(text).filter((c) => c.open < pos && pos <= c.close).sort((a, b) => b.open - a.open).find((c) => c.name) || null;
// ... else the one pos is on or right after
export const callAt = (text, pos) => callIn(text, pos) || calls(text).filter((c) => c.name && c.at <= pos && pos <= c.close + 1).sort((a, b) => b.at - a.at)[0] || null;

export const argTexts = (text, c) => { const a = c.args.map((x) => text.slice(x.s, x.e).trim()); return a.length === 1 && !a[0] ? [] : a; };

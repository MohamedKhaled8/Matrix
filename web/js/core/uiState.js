// A live snapshot rebuilds the page from scratch. These two helpers carry the small things a person
// changed by hand across that rebuild, so nothing "closes by itself": open <details> panels, scroll
// positions of inner scrollers (logs, lists) and which control had focus.
const keyOf = (d, seen) => {
  const s = d.querySelector(":scope > summary");
  const base = (s ? s.textContent : "").trim();
  seen[base] = (seen[base] || 0) + 1;
  return base + "#" + seen[base];
};
const pathOf = (root, el) => {
  const p = [];
  for (let n = el; n && n !== root; n = n.parentElement) {
    if (!n.parentElement) return null;
    p.unshift(Array.prototype.indexOf.call(n.parentElement.children, n));
  }
  return p;
};
const byPath = (root, p) => { let n = root; for (const i of p) { n = n && n.children[i]; } return n || null; };
const sig = (el) => el.tagName + "|" + (el.id || "") + "|" + (el.className && el.className.baseVal === undefined ? el.className : "");

// Read the state from the DOM that is about to be replaced.
export function captureUi(root) {
  const st = { open: {}, scroll: [], focus: null };
  if (!root) return st;
  const seen = {};
  for (const d of root.querySelectorAll("details")) st.open[keyOf(d, seen)] = d.open;
  for (const el of root.querySelectorAll("*")) {
    if ((el.scrollTop > 0 || el.scrollLeft > 0) && el !== root) {
      const p = pathOf(root, el); if (p) st.scroll.push({ p, s: sig(el), top: el.scrollTop, left: el.scrollLeft });
    }
  }
  const a = document.activeElement;
  if (a && a !== document.body && root.contains(a) && a !== root) {
    const p = pathOf(root, a);
    if (p) {
      st.focus = { p, s: sig(a) };
      try { if (a.selectionStart != null) { st.focus.sel = [a.selectionStart, a.selectionEnd]; } } catch { /* not a text control */ }
    }
  }
  return st;
}

// Apply it to the freshly built DOM (call after it is attached to the document).
export function restoreUi(root, st) {
  if (!root || !st) return;
  const seen = {};
  for (const d of root.querySelectorAll("details")) {
    const k = keyOf(d, seen);
    if (Object.prototype.hasOwnProperty.call(st.open, k)) d.open = st.open[k];
  }
  for (const r of st.scroll) { const el = byPath(root, r.p); if (el && sig(el) === r.s) { el.scrollTop = r.top; el.scrollLeft = r.left; } }
  if (st.focus && !(document.activeElement && root.contains(document.activeElement) && document.activeElement !== root)) {
    const el = byPath(root, st.focus.p);
    if (el && sig(el) === st.focus.s && typeof el.focus === "function") {
      el.focus({ preventScroll: true });
      if (st.focus.sel) { try { el.setSelectionRange(st.focus.sel[0], st.focus.sel[1]); } catch { /* ignore */ } }
    }
  }
}

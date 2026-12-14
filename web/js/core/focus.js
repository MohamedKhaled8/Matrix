// One-shot "take me to that item" hand-off between pages (e.g. an Overview
// attention card -> the matching row on People). The target page reads it on
// render, scrolls to the row and outlines it for a few seconds.
let pending = null, until = 0;
export function setFocus(key) { pending = key; until = 0; }
// Returns the key to highlight (kept for ~6 s so the page's 5 s refresh keeps the outline).
export function activeFocus() {
  if (pending && !until) until = Date.now() + 6000;
  if (pending && Date.now() > until) pending = null;
  return pending;
}
export function consumeScroll(key) {
  if (!key || consumedFor === key + until) return false;
  consumedFor = key + until; return true;
}
let consumedFor = "";

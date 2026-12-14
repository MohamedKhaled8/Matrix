import test from "node:test";
import assert from "node:assert/strict";

// Minimal DOM: just what uiState.js touches.
class El {
  constructor(tag, kids = [], props = {}) {
    this.tagName = tag.toUpperCase(); this.children = kids; this.parentElement = null; this.text = props.text || "";
    this.id = props.id || ""; this.className = props.cls || ""; this.open = !!props.open; this.scrollTop = 0; this.scrollLeft = 0;
    kids.forEach((k) => { k.parentElement = this; });
  }
  get textContent() { return this.text + this.children.map((c) => c.textContent).join(""); }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
  contains(n) { return n === this || this.all().includes(n); }
  querySelectorAll(sel) { return sel === "*" ? this.all() : this.all().filter((e) => e.tagName === sel.toUpperCase()); }
  querySelector(sel) { return this.children.find((e) => e.tagName === sel.replace(":scope > ", "").toUpperCase()) || null; }
  focus() { global.document.activeElement = this; }
}
global.document = { body: new El("body"), activeElement: null };
document.activeElement = document.body;
const { captureUi, restoreUi } = await import("./uiState.js");

const det = (title, open) => new El("details", [new El("summary", [], { text: title }), new El("pre", [], { cls: "logs" })], { open });
const page = (...d) => new El("div", [new El("div", [...d, new El("button", [], { id: "go" })])]);

test("a details the person opened is still open after a rebuild", () => {
  const before = page(det("Auto", false), det("Help", false));
  before.querySelectorAll("details")[0].open = true;
  const st = captureUi(before);
  const after = page(det("Auto", false), det("Help", false));
  restoreUi(after, st);
  assert.deepEqual(after.querySelectorAll("details").map((d) => d.open), [true, false]);
});

test("one the person closed stays closed even if it opens by default", () => {
  const before = page(det("Devices", true));
  before.querySelectorAll("details")[0].open = false;
  const st = captureUi(before);
  const after = page(det("Devices", true));
  restoreUi(after, st);
  assert.equal(after.querySelectorAll("details")[0].open, false);
});

test("same-titled panels are told apart by order; new panels keep their default", () => {
  const before = page(det("More", false), det("More", false));
  before.querySelectorAll("details")[1].open = true;
  const st = captureUi(before);
  const after = page(det("More", false), det("More", false), det("Fresh", true));
  restoreUi(after, st);
  assert.deepEqual(after.querySelectorAll("details").map((d) => d.open), [false, true, true]);
});

test("inner scroll position and focus survive", () => {
  const before = page(det("Logs", true));
  before.querySelectorAll("pre")[0].scrollTop = 80;
  before.querySelectorAll("button")[0].focus();
  const st = captureUi(before);
  document.activeElement = document.body;
  const after = page(det("Logs", false));
  restoreUi(after, st);
  assert.equal(after.querySelectorAll("pre")[0].scrollTop, 80);
  assert.equal(document.activeElement, after.querySelectorAll("button")[0]);
});

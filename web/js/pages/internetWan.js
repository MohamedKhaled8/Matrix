// WAN topology card: the box dials PPPoE itself ("strong" mode) or keeps the router uplink (LAN).
// A mistake here can cut the internet, so every apply is a two-step action with the full warning shown.
// The "WAN mode" switch is the ONLY mode control: off + Apply goes back to LAN (no separate revert button).
import { h } from "../core/dom.js";
import { t, iso, privacyHidden } from "../core/i18n.js";
import { api } from "../core/api.js";
import { sw, chip } from "../components/ui.js";
import { toast } from "../components/toast.js";

const s = { loaded: false, loading: false, failAt: 0, on: null, dirty: false, user: "", pass: "", wanIf: "", hasPass: false, msg: null, testing: false, applying: false, armed: "", autoRan: false, note: "", binding: null, bindingTimer: 0, repairing: false, repairError: "", applyError: "", prog: null, testStart: 0, tick: 0 };
let armTimer = 0;

async function load(ctx) {
  if (s.loading || Date.now() - s.failAt < 10000) return;
  s.loading = true;
  try {
    const w = await api.get("/api/wan");
    if (!s.dirty) { s.on = (w.configured || w.topology) === "wan"; s.user = privacyHidden() ? "" : (w.pppoe_user || ""); s.wanIf = w.wan_if || ""; s.pass = ""; }
    s.hasPass = !!w.pppoe_has_password; s.loaded = true;
  } catch { s.failAt = Date.now(); s.loaded = true; } finally { s.loading = false; ctx.touch(); }
}
const field = (label, control, hint) => h("div", { class: "field" }, h("label", {}, label), control, hint ? h("span", { class: "sub" }, hint) : null);
function arm(ctx, which) { s.armed = which; clearTimeout(armTimer); armTimer = setTimeout(() => { s.armed = ""; ctx.touch(); }, 8000); ctx.touch(); }

async function repairLan(ctx) {
  if (s.repairing) return;
  s.repairing = true; s.repairError = ""; ctx.touch();
  try {
    const result = await api.post("/api/wan/repair-lan");
    s.binding = result.lan_binding || null;
    clearTimeout(s.bindingTimer);
    s.bindingTimer = setTimeout(() => { s.binding = null; ctx.touch(); }, 65000);
    toast(t("wan.lan.repair.ok"));
    await ctx.refresh();
  } catch (e) {
    if (e.detail?.lan_binding) s.binding = e.detail.lan_binding;
    s.repairError = e.detail?.message || e.message || t("wan.lan.repair.fail");
  } finally { s.repairing = false; ctx.touch(); }
}

function verdict(r) {
  const raw = (r && r.script_output) || "";
  if (r && r.ok) return { ok: true, raw, text: `${t("wan.t.ok")}${r.local_ip ? `  ${iso(r.local_ip)}` : ""}\n${t("wan.t.net")}: ${r.internet ? t("wan.yes") : t("wan.no")}${r.code === "reused" ? "\n" + t("wan.t.reused") : ""}${r.internet ? "" : "\n→ " + t("wan.t.nonet")}` };
  const st = (r && r.status) || "error";
  const known = r && r.code === "still-dialing" ? "still-dialing" : ["no-pppoe-server", "auth-failed", "concurrent-session", "link-down", "error"].includes(st) ? st : "error";
  const lead = known === "concurrent-session" ? t("wan.t.second") : t("wan.t.fail");
  return { ok: known === "concurrent-session" ? null : false, raw, text: `${lead}\n→ ${t("wan.fix." + known)}` };
}

// Live progress of an apply: real steps read from /api/wan, never a timer pretending to know.
const STEPS = { wan: ["save", "restart", "dial", "ip", "net"], lan: ["save", "restart", "back"] };
export function progressPhase(target, w, reachable) {
  if (!reachable || !w || w.topology !== target) return "restart";
  if (target === "lan") return w.internet === true ? "done" : "back";
  if (w.ppp0 !== "up") return "dial";
  if (w.internet !== true) return w.ppp_ip ? "net" : "ip";
  return "done";
}
let progToken = 0;
async function track(ctx, target) {
  const token = ++progToken, t0 = Date.now();
  s.prog = { target, phase: "restart", fail: "" }; ctx.touch();
  while (token === progToken && Date.now() - t0 < 180000) {
    await new Promise((res) => setTimeout(res, 2000));
    if (token !== progToken) return;
    let w = null;
    try { w = await api.get("/api/wan"); } catch { w = null; }
    const phase = progressPhase(target, w, !!w);
    const dg = w && w.ppp_diag;
    s.prog = { target, phase, fail: "" };
    if (phase === "done") { s.prog.done = true; if (!s.dirty) s.on = target === "wan"; ctx.touch(); await ctx.refresh(); setTimeout(() => { if (token === progToken) { s.prog = null; ctx.touch(); } }, 6000); return; }
    if (target === "wan" && dg && ["auth-failed", "no-nic"].includes(dg.code) && Date.now() - t0 > 20000) { s.prog = { target, phase, fail: "wan.diag." + dg.code }; ctx.touch(); return; }
    ctx.touch();
  }
  if (token === progToken) { s.prog = { target, phase: s.prog ? s.prog.phase : "restart", fail: "wan.p.timeout" }; ctx.touch(); }
}
const spin = () => h("span", { class: "spin", "aria-hidden": "true" });
function progressCard(p) {
  const steps = STEPS[p.target], idx = p.done ? steps.length : Math.max(0, steps.indexOf(p.phase));
  return h("div", { class: "banner " + (p.fail ? "warn" : p.done ? "info" : "info"), role: "status", "aria-live": "polite" },
    h("b", {}, p.done ? t("wan.p.done." + p.target) : p.fail ? t("wan.p.failed") : t("wan.p.title." + p.target)),
    h("ol", { class: "guide", style: { "list-style": "none", padding: 0, margin: "8px 0 0" } }, steps.map((k, i) =>
      h("li", { style: { display: "flex", gap: "8px", "align-items": "center", opacity: i > idx ? ".5" : "1" } },
        i < idx ? h("span", {}, "✓") : i === idx && !p.done && !p.fail ? spin() : h("span", {}, i === idx && p.fail ? "✗" : "○"), t("wan.p." + k)))),
    p.fail ? h("p", { class: "sub", style: { "margin-top": "6px" } }, t(p.fail)) : null);
}

export default function wanCard(ctx) {
  const d = ctx.dashboard, w = d?.wan || {};
  if (!s.loaded) load(ctx);
  if (s.on === null) s.on = (w.configured || w.topology) === "wan";
  const desired = (w.configured || w.topology) === "wan", live = w.topology === "wan", linkUp = (w.ppp0 || "") === "up", on = s.on;
  const pending = w.pending && w.pending !== w.topology;
  const dirty = s.dirty;
  const binding = s.binding || w.lan_binding || { state: "unknown" };
  const bindingMismatch = !!binding.active && (
    (binding.dhcp_v4 && binding.dhcp_v4 !== binding.active) ||
    (binding.dhcp_v6 && binding.dhcp_v6 !== binding.active) ||
    (binding.shaper && binding.shaper !== binding.active));
  const bindingBad = binding.state === "degraded" || bindingMismatch;

  const runTest = async (auto) => {
    if (s.testing) return; s.testing = true; s.msg = { text: t(auto ? "wan.t.auto" : "wan.t.run") }; ctx.touch();
    try { s.msg = verdict(await api.post("/api/wan/test", { pppoe_user: s.user.trim(), pppoe_password: s.pass, wan_if: s.wanIf.trim() })); }
    catch (e) { s.msg = { ok: false, text: `${t("wan.t.err")}: ${e.message}` }; } finally { s.testing = false; ctx.touch(); }
  };
  if (!s.autoRan && s.loaded && !dirty && desired && !linkUp && w.ppp0 !== undefined) { s.autoRan = true; setTimeout(() => runTest(true), 0); }

  const apply = async (target) => {
    if (s.armed !== target) { arm(ctx, target); return; }
    s.armed = ""; s.applying = true; s.applyError = ""; s.prog = null; progToken++; ctx.touch();
    try {
      const body = { topology: target };
      if (target === "wan") { body.pppoe_user = s.user.trim(); body.pppoe_password = s.pass; body.wan_if = s.wanIf.trim(); }
      await api.post("/api/wan", body);
      // The switch IS the mode: after a successful apply it shows the mode just applied (off after going back to LAN),
      // even while the gateway restarts and /api/wan cannot be read yet.
      s.on = target === "wan"; s.dirty = false; s.pass = ""; s.note = ""; toast(t(target === "wan" ? "wan.applied.wan" : "wan.applied.lan")); track(ctx, target);
    } catch (e) { s.on = desired; s.dirty = false; s.applyError = e.message; toast(`${t("dr.failed")}: ${String(e.message).split("\n")[0]}`, "bad"); }
    finally { s.applying = false; s.loaded = false; await ctx.refresh(); ctx.touch(); }
  };
  const warn = (which) => s.armed === which ? h("p", { class: "banner warn", role: "alert" }, t(which === "wan" ? "wan.warn.wan" : "wan.warn.lan")) : null;
  const banner = dirty ? t("wan.b.pending") : w.restart_scheduled ? t(desired ? "wan.b.rs.wan" : "wan.b.rs.lan")
    : pending ? t("wan.b.next").replace("{p}", w.pending).replace("{t}", w.topology)
    : desired ? t(linkUp ? "wan.b.up" : "wan.b.down") : "";
  // Nothing to apply: no edits, the switch matches the saved mode, and (in WAN) the line is healthy.
  // A WAN box whose line is down keeps the button so the dial can be re-applied.
  const working = s.applying || s.testing || (s.prog && !s.prog.done && !s.prog.fail);
  const nothingToApply = !dirty && on === desired && (!desired || (linkUp && w.internet === true));
  const diag = desired && live && !dirty && w.ppp_diag && w.ppp_diag.code && w.ppp_diag.code !== "ok" ? w.ppp_diag : null;

  return h("section", { class: "card c12" },
    h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("wan.title")), h("span", { class: "sub" }, t("wan.sub"))),
      h("div", { style: { display: "flex", gap: "10px", "align-items": "center" } }, chip(live ? "warn" : "ok", live ? "WAN" : "LAN"), chip(linkUp ? "ok" : "", `ppp0 ${w.ppp0 || "n/a"}`))),
    banner ? h("p", { class: "banner " + (desired && !linkUp && !dirty ? "warn" : "info"), role: "status" }, banner) : null,
    s.prog ? progressCard(s.prog) : null,
    s.applyError ? h("div", { class: "banner warn", role: "alert" }, h("b", {}, t("wan.apply.failed")), h("pre", { class: "wan-msg bad", style: { "white-space": "pre-wrap", direction: "ltr", "text-align": "start", "margin-top": "6px" } }, s.applyError)) : null,
    diag ? h("p", { class: "banner warn", role: "alert" }, h("b", {}, t("wan.diag.stage." + diag.stage)), " — ", t("wan.diag." + diag.code),
      diag.detail ? h("span", { class: "sub", style: { display: "block", "margin-top": "4px", direction: "ltr", "text-align": "start" } }, diag.detail) : null) : null,
    s.note ? h("p", { class: "sub" }, s.note) : null,
    h("div", { class: "kv", style: { margin: "6px 0 14px" } },
      h("div", {}, h("span", { class: "k" }, t("wan.k.source")), h("span", { class: "v" }, w.source === "dashboard" ? "dashboard" : "config.yaml")),
      h("div", {}, h("span", { class: "k" }, t("wan.k.ip")), h("span", { class: "v mono" }, w.ppp_ip ? iso(w.ppp_ip) : "—")),
      h("div", {}, h("span", { class: "k" }, "IPv6"), h("span", { class: "v mono" }, w.public_ip6 ? iso(w.public_ip6) : t("wan.k.v6none")))),
    h("hr", { class: "sep" }),
    h("div", { class: "h-with", style: { "justify-content": "space-between", "align-items": "center" } },
      h("h4", {}, t("wan.lan.title")),
      chip(bindingBad ? "danger" : binding.state === "healthy" ? "ok" : "", t(`wan.lan.${binding.state || "unknown"}`))),
    h("div", { class: "kv", style: { margin: "8px 0" } },
      h("div", {}, h("span", { class: "k" }, t("wan.lan.active")), h("span", { class: "v mono" }, binding.active || "—")),
      h("div", {}, h("span", { class: "k" }, t("wan.lan.dhcp4")), h("span", { class: "v mono" }, binding.dhcp_v4 || "—")),
      h("div", {}, h("span", { class: "k" }, t("wan.lan.dhcp6")), h("span", { class: "v mono" }, binding.dhcp_v6 || "—")),
      h("div", {}, h("span", { class: "k" }, t("wan.lan.shaper")), h("span", { class: "v mono" }, binding.shaper || "—"))),
    bindingBad ? h("p", { class: "banner warn", role: "alert" },
      bindingMismatch ? t("wan.lan.mismatch") : t("wan.lan.degraded.message"),
      binding.reason ? h("span", { class: "sub", style: { display: "block", "margin-top": "4px", direction: "ltr", "text-align": "start" } }, binding.reason) : null) : null,
    s.repairError ? h("p", { class: "banner warn", role: "alert" }, s.repairError) : null,
    h("div", { class: "fa" }, h("button", { type: "button", class: "btn ghost sm",
      disabled: s.repairing, "aria-busy": String(s.repairing),
      onclick: () => repairLan(ctx) }, s.repairing ? t("wan.lan.repair.running")
        : t("wan.lan.repair.button"))),
    h("div", { class: "row-sw", style: { padding: "10px 0" } }, h("div", {}, h("b", {}, t("wan.mode")), h("span", {}, t("wan.mode.d"))),
      sw(on, t("wan.mode"), () => { s.on = !s.on; s.dirty = s.on !== desired; s.armed = ""; ctx.touch(); })),
    on ? h("div", { style: { display: "flex", "flex-direction": "column", gap: "12px", "margin-top": "6px" } },
      h("p", { class: "sub" }, t("wan.creds.d")),
      h("div", { class: "form-row" },
        field(t("wan.user"), h("input", { class: "input ltr", value: s.user, placeholder: "user@isp", spellcheck: "false", autocomplete: "username", oninput: (e) => { s.user = e.target.value; s.dirty = true; } })),
        field(t("wan.pass"), h("input", { class: "input ltr", type: "password", value: s.pass, autocomplete: "new-password", placeholder: s.hasPass ? t("wan.pass.stored") : t("wan.pass.enter"), oninput: (e) => { s.pass = e.target.value; s.dirty = true; } }))),
      field(t("wan.if"), h("input", { class: "input ltr", value: s.wanIf, placeholder: "eth1", spellcheck: "false", oninput: (e) => { s.wanIf = e.target.value; s.dirty = true; } }), t("wan.if.h")),
      h("div", { class: "fa" }, h("button", { type: "button", class: "btn ghost sm", disabled: s.testing, onclick: () => runTest(false) }, s.testing ? t("wan.t.running") : t("wan.t.btn"))),
      s.testing ? h("div", { class: "banner info", role: "status", style: { display: "flex", gap: "8px", "align-items": "center" } }, spin(), s.msg ? s.msg.text : t("wan.t.run")) : null,
      !s.testing && s.msg ? h("pre", { class: "wan-msg " + (s.msg.ok ? "ok" : s.msg.ok === false ? "bad" : "") }, s.msg.text) : null,
      !s.testing && s.msg && s.msg.raw ? h("details", {}, h("summary", { class: "sub" }, t("wan.t.details")), h("pre", { class: "wan-msg" }, s.msg.raw)) : null,
      h("p", { class: "sub" }, t("wan.t.h"))) : null,
    s.armed ? warn(s.armed) : null,
    h("div", { class: "fa", style: { "margin-top": "14px" } },
      h("button", { type: "button", class: "btn " + (s.armed === (on ? "wan" : "lan") ? "danger" : "primary"), disabled: working || nothingToApply, onclick: () => apply(on ? "wan" : "lan") }, working ? t("wan.applying") : s.armed === (on ? "wan" : "lan") ? t("dr.confirm") : t("wan.apply")),
      dirty ? h("button", { type: "button", class: "btn ghost", onclick: () => { s.dirty = false; s.on = desired; s.loaded = false; ctx.touch(); } }, t("wan.cancel")) : null),
    h("hr", { class: "sep" }),
    h("h4", {}, t("wan.guide")),
    h("ol", { class: "guide" }, h("li", {}, t("wan.g1")), h("li", {}, t("wan.g2")), h("li", {}, t("wan.g3"))),
    h("p", { class: "sub" }, t("wan.g.rev")));
}

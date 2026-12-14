// The Internet line card: ONE place that says, in plain words, whether the internet is up, why not, and
// the single thing to do about it. The "WAN mode" switch is the ONLY mode control (off + Apply = back to the router).
// A mistake here can cut the internet, so every apply is a two-step action (tap, tap again to confirm).
import { h, icon } from "../core/dom.js";
import { t, iso, privacyHidden } from "../core/i18n.js";
import { api } from "../core/api.js";
import { sw, chip } from "../components/ui.js";
import { toast } from "../components/toast.js";

const s = { loaded: false, loading: false, failAt: 0, on: null, dirty: false, user: "", pass: "", wanIf: "", hasPass: false, msg: null, testing: false, applying: false, armed: "", binding: null, bindingTimer: 0, repairing: false, repairError: "", applyError: "", prog: null, auto: null, busy: false };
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
const kv = (rows) => h("div", { class: "kv" }, rows.filter(Boolean).map(([k, v, mono]) => h("div", {}, h("span", { class: "k" }, k), h("span", { class: "v" + (mono ? " mono" : "") }, v))));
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

function verdict(r, pf) {
  const raw = (r && r.script_output) || "";
  if (r && r.ok) return { ok: true, raw, text: `${t("wan.t.ok")}${r.local_ip ? `  ${iso(r.local_ip)}` : ""}\n${t("wan.t.net")}: ${r.internet ? t("wan.yes") : t("wan.no")}${r.code === "reused" ? "\n" + t("wan.t.reused") : ""}${r.internet ? "" : "\n→ " + t("wan.t.nonet")}` };
  const st = (r && r.status) || "error";
  const known = r && r.code === "still-dialing" ? "still-dialing" : ["no-pppoe-server", "auth-failed", "concurrent-session", "link-down", "error"].includes(st) ? st : "error";
  const lead = known === "concurrent-session" ? t("wan.t.second") : t("wan.t.fail");
  const extra = ["no-pppoe-server", "still-dialing"].includes(known) ? "\n→ " + pfHint("pppoe", pf) : "";
  return { ok: known === "concurrent-session" ? null : false, raw, text: `${lead}\n→ ${t("wan.fix." + known)}${extra}` };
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
// Advice that fits THIS machine: the same failure means "check the cable" on a PC, but "VMware's virtual network
// card is bridged to the wrong host card / to Wi-Fi" inside a VM (a live box: an hour of "check the router's lights"
// while the router was fine and VMware's "Bridged (Automatic)" had picked the wrong card). pf = /api/wan .platform.
export function pfVariant(kind, pf) {
  const fam = (pf && pf.family) || "pc";
  if (["vmware", "virtualbox", "hyperv", "vm"].includes(fam)) return fam;
  if (kind === "pppoe" && pf && pf.wan_card_wireless) return "pc.wifi";
  if (kind === "norouter" && pf && pf.wireless) return "pc.wifi";
  return "pc";
}
export const pfHint = (kind, pf) => t("pf." + kind + "." + pfVariant(kind, pf));
// A failed switch: the applier's last line is for support, not for people. Map it to one plain reason + what to do.
export function applyKind(text) {
  const x = String(text || "");
  if (/default route|router.*(reachable|not answer)|is the router reachable/i.test(x)) return "norouter";
  if (/does not carry|is down or its identity changed|re-detect LAN|LAN interface|no injected LAN|not set \(the app passes it\)/i.test(x)) return "nocard";
  if (/pppd not found|install the 'ppp' package/i.test(x)) return "noppp";
  if (/dnsmasq|DHCP/i.test(x)) return "dhcp";
  if (/password|admin password|default password/i.test(x)) return "password";
  return "other";
}
const PF_KIND = { norouter: "norouter", nocard: "nocard" };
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
// WAN mode needs a WIRED card that reaches the modem/router. Say it up front on a VM (bridged virtual card, never
// over Wi-Fi) and on a PC whose card is Wi-Fi, instead of letting the dial fail with "no PPPoE server".
// A gateway VM must be bridged to a WIRED host card. Over a Wi-Fi bridge the VM itself gets internet, but the
// hypervisor only hands it frames addressed to its own IP, so it can never forward for the devices (LAN or WAN mode).
// A live box: "internet works on the VM but not on the devices". The VM cannot see the host's card, so say it always.
export function vmBridgeNote(pf) {
  const fam = pf && pf.family;
  return ["vmware", "virtualbox", "hyperv", "vm"].includes(fam) ? h("p", { class: "sub", role: "note" }, t("pf.vmbridge." + fam)) : null;
}
function pfNote(pf) {
  const fam = (pf && pf.family) || "pc";
  const key = ["vmware", "virtualbox", "hyperv", "vm"].includes(fam) ? "pf.wanneeds." + fam : pf && pf.wan_card_wireless ? "pf.wanneeds.pc.wifi" : "";
  return key ? h("p", { class: "sub", role: "note" }, h("b", {}, t("pf.on." + fam) + " "), t(key)) : null;
}

// ONE status message for the whole line. Priority: a running switch, a test the admin just started (or its result),
// a failed switch, an unapplied edit, the live diagnosis, a bad LAN binding, then plain online/offline. Each state
// carries at most one reason and one "what to do" line, so the page never stacks several warning boxes.
// The test sits ABOVE "unapplied edit": testing new credentials always means the form is edited (the switch was just
// turned on, or a password typed), so below it the result was never shown at all (a live box report: "the test says
// nothing, not success, not failure"). Editing a field again clears the old result.
export function lineStatus(m) {
  const { p, applying, testing, msg, applyError, dirty, restarting, diag, bindingBad, bindingText, desired, live, linkUp, internet } = m;
  const pf = m.pf || null;
  if (p) {
    const steps = STEPS[p.target];
    const head = p.done ? t("wan.p.done." + p.target) : p.fail ? t("wan.p.failed") : t("wan.p.title." + p.target);
    return { tone: p.fail ? "warn" : "info", head, steps: { list: steps, idx: p.done ? steps.length : Math.max(0, steps.indexOf(p.phase)), done: !!p.done, fail: !!p.fail },
      reason: p.fail ? t(p.fail) : "", todo: p.fail ? t("ln.todo.retry") : "" };
  }
  if (applying || restarting) return { tone: "info", busy: true, head: t("ln.s.restart") };
  if (testing) return { tone: "info", busy: true, head: t("ln.s.testing") };
  if (msg) return { tone: msg.ok ? "ok" : msg.ok === false ? "warn" : "info", head: msg.ok ? t("ln.s.testok") : t("ln.s.testbad"), reason: msg.text, mono: true, raw: msg.raw,
    todo: dirty ? t("ln.todo.dirty") : "" };
  if (applyError) {
    const k = applyKind(applyError);
    return { tone: "warn", head: t("ln.s.applyfail"), reason: t("ln.af." + k), raw: applyError,
      todo: PF_KIND[k] ? pfHint(PF_KIND[k], pf) + " " + t("ln.todo.applyfail") : t("ln.todo.applyfail") };
  }
  if (dirty) return { tone: "info", head: t("ln.s.dirty"), todo: t("ln.todo.dirty") };
  if (bindingBad) return { tone: "warn", head: t("ln.s.binding"), reason: bindingText, todo: t("ln.todo.binding") };
  if (desired && live) {
    if (linkUp && internet === true) return { tone: "ok", head: t("ln.s.online.wan") };
    const router = diag && diag.code === "router-dialing";
    // No PPPoE answer at all / no session: on a VM that is nearly always the virtual card (bridged to Wi-Fi, or to
    // the wrong host card); on a PC the router is not in bridge mode or the cable. Say it for this machine.
    const code = diag && diag.code;
    const todo = router ? t("ln.todo.router")
      : ["no-server", "no-session", "still-dialing"].includes(code) ? pfHint("pppoe", pf) + " " + t("ln.todo.lanfallback")
      : code === "no-nic" ? pfHint("nocard", pf)
      : t("ln.todo.wan.down");
    return { tone: "warn", head: linkUp ? t("ln.s.noint.wan") : t("ln.s.down.wan"),
      reason: diag ? t("wan.diag." + diag.code) : t("ln.r.wan.unknown"), stage: diag && diag.stage && diag.stage !== "ok" ? t("wan.diag.stage." + diag.stage) : "", detail: diag && diag.detail,
      todo };
  }
  if (internet === false && m.lanDiag === "router-unreachable") return { tone: "warn", head: t("ln.s.norouter.lan"),
    reason: t("ln.r.norouter.lan").replace("{ip}", m.lanRouter || "?"), todo: pfHint("norouter", pf) };
  if (internet === false) return { tone: "warn", head: t("ln.s.off.lan"), todo: t("ln.todo.lan.off") };
  if (internet === true) return { tone: "ok", head: t("ln.s.online.lan") };
  return { tone: "info", head: t("ln.s.checking") };
}

function statusBox(st) {
  const stepsEl = st.steps ? h("ol", { class: "guide", style: { "list-style": "none", padding: 0, margin: "8px 0 0" } }, st.steps.list.map((k, i) =>
    h("li", { style: { display: "flex", gap: "8px", "align-items": "center", opacity: i > st.steps.idx ? ".5" : "1" } },
      i < st.steps.idx ? h("span", {}, "✓") : i === st.steps.idx && !st.steps.done && !st.steps.fail ? spin() : h("span", {}, i === st.steps.idx && st.steps.fail ? "✗" : "○"), t("wan.p." + k)))) : null;
  return h("div", { class: "banner " + (st.tone === "ok" ? "info" : st.tone), role: st.tone === "warn" ? "alert" : "status", "aria-live": "polite" },
    h("div", { style: { display: "flex", gap: "8px", "align-items": "center" } }, st.busy ? spin() : null, h("b", {}, st.head)),
    stepsEl,
    st.stage ? h("span", { class: "sub", style: { display: "block", "margin-top": "6px" } }, st.stage) : null,
    st.reason ? (st.mono ? h("pre", { class: "wan-msg " + (st.tone === "ok" ? "ok" : st.tone === "warn" ? "bad" : ""), style: { "margin-top": "8px" } }, st.reason)
      : h("p", { style: { margin: "6px 0 0" } }, st.reason)) : null,
    st.detail ? h("span", { class: "sub", style: { display: "block", "margin-top": "4px", direction: "ltr", "text-align": "start" } }, st.detail) : null,
    st.raw ? h("details", {}, h("summary", { class: "sub" }, t("wan.t.details")), h("pre", { class: "wan-msg" }, st.raw)) : null,
    st.todo ? h("p", { style: { margin: "8px 0 0" } }, h("b", {}, t("ln.todo.label")), " ", st.todo) : null);
}

export default function wanCard(ctx) {
  const d = ctx.dashboard, w = d?.wan || {};
  if (!s.loaded) load(ctx);
  if (s.on === null) s.on = (w.configured || w.topology) === "wan";
  if (!s.auto) s.auto = { enabled: !!w.renew_enabled, minutes: w.renew_minutes || 15 };
  const desired = (w.configured || w.topology) === "wan", live = w.topology === "wan", linkUp = (w.ppp0 || "") === "up", on = s.on;
  const dirty = s.dirty;
  const internet = typeof w.internet === "boolean" ? w.internet : d?.internet;
  const binding = s.binding || w.lan_binding || { state: "unknown" };
  const bindingMismatch = !!binding.active && (
    (binding.dhcp_v4 && binding.dhcp_v4 !== binding.active) ||
    (binding.dhcp_v6 && binding.dhcp_v6 !== binding.active) ||
    (binding.shaper && binding.shaper !== binding.active));
  const bindingBad = binding.state === "degraded" || bindingMismatch;
  const restarting = !!w.restart_scheduled || (!!w.pending && w.pending !== w.topology);

  const runTest = async () => {
    if (s.testing) return; s.testing = true; s.msg = null; ctx.touch();
    try { s.msg = verdict(await api.post("/api/wan/test", { pppoe_user: s.user.trim(), pppoe_password: s.pass, wan_if: s.wanIf.trim() }), w.platform); }
    catch (e) { s.msg = { ok: false, text: `${t("wan.t.err")}: ${e.message}` }; } finally { s.testing = false; ctx.touch(); }
  };

  const apply = async (target) => {
    if (s.armed !== target) { arm(ctx, target); return; }
    s.armed = ""; s.applying = true; s.applyError = ""; s.msg = null; s.prog = null; progToken++; ctx.touch();
    try {
      const body = { topology: target };
      if (target === "wan") { body.pppoe_user = s.user.trim(); body.pppoe_password = s.pass; body.wan_if = s.wanIf.trim(); }
      await api.post("/api/wan", body);
      // The switch IS the mode: after a successful apply it shows the mode just applied (off after going back to LAN),
      // even while the gateway restarts and /api/wan cannot be read yet.
      s.on = target === "wan"; s.dirty = false; s.pass = ""; toast(t(target === "wan" ? "wan.applied.wan" : "wan.applied.lan")); track(ctx, target);
    } catch (e) { s.on = desired; s.dirty = false; s.applyError = e.message; toast(`${t("dr.failed")}: ${String(e.message).split("\n")[0]}`, "bad"); }
    finally { s.applying = false; s.loaded = false; await ctx.refresh(); ctx.touch(); }
  };
  const run = (fn, ok) => async () => {
    if (s.busy) return; s.busy = true;
    try { await fn(); if (ok) toast(ok); await ctx.refresh(); } catch (e) { toast(`${t("dr.failed")}: ${e.message}`, "bad"); } finally { s.busy = false; ctx.touch(); }
  };
  const renew = () => { if (s.armed !== "renew") { arm(ctx, "renew"); return; } s.armed = ""; return run(() => api.post("/api/wan/renew"), t("i.renewed"))(); };
  const saveAuto = run(async () => { await api.post("/api/wan/renew-config", { enabled: s.auto.enabled, minutes: Math.max(5, s.auto.minutes || 15) }); s.auto = null; }, t("q.saved"));

  const working = s.applying || s.testing || (s.prog && !s.prog.done && !s.prog.fail);
  // Nothing to apply: no edits, the switch matches the saved mode, and (in WAN) the line is healthy.
  const wanBroken = desired && live && !(linkUp && w.internet === true);
  const nothingToApply = !dirty && on === desired && !wanBroken;
  const diag = desired && live && !dirty && w.ppp_diag && w.ppp_diag.code && w.ppp_diag.code !== "ok" ? w.ppp_diag : null;
  const bindingText = (bindingMismatch ? t("wan.lan.mismatch") : t("wan.lan.degraded.message")) + (binding.reason ? "\n" + binding.reason : "") + (s.repairError ? "\n" + s.repairError : "");
  const st = lineStatus({ p: s.prog, applying: s.applying, testing: s.testing, msg: s.msg, applyError: s.applyError, dirty, restarting, diag, bindingBad, bindingText, desired, live, linkUp, internet, lanDiag: w.lan_diag, lanRouter: w.lan_router, pf: w.platform });

  // The ONE primary action for the situation: apply a change, reconnect a broken WAN line, or repair a bad LAN binding.
  const target = on ? "wan" : "lan";
  const onlyRepair = !dirty && bindingBad && !wanBroken;
  const applyLabel = working ? t("wan.applying") : s.armed === target ? t("dr.confirm") : (!dirty && wanBroken ? t("ln.act.reconnect") : t("wan.apply"));
  const action = onlyRepair
    ? h("button", { type: "button", class: "btn primary", disabled: s.repairing, "aria-busy": String(s.repairing), onclick: () => repairLan(ctx) }, s.repairing ? t("wan.lan.repair.running") : t("wan.lan.repair.button"))
    : h("button", { type: "button", class: "btn " + (s.armed === target ? "danger" : "primary"), disabled: working || nothingToApply, onclick: () => apply(target) }, applyLabel);
  const cancel = dirty ? h("button", { type: "button", class: "btn ghost", onclick: () => { s.dirty = false; s.on = desired; s.msg = null; s.loaded = false; ctx.touch(); } }, t("wan.cancel")) : null;
  const confirmHint = s.armed === "wan" || s.armed === "lan" ? h("p", { class: "sub", role: "alert" }, t(s.armed === "wan" ? "wan.warn.wan" : "wan.warn.lan")) : null;

  const chipTone = st.tone === "ok" ? "ok" : st.tone === "warn" ? "warn" : "";
  const renewOk = desired && live && linkUp;
  const autoDirty = s.auto.enabled !== !!w.renew_enabled || Math.max(5, s.auto.minutes || 15) !== (w.renew_minutes || 15);
  const ipBlock = [
    h("div", { class: "setting" }, h("div", {}, h("div", { class: "t" }, t("i.renew")),
      h("div", { class: "d" }, s.armed === "renew" ? t("i.renew.d") : renewOk ? (w.ppp_ip ? iso(w.ppp_ip) : "—") + (w.renew_last ? " · " + t("i.last") + ": " + iso(w.renew_last) : "") + " — " + t("ln.info.renew") : t("ln.info.wanonly"))),
      h("button", { type: "button", class: "btn ghost sm" + (s.armed === "renew" ? " danger" : ""), disabled: !renewOk || s.busy || working, onclick: renew }, icon("bolt", 15), s.armed === "renew" ? t("dr.confirm") : t("i.renew.btn"))),
    h("details", {}, h("summary", { class: "sub" }, t("i.auto")),
      h("p", { class: "sub" }, renewOk ? t("ln.info.auto") : t("ln.info.wanonly")),
      h("div", { class: "row-sw", style: { margin: "10px 0" } }, h("div", {}, h("b", {}, t("i.auto.on"))), sw(s.auto.enabled, t("i.auto.on"), () => { if (renewOk) { s.auto.enabled = !s.auto.enabled; ctx.touch(); } })),
      field(t("i.auto.min"), h("input", { class: "input", type: "number", min: "5", step: "1", disabled: !renewOk, value: String(s.auto.minutes), oninput: (e) => { s.auto.minutes = parseInt(e.target.value || "15", 10); ctx.touch(); } })),
      h("div", { class: "fa", style: { "margin-top": "12px" } }, h("button", { type: "button", class: "btn primary sm", disabled: !renewOk || !autoDirty || s.busy, onclick: saveAuto }, t("i.save"))))];

  return h("section", { class: "card c12" },
    h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("wan.title")), h("span", { class: "sub" }, t("wan.sub"))),
      chip(chipTone, live ? "WAN" : "LAN")),
    statusBox(st),
    vmBridgeNote(w.platform),
    h("div", { class: "row-sw", style: { padding: "10px 0" } }, h("div", {}, h("b", {}, t("wan.mode")), h("span", {}, t("wan.mode.d"))),
      sw(on, t("wan.mode"), () => { s.on = !s.on; s.dirty = s.on !== desired; s.armed = ""; s.msg = null; s.applyError = ""; ctx.touch(); })),
    !on ? h("p", { class: "sub" }, t("ln.info.lanmode")) : null,
    on ? h("div", { style: { display: "flex", "flex-direction": "column", gap: "12px", "margin-top": "6px" } },
      pfNote(w.platform),
      h("p", { class: "sub" }, t("wan.creds.d")),
      h("div", { class: "form-row" },
        field(t("wan.user"), h("input", { class: "input ltr", value: s.user, placeholder: "user@isp", spellcheck: "false", autocomplete: "username", oninput: (e) => { s.user = e.target.value; s.dirty = true; s.msg = null; } })),
        field(t("wan.pass"), h("input", { class: "input ltr", type: "password", value: s.pass, autocomplete: "new-password", placeholder: s.hasPass ? t("wan.pass.stored") : t("wan.pass.enter"), oninput: (e) => { s.pass = e.target.value; s.dirty = true; s.msg = null; } }))),
      field(t("wan.if"), h("input", { class: "input ltr", value: s.wanIf, placeholder: "eth1", spellcheck: "false", oninput: (e) => { s.wanIf = e.target.value; s.dirty = true; s.msg = null; } }), t("wan.if.h")),
      h("div", {}, h("button", { type: "button", class: "btn ghost sm", disabled: s.testing || working, onclick: runTest }, s.testing ? t("wan.t.running") : t("wan.t.btn")),
        h("span", { class: "sub", style: { "margin-inline-start": "10px" } }, t("wan.t.h")))) : null,
    h("div", { class: "fa", style: { "margin-top": "14px" } }, action, cancel),
    confirmHint || (nothingToApply && !onlyRepair ? h("p", { class: "sub" }, t("ln.info.nochange")) : null),
    ...ipBlock,
    h("details", { style: { "margin-top": "12px" } }, h("summary", { class: "sub" }, t("ln.details")),
      kv([[t("wan.k.source"), w.source === "dashboard" ? "dashboard" : "config.yaml"], [t("i.ppp"), w.ppp0 || "n/a", true], [t("wan.k.ip"), w.ppp_ip ? iso(w.ppp_ip) : "—", true],
        live ? [t("i.peer"), w.ppp_peer ? iso(w.ppp_peer) : "—", true] : null, ["IPv6", w.public_ip6 ? iso(w.public_ip6) : t("wan.k.v6none"), true],
        [t("wan.lan.active"), binding.active || "—", true], [t("wan.lan.dhcp4"), binding.dhcp_v4 || "—", true], [t("wan.lan.dhcp6"), binding.dhcp_v6 || "—", true], [t("wan.lan.shaper"), binding.shaper || "—", true],
        [t("wan.lan.title"), t(`wan.lan.${binding.state || "unknown"}`)],
        w.platform ? [t("pf.k.machine"), t("pf.name." + ((w.platform && w.platform.family) || "pc")) + (w.platform.product ? " · " + w.platform.product : "") + (w.platform.wireless ? " · Wi-Fi" : ""), false] : null]),
      !onlyRepair ? h("div", { class: "fa", style: { margin: "10px 0" } }, h("button", { type: "button", class: "btn ghost sm", disabled: s.repairing, "aria-busy": String(s.repairing), onclick: () => repairLan(ctx) }, s.repairing ? t("wan.lan.repair.running") : t("wan.lan.repair.button"))) : null,
      h("h4", {}, t("wan.guide")),
      h("ol", { class: "guide" }, h("li", {}, t("wan.g1")), h("li", {}, t("wan.g2")), h("li", {}, t("wan.g3"))),
      h("p", { class: "sub" }, t("wan.g.rev"))));
}

import { h, icon } from "../core/dom.js";
import { t, num, iso } from "../core/i18n.js";
import { api } from "../core/api.js";
import { actions } from "../core/actions.js";
import { sw, chip, devIcon } from "../components/ui.js";
import { toast } from "../components/toast.js";

// Saving: one place for what makes the bundle last. Everything this tab adds (video saver, ping
// protection) hangs on one master switch; speeds, quotas and the ad blocker are only linked here
// and keep working when it is off.
const sv = { cfg: null, ads: null, loading: false, at: 0, failAt: 0, busy: false };
let draft = null;            // { mbps, sites, typed } of the common video settings
let phones = {};             // device id -> { down?, video? } typed but not saved yet

// Speeds at which players usually settle on that quality.
const QUALITY = [[0.8, "360p"], [1.5, "480p"], [3, "720p"], [6, "1080p"]];
const known = (v) => QUALITY.some(([m]) => m === v);
const AD_LISTS = ["adblock-ultra", "ads-tracking"];

async function load(ctx, force) {
  if (sv.loading || (!force && sv.cfg && Date.now() - sv.at < 15000)) return;
  sv.loading = true;
  try {
    const [cfg, presets] = await Promise.all([api.get("/api/saver"), api.get("/api/dns/presets").catch(() => null)]);
    sv.cfg = cfg; sv.at = Date.now();
    if (draft && !draft.typed) draft = null;   // nothing typed: show what the server has
    sv.ads = presets ? presets.some((p) => AD_LISTS.includes(p.id) && p.enabled) : null;
  } catch { sv.failAt = Date.now(); } finally { sv.loading = false; ctx.touch(); }
}

// Quality list + a free number. value: null = same as everyone (one phone only), 0 = full speed.
// Returns { el, get }; get() gives Mbps, 0 or null, and throws on a bad number.
function videoPicker(value, { common = null, onchange } = {}) {
  const start = value == null ? "common" : value === 0 ? "0" : known(value) ? String(value) : "custom";
  const opt = (v, label) => h("option", { value: v, selected: start === v }, label);
  const custom = h("input", { class: "input", type: "number", min: "0.1", max: "1000", step: "any", inputmode: "decimal", "aria-label": t("vs.custom"), value: String(value || 1.5), oninput: () => changed() });
  const wrap = h("div", { class: "field", hidden: start !== "custom" }, h("label", {}, t("vs.custom")), custom);
  const select = h("select", { class: "select", "aria-label": t("vs.quality"), onchange: () => { wrap.hidden = select.value !== "custom"; changed(); } },
    common ? opt("common", common) : null,
    QUALITY.map(([m, q]) => opt(String(m), t("vs.q").replace("{q}", q).replace("{m}", num(m, 1)))),
    common ? opt("0", t("vs.full")) : null,
    opt("custom", t("vs.custom.pick")));
  const get = () => {
    if (select.value === "common") return null;
    if (select.value !== "custom") return +select.value;
    const v = +custom.value;
    if (!(v >= 0.1 && v <= 1000)) throw new Error(t("vs.custom.bad"));
    return v;
  };
  function changed() { try { onchange(get()); } catch { /* still typing */ } }
  return { el: h("div", { class: "sv-pick" }, h("div", { class: "field" }, h("label", {}, t("vs.quality")), select), wrap), get };
}

const devices = (ctx) => ((ctx.dashboard && ctx.dashboard.users) || []).filter((u) => !u.protected)
  .flatMap((u) => (u.devices || []).filter((d) => !d.gateway).map((d) => ({ ...d, owner: u.name })));

function videoCard(cfg, run, put) {
  const st = cfg.status || {}, on = cfg.video, working = st.state === "on";
  const picker = videoPicker(draft.mbps, { onchange: (v) => { draft.mbps = v; draft.typed = true; } });
  const sites = h("textarea", { class: "input ltr", rows: "3", spellcheck: "false", placeholder: "video.example.com", "aria-label": t("vs.sites"), style: { height: "auto" }, oninput: (e) => { draft.sites = e.target.value; draft.typed = true; } });
  sites.value = draft.sites;
  const save = run(() => put({ mbps: picker.get(), sites: draft.sites.split(/[\s,]+/).filter(Boolean) }), () => { draft = null; });
  return h("section", { class: "card c7" },
    h("header", { class: "card-h" },
      h("div", {}, h("h3", {}, t("vs.title")), h("span", { class: "sub" }, t("vs.d"))),
      h("div", { class: "sv-on" },
        chip(!on ? "" : working ? "ok" : "warn", !on ? t("n.st.off") : working ? t("n.st.on") : t("vs.notworking")),
        sw(on, t("vs.title"), run(() => put({ video: !on }))))),
    on ? [
      cfg.status && !working ? h("div", { class: "warnbox", style: { margin: "0 0 14px" } }, t("vs.why." + st.state)) : null,
      picker.el,
      h("p", { class: "sub", style: { "margin-top": "8px" } }, t("vs.common.h")),
      h("details", { class: "field", style: { "margin-top": "14px" } }, h("summary", {}, t("vs.sites")), sites, h("span", { class: "sub" }, t("vs.sites.h"))),
      working ? h("div", { class: "kv", style: { "margin-top": "14px" } },
        h("div", {}, h("span", { class: "k" }, t("vs.st.addr")), h("span", { class: "v" }, num(st.addresses || 0, 0))),
        h("div", {}, h("span", { class: "k" }, t("vs.st.gb")), h("span", { class: "v" }, `${num((st.bytes || 0) / 1e9, 2)} ${t("common.gb")}`))) : null,
      h("div", { class: "fa", style: { "margin-top": "14px" } }, h("button", { type: "button", class: "btn primary", onclick: save }, t("n.save")))] : null);
}

function pingCard(cfg, idle, run, put) {
  const on = cfg.ping;
  return h("section", { class: "card c5" },
    h("header", { class: "card-h", style: { "margin-bottom": on && idle ? "" : "0" } },
      h("div", {}, h("h3", {}, t("sv.ping")), h("span", { class: "sub" }, t("sv.ping.d"))),
      h("div", { class: "sv-on" },
        chip(!on ? "" : idle ? "warn" : "ok", !on ? t("n.st.off") : idle ? t("vs.notworking") : t("n.st.on")),
        sw(on, t("sv.ping"), run(() => put({ ping: !on }))))),
    on && idle ? [h("div", { class: "warnbox", style: { margin: "0 0 14px" } }, t("sv.ping.idle")),
      h("a", { class: "btn ghost sm", href: "#/network" }, t("sv.ping.fix"))] : null);
}

function phonesCard(ctx, withVideo, idle, run) {
  const list = devices(ctx), pickers = {};
  const row = (d) => {
    const typed = phones[d.id] || {}, keep = (k, v) => { phones[d.id] = { ...phones[d.id], [k]: v }; };
    const down = h("input", { class: "input", type: "number", min: "0", step: "any", inputmode: "decimal", "aria-label": `${t("sv.speed")}: ${d.name || d.mac}`, value: String(typed.down ?? d.limit_down_mbps ?? 0), oninput: (e) => keep("down", e.target.value) });
    const picker = withVideo ? pickers[d.id] = videoPicker("video" in typed ? typed.video : d.video_mbps, { common: t("vs.common"), onchange: (v) => keep("video", v) }) : null;
    return h("div", { class: "sv-row" + (withVideo ? "" : " short") },
      h("span", { class: "d-ic" }, icon(devIcon(d), 16)),
      h("div", { class: "c-name" }, d.name || iso(d.mac), h("span", {}, d.owner)),
      h("div", { class: "field" }, h("label", {}, t("sv.speed")), down),
      picker ? picker.el : null);
  };
  const save = run(async () => {
    const jobs = [];
    for (const d of list) {
      const typed = phones[d.id], body = {};
      if (!typed) continue;
      if ("down" in typed) body.limit_down_mbps = Math.max(0, +typed.down || 0);
      if (pickers[d.id]) { const v = pickers[d.id].get(); if (v !== (d.video_mbps ?? null)) body.video_mbps = v == null ? -1 : v; }
      if (Object.keys(body).length) jobs.push([d.id, body]);
    }
    for (const [id, body] of jobs) { await actions.patchDevice(id, body); delete phones[id]; }
  }, () => { phones = {}; });
  return h("section", { class: "card c12" },
    h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("sv.phones")), h("span", { class: "sub" }, t(withVideo ? "sv.phones.d" : "sv.phones.d2")))),
    idle && list.some((d) => d.limit_down_mbps > 0) ? h("div", { class: "warnbox", style: { margin: "0 0 10px" } }, t(idle === "off" ? "dr.limit.idle.off" : "dr.limit.idle.line")) : null,
    list.length ? [h("div", {}, list.map(row)),
      h("div", { class: "fa", style: { "margin-top": "14px" } }, h("button", { type: "button", class: "btn primary", onclick: save }, t("n.save")))]
      : h("div", { class: "empty" }, t("sv.phones.none")));
}

function linksCard() {
  const link = (ic, title, sub, href, state) => h("div", { class: "setting" },
    h("div", { class: "sv-link" }, h("span", { class: "d-ic" }, icon(ic, 16)), h("div", {}, h("div", { class: "t" }, title), h("div", { class: "d" }, sub))),
    h("div", { class: "sv-on" }, state, h("a", { class: "btn ghost sm", href }, t("sv.open"))));
  return h("section", { class: "card c12" },
    h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("sv.links")), h("span", { class: "sub" }, t("sv.links.d")))),
    link("people", t("sv.l.people"), t("sv.l.people.d"), "#/people"),
    link("quota", t("sv.l.quota"), t("sv.l.quota.d"), "#/quota"),
    link("security", t("sv.l.ads"), t("sv.l.ads.d"), "#/security", sv.ads == null ? null : chip(sv.ads ? "ok" : "", t(sv.ads ? "n.st.on" : "n.st.off"))));
}

export default function saverPage(ctx) {
  if (Date.now() - sv.failAt > 10000) load(ctx);
  const cfg = sv.cfg;
  if (!cfg) return h("div", { class: "page" }, h("div", { class: "skeleton", style: { height: "280px" } }));
  if (!draft) draft = { mbps: cfg.mbps, sites: (cfg.sites || []).join("\n") };
  const run = (fn, done) => async () => {
    if (sv.busy) return;
    sv.busy = true;
    try { await fn(); if (done) done(); toast(t("n.saved")); await load(ctx, true); await ctx.refresh(); } catch (e) { toast(`${t("dr.failed")}: ${e.message}`, "bad"); } finally { sv.busy = false; }
  };
  const put = (body) => api.put("/api/saver", body);
  const on = cfg.enabled, idle = ((ctx.dashboard && ctx.dashboard.shaping) || {}).idle_reason;
  return h("div", { class: "page" }, h("div", { class: "grid" },
    h("section", { class: "card c12" },
      h("header", { class: "card-h", style: { margin: "0" } },
        h("div", {}, h("h3", {}, t("sv.master")), h("span", { class: "sub" }, t(on ? "sv.master.d" : "sv.master.off"))),
        h("div", { class: "sv-on" }, chip(on ? "ok" : "", t(on ? "n.st.on" : "n.st.off")), sw(on, t("sv.master"), run(() => put({ enabled: !on })))))),
    on ? [videoCard(cfg, run, put), pingCard(cfg, idle, run, put)] : null,
    phonesCard(ctx, on && cfg.video, idle, run),
    linksCard()));
}

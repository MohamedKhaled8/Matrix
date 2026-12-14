import { h, icon } from "../core/dom.js";
import { t, num, iso } from "../core/i18n.js";
import { api } from "../core/api.js";
import { sw, chip } from "../components/ui.js";
import { openDialog } from "../components/dialog.js";
import { toast } from "../components/toast.js";

let macArmed = "";
const net = { cfg: null, guest: null, up: null, vlan: null, dns: null, alerts: null, leases: [], vouchers: [], macs: { allow: [], deny: [] }, loading: false, at: 0, failAt: 0 };
const macDraft = { allow: "", deny: "" };
let draft = null, gdraft = null, udraft = null, vdraft = null, ddraft = null, adraft = null, voucherDraft = { quota_gb: 1, expires_at: "", comment: "" }, armedDel = null, voucherArmed = "", voucherBusy = false, busy = false;

async function load(ctx, force) {
  if (net.loading || (!force && net.cfg && Date.now() - net.at < 30000)) return;
  net.loading = true;
  try { const [cfg, leases, macs, guest, vouchers, up, vlan, dns, alerts] = await Promise.all([api.get("/api/network"), api.get("/api/network/static-leases"), api.get("/api/mac-lists"), api.get("/api/guest"), api.get("/api/guest/vouchers"), api.get("/api/network/uplinks").catch(() => null), api.get("/api/network/guest-vlan").catch(() => null), api.get("/api/network/dns-mode").catch(() => null), api.get("/api/network/alerts").catch(() => null)]); net.cfg = cfg; net.guest = guest; net.up = up; net.vlan = vlan; net.dns = dns; net.alerts = alerts; gdraft = null; udraft = null; vdraft = null; ddraft = null; adraft = null; net.leases = leases; net.vouchers = vouchers.vouchers || []; net.macs = { allow: macs.allow || [], deny: macs.deny || [] }; net.at = Date.now(); }
  catch { net.failAt = Date.now(); } finally { net.loading = false; ctx.touch(); }
}

export default function network(ctx) {
  const d = ctx.dashboard;
  if (Date.now() - net.failAt > 10000 && (!net.cfg || Date.now() - net.at > 30000)) load(ctx);
  if (!net.cfg) return h("div", { class: "page" }, h("div", { class: "skeleton", style: { height: "280px" } }));
  const c = net.cfg, vs = c.vpn_share || {}, live = d?.vpn_share || vs;
  if (!draft) draft = { total_down_mbps: c.total_down_mbps, total_up_mbps: c.total_up_mbps, lan_rate_mbps: c.lan_rate_mbps, vpn_pct: c.vpn_pct, vpn_down_mbps: c.vpn_down_mbps, vpn_up_mbps: c.vpn_up_mbps };
  const run = (fn, ok) => async () => {
    if (busy) return; busy = true;
    try { await fn(); toast(ok || t("n.saved")); await load(ctx, true); } catch (e) { toast(`${t("dr.failed")}: ${e.message}`, "bad"); } finally { busy = false; ctx.touch(); }
  };
  const post = (body) => api.post("/api/network", body);
  const g = net.guest || {};
  if (!gdraft) gdraft = { quota_gb: g.quota_gb ?? 0, speed_limit_mbps: g.speed_limit_mbps ?? 0, limit: g.limit ?? 0 };
  const gpost = (body) => api.post("/api/guest", body);
  const gfield = (label, key, hint) => h("div", { class: "field" }, h("label", {}, label),
    h("input", { class: "input", type: "number", min: "0", step: "any", value: String(gdraft[key] ?? 0), oninput: (e) => { gdraft[key] = Math.max(0, +e.target.value || 0); } }), hint ? h("span", { class: "sub" }, hint) : null);
  const gsave = run(async () => { const b = {}; if (gdraft.quota_gb > 0) b.quota_gb = gdraft.quota_gb; if (gdraft.limit >= 1) b.limit = Math.round(gdraft.limit); b.speed_limit_mbps = gdraft.speed_limit_mbps; await gpost(b); });
  const u = net.up, ust = (u && u.status) || {};
  if (u && !udraft) udraft = { enabled: !!u.enabled, backup_interface: u.backup_interface, backup_gateway: u.backup_gateway, primary_interface: u.primary_interface, check_hosts: (u.check_hosts || []).join(", "), interval_s: u.interval_s, fail_count: u.fail_count, failback_delay_s: u.failback_delay_s, policy_routing: !!u.policy_routing };
  const ufield = (label, key, type, hint) => h("div", { class: "field" }, h("label", {}, label),
    h("input", { class: "input" + (type === "number" ? "" : " ltr"), type, spellcheck: "false", value: String(udraft[key] ?? ""), oninput: (e) => { udraft[key] = type === "number" ? (+e.target.value || 0) : e.target.value.trim(); } }), hint ? h("span", { class: "sub" }, hint) : null);
  const usel = (label, key, hint) => h("div", { class: "field" }, h("label", {}, label),
    h("select", { class: "input", onchange: (e) => { udraft[key] = e.target.value; } }, [h("option", { value: "" }, t("n.up.auto")), ...(u.interfaces || []).map((n) => h("option", { value: n, selected: udraft[key] === n }, n))]), hint ? h("span", { class: "sub" }, hint) : null);
  const usave = run(async () => { await api.post("/api/network/uplinks", { ...udraft, check_hosts: String(udraft.check_hosts).split(/[\s,]+/).filter(Boolean) }); });
  const line = (name, l) => h("div", {}, h("span", { class: "k" }, name), h("span", { class: "v" }, chip(l.healthy === true ? "ok" : l.healthy === false ? "danger" : "", l.healthy === true ? t("n.up.healthy") : l.healthy === false ? t("n.up.down") : t("n.up.unknown")), " ", h("span", { class: "mono" }, l.interface || "—")));
  const v = net.vlan;
  if (v && !vdraft) vdraft = { enabled: !!v.enabled, vlan_id: v.vlan_id, gateway_ip: v.gateway_ip, prefix: v.prefix, pool_start: v.pool_start, pool_end: v.pool_end };
  const vfield = (label, key, type, hint) => h("div", { class: "field" }, h("label", {}, label),
    h("input", { class: "input" + (type === "number" ? "" : " ltr"), type, spellcheck: "false", value: String(vdraft[key] ?? ""), oninput: (e) => { vdraft[key] = type === "number" ? (+e.target.value || 0) : e.target.value.trim(); } }), hint ? h("span", { class: "sub" }, hint) : null);
  const vsave = run(async () => { const r = await api.post("/api/network/guest-vlan", { ...vdraft }); if (r.error) throw new Error(r.error); }, t("n.saved"));
  const dn = net.dns;
  if (dn && !ddraft) ddraft = { mode: dn.mode || "builtin", primary: dn.primary || "", secondary: dn.secondary || "", ipv6_servers: (dn.ipv6_servers || []).join(", "), ipv6_advertise: dn.ipv6_advertise !== false };
  const dfield = (label, key, hint) => h("div", { class: "field" }, h("label", {}, label),
    h("input", { class: "input ltr", type: "text", spellcheck: "false", value: String(ddraft[key] ?? ""), oninput: (e) => { ddraft[key] = e.target.value.trim(); } }), hint ? h("span", { class: "sub" }, hint) : null);
  const dsave = run(async () => { const r = await api.post("/api/network/dns-mode", { ...ddraft, ipv6_servers: String(ddraft.ipv6_servers).split(/[\s,]+/).filter(Boolean) }); if (r.error) throw new Error(r.error); if (r.warnings && r.warnings.length) toast(r.warnings.join(" "), "bad"); }, t("n.saved"));
  const a = net.alerts;
  if (a && !adraft) adraft = { enabled: !!a.enabled, webhook_url: a.webhook_url || "", events: a.events || ["device.new"] };
  const asave = run(async () => { await api.post("/api/network/alerts", { ...adraft }); });
  const atest = run(async () => { await api.post("/api/network/alerts/test", { webhook_url: adraft.webhook_url }); }, t("n.alert.test.ok"));
  const field = (label, key, hint) => h("div", { class: "field" }, h("label", {}, label),
    h("input", { class: "input", type: "number", min: "0", step: "any", value: String(draft[key] ?? 0), oninput: (e) => { draft[key] = Math.max(0, +e.target.value || 0); } }), hint ? h("span", { class: "sub" }, hint) : null);
  const row = (title, sub, on, fn) => h("div", { class: "row-sw", style: { padding: "12px 0" } }, h("div", {}, h("b", {}, title), h("span", {}, sub)), sw(on, title, fn));

  const save = run(async () => { await post({ ...draft }); draft = null; });
  const st = (live.status && live.status.state) || "";
  const sp = d?.shaping, rebuilding = !!(sp && sp.available && !sp.applied), vpnOn = st === "on" || st === "connected" || st === "active";
  const capped = (d?.users || []).flatMap((u) => (u.devices || []).map((x) => ({ ...x, owner: u.name }))).filter((x) => x.limit_down_mbps || x.limit_up_mbps);
  const stChip = st ? chip(st === "connected" || st === "active" ? "ok" : st === "error" ? "danger" : "", vpnOn ? `${st} · ${t("n.share.v6chip")}` : st) : null;

  function leaseDialog() {
    const devs = (d?.users || []).flatMap((u) => (u.devices || []).map((x) => ({ ...x, owner: u.name })));
    const mac = h("input", { class: "input ltr", required: true, placeholder: t("n.lease.mac.ph"), list: "qm-macs", spellcheck: "false" });
    const list = h("datalist", { id: "qm-macs" }, devs.map((x) => h("option", { value: x.mac }, `${x.name || x.mac} · ${x.owner}`)));
    const ip = h("input", { class: "input ltr", required: true, placeholder: "192.168.2.50", spellcheck: "false" });
    const ip6 = h("input", { class: "input ltr", spellcheck: "false" }), host = h("input", { class: "input" });
    const f = (l, i) => h("div", { class: "field" }, h("label", {}, l), i);
    openDialog({ title: t("n.lease.title"), submitLabel: t("n.lease.save"),
      content: [f(t("n.lease.mac"), mac), list, h("div", { class: "form-row" }, f(t("n.lease.ip"), ip), f(t("n.lease.ip6"), ip6)), f(t("n.lease.host"), host)],
      onSubmit: async () => { await api.post("/api/network/static-leases", { mac: mac.value.trim(), ip: ip.value.trim(), ip6: ip6.value.trim(), hostname: host.value.trim() }); await load(ctx, true); toast(t("n.saved")); return true; } });
  }
  // One row per reserved IP (a device may hold several): delete only that IP.
  const delLease = (l) => h("button", { type: "button", class: "btn danger sm", onclick: async (ev) => {
    const key = `${l.mac}|${l.ip}`;
    if (armedDel !== key) { armedDel = key; ev.currentTarget.classList.add("armed"); ev.currentTarget.textContent = t("dr.confirm"); setTimeout(() => { if (armedDel === key) armedDel = null; }, 4000); return; }
    armedDel = null; await run(() => api.del(`/api/network/static-leases/${encodeURIComponent(l.mac)}?ip=${encodeURIComponent(l.ip)}`), t("dr.done"))();
  } }, icon("x", 15));
  const leaseCount = net.leases.reduce((m, l) => m.set(l.mac, (m.get(l.mac) || 0) + 1), new Map());


  const MAC = /^([0-9a-f]{2}[:-]){5}[0-9a-f]{2}$/i;
  const known = new Map((d?.users || []).flatMap((u) => (u.devices || []).map((x) => [String(x.mac).toLowerCase(), `${x.name || x.mac} · ${u.name}`])));
  const macCard = (kind) => {
    const list = net.macs[kind] || [];
    const input = h("input", { class: "input ltr", placeholder: t("n.lease.mac.ph"), list: "qm-macs2", spellcheck: "false", value: macDraft[kind], oninput: (e) => { macDraft[kind] = e.target.value; },
      onkeydown: (e) => { if (e.key === "Enter") { e.preventDefault(); add(); } } });
    const set = (next) => run(() => api.post("/api/mac-lists", { [kind]: next }), t("n.saved"))();
    const add = () => { const m = macDraft[kind].trim().toLowerCase().replace(/-/g, ":"); if (!MAC.test(m)) { toast(t("n.mac.bad"), "bad"); return; } macDraft[kind] = ""; if (!list.includes(m)) set([...list, m]); };
    return h("section", { class: "card c6" },
      h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("n." + kind)), h("span", { class: "sub" }, t("n." + kind + ".d")))),
      h("div", { style: { display: "flex", gap: "10px", "margin-bottom": "12px" } }, h("div", { class: "grow" }, input), h("button", { type: "button", class: "btn primary sm", style: { height: "40px" }, onclick: add }, icon("plus", 15), t("n.mac.add"))),
      list.length ? h("div", {}, list.map((m) => h("div", { class: "crow", style: { "grid-template-columns": "36px 1fr auto" } },
        h("span", { class: "d-ic" }, icon(kind === "allow" ? "check" : "ban", 16)),
        h("div", { class: "c-name" }, known.get(m) || iso(m), known.get(m) ? h("span", { class: "mono" }, iso(m)) : null),
        h("button", { type: "button", class: "btn danger sm", "aria-label": t("q.pack.del"), onclick: (ev) => { const k = kind + m; if (macArmed !== k) { macArmed = k; ev.currentTarget.classList.add("armed"); ev.currentTarget.textContent = t("dr.confirm"); setTimeout(() => { if (macArmed === k) { macArmed = ""; ctx.touch(); } }, 4000); return; } macArmed = ""; set(list.filter((x) => x !== m)); } }, macArmed === kind + m ? t("dr.confirm") : icon("x", 15)))))
        : h("div", { class: "empty" }, t("n.mac.none")));
  };

  const submitVoucher = async (event) => {
    event.preventDefault();
    if (voucherBusy) return;
    const quota = Number(voucherDraft.quota_gb);
    if (!Number.isFinite(quota) || quota <= 0) { toast(t("n.voucher.quota.bad"), "bad"); return; }
    const body = { quota_gb: quota, comment: voucherDraft.comment.trim() };
    if (voucherDraft.expires_at) {
      const expiresAt = Date.parse(voucherDraft.expires_at) / 1000;
      if (!Number.isFinite(expiresAt) || expiresAt <= Date.now() / 1000) { toast(t("n.voucher.expiry.bad"), "bad"); return; }
      body.expires_at = expiresAt;
    }
    voucherBusy = true; ctx.touch();
    try {
      await api.post("/api/guest/vouchers", body);
      voucherDraft = { quota_gb: 1, expires_at: "", comment: "" };
      await load(ctx, true);
      toast(t("n.voucher.created"));
    } catch (e) { toast(`${t("dr.failed")}: ${e.message}`, "bad"); }
    finally { voucherBusy = false; ctx.touch(); }
  };
  const revokeVoucher = async (voucher) => {
    if (voucherBusy) return;
    if (voucherArmed !== voucher.code) {
      voucherArmed = voucher.code; ctx.touch();
      setTimeout(() => { if (voucherArmed === voucher.code) { voucherArmed = ""; ctx.touch(); } }, 4000);
      return;
    }
    voucherArmed = ""; voucherBusy = true; ctx.touch();
    try {
      await api.post(`/api/guest/vouchers/${encodeURIComponent(voucher.code)}/revoke`, {});
      await load(ctx, true);
      toast(t("n.voucher.revoked"));
    } catch (e) { toast(`${t("dr.failed")}: ${e.message}`, "bad"); }
    finally { voucherBusy = false; ctx.touch(); }
  };
  const voucherStatusKey = (status) => `n.voucher.status.${status || "unused"}`;
  const voucherDate = (value) => value
    ? new Date(Number(value) * 1000).toLocaleString(
      document.documentElement.lang === "ar" ? "ar-EG" : "en-GB") : "—";
  const voucherDetail = (label, value, valueClass = "") => h("div", { class: "voucher-detail" },
    h("span", { class: "sub" }, label), h("span", { class: valueClass }, value));
  const voucherRows = net.vouchers.length ? net.vouchers.map((v) => h("div", { class: "crow voucher-row" },
    h("div", { class: "c-name voucher-code" }, h("code", { class: "mono", dir: "ltr" }, v.code), v.comment ? h("span", { class: "sub" }, v.comment) : null),
    voucherDetail(t("n.voucher.quota"), `${num(v.quota_gb, 2)} ${t("common.gb")}`),
    voucherDetail(t("n.voucher.status_label"), chip(v.status === "unused" ? "warn" : v.status === "used" ? "ok" : "danger", t(voucherStatusKey(v.status)))),
    voucherDetail(t("n.voucher.expiry_time"), v.expires_at ? voucherDate(v.expires_at) : t("n.voucher.no_expiry")),
    voucherDetail(t("n.voucher.redeemed_by"), v.used_mac || t("n.voucher.not_redeemed"), "mono"),
    voucherDetail(t("n.voucher.redeemed_at"), voucherDate(v.used_at)),
    h("button", { type: "button", class: "btn danger sm voucher-action", disabled: voucherBusy || v.status !== "unused", onclick: () => revokeVoucher(v) }, voucherArmed === v.code ? t("dr.confirm") : t("n.voucher.revoke"))))
    : h("div", { class: "empty" }, t("n.voucher.none"));
  const vouchersPanel = () => h("section", { class: "card c12" },
    h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("n.voucher.title")), h("span", { class: "sub" }, t("n.voucher.desc")))),
    h("form", { onsubmit: submitVoucher },
      h("div", { class: "form-row" },
        h("div", { class: "field" }, h("label", { for: "voucher-quota" }, t("n.voucher.quota")), h("input", { id: "voucher-quota", class: "input voucher-input", type: "number", min: "0.01", max: "100000", step: "0.01", required: true, value: String(voucherDraft.quota_gb), oninput: (e) => { voucherDraft.quota_gb = e.target.value; } })),
        h("div", { class: "field" }, h("label", { for: "voucher-expires" }, t("n.voucher.expires")), h("input", { id: "voucher-expires", class: "input voucher-input", type: "datetime-local", value: voucherDraft.expires_at, oninput: (e) => { voucherDraft.expires_at = e.target.value; } }))),
      h("div", { class: "form-row", style: { "margin-top": "12px" } },
        h("div", { class: "field" }, h("label", { for: "voucher-comment" }, t("n.voucher.comment")), h("input", { id: "voucher-comment", class: "input voucher-input", type: "text", maxlength: "200", value: voucherDraft.comment, oninput: (e) => { voucherDraft.comment = e.target.value; } })),
        h("div", { class: "fa", style: { "align-items": "end" } }, h("button", { type: "submit", class: "btn primary", disabled: voucherBusy }, voucherBusy ? t("n.voucher.working") : t("n.voucher.create"))))),
    h("div", { style: { "margin-top": "16px" } }, voucherRows));

  return h("div", { class: "page" }, h("div", { class: "grid" },
    h("section", { class: "card c7" },
      h("header", { class: "card-h" }, h("h3", {}, t("n.shape")), sw(c.enabled, t("n.enabled"), run(() => post({ enabled: !c.enabled })))),
      h("p", { class: "sub", style: { "margin-bottom": "14px" } }, t("n.shape.d")),
      // Speed caps (per person / device) only take effect with shaping ON and
      // a line speed set — say so when caps exist but cannot apply (#87).
      capped.length && sp && sp.idle_reason ? h("div", { class: "warnbox", style: { "margin-bottom": "14px" } }, t(sp.idle_reason === "off" ? "n.shape.idle.off" : "n.shape.idle.line")) : null,
      h("div", { class: "form-row" }, field(t("n.down"), "total_down_mbps"), field(t("n.up"), "total_up_mbps")),
      h("div", { class: "form-row", style: { "margin-top": "12px" } }, field(t("n.lan"), "lan_rate_mbps", t("n.lan.h")), field(t("n.vpnpct"), "vpn_pct", t("n.vpnpct.h"))),
      h("div", { class: "form-row", style: { "margin-top": "12px" } }, field(t("n.vpndown"), "vpn_down_mbps"), field(t("n.vpnup"), "vpn_up_mbps")),
      h("div", { class: "fa", style: { "margin-top": "18px" } }, h("button", { type: "button", class: "btn primary", onclick: save }, t("n.save")))),
    h("section", { class: "card c5" },
      h("header", { class: "card-h" }, h("h3", {}, t("nav.vpn")), stChip),
      row(t("n.share"), t("n.share.d"), vs.enabled, run(() => post({ vpn_share: !vs.enabled }))),
      // P0-4 (b): the share is IPv4-only — say so under the switch whenever
      // it is on, so "ON" is never read as "everything is hidden".
      vs.enabled ? h("div", { class: "warnbox" }, t("n.share.v6warn"), h("div", { style: { "margin-top": "4px" } }, t("n.share.v6warn.d"))) : null,
      vs.interface ? h("div", { class: "kv", style: { margin: "6px 0 10px" } }, h("div", {}, h("span", { class: "k" }, t("n.share.iface")), h("span", { class: "v mono" }, vs.interface))) : null,
      h("div", { style: { "border-top": "1px solid var(--line)" } }, row(t("n.rand"), t("n.rand.d"), c.decline_random_macs, run(() => post({ decline_random_macs: !c.decline_random_macs }))),
        !c.decline_random_macs ? h("button", { type: "button", class: "btn ghost sm", onclick: run(() => post({ decline_random_macs: true, decline_random_macs_existing: true })) }, t("n.rand.old")) : null)),
    h("section", { class: "card c12" },
      h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("n.status")), h("span", { class: "sub" }, t("n.status.d"))), chip(rebuilding ? "warn" : c.enabled ? "ok" : "", rebuilding ? t("n.st.applying") : c.enabled ? t("n.st.on") : t("n.st.off"))),
      h("div", { class: "kv" },
        h("div", {}, h("span", { class: "k" }, t("n.st.down")), h("span", { class: "v" }, c.total_down_mbps ? `${num(c.total_down_mbps, 0)} ${t("unit.mbps")}` : "—")),
        h("div", {}, h("span", { class: "k" }, t("n.st.up")), h("span", { class: "v" }, c.total_up_mbps ? `${num(c.total_up_mbps, 0)} ${t("unit.mbps")}` : "—")),
        h("div", {}, h("span", { class: "k" }, t("n.st.lan")), h("span", { class: "v" }, `${num(c.lan_rate_mbps || 1000, 0)} ${t("unit.mbps")}`)),
        // P0-4 (b): never a bare "On" — the short warning (which opens with
        // "IPv4 only") qualifies the state inline, with the tunnel iface.
        h("div", {}, h("span", { class: "k" }, t("n.st.vpn")), h("span", { class: "v" }, vpnOn ? `${t("n.st.on")} (${t("n.share.v6warn")}) · ${(live.status && live.status.interface) || vs.interface || ""}` : t("n.st.off"))),
        h("div", {}, h("span", { class: "k" }, t("n.st.caps")), h("span", { class: "v" }, num(capped.length, 0)))),
      capped.length ? h("div", { style: { "margin-top": "10px" } }, capped.slice(0, 30).map((x) => h("div", { class: "crow", style: { "grid-template-columns": "36px 1fr auto" } }, h("span", { class: "d-ic" }, icon("laptop", 16)), h("div", { class: "c-name" }, x.name || iso(x.mac), h("span", { class: "mono" }, x.owner)), h("span", { class: "sub" }, `↓${x.limit_down_mbps || "∞"} ↑${x.limit_up_mbps || "∞"}`)))) : h("div", { class: "empty", style: { "margin-top": "8px" } }, t("n.st.nocaps"))),
    h("section", { class: "card c12" },
      h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("n.guest")), h("span", { class: "sub" }, t("n.guest.d")))),
      h("div", { class: "grid", style: { "grid-template-columns": "repeat(auto-fit,minmax(280px,1fr))", gap: "0 28px" } },
        h("div", {}, row(t("n.stopnew"), t("n.stopnew.d"), !!g.stop_new, run(() => gpost({ stop_new: !g.stop_new }))),
          h("div", { style: { "border-top": "1px solid var(--line)" } }, row(t("n.guestmode"), t("n.guestmode.d"), !!g.enabled, run(() => gpost({ enabled: !g.enabled }))))),
        h("div", {}, h("div", { class: "form-row" }, gfield(t("n.guest.quota"), "quota_gb"), gfield(t("n.guest.speed"), "speed_limit_mbps", t("n.guest.speed.h"))),
          h("div", { class: "form-row", style: { "margin-top": "12px" } }, gfield(t("n.guest.max"), "limit", t("n.guest.max.h"))),
          h("div", { class: "fa", style: { "margin-top": "14px" } }, h("button", { type: "button", class: "btn primary", onclick: gsave }, t("n.save")))))),
    u ? h("section", { class: "card c12" },
      h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("n.up.title")), h("span", { class: "sub" }, t("n.up.d"))), chip(u.enabled ? (ust.active === "backup" ? "warn" : "ok") : "", u.enabled ? (ust.active === "backup" ? t("n.up.on_backup") : t("n.up.on_primary")) : t("n.st.off"))),
      h("div", { class: "warnbox", style: { "margin-bottom": "14px" } }, t("n.up.note")),
      ust.error ? h("div", { class: "warnbox", style: { "margin-bottom": "14px" } }, ust.error) : null,
      row(t("n.up.enable"), t("n.up.enable.d"), udraft.enabled, () => { udraft.enabled = !udraft.enabled; ctx.touch(); }),
      h("div", { class: "form-row", style: { "margin-top": "12px" } }, usel(t("n.up.backup"), "backup_interface", t("n.up.backup.h")), ufield(t("n.up.gw"), "backup_gateway", "text", t("n.up.gw.h")), usel(t("n.up.primary"), "primary_interface", t("n.up.primary.h"))),
      h("div", { class: "form-row", style: { "margin-top": "12px" } }, ufield(t("n.up.hosts"), "check_hosts", "text", t("n.up.hosts.h")), ufield(t("n.up.interval"), "interval_s", "number"), ufield(t("n.up.fails"), "fail_count", "number"), ufield(t("n.up.delay"), "failback_delay_s", "number", t("n.up.delay.h"))),
      h("div", { style: { "margin-top": "12px", "border-top": "1px solid var(--line)" } }, row(t("n.up.policy"), t("n.up.policy.d"), udraft.policy_routing, () => { udraft.policy_routing = !udraft.policy_routing; ctx.touch(); })),
      u.enabled ? h("div", { class: "kv", style: { margin: "12px 0 0" } }, line(t("n.up.primary.l"), ust.primary || {}), line(t("n.up.backup.l"), ust.backup || {}),
        h("div", {}, h("span", { class: "k" }, t("n.up.last")), h("span", { class: "v" }, ust.last_event ? `${ust.last_change ? iso(ust.last_change) + " · " : ""}${ust.last_event}` : "—"))) : null,
      h("div", { class: "fa", style: { "margin-top": "14px" } }, h("button", { type: "button", class: "btn primary", onclick: usave }, t("n.save")))) : null,
    v ? h("section", { class: "card c12" },
      h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("n.vlan")), h("span", { class: "sub" }, t("n.vlan.d"))), chip(v.enabled ? (v.error ? "warn" : "ok") : "", v.enabled ? (v.error ? t("n.vlan.err") : t("n.st.on")) : t("n.st.off"))),
      h("div", { class: "warnbox", style: { "margin-bottom": "14px" } }, t("n.vlan.hw")),
      v.error ? h("div", { class: "warnbox", style: { "margin-bottom": "14px" } }, v.error) : null,
      row(t("n.vlan.on"), t("n.vlan.on.d"), vdraft.enabled, () => { vdraft.enabled = !vdraft.enabled; ctx.touch(); }),
      h("div", { class: "form-row", style: { "margin-top": "12px" } }, vfield(t("n.vlan.id"), "vlan_id", "number"), vfield(t("n.vlan.gw"), "gateway_ip", "text"), vfield(t("n.vlan.prefix"), "prefix", "number")),
      h("div", { class: "form-row", style: { "margin-top": "12px" } }, vfield(t("n.vlan.start"), "pool_start", "text", t("n.vlan.pool.h")), vfield(t("n.vlan.end"), "pool_end", "text")),
      v.enabled ? h("div", { class: "kv", style: { margin: "12px 0 0" } }, h("div", {}, h("span", { class: "k" }, t("n.vlan.subnet")), h("span", { class: "v mono" }, v.subnet)), h("div", {}, h("span", { class: "k" }, t("n.vlan.devs")), h("span", { class: "v" }, num(v.devices || 0, 0)))) : null,
      h("div", { class: "fa", style: { "margin-top": "14px" } }, h("button", { type: "button", class: "btn primary", onclick: vsave }, t("n.save")))) : null,
    dn ? h("section", { class: "card c12" },
      h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("n.dns")), h("span", { class: "sub" }, t("n.dns.d"))), chip(dn.mode === "external" ? "warn" : "ok", dn.mode === "external" ? t("n.dns.external") : t("n.dns.builtin"))),
      dn.error ? h("div", { class: "warnbox", style: { "margin-bottom": "14px" } }, dn.error) : null,
      row(t("n.dns.on"), t("n.dns.on.d"), ddraft.mode === "external", () => { ddraft.mode = ddraft.mode === "external" ? "builtin" : "external"; ctx.touch(); }),
      ddraft.mode === "external" ? h("div", { class: "warnbox", style: { margin: "12px 0" } }, t("n.dns.warn")) : null,
      h("div", { class: "form-row", style: { "margin-top": "12px" } }, dfield(t("n.dns.primary"), "primary", t("n.dns.primary.h")), dfield(t("n.dns.secondary"), "secondary", t("n.dns.secondary.h"))),
      h("div", { class: "form-row", style: { "margin-top": "12px" } }, dfield(t("n.dns.v6"), "ipv6_servers", t("n.dns.v6.h"))),
      row(t("n.dns.v6adv"), t("n.dns.v6adv.d"), ddraft.ipv6_advertise, () => { ddraft.ipv6_advertise = !ddraft.ipv6_advertise; ctx.touch(); }),
      h("div", { class: "fa", style: { "margin-top": "14px" } }, h("button", { type: "button", class: "btn primary", onclick: dsave }, t("n.save")))) : null,
    a ? h("section", { class: "card c12" },
      h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("n.alert.title")), h("span", { class: "sub" }, t("n.alert.d"))), chip(a.enabled ? "ok" : "", a.enabled ? t("n.st.on") : t("n.st.off"))),
      h("div", { class: "warnbox", style: { "margin-bottom": "14px" } }, t("n.alert.note")),
      row(t("n.alert.on"), t("n.alert.on.d"), adraft.enabled, () => { adraft.enabled = !adraft.enabled; ctx.touch(); }),
      h("div", { class: "field", style: { "margin-top": "12px" } }, h("label", {}, t("n.alert.url")),
        h("input", { class: "input ltr", type: "url", spellcheck: "false", autocomplete: "off", value: adraft.webhook_url, oninput: (e) => { adraft.webhook_url = e.target.value.trim(); } }),
        h("span", { class: "sub" }, t("n.alert.url.h"))),
      h("div", { class: "fa", style: { "margin-top": "14px" } },
        h("button", { type: "button", class: "btn ghost", onclick: atest }, t("n.alert.test")),
        h("button", { type: "button", class: "btn primary", onclick: asave }, t("n.save")))) : null,
    vouchersPanel(), macCard("allow"), macCard("deny"), h("datalist", { id: "qm-macs2" }, [...known].map(([m, n]) => h("option", { value: m }, n))),
    h("section", { class: "card c12" },
      h("header", { class: "card-h" }, h("div", {}, h("h3", {}, t("n.leases")), h("span", { class: "sub" }, t("n.leases.d"))), h("button", { type: "button", class: "btn primary sm", onclick: leaseDialog }, icon("plus", 15), t("n.leases.new"))),
      net.leases.length ? h("div", {}, net.leases.map((l) => h("div", { class: "crow", style: { "grid-template-columns": "36px minmax(140px,1fr) minmax(160px,1.2fr) auto" } },
        h("span", { class: "d-ic" }, icon("network", 16)),
        h("div", { class: "c-name" }, l.device_name || l.hostname || iso(l.mac), h("span", { class: "mono" }, iso(l.mac))),
        h("div", { class: "c-name" }, h("span", { class: "mono", style: { color: "var(--text)" } }, iso(l.ip), leaseCount.get(l.mac) > 1 ? h("span", { style: { "margin-inline-start": "8px" } }, chip(l.primary ? "ok" : "", t(l.primary ? "n.lease.primary" : "n.lease.extra"))) : null), l.ip6 ? h("span", { class: "mono" }, iso(l.ip6)) : null), delLease(l))))
        : h("div", { class: "empty" }, t("n.leases.none")))));
}

// What the update guard decided about the last update, in plain words.
// Shared by the Software updates tab and the banner above every page.
import { h } from "../core/dom.js";
import { t } from "../core/i18n.js";
import { api } from "../core/api.js";

const fill = (txt, v) => Object.entries(v).reduce((s, [k, x]) => s.split("{" + k + "}").join(x), txt);

// {kind: ok|warn|danger, text, extra} or null when there is nothing to say
export function updateResult(u) {
  const r = u && u.last_result;
  if (!r || !r.status) return null;
  const why = t("upd.reason." + r.reason) !== "upd.reason." + r.reason ? t("upd.reason." + r.reason) : (r.reason || "");
  const v = { to: r.to || "?", from: r.from || "?", reason: why };
  if (r.status === "ok") return { kind: "info", text: fill(t("upd.res.ok"), v), at: r.at, acked: r.acked };
  if (r.status === "rolled_back") {
    const extra = r.internet_after === "no" ? t("upd.res.netstill") : "";
    return { kind: "warn", text: fill(t("upd.res.rolled"), v), extra, at: r.at, acked: r.acked };
  }
  return { kind: "danger", text: fill(t("upd.res.failed"), v), extra: t("upd.res.failed.how"), at: r.at, acked: r.acked };
}

// banner above the page: only for a rollback / failed rollback, until dismissed
export function updateBanner(ctx) {
  const u = ctx.dashboard && ctx.dashboard.update;
  const res = updateResult(u);
  if (!res || res.kind === "info" || res.acked) return null;
  // The System > Updates tab shows the same notice in its own card: do not stack two.
  if (String(location.hash).startsWith("#/system")) return null;
  const dismiss = async () => { try { await api.post("/api/updates/ack"); } catch { /* ignore */ } location.hash = "#/system"; ctx.refresh && ctx.refresh(); };
  return h("div", { class: "banner " + res.kind, role: "alert" },
    h("b", {}, t("upd.res.title") + " "), res.text, res.extra ? h("div", {}, res.extra) : null,
    h("div", { class: "fa", style: { "margin-top": "8px" } },
      h("button", { type: "button", class: "btn sm", onclick: dismiss }, t("upd.res.dismiss"))));
}

// the "what will happen" text shown before installing
export function preUpdateBody(u) {
  const v = { to: u.latest_version || "?", from: u.current_version || "?" };
  const items = [t("upd.pre.1"), t("upd.pre.2"), fill(t("upd.pre.3"), v)];
  const nodes = [h("p", { class: "sub" }, fill(t("upd.pre.lead"), v)), h("ul", { class: "upd-pre" }, ...items.map((x) => h("li", {}, x)))];
  if (u.blocked_version && u.blocked_version === u.latest_version) nodes.push(h("p", { class: "banner warn" }, fill(t("upd.pre.blocked"), v)));
  if (u.safe_update === false) nodes.push(h("p", { class: "banner warn" }, t("upd.pre.noguard")));
  return nodes;
}

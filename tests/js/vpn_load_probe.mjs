// Drives web/js/core/vpn.js with a fake fetch; prints one JSON line per step.
// usage: node vpn_load_probe.mjs <repo root>
let fail = true;
globalThis.fetch = async () => {
  if (fail) throw new TypeError("fetch failed");
  return { ok: true, status: 200, headers: { get: () => null }, json: async () => [{ id: 1, name: "a" }] };
};
const v = await import(process.argv[2] + "/web/js/core/vpn.js");
const snap = () => console.log(JSON.stringify({ ok: v.vpn.nodesOk, n: v.vpn.nodes.length, err: v.vpn.nodesErr, loaded: v.vpn.loaded }));
await v.loadAll(); snap();
fail = false; await v.loadNodes(); snap();
fail = true; await v.loadNodes().catch(() => {}); snap();

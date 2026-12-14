"""Guest VLAN (issue #113): validation, rendered rules, idempotent apply, API."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from quota import db as _db
from quota import guest_vlan as gv
from quota.engine import SnapshotHolder
from quota.service import QuotaService


def _cfg(**kw):
    base = {"enabled": True, "vlan_id": 20, "gateway_ip": "10.255.1.1", "prefix": 24}
    base.update(kw)
    return gv.normalize(base, ["192.168.2.0/24"])


def test_defaults_and_pool():
    c = _cfg()
    assert gv.subnet_of(c) == "10.255.1.0/24"
    assert c["pool_start"] == "10.255.1.50" and c["pool_end"] == "10.255.1.250"
    assert not gv.normalize({})["enabled"]          # off unless asked


@pytest.mark.parametrize("bad", [
    {"vlan_id": 1}, {"vlan_id": 4095}, {"vlan_id": "x"}, {"prefix": 8},
    {"prefix": 31}, {"gateway_ip": "8.8.8.8"}, {"gateway_ip": "nope"},
    {"gateway_ip": "10.255.1.0"}, {"gateway_ip": "192.168.2.9"},
    {"pool_start": "10.255.2.5", "pool_end": "10.255.2.9"},
    {"pool_start": "10.255.1.9", "pool_end": "10.255.1.5"},
    {"pool_start": "10.255.1.1", "pool_end": "10.255.1.9"},
])
def test_invalid_configs_rejected(bad):
    with pytest.raises(ValueError):
        _cfg(**bad)


def test_ruleset_isolates_guest():
    r = gv.nft_ruleset(_cfg(), 8080)
    assert 'iifname "qvlan20" ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16 } counter drop' in r
    assert 'oifname "qvlan20" ct state new counter drop' in r
    assert 'iifname "qvlan20" meta nfproto ipv6 counter drop' in r
    assert "tcp dport { 53, 8080 } accept" in r and "udp dport { 53, 67 } accept" in r
    assert 'ip saddr 10.255.1.0/24 oifname != "qvlan20" masquerade' in r
    assert r.startswith("table inet quota_guest_vlan\ndelete table")


def test_dnsmasq_fragment_is_minimal():
    f = gv.dnsmasq_fragment(_cfg())
    assert "interface=qvlan20" in f
    assert "dhcp-range=set:guestvlan,10.255.1.50,10.255.1.250,255.255.255.0,2h" in f
    assert "option:router,10.255.1.1" in f and "option:dns-server,10.255.1.1" in f


class FakeHost:
    """Records commands; models the VLAN links, nft table and dnsmasq state."""

    def __init__(self, dnsmasq_ok=True):
        self.cmds, self.links, self.table, self.dnsmasq_ok = [], {}, False, dnsmasq_ok
        self.up = set()                 # links currently up
        self.nft_ok = True              # False: `nft -f` is rejected
        self.del_ok = True              # False: `ip link del` fails
        self.addrs = {}                 # link -> "gw/prefix"
        self.parents = {}               # link -> parent card

    def __call__(self, argv):
        self.cmds.append(argv)
        if argv[:4] == ["ip", "-d", "-o", "link"]:
            name = argv[-1]
            vid = self.links.get(name)
            if not vid:
                return 1, ""
            flags = "BROADCAST,MULTICAST" + (",UP,LOWER_UP" if name in self.up else "")
            return 0, (f"3: {name}@{self.parents.get(name, 'eth0')}: <{flags}> mtu 1500 "
                       f"\\ vlan protocol 802.1Q id {vid}")
        if argv[:4] == ["ip", "-o", "-4", "addr"]:
            name = argv[-1]
            return 0, f"3: {name} inet {self.addrs[name]} scope global {name}" if name in self.addrs else ""
        if argv[:3] == ["ip", "addr", "flush"]:
            self.addrs.pop(argv[-1], None)
        if argv[:3] == ["ip", "addr", "add"]:
            self.addrs[argv[-1]] = argv[3]
        if argv[:4] == ["ip", "-o", "link", "show"]:
            return 0, "\n".join(
                f"{i + 3}: {name}@eth0: <BROADCAST,MULTICAST> mtu 1500"
                for i, name in enumerate(sorted(self.links)))
        if argv[:3] == ["ip", "link", "add"]:
            self.links[argv[argv.index("name") + 1]] = int(argv[-1])
            self.parents[argv[argv.index("name") + 1]] = argv[argv.index("link", 2) + 1]
        if argv[:3] == ["ip", "link", "del"]:
            if not self.del_ok:
                return 1, "RTNETLINK answers: Operation not permitted"
            self.links.pop(argv[3], None)
            self.up.discard(argv[3])
        if argv[:3] == ["ip", "link", "set"]:
            if argv[-1] == "up":
                self.up.add(argv[3])
            elif argv[-1] == "down":
                self.up.discard(argv[3])
        if argv[:2] == ["nft", "-f"]:
            if not self.nft_ok:
                return 1, "Error: syntax error, unexpected junk"
            self.table = True
        if argv[:3] == ["nft", "delete", "table"]:
            self.table = False
        if argv[:3] == ["nft", "list", "table"]:
            return (0, "") if self.table else (1, "")
        if argv[:2] == ["systemctl", "is-active"]:
            return (0, "") if self.dnsmasq_ok else (3, "")
        return 0, ""

    def count(self, prefix):
        return sum(1 for c in self.cmds if c[:len(prefix)] == prefix)


def _mgr(tmp_path, host):
    return gv.GuestVlan(run=host, dnsmasq_path=tmp_path / "g.conf", nft_path=tmp_path / "g.nft")


def test_apply_then_noop_then_remove(tmp_path):
    host, cfg = FakeHost(), _cfg()
    m = _mgr(tmp_path, host)
    assert m.apply(cfg, "eth0", 8080)
    assert host.links == {"qvlan20": 20} and host.table
    assert (tmp_path / "g.conf").exists() and (tmp_path / "g.nft").exists()
    assert host.count(["systemctl", "restart", "dnsmasq"]) == 1
    host.cmds.clear()
    assert m.apply(cfg, "eth0", 8080)               # healthy second run: nothing changes
    assert host.count(["nft", "-f"]) == 0 and host.count(["ip", "addr"]) == 0
    assert host.count(["systemctl", "restart", "dnsmasq"]) == 0
    assert m.apply({**cfg, "enabled": False}, "eth0", 8080)   # disable = clean removal
    assert not host.links and not host.table and not (tmp_path / "g.conf").exists()
    host.cmds.clear()
    assert m.apply({**cfg, "enabled": False}, "eth0", 8080)   # and stays a no-op
    assert host.cmds == []


def test_disabled_gateway_touches_nothing(tmp_path):
    host = FakeHost()
    assert _mgr(tmp_path, host).apply(gv.normalize({}), "eth0", 8080)
    assert host.count(["ip", "link", "add"]) == 0 and host.count(["nft", "-f"]) == 0
    assert host.count(["systemctl", "restart", "dnsmasq"]) == 0


def test_rolls_back_when_dnsmasq_will_not_start(tmp_path):
    host = FakeHost(dnsmasq_ok=False)
    m = _mgr(tmp_path, host)
    assert not m.apply(_cfg(), "eth0", 8080)
    assert not (tmp_path / "g.conf").exists()       # household DHCP/DNS kept (rule 5)
    assert "rolled back" in m.last_error


def test_vlan_id_change_removes_old_link(tmp_path):
    host = FakeHost()
    m = _mgr(tmp_path, host)
    assert m.apply(_cfg(), "eth0", 8080)
    assert m.apply(_cfg(vlan_id=30), "eth0", 8080)
    # the old interface must be gone, not left up without isolation (#126)
    assert host.links == {"qvlan30": 30} and host.up == {"qvlan30"}


def test_apply_removes_stale_guest_link(tmp_path):
    host = FakeHost()
    m = _mgr(tmp_path, host)
    assert m.apply(_cfg(), "eth0", 8080)
    host.links["qvlan99"] = 99            # leftover from an earlier config
    host.up.add("qvlan99")
    assert m.apply(_cfg(), "eth0", 8080)  # same config still self-heals
    assert host.links == {"qvlan20": 20} and host.up == {"qvlan20"}


def test_remove_cleans_all_guest_links(tmp_path):
    host = FakeHost()
    host.links = {"qvlan20": 20, "qvlan30": 30}   # leaked pair, config says off
    host.up = {"qvlan20", "qvlan30"}
    host.table = True
    m = _mgr(tmp_path, host)
    assert m.apply(gv.normalize({}), "eth0", 8080)
    assert not host.links and not host.up and not host.table


def test_remove_failure_keeps_isolation_and_retries(tmp_path):
    host = FakeHost()
    m = _mgr(tmp_path, host)
    assert m.apply(_cfg(), "eth0", 8080)
    host.del_ok = False
    assert not m.apply({**_cfg(), "enabled": False}, "eth0", 8080)
    # link stranded => its firewall table must still be there, not "clean"
    assert host.links == {"qvlan20": 20} and host.table and m.last_error
    host.del_ok = True
    assert m.apply({**_cfg(), "enabled": False}, "eth0", 8080)   # retry works
    assert not host.links and not host.table


def test_nft_failure_leaves_no_up_interface(tmp_path):
    host = FakeHost()
    host.nft_ok = False
    m = _mgr(tmp_path, host)
    assert not m.apply(_cfg(), "eth0", 8080)
    assert not host.up and not host.links     # firewall first, link never came up
    host.nft_ok = True
    assert m.apply(_cfg(), "eth0", 8080)      # and the retry succeeds
    assert host.links == {"qvlan20": 20} and host.up == {"qvlan20"} and host.table


def test_unknown_parent_is_an_error_not_a_crash(tmp_path):
    m = _mgr(tmp_path, FakeHost())
    assert not m.apply(_cfg(), "", 8080)
    assert m.last_error


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_api_round_trip_and_device_membership(tmp_path):
    database = _db.Database(tmp_path / "vlan.db")
    service = QuotaService(database, timezone="Africa/Cairo")
    _run(database.connect())
    calls = []

    async def sync():
        calls.append(1)
        return {"ok": True, "error": ""}

    app = create_app(database, service, SnapshotHolder(), guest_vlan_sync=sync,
                     lan_networks_getter=lambda: ["192.168.2.0/24"])
    with TestClient(app) as c:
        assert c.get("/api/network/guest-vlan").status_code == 401
        c.post("/api/login", json={"password": "admin"})
        r = c.get("/api/network/guest-vlan")
        assert r.status_code == 200 and r.json()["enabled"] is False
        r = c.post("/api/network/guest-vlan", json={"enabled": True, "vlan_id": 20,
                   "gateway_ip": "10.255.1.1", "prefix": 24})
        assert r.status_code == 200, r.text
        assert r.json()["subnet"] == "10.255.1.0/24" and calls
        bad = c.post("/api/network/guest-vlan", json={"enabled": True, "vlan_id": 20,
                     "gateway_ip": "192.168.2.1", "prefix": 24})
        assert bad.status_code == 400 and "overlaps" in bad.text
        assert c.get("/api/network/guest-vlan").json()["gateway_ip"] == "10.255.1.1"
    _run(database.close())


def test_ruleset_forces_guest_dns_and_blocks_more_ranges():
    r = gv.nft_ruleset(_cfg(), 8080)
    assert "type nat hook prerouting" in r
    assert 'iifname "qvlan20" ip daddr != 10.255.1.1 udp dport 53 dnat ip to 10.255.1.1:53' in r
    assert 'iifname "qvlan20" ip daddr != 10.255.1.1 tcp dport 53 dnat ip to 10.255.1.1:53' in r
    for net in ("100.64.0.0/10", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4"):
        assert net in r


def test_ruleset_opens_the_https_portal_port_only_when_there_is_one():
    assert "tcp dport { 53, 8080 } accept" in gv.nft_ruleset(_cfg(), 8080)
    assert "tcp dport { 53, 8080 } accept" in gv.nft_ruleset(_cfg(), 8080, 8080)
    assert "tcp dport { 53, 8080, 8081 } accept" in gv.nft_ruleset(_cfg(), 8080, 8081)


def test_portal_port_reaches_the_ruleset(tmp_path):
    host = FakeHost()
    m = _mgr(tmp_path, host)
    assert m.apply(_cfg(), "eth0", 8080, 8081)
    assert "8081" in (tmp_path / "g.nft").read_text()


def test_missing_address_or_down_link_is_repaired(tmp_path):
    host = FakeHost()
    m = _mgr(tmp_path, host)
    assert m.apply(_cfg(), "eth0", 8080)
    host.addrs.clear()                       # address lost
    assert m.apply(_cfg(), "eth0", 8080) and host.addrs == {"qvlan20": "10.255.1.1/24"}
    host.up.clear()                          # link went down
    assert m.apply(_cfg(), "eth0", 8080) and host.up == {"qvlan20"}


def test_link_on_the_wrong_lan_card_is_rebuilt(tmp_path):
    host = FakeHost()
    m = _mgr(tmp_path, host)
    assert m.apply(_cfg(), "eth0", 8080)
    host.parents["qvlan20"] = "eth5"
    assert m.apply(_cfg(), "eth0", 8080)
    assert host.parents["qvlan20"] == "eth0" and host.table


def test_dnsmasq_failure_is_not_retried_every_tick(tmp_path, monkeypatch):
    host = FakeHost(dnsmasq_ok=False)
    m = _mgr(tmp_path, host)
    assert not m.apply(_cfg(), "eth0", 8080)
    restarts = host.count(["systemctl", "restart", "dnsmasq"])
    for _ in range(5):                        # following ticks: no more restarts
        assert not m.apply(_cfg(), "eth0", 8080)
    assert host.count(["systemctl", "restart", "dnsmasq"]) == restarts
    host.dnsmasq_ok = True                    # a changed config retries at once
    assert m.apply(_cfg(vlan_id=21), "eth0", 8080)
    # and the same config retries after the wait
    host2 = FakeHost(dnsmasq_ok=False)
    m2 = _mgr(tmp_path, host2)
    assert not m2.apply(_cfg(), "eth0", 8080)
    host2.dnsmasq_ok = True
    m2._dns_retry_at = 0.0
    assert m2.apply(_cfg(), "eth0", 8080)

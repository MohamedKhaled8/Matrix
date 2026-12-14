"""External DNS / DHCP-only mode (issue #125)."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from quota import db as _db
from quota import dns_mode as dm
from quota import guest_vlan as gv
from quota.dns_rules import DnsRuleManager
from quota.engine import SnapshotHolder
from quota.ipv6_setup import dnsmasq_fragment as ipv6_fragment
from quota.service import QuotaService

GW = "192.168.2.1"
GATEWAY_CONF = (
    "# Netrex gateway\n"
    "interface=eth0\n"
    "bind-interfaces\n"
    "dhcp-range=192.168.2.100,192.168.2.200,255.255.255.0,24h\n"
    "dhcp-option=3,192.168.2.1\n"
    "dhcp-option=6,192.168.2.1          # DNS = the quota laptop\n"
    "dhcp-option=tag:qmdev7,option:dns-server,1.1.1.1\n"
    "no-resolv\n"
    "server=8.8.8.8\n"
)


def _ext(**kw):
    base = {"mode": "external", "primary": "192.168.2.2"}
    base.update(kw)
    return dm.normalize(base)


# -- normalize / warnings ------------------------------------------------------

def test_defaults_are_builtin():
    cfg = dm.normalize({})
    assert cfg == {"mode": "builtin", "primary": "", "secondary": "",
                   "ipv6_servers": [], "ipv6_advertise": True}
    assert dm.fragment(cfg) == ""


def test_external_requires_primary_secondary_optional():
    with pytest.raises(ValueError, match="external DNS"):
        dm.normalize({"mode": "external"})
    cfg = _ext()
    assert dm.external_servers(cfg) == ["192.168.2.2"]     # no secondary forced
    cfg = _ext(secondary="192.168.2.3")
    assert dm.external_servers(cfg) == ["192.168.2.2", "192.168.2.3"]
    assert _ext(secondary="192.168.2.2")["secondary"] == ""  # duplicate dropped


@pytest.mark.parametrize("bad", [
    {"mode": "sideways"},
    {"mode": "external", "primary": "not-an-ip"},
    {"mode": "external", "primary": "fd00::2"},            # v6 in the v4 field
    {"mode": "external", "primary": "192.168.2.2", "secondary": "999.1.1.1"},
    {"mode": "external", "primary": "192.168.2.2", "ipv6_servers": ["192.168.2.2"]},
    {"mode": "external", "primary": "192.168.2.2", "ipv6_servers": ["junk"]},
])
def test_invalid_configs_rejected(bad):
    with pytest.raises(ValueError):
        dm.normalize(bad)


def test_ipv6_servers_parsed_and_deduped():
    cfg = _ext(ipv6_servers="fd00::53, fd00::53 2606:4700:4700::1111")
    assert cfg["ipv6_servers"] == ["fd00::53", "2606:4700:4700::1111"]


def test_warnings_pool_and_gateway():
    cfg = _ext(primary="192.168.2.150")
    warns = dm.warnings(cfg, gateway_ip=GW, pool_start="192.168.2.100",
                        pool_end="192.168.2.200")
    assert len(warns) == 1 and "DHCP pool" in warns[0]
    warns = dm.warnings(_ext(primary=GW), gateway_ip=GW)
    assert len(warns) == 1 and "gateway itself" in warns[0]
    assert dm.warnings(dm.normalize({}), gateway_ip=GW) == []


# -- fragments -----------------------------------------------------------------

def test_fragment_external_only():
    frag = dm.fragment(_ext(secondary="192.168.2.3"))
    assert "port=0\n" in frag
    assert "dhcp-option=6,192.168.2.2,192.168.2.3\n" in frag
    assert GW not in frag


def test_patch_gateway_conf_both_modes():
    ext = dm.patch_gateway_conf(GATEWAY_CONF, _ext(), GW)
    assert "dhcp-option=6,192.168.2.1" not in ext          # gateway not advertised
    assert "tag:qmdev7,option:dns-server,1.1.1.1" in ext   # tagged lines untouched
    back = dm.patch_gateway_conf(ext, dm.normalize({}), GW)
    assert back.count("dhcp-option=6,192.168.2.1") == 1
    # built-in patch of today's file is a no-op apart from the comment
    same = dm.patch_gateway_conf(GATEWAY_CONF, dm.normalize({}), GW)
    assert same.count("dhcp-option=6,") == 1 and "server=8.8.8.8" in same


def test_ipv6_fragment_dns_variants():
    prefix, gw6 = "fd00:da7a:2::/64", "fd00:da7a:2::1"
    assert "option6:dns-server,[fd00:da7a:2::1]" in ipv6_fragment(prefix, gw6)
    ext = ipv6_fragment(prefix, gw6, dns_servers=["fd00::53"])
    assert "option6:dns-server,[fd00::53]" in ext and f"[{gw6}]" not in ext
    none = ipv6_fragment(prefix, gw6, dns_servers=[])
    assert "option6" not in none
    assert "enable-ra" in none and "slaac" in none          # RA/SLAAC untouched
    assert dm.ipv6_dns_servers(_ext(), gw6) == []
    assert dm.ipv6_dns_servers(_ext(ipv6_servers=["fd00::53"]), gw6) == ["fd00::53"]
    assert dm.ipv6_dns_servers(_ext(ipv6_advertise=False,
                                    ipv6_servers=["fd00::53"]), gw6) == []
    assert dm.ipv6_dns_servers(dm.normalize({}), gw6) == [gw6]
    assert dm.ipv6_dns_servers(dm.normalize({"ipv6_advertise": False}), gw6) == []


def test_guest_vlan_follows_external_dns():
    cfg = gv.normalize({"enabled": True, "vlan_id": 20,
                        "gateway_ip": "10.255.1.1", "prefix": 24},
                       ["192.168.2.0/24"])
    assert "option:dns-server,10.255.1.1" in gv.dnsmasq_fragment(cfg)
    frag = gv.dnsmasq_fragment(cfg, ["192.168.2.2"])
    assert "option:dns-server,192.168.2.2" in frag
    rules = gv.nft_ruleset(cfg, 8080, dns_servers=["192.168.2.2"])
    # the RFC1918 resolver is reachable on :53 only, before the isolation drop
    assert 'iifname "qvlan20" ip daddr 192.168.2.2 udp dport 53 accept' in rules
    assert rules.index("daddr 192.168.2.2 udp") < rules.index("counter drop\n  }\n  chain dns_redirect")
    assert "192.168.2.2" not in gv.nft_ruleset(cfg, 8080)


# -- redirects -----------------------------------------------------------------

class FakeNft:
    """Models `inet quota_nat prerouting` with handles."""

    def __init__(self, rules=None):
        self._by_handle = {i + 1: r for i, r in enumerate(rules or [])}
        self._next = len(self._by_handle) + 1
        self.cmds = []

    @property
    def rules(self):
        return [self._by_handle[h] for h in sorted(self._by_handle)]

    def __call__(self, argv):
        self.cmds.append(argv)
        if argv[:4] == ["nft", "-a", "list", "chain"]:
            return 0, "\n".join(f"\t\t{r} # handle {h}"
                                for h, r in sorted(self._by_handle.items()))
        if argv[:3] == ["nft", "delete", "rule"]:
            del self._by_handle[int(argv[-1])]
            return 0, ""
        if argv[:3] == ["nft", "add", "rule"]:
            self._by_handle[self._next] = argv[-1]
            self._next += 1
            return 0, ""
        return 0, ""


REDIRECTS = [
    "ip saddr 192.168.2.0/24 udp dport 53 redirect to :53",
    "ip saddr 192.168.2.0/24 tcp dport 53 redirect to :53",
    "ip6 saddr fd00:da7a:2::/64 udp dport 53 redirect to :53",
    "ip6 saddr fd00:da7a:2::/64 tcp dport 53 redirect to :53",
    "ip daddr 192.168.2.1 tcp dport 80 redirect to :8080",
]


def test_redirects_removed_in_external_restored_in_builtin():
    nft = FakeNft(REDIRECTS)
    assert dm.sync_redirects(nft, external=True,
                             client_subnet="192.168.2.0/24",
                             ipv6_prefix="fd00:da7a:2::/64")
    assert nft.rules == ["ip daddr 192.168.2.1 tcp dport 80 redirect to :8080"]
    assert dm.sync_redirects(nft, external=False,
                             client_subnet="192.168.2.0/24",
                             ipv6_prefix="fd00:da7a:2::/64")
    assert sorted(nft.rules) == sorted(REDIRECTS)
    # idempotent both ways
    assert dm.sync_redirects(nft, external=False,
                             client_subnet="192.168.2.0/24",
                             ipv6_prefix="fd00:da7a:2::/64")
    assert sorted(nft.rules) == sorted(REDIRECTS)


def test_redirects_missing_chain_left_alone():
    assert dm.sync_redirects(lambda argv: (1, "No such file"), external=True)


# -- applier -------------------------------------------------------------------

class FakeHost(FakeNft):
    def __init__(self, dnsmasq_ok=True):
        super().__init__(REDIRECTS)
        self.dnsmasq_ok = dnsmasq_ok
        self.restarts = 0

    def __call__(self, argv):
        if argv[:2] == ["systemctl", "restart"]:
            self.restarts += 1
            return 0, ""
        if argv[:2] == ["systemctl", "is-active"]:
            return (0, "") if self.dnsmasq_ok else (3, "")
        if argv[:2] == ["dnsmasq", "--test"]:
            return 0, ""
        return super().__call__(argv)


def _applier(tmp_path, host):
    (tmp_path / "quota-gateway.conf").write_text(GATEWAY_CONF)
    return dm.DnsMode(run=host,
                      fragment_path=tmp_path / "quota-dns-mode.conf",
                      gateway_conf_path=tmp_path / "quota-gateway.conf",
                      ipv6_fragment_path=tmp_path / "quota-ipv6.conf")


KW = dict(gateway_ip=GW, client_subnet="192.168.2.0/24",
          ipv6_prefix="fd00:da7a:2::/64", ipv6_gateway="fd00:da7a:2::1",
          ipv6_enabled=True)


def test_apply_external_then_back(tmp_path):
    host = FakeHost()
    app = _applier(tmp_path, host)
    assert app.apply(_ext(ipv6_servers=["fd00::53"]), **KW)
    frag = (tmp_path / "quota-dns-mode.conf").read_text()
    assert "port=0" in frag and "dhcp-option=6,192.168.2.2" in frag
    gateway = (tmp_path / "quota-gateway.conf").read_text()
    assert "dhcp-option=6,192.168.2.1" not in gateway
    ipv6 = (tmp_path / "quota-ipv6.conf").read_text()
    assert "[fd00::53]" in ipv6 and "enable-ra" in ipv6
    assert not any("dport 53" in r for r in host.rules)
    assert host.restarts == 1
    # second apply: no file change, no restart
    assert app.apply(_ext(ipv6_servers=["fd00::53"]), **KW)
    assert host.restarts == 1
    # back to built-in: fragment gone, gateway advertised, redirects restored
    assert app.apply(dm.normalize({}), **KW)
    assert not (tmp_path / "quota-dns-mode.conf").exists()
    assert "dhcp-option=6,192.168.2.1" in (tmp_path / "quota-gateway.conf").read_text()
    assert "[fd00:da7a:2::1]" in (tmp_path / "quota-ipv6.conf").read_text()
    assert sorted(host.rules) == sorted(REDIRECTS)


def test_apply_builtin_on_fresh_install_writes_nothing(tmp_path):
    host = FakeHost()
    app = _applier(tmp_path, host)
    # gateway conf already advertises the gateway; ipv6 fragment absent but
    # ipv6 disabled here -> zero writes, zero restarts
    kw = dict(KW, ipv6_enabled=False)
    assert app.apply(dm.normalize({}), **kw)
    assert host.restarts == 0
    assert not (tmp_path / "quota-dns-mode.conf").exists()


def test_apply_rolls_back_when_dnsmasq_fails(tmp_path):
    host = FakeHost(dnsmasq_ok=False)
    app = _applier(tmp_path, host)
    assert not app.apply(_ext(), **KW)
    assert app.last_error
    assert not (tmp_path / "quota-dns-mode.conf").exists()
    assert (tmp_path / "quota-gateway.conf").read_text() == GATEWAY_CONF


# -- dns_rules suppression -------------------------------------------------------

def test_dns_rules_suppressed_in_external_mode(tmp_path):
    mgr = DnsRuleManager(conf_dir=str(tmp_path), reload_dnsmasq=False)
    mgr.apply([], [], [], {}, schedule_sites=["example.com"], external_dns=True)
    rules = (tmp_path / "quota-domains.conf").read_text()
    assert "external DNS mode" in rules and "server=" not in rules
    schedule = (tmp_path / "quota-schedule.conf").read_text()
    assert "nftset=" not in schedule
    assert (tmp_path / "quota-tags.conf").exists()          # tags/leases kept


# -- API -------------------------------------------------------------------------

def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_api_round_trip(tmp_path):
    database = _db.Database(tmp_path / "dns.db")
    service = QuotaService(database, timezone="Africa/Cairo")
    _run(database.connect())
    calls = []

    async def sync():
        calls.append(1)
        return {"ok": True, "error": "", "warnings": ["careful"]}

    app = create_app(database, service, SnapshotHolder(), dns_mode_sync=sync)
    with TestClient(app) as c:
        assert c.get("/api/network/dns-mode").status_code == 401
        c.post("/api/login", json={"password": "admin"})
        r = c.get("/api/network/dns-mode")
        assert r.status_code == 200 and r.json()["mode"] == "builtin"
        r = c.post("/api/network/dns-mode",
                   json={"mode": "external", "primary": "192.168.2.2"})
        assert r.status_code == 200, r.text
        assert r.json()["mode"] == "external" and r.json()["warnings"] == ["careful"]
        assert calls
        bad = c.post("/api/network/dns-mode",
                     json={"mode": "external", "primary": "junk"})
        assert bad.status_code == 400
        assert c.get("/api/network/dns-mode").json()["primary"] == "192.168.2.2"
    _run(database.close())

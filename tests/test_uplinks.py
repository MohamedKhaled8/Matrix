"""Backup uplink failover (issue #112, stage 1): config, state machine, API."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from quota import db as _db
from quota import uplinks as up
from quota.engine import SnapshotHolder
from quota.service import QuotaService


def _cfg(**kw):
    base = {"enabled": True, "backup_interface": "eth1", "fail_count": 3,
            "policy_routing": True,
            "failback_delay_s": 60}
    base.update(kw)
    return up.normalize(base)


@pytest.mark.parametrize("bad", [
    {"backup_interface": ""}, {"backup_interface": "bad name!"},
    {"backup_interface": "eth0", "primary_interface": "eth0"},
    {"backup_gateway": "8.8.8.8"}, {"backup_gateway": "x"},
    {"check_hosts": []}, {"check_hosts": ["nope"]},
    {"interval_s": 1}, {"fail_count": 0}, {"failback_delay_s": 99999},
])
def test_invalid_configs_rejected(bad):
    with pytest.raises(ValueError):
        _cfg(**bad)


def test_disabled_needs_nothing_and_defaults_are_off():
    assert up.normalize({})["enabled"] is False
    assert up.normalize({"enabled": False, "backup_interface": ""})["enabled"] is False


class Host:
    """Fake kernel: main-table defaults, policy rules, the failover table,
    connected routes, and per-interface link health."""

    def __init__(self):
        self.routes = ["default via 192.168.1.1 dev eth0 metric 100",
                       "default via 192.168.8.1 dev eth1 metric 600"]
        self.connected = ["192.168.1.0/24 dev eth0 proto kernel scope link src 192.168.1.2",
                          "192.168.8.0/24 dev eth1 proto kernel scope link src 192.168.8.2",
                          "10.0.0.0/24 dev eth0 proto kernel scope link src 10.0.0.1"]
        self.rules = []          # [(pref, lookup)]
        self.table = []          # routes in the failover table
        self.up = {"eth0": True, "eth1": True, "ppp0": True}
        self.cmds = []
        self.now = 1000.0

    def run(self, argv):
        self.cmds.append(argv)
        if argv[:5] == ["ip", "-4", "route", "show", "default"]:
            return 0, "\n".join(self.routes) + "\n"
        if argv[:4] == ["ip", "-4", "rule", "show"]:
            lines = ["0:\tfrom all lookup local"]
            lines += [f"{p}:\tfrom all lookup {t}" for p, t in sorted(self.rules)]
            lines.append("32766:\tfrom all lookup main")
            return 0, "\n".join(lines) + "\n"
        if argv[:3] == ["ip", "rule", "add"]:
            pref = int(argv[argv.index("pref") + 1])
            lookup = argv[argv.index("lookup") + 1]
            if (pref, lookup) in self.rules:
                return 2, "RTNETLINK answers: File exists"
            self.rules.append((pref, lookup))
            return 0, ""
        if argv[:3] == ["ip", "rule", "del"]:
            pref = int(argv[argv.index("pref") + 1])
            lookup = argv[argv.index("lookup") + 1]
            if (pref, lookup) not in self.rules:
                return 2, "RTNETLINK answers: No such file or directory"
            self.rules.remove((pref, lookup))
            return 0, ""
        if argv[:6] == ["ip", "-4", "route", "show", "table", str(up.FAILOVER_TABLE)]:
            return 0, "\n".join(r for r in self.table if r.startswith("default")) + "\n"
        if argv[:5] == ["ip", "-4", "route", "show", "scope"]:
            return 0, "\n".join(self.connected) + "\n"
        if argv[:5] == ["ip", "route", "replace", "table", str(up.FAILOVER_TABLE)]:
            route = " ".join(argv[5:])
            key = route.split(" dev ")[0]
            self.table = [r for r in self.table if r.split(" dev ")[0] != key]
            self.table.append(route)
            return 0, ""
        if argv[:5] == ["ip", "route", "flush", "table", str(up.FAILOVER_TABLE)]:
            self.table = []
            return 0, ""
        if argv[:3] == ["ip", "route", "replace"]:
            self.routes = [r for r in self.routes if "metric 5" not in r]
            self.routes.append(" ".join(argv[3:]))
            return 0, ""
        if argv[:3] == ["ip", "route", "del"]:
            self.routes = [r for r in self.routes if r != " ".join(argv[3:])]
            return 0, ""
        return 0, ""

    def probe(self, iface, hosts, timeout):
        return self.up[iface]

    def mon(self):
        return up.UplinkMonitor(run=self.run, probe=self.probe, clock=lambda: self.now)

    def effective_default_dev(self):
        """Where a new connection actually leaves: failover rule first
        (pref 2000 < main 32766), else lowest-metric main default."""
        if (up.FAILOVER_RULE_PREF, str(up.FAILOVER_TABLE)) in self.rules:
            for r in self.table:
                if r.startswith("default"):
                    return r.split(" dev ")[1].split()[0]
        best = min(up.parse_default_routes("\n".join(self.routes)),
                   key=lambda r: r["metric"], default=None)
        return best["dev"] if best else ""


def _tick(h, m, cfg, secs=10):
    h.now += secs
    return m.check_once(cfg, "2026-12-12T00:00:00+00:00")


def test_fails_over_after_threshold_then_fails_back_after_delay():
    h, cfg = Host(), _cfg()
    m = h.mon()
    assert _tick(h, m, cfg) == [] and m.active == "primary"
    h.up["eth0"] = False
    assert _tick(h, m, cfg) == [] and _tick(h, m, cfg) == []     # 2 fails: not yet
    ev = _tick(h, m, cfg)                                         # 3rd: switch
    assert m.active == "backup" and ev and "switched to the backup" in ev[0][0]
    assert h.effective_default_dev() == "eth1"
    assert any(r.startswith("default via 192.168.8.1 dev eth1") for r in h.table)
    # connected subnets stay local in the failover table
    assert any(r.startswith("10.0.0.0/24 dev eth0") for r in h.table)
    assert m.status(cfg)["last_change"]
    # primary returns: no failback until it has been steady for the delay
    h.up["eth0"] = True
    for _ in range(5):
        assert _tick(h, m, cfg) == []
    assert m.active == "backup"
    ev = _tick(h, m, cfg, secs=20)
    assert m.active == "primary" and "is back" in ev[0][0]
    assert h.effective_default_dev() == "eth0"
    assert h.rules == [] and h.table == []


def test_flapping_primary_does_not_fail_back():
    h, cfg = Host(), _cfg()
    m = h.mon()
    _tick(h, m, cfg)
    h.up["eth0"] = False
    for _ in range(3):
        _tick(h, m, cfg)
    assert m.active == "backup"
    for _ in range(4):                 # up for 40 s, then a gap resets the timer
        h.up["eth0"] = True
        _tick(h, m, cfg)
    h.up["eth0"] = False
    _tick(h, m, cfg)
    h.up["eth0"] = True
    for _ in range(5):
        _tick(h, m, cfg)
    assert m.active == "backup"


def test_no_switch_when_backup_is_also_down_and_logged_once():
    h, cfg = Host(), _cfg()
    m = h.mon()
    _tick(h, m, cfg)
    h.up.update(eth0=False, eth1=False)
    evs = [_tick(h, m, cfg) for _ in range(6)]
    assert m.active == "primary" and h.rules == [] and h.table == []
    assert sum(len(e) for e in evs) == 1 and "Both internet lines are down" in evs[2][0][0]


def test_needs_a_gateway():
    h, cfg = Host(), _cfg()
    h.routes = ["default via 192.168.1.1 dev eth0 metric 100"]
    m = h.mon()
    _tick(h, m, cfg)
    h.up["eth0"] = False
    for _ in range(3):
        _tick(h, m, cfg)
    assert m.active == "primary" and "no gateway" in m.error
    cfg2 = _cfg(backup_gateway="192.168.8.1")           # explicit gateway fixes it
    _tick(h, m, cfg2)
    assert m.active == "backup"


def test_restart_mid_failover_is_adopted_and_disable_cleans_up():
    h, cfg = Host(), _cfg()
    h.rules.append((up.FAILOVER_RULE_PREF, str(up.FAILOVER_TABLE)))
    h.table.append("default via 192.168.8.1 dev eth1")
    m = h.mon()
    _tick(h, m, cfg)
    assert m.active == "backup" and h.effective_default_dev() == "eth1"
    off = _cfg(enabled=False, backup_interface="eth1")
    _tick(h, m, off)
    assert h.rules == [] and h.table == [] and m.active == "primary"
    h.cmds.clear()
    _tick(h, m, off)                    # clean already: read-only listings only
    assert all(c[1:3] not in (["route", "replace"], ["route", "del"],
                              ["route", "flush"], ["rule", "add"], ["rule", "del"])
               for c in h.cmds)


def test_single_uplink_gateway_does_nothing():
    h = Host()
    m = h.mon()
    assert m.check_once(up.normalize({}), "") == []
    # read-only listings only, nothing installed or removed
    assert all(c[:4] in (["ip", "-4", "route", "show"],
                         ["ip", "-4", "rule", "show"]) for c in h.cmds)
    assert h.rules == [] and h.table == []


def test_pppoe_primary_metric_zero_actually_switches():
    """Issue #127 item 1: ppp0's default is metric 0, so the old metric-5
    route never won. Policy routing must move the effective default."""
    h, cfg = Host(), _cfg()
    h.routes = ["default dev ppp0",                              # metric 0
                "default via 192.168.8.1 dev eth1 metric 600"]
    m = h.mon()
    _tick(h, m, cfg)
    assert h.effective_default_dev() == "ppp0"
    h.up["ppp0"] = False                     # session up, upstream dead
    for _ in range(3):
        _tick(h, m, cfg)
    assert m.active == "backup" and h.effective_default_dev() == "eth1"
    h.up["ppp0"] = True
    for _ in range(7):
        _tick(h, m, cfg)
    assert m.active == "primary" and h.effective_default_dev() == "ppp0"
    assert h.rules == [] and h.table == []


def test_early_failback_when_backup_dies():
    h, cfg = Host(), _cfg()
    m = h.mon()
    _tick(h, m, cfg)
    h.up["eth0"] = False
    for _ in range(3):
        _tick(h, m, cfg)
    assert m.active == "backup"
    h.up.update(eth0=True, eth1=False)       # primary back, backup dead
    ev = _tick(h, m, cfg)                    # no waiting out the 60 s delay
    assert m.active == "primary" and "Backup line eth1 failed" in ev[0][0]
    assert h.effective_default_dev() == "eth0" and h.rules == []


def test_orphan_state_cleaned_when_backup_cleared_or_changed():
    h, cfg = Host(), _cfg()
    m = h.mon()
    _tick(h, m, cfg)
    h.up["eth0"] = False
    for _ in range(3):
        _tick(h, m, cfg)
    assert m.active == "backup"
    # backup field cleared + disabled: state points at eth1, config doesn't
    _tick(h, m, up.normalize({"enabled": False, "backup_interface": ""}))
    assert h.rules == [] and h.table == [] and m.active == "primary"
    # switch again, then point the config at a different backup NIC
    h.up["eth0"] = False
    for _ in range(3):
        _tick(h, m, cfg)
    assert m.active == "backup"
    h.up.update(eth0=True, eth2=True)
    h.routes.append("default via 192.168.9.1 dev eth2 metric 700")
    _tick(h, m, _cfg(backup_interface="eth2"))
    assert h.rules == [] and h.table == [] and m.active == "primary"


def test_boot_with_primary_down_still_arms_failover():
    h, cfg = Host(), _cfg()
    h.routes = ["default via 192.168.8.1 dev eth1 metric 600"]   # PPPoE down
    m = h.mon()
    for _ in range(3):
        _tick(h, m, cfg)
    assert m.active == "backup" and h.effective_default_dev() == "eth1"
    # primary returns: its route appears, failback after the delay
    h.routes.insert(0, "default dev ppp0")
    for _ in range(7):
        _tick(h, m, cfg)
    assert m.active == "primary" and h.effective_default_dev() == "ppp0"


def test_legacy_metric5_switch_is_adopted_and_migrated():
    h, cfg = Host(), _cfg()
    h.routes.append("default via 192.168.8.1 dev eth1 metric 5")  # <=0.6.6
    m = h.mon()
    _tick(h, m, cfg)
    assert m.active == "backup"
    assert h.effective_default_dev() == "eth1"                    # policy rule
    assert not any("metric 5" in r for r in h.routes)             # legacy gone


FOREIGN = ["default via 10.9.9.1 dev eth2 metric 5",           # another card
           "default via 192.168.1.254 dev eth0 metric 5"]       # the LAN card


def _fail_over_and_back(h, m, cfg):
    _tick(h, m, cfg)
    h.up["eth0"] = False
    for _ in range(3):
        _tick(h, m, cfg)
    h.up["eth0"] = True
    for _ in range(8):
        _tick(h, m, cfg)


@pytest.mark.parametrize("mode", [
    dict(enabled=False),                                  # failover off
    dict(enabled=False, backup_interface=""),             # never configured
    dict(policy_routing=True), dict(policy_routing=True, fail=False),
])
def test_foreign_metric5_routes_are_never_touched(mode):
    """Hundreds of gateways: a static/NetworkManager metric-5 default on
    another card or on the LAN card must survive start-up, failover,
    failback and disabling (review of #131)."""
    mode = dict(mode)
    fail = mode.pop("fail", True)
    h = Host()
    h.routes += FOREIGN
    cfg = _cfg(**mode) if mode.get("enabled", True) else up.normalize(
        {"enabled": False, "backup_interface": mode.get("backup_interface", "eth1")})
    m = h.mon()
    if fail and cfg["enabled"]:
        _fail_over_and_back(h, m, cfg)
    else:
        for _ in range(4):
            _tick(h, m, cfg)
    _tick(h, m, up.normalize({"enabled": False, "backup_interface": "eth1"}))
    for route in FOREIGN:
        assert route in h.routes, route
    assert h.rules == [] and h.table == []


def test_metric_mode_refuses_to_overwrite_a_foreign_metric5_default():
    h = Host()
    h.routes.append(FOREIGN[0])
    cfg = _cfg(policy_routing=False)
    m = h.mon()
    _tick(h, m, cfg)
    h.up["eth0"] = False
    for _ in range(4):
        _tick(h, m, cfg)
    assert m.active == "primary" and "eth2" in m.error
    assert FOREIGN[0] in h.routes


def test_foreign_rule_and_table_are_not_ours_to_remove():
    """A rule at pref 2000 pointing elsewhere, or a table 201 nobody told us
    about, stays when failover is off or never switched."""
    h = Host()
    h.rules.append((up.FAILOVER_RULE_PREF, "300"))
    h.table.append("default via 10.1.1.1 dev eth2")
    m = h.mon()
    off = up.normalize({"enabled": False, "backup_interface": "eth1"})
    on = _cfg()
    for cfg in (off, on, on, off):
        _tick(h, m, cfg)
    assert (up.FAILOVER_RULE_PREF, "300") in h.rules
    assert h.table == ["default via 10.1.1.1 dev eth2"]
    assert m.active == "primary"


def test_default_mode_uses_metric5_route_and_cleans_up():
    h, cfg = Host(), _cfg(policy_routing=False)
    m = h.mon()
    _tick(h, m, cfg)
    h.up["eth0"] = False
    for _ in range(3):
        _tick(h, m, cfg)
    assert m.active == "backup"
    assert "default via 192.168.8.1 dev eth1 metric 5" in h.routes
    assert h.rules == [] and h.table == []            # no policy routing used
    h.up["eth0"] = True
    for _ in range(8):
        _tick(h, m, cfg)
    assert m.active == "primary"
    assert not any("metric 5" in r for r in h.routes)


def test_default_mode_adopts_restart_and_policy_off_migrates_back():
    h = Host()
    h.routes.append("default via 192.168.8.1 dev eth1 metric 5")
    m = h.mon()
    _tick(h, m, _cfg(policy_routing=False))
    assert m.active == "backup"
    # experimental mode on -> migrated to policy routing
    _tick(h, m, _cfg())
    assert h.rules and not any("metric 5" in r for r in h.routes)
    # and off again -> back to the plain route, our rule + table gone
    _tick(h, m, _cfg(policy_routing=False))
    assert h.rules == [] and h.table == []
    assert "default via 192.168.8.1 dev eth1 metric 5" in h.routes
    assert m.active == "backup"


def test_policy_routing_is_off_by_default():
    assert up.normalize({})["policy_routing"] is False
    assert up.normalize({"policy_routing": True})["policy_routing"] is True


def test_lan_interface_rejected_as_either_line():
    with pytest.raises(ValueError, match="LAN interface"):
        up.normalize({"enabled": True, "backup_interface": "eth0"}, "eth0")
    with pytest.raises(ValueError, match="LAN interface"):
        up.normalize({"enabled": True, "backup_interface": "eth1",
                      "primary_interface": "eth0"}, "eth0")
    # disabled config is not invalidated by a stale LAN value
    assert up.normalize({"enabled": False, "backup_interface": "eth0"},
                        "eth0")["enabled"] is False


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_api_round_trip(tmp_path):
    database = _db.Database(tmp_path / "up.db")
    service = QuotaService(database, timezone="Africa/Cairo")
    _run(database.connect())
    lan = {"name": "lan0"}
    app = create_app(database, service, SnapshotHolder(),
                     uplink_status_getter=lambda cfg: {"enabled": cfg["enabled"], "active": "primary"},
                     lan_interface_getter=lambda: lan["name"])
    with TestClient(app) as c:
        assert c.get("/api/network/uplinks").status_code == 401
        c.post("/api/login", json={"password": "admin"})
        payload = c.get("/api/network/uplinks").json()
        assert payload["enabled"] is False
        nic = payload["interfaces"][0] if payload["interfaces"] else "eth1"
        if len(payload["interfaces"]) > 1:
            lan["name"] = payload["interfaces"][1]   # a real NIC = LAN card
        r = c.post("/api/network/uplinks", json={"enabled": True, "backup_interface": nic})
        assert r.status_code == 200, r.text
        assert r.json()["status"]["active"] == "primary" and r.json()["fail_count"] == 3
        assert c.post("/api/network/uplinks", json={"enabled": True}).status_code == 400
        # LAN interface and nonexistent names are rejected (issue #127)
        assert c.post("/api/network/uplinks",
                      json={"enabled": True, "backup_interface": lan["name"]}).status_code == 400
        assert c.post("/api/network/uplinks",
                      json={"enabled": True, "backup_interface": nic,
                            "primary_interface": lan["name"]}).status_code == 400
        if payload["interfaces"]:
            assert c.post("/api/network/uplinks",
                          json={"enabled": True,
                                "backup_interface": "nosuchnic0"}).status_code == 400
        assert c.get("/api/network/uplinks").json()["backup_interface"] == nic
    _run(database.close())


def test_probe_reply_must_answer_our_query_with_rcode_0():
    import struct
    ok = struct.pack(">HHHHHH", 0x1234, 0x8180, 1, 1, 0, 0)
    assert up.valid_probe_reply(0x1234, ok)
    assert not up.valid_probe_reply(0x9999, ok)                           # other id
    assert not up.valid_probe_reply(0x1234, struct.pack(">HHHHHH", 0x1234, 0x8182, 1, 0, 0, 0))   # SERVFAIL
    assert not up.valid_probe_reply(0x1234, struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0))   # a query, not a reply
    assert not up.valid_probe_reply(0x1234, b"junk")


def test_probe_query_ids_are_random():
    ids = {up._probe_query()[0] for _ in range(20)}
    assert len(ids) > 1

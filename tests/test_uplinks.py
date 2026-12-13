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
    """Fake kernel: a default-route table + per-interface link health."""

    def __init__(self):
        self.routes = ["default via 192.168.1.1 dev eth0 metric 100",
                       "default via 192.168.8.1 dev eth1 metric 600"]
        self.up = {"eth0": True, "eth1": True}
        self.cmds = []
        self.now = 1000.0

    def run(self, argv):
        self.cmds.append(argv)
        if argv[:5] == ["ip", "-4", "route", "show", "default"]:
            return 0, "\n".join(self.routes) + "\n"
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
    assert "default via 192.168.8.1 dev eth1 metric 5" in h.routes
    assert m.status(cfg)["last_change"]
    # primary returns: no failback until it has been steady for the delay
    h.up["eth0"] = True
    for _ in range(5):
        assert _tick(h, m, cfg) == []
    assert m.active == "backup"
    ev = _tick(h, m, cfg, secs=20)
    assert m.active == "primary" and "is back" in ev[0][0]
    assert not any("metric 5" in r for r in h.routes)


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
    assert m.active == "primary" and not any("metric 5" in r for r in h.routes)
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
    h.routes.append("default via 192.168.8.1 dev eth1 metric 5")
    m = h.mon()
    _tick(h, m, cfg)
    assert m.active == "backup"
    off = _cfg(enabled=False, backup_interface="eth1")
    _tick(h, m, off)
    assert not any("metric 5" in r for r in h.routes) and m.active == "primary"
    h.cmds.clear()
    _tick(h, m, off)                    # clean already: only the read-only route listing
    assert all(c[:3] != ["ip", "route", "replace"] and c[:3] != ["ip", "route", "del"]
               for c in h.cmds)


def test_single_uplink_gateway_does_nothing():
    h = Host()
    m = h.mon()
    assert m.check_once(up.normalize({}), "") == []
    assert h.cmds == [["ip", "-4", "route", "show", "default"]]


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_api_round_trip(tmp_path):
    database = _db.Database(tmp_path / "up.db")
    service = QuotaService(database, timezone="Africa/Cairo")
    _run(database.connect())
    app = create_app(database, service, SnapshotHolder(),
                     uplink_status_getter=lambda cfg: {"enabled": cfg["enabled"], "active": "primary"})
    with TestClient(app) as c:
        assert c.get("/api/network/uplinks").status_code == 401
        c.post("/api/login", json={"password": "admin"})
        assert c.get("/api/network/uplinks").json()["enabled"] is False
        r = c.post("/api/network/uplinks", json={"enabled": True, "backup_interface": "eth1"})
        assert r.status_code == 200, r.text
        assert r.json()["status"]["active"] == "primary" and r.json()["fail_count"] == 3
        assert c.post("/api/network/uplinks", json={"enabled": True}).status_code == 400
        assert c.get("/api/network/uplinks").json()["backup_interface"] == "eth1"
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

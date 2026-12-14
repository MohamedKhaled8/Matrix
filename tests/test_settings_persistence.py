"""Settings must survive a service restart, a refresh and a package update.

Every test here saves something the way the dashboard does, then simulates what
a restart or an upgrade does (a brand-new Gateway/Database on the same files, a
re-run of the setup script's config rewrite) and asserts the value is still there.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from core import config as cfg_mod
from quota import db as _db
from quota import totp as _totp
from quota.engine import SnapshotHolder
from quota.service import QuotaService
from run import Gateway

REPO = Path(__file__).resolve().parent.parent
CARRY = REPO / "scripts" / "config_carry.py"
ORIGIN = "https://box.example"


def _cfg(tmp_path) -> cfg_mod.Config:
    cfg = cfg_mod.Config()
    cfg.db_path = str(tmp_path / "data" / "p.db")
    cfg.log_file = str(tmp_path / "logs" / "p.log")
    cfg.dhcp.enable = False
    cfg.engine.enabled = False
    cfg.history.enabled = False
    cfg.updates.enabled = False
    return cfg


def _run(loop, coro):
    return loop.run_until_complete(coro)


@pytest.fixture
def loop():
    lp = asyncio.new_event_loop()
    asyncio.set_event_loop(lp)
    yield lp
    lp.close()


def _boot(tmp_path, loop) -> Gateway:
    gw = Gateway(_cfg(tmp_path))
    _run(loop, gw.startup())
    task = getattr(gw, "_maintenance_task", None)
    if task is not None:
        task.cancel()
        try:
            _run(loop, task)
        except asyncio.CancelledError:
            pass
    return gw


# -- 2FA + passkeys + admin password over a restart --------------------------


def test_totp_and_passkeys_survive_service_restart(tmp_path, loop):
    gw = _boot(tmp_path, loop)
    secret = _totp.generate_secret()
    db = gw.database
    _run(loop, db.set_setting("totp_secret", secret))
    _run(loop, db.set_setting("totp_enabled", "1"))
    _run(loop, db.set_setting("totp_pending", "0"))
    keys = json.dumps([{"id": "abc", "name": "Phone", "rp_id": "box.example",
                        "public_key": "AAEC", "sign_count": 3}])
    _run(loop, db.set_setting("passkeys", keys))
    _run(loop, db.set_setting("admin_password", "pbkdf2$stub"))
    _run(loop, db.set_setting("admin_password_default", "0"))
    _run(loop, gw.shutdown())

    for _ in range(2):  # two consecutive restarts
        gw = _boot(tmp_path, loop)
        g = lambda k: _run(loop, gw.database.get_setting(k, ""))  # noqa: E731
        assert g("totp_secret") == secret
        assert g("totp_enabled") == "1"
        assert g("passkeys") == keys
        assert g("admin_password") == "pbkdf2$stub"
        assert g("admin_password_default") == "0"
        _run(loop, gw.shutdown())


def test_totp_enabled_over_api_still_enforced_after_restart(tmp_path, loop):
    db = _db.Database(tmp_path / "t.db")
    _run(loop, db.connect())
    app = create_app(db, QuotaService(db, timezone="Africa/Cairo"), SnapshotHolder())
    with TestClient(app) as c:
        assert c.post("/api/login", json={"password": "admin"}).status_code == 200
        secret = c.post("/api/totp/enroll").json()["secret"]
        code = _totp._totp(secret, __import__("time").time())
        assert c.post("/api/totp/enable", json={"code": code}).status_code == 200
    _run(loop, db.close())

    db2 = _db.Database(tmp_path / "t.db")  # "restart": new process, same file
    _run(loop, db2.connect())
    app2 = create_app(db2, QuotaService(db2, timezone="Africa/Cairo"), SnapshotHolder())
    with TestClient(app2) as c:
        r = c.post("/api/login", json={"password": "admin"})
        assert r.json() == {"ok": False, "totp": True}, "2FA was lost on restart"
    _run(loop, db2.close())


# -- VPN: nodes, active node and auto-connect over restart -------------------


def test_vpn_nodes_and_saved_connection_survive_restart(tmp_path, loop):
    gw = _boot(tmp_path, loop)
    db = gw.database
    node = _run(loop, db.create_vpn_node(
        "Home server", "vless", "vless://u@h.example:443?security=tls#x",
        json.dumps({"type": "vless", "server": "h.example", "server_port": 443})))
    _run(loop, db.set_setting("vpn_active_node_id", str(node.id)))
    _run(loop, db.set_setting("vpn_auto_connect", "1"))
    _run(loop, db.set_setting("vpn_share_enabled", "1"))
    _run(loop, db.set_setting("vpn_allow_insecure", "1"))
    _run(loop, gw.shutdown())  # shutdown disconnects with user_initiated=False

    gw = _boot(tmp_path, loop)
    db = gw.database
    nodes = _run(loop, db.list_vpn_nodes())
    assert [n.name for n in nodes] == ["Home server"]
    assert nodes[0].raw_uri.startswith("vless://u@h.example")
    for key, want in (("vpn_active_node_id", str(node.id)), ("vpn_auto_connect", "1"),
                      ("vpn_share_enabled", "1"), ("vpn_allow_insecure", "1")):
        assert _run(loop, db.get_setting(key, "")) == want, key
    _run(loop, gw.shutdown())


def test_vpn_nodes_survive_upgrade_from_065_layout(tmp_path, loop):
    """A database written by 0.6.5 (hand-built old layout, WAL on) opens with this
    version's migrations and still lists every VPN node, routing rule and setting."""
    import sqlite3
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript("""
        CREATE TABLE vpn_nodes (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            protocol TEXT NOT NULL DEFAULT 'vless', raw_uri TEXT NOT NULL DEFAULT '',
            config_json TEXT NOT NULL DEFAULT '{}', ping_ms REAL NOT NULL DEFAULT -1.0,
            created_at REAL NOT NULL);
        CREATE TABLE vpn_routing (target_type TEXT NOT NULL, target_id INTEGER NOT NULL,
            route_vpn INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (target_type, target_id));
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    for i in (1, 2, 3):
        con.execute("INSERT INTO vpn_nodes (name, raw_uri, created_at) VALUES (?,?,?)",
                    (f"node{i}", f"vless://u@h{i}.example:443", float(i)))
    con.execute("INSERT INTO vpn_routing VALUES ('user', 7, 0)")
    con.execute("INSERT INTO settings VALUES ('vpn_active_node_id', '2')")
    con.commit()
    con.close()
    for _ in range(2):  # opening twice = restart after the upgrade
        db = _db.Database(path)
        _run(loop, db.connect())
        assert [n.name for n in _run(loop, db.list_vpn_nodes())] == ["node1", "node2", "node3"]
        assert _run(loop, db.get_setting("vpn_active_node_id", "")) == "2"
        _run(loop, db.close())


# -- bundle / dashboard-owned settings over restart ---------------------------


def test_dashboard_bundle_and_settings_survive_restart_even_if_yaml_differs(tmp_path, loop):
    gw = _boot(tmp_path, loop)
    db = gw.database
    _run(loop, db.set_setting("bundle_source", "dashboard"))
    b = _run(loop, db.get_bundle())
    b.total_gb, b.reset_day = 321.0, 17
    _run(loop, db.set_bundle(b))
    for k, v in (("shaping_enabled", "1"), ("guest_mode", "1"), ("updates_auto_install", "1"),
                 ("free_when_exhausted", "1"), ("daily_quota_enabled", "1")):
        _run(loop, db.set_setting(k, v))
    _run(loop, gw.shutdown())

    gw = Gateway(_cfg(tmp_path))  # config.yaml now says 140 GB / day 1 (a fresh package default)
    _run(loop, gw.startup())
    task = getattr(gw, "_maintenance_task", None)
    if task is not None:
        task.cancel()
    b = _run(loop, gw.database.get_bundle())
    assert (b.total_gb, b.reset_day) == (321.0, 17)
    for k in ("shaping_enabled", "guest_mode", "updates_auto_install",
              "free_when_exhausted", "daily_quota_enabled"):
        assert _run(loop, gw.database.get_setting(k, "")) == "1", k
    _run(loop, gw.shutdown())


# -- the setup script's config rewrite (runs on every package update) ---------

OLD_CONFIG = """\
bundle:
  total_gb: 80.0
  reset_day: 9
db_path: /var/lib/quota-gateway/quota.db
timezone: Africa/Cairo
dhcp:
  enable: true
  interface: enp3s0
  gateway_ip: 10.20.0.1
  router_ip: 192.168.0.1
  dns_servers: [192.168.0.1, 1.1.1.1]
  dns_forward: true
  subnet: 255.255.255.0
  pool_start: 10.20.0.50
  pool_end: 10.20.0.99
  lease_file: /var/lib/misc/dnsmasq.leases
  lease_hours: 72
  lan_router_ip: 192.168.0.1
  lan_dns_servers: [192.168.0.1, 1.1.1.1]
  uplink_ip: 192.168.0.110
  lan_cidr: 24
  ipv6_enable: false
  ipv6_probe_interval_s: 120
engine:
  enabled: true
  client_subnet: 10.20.0.0/24
  uplink_subnet: 192.168.0.0/24
  topology: lan
  gateway_arp_lock: true
  prevent_sleep: false
  gateway_allow_ips: [8.8.8.8]
shaping: {enabled: true, interface: enp3s0, lan_rate_mbps: 100}
history:
  enabled: true
  retention_days: 30
  ip_owner_lookup: false
web:
  host: 0.0.0.0
  port: 9090
  secure_cookies: true
  tls_certfile: /etc/quota-gateway/tls/cert.pem
  tls_keyfile: /etc/quota-gateway/tls/key.pem
firewall:
  posture: strict
"""

# what the script's heredoc writes with its FACTORY defaults (fresh variables)
FRESH_CONFIG = """\
bundle:
  total_gb: 80.0
  reset_day: 9
db_path: /var/lib/quota-gateway/quota.db
timezone: Africa/Cairo
dhcp:
  enable: true
  interface: enp3s0
  gateway_ip: 192.168.2.1
  router_ip: 192.168.1.1
  dns_servers: [192.168.1.1, 8.8.8.8]
  dns_forward: true
  subnet: 255.255.255.0
  pool_start: 192.168.2.100
  pool_end: 192.168.2.200
  lease_file: /var/lib/misc/dnsmasq.leases
  lease_hours: 24
  lan_router_ip: 192.168.1.1
  lan_dns_servers: [192.168.1.1, 8.8.8.8]
  uplink_ip: 192.168.1.110
  lan_cidr: 24
engine:
  enabled: true
  client_subnet: 192.168.2.0/24
  uplink_subnet: 192.168.1.0/24
  topology: lan
  gateway_arp_lock: true
  lan_gateway_arp_lock: true
shaping:
  enabled: true
  interface: enp3s0
  client_subnet: 192.168.2.0/24
  lan_rate_mbps: 1000
  ifb: ifb0
history:
  enabled: true
  retention_days: 7
web:
  host: 0.0.0.0
  port: 8080
"""


def _carry(*args: str) -> str:
    r = subprocess.run([sys.executable, "-I", str(CARRY), *args],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_setup_rerun_keeps_admin_network_and_tunables(tmp_path):
    old, new = tmp_path / "old.yaml", tmp_path / "new.yaml"
    old.write_text(OLD_CONFIG)
    # 1. the variables the script reads BEFORE it generates the file
    env = dict(line.split("=", 1) for line in _carry("defaults", str(old)).splitlines())
    assert env["CLIENT_IP"] == "10.20.0.1"
    assert env["CLIENT_NET"] == "10.20.0.0/24"
    assert (env["POOL_START"], env["POOL_END"]) == ("10.20.0.50", "10.20.0.99")
    assert env["LEASE_HOURS"] == "72"
    assert env["WAN_GATEWAY"] == "192.168.0.1" and env["LAN_IP"] == "192.168.0.110"
    assert env["UPSTREAM_DNS"] == "1.1.1.1"
    # 2. the file is regenerated, then merged with the previous one
    new.write_text(FRESH_CONFIG)
    _carry("merge", str(old), str(new))
    import yaml
    got = yaml.safe_load(new.read_text())
    assert got["web"]["port"] == 9090
    assert got["web"]["tls_certfile"] == "/etc/quota-gateway/tls/cert.pem"
    assert got["web"]["secure_cookies"] is True
    assert got["history"]["retention_days"] == 30 and got["history"]["ip_owner_lookup"] is False
    assert got["engine"]["prevent_sleep"] is False
    assert got["engine"]["gateway_allow_ips"] == ["8.8.8.8"]
    assert got["dhcp"]["ipv6_enable"] is False and got["dhcp"]["ipv6_probe_interval_s"] == 120
    assert got["firewall"] == {"posture": "strict"}
    # machine-derived values stay the script's
    assert got["dhcp"]["interface"] == "enp3s0" and got["engine"]["topology"] == "lan"
    # still loads as a valid app config with the admin's values
    cfg = cfg_mod.load_config(new)
    assert cfg.web.port == 9090 and cfg.history.retention_days == 30


def test_setup_rerun_is_idempotent(tmp_path):
    old, new = tmp_path / "old.yaml", tmp_path / "new.yaml"
    old.write_text(OLD_CONFIG)
    new.write_text(FRESH_CONFIG)
    _carry("merge", str(old), str(new))
    once = new.read_text()
    # second update: previous = the merged file, fresh = factory output again
    prev = tmp_path / "prev.yaml"
    prev.write_text(once)
    new.write_text(FRESH_CONFIG)
    _carry("merge", str(prev), str(new))
    assert new.read_text() == once


def test_setup_script_wires_the_carry_helper():
    text = (REPO / "scripts" / "setup_gateway_kali.sh").read_text()
    assert text.count("config_carry.py") >= 2
    assert shutil.which("bash")
    assert subprocess.run(["bash", "-n", str(REPO / "scripts" / "setup_gateway_kali.sh")]).returncode == 0


def test_config_writes_are_atomic_and_keep_the_mode(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("old: 1\n")
    path.chmod(0o600)
    cfg_mod.atomic_write_text(path, "new: 2\n")
    assert path.read_text() == "new: 2\n"
    assert (path.stat().st_mode & 0o777) == 0o600
    # a failure while writing must leave the previous file untouched, no temp files left
    import os as _os

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(_os, "fsync", boom)
    with pytest.raises(OSError):
        cfg_mod.atomic_write_text(path, "partial: 3\n")
    assert path.read_text() == "new: 2\n"
    assert [p.name for p in tmp_path.iterdir()] == ["config.yaml"]

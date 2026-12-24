"""matrix-rescue: the emergency switch back to LAN mode must work with the app down."""
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from quota import rescue
from quota.lan_interface import LanSelection
from quota.netmgr import TopologyManager

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def box(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    shutil.copy(REPO / "config.yaml", cfg)
    text = cfg.read_text(encoding="utf-8").replace("topology: lan", "topology: wan")
    cfg.write_text(text, encoding="utf-8")
    db = tmp_path / "quota.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("INSERT INTO settings VALUES ('topology','wan')")
    con.commit()
    con.close()
    monkeypatch.setattr(TopologyManager, "resolve_lan",
                        lambda self, wan_interface="": LanSelection("eth0", 2, "test"))
    stopped = []
    monkeypatch.setattr(rescue, "stop_dial", lambda: stopped.append(1))
    return cfg, db, stopped


def test_lan_rescue_writes_config_and_db(box, monkeypatch):
    cfg, db, stopped = box
    seen = {}

    def fake(self, env):
        seen.update(env)
        return 0, "ok"
    monkeypatch.setattr(TopologyManager, "_run_applier", fake)
    assert rescue.go_lan(str(cfg), str(db)) == 0
    assert seen["TOPO"] == "lan" and seen["LAN_IF"] == "eth0"
    rows = dict(sqlite3.connect(db).execute("SELECT key, value FROM settings"))
    assert rows["topology"] == "lan" and rows["topology_source"] == "dashboard"
    assert "topology: wan" not in cfg.read_text(encoding="utf-8")


def test_lan_rescue_failure_stops_dial_and_keeps_config(box, monkeypatch):
    cfg, db, stopped = box
    before = cfg.read_text(encoding="utf-8")
    monkeypatch.setattr(TopologyManager, "_run_applier", lambda self, env: (1, "boom"))
    assert rescue.go_lan(str(cfg), str(db)) == 1
    assert stopped, "the PPPoE dial must be stopped even when the applier fails"
    assert cfg.read_text(encoding="utf-8") == before


def test_rescue_script_is_valid_and_documented():
    script = REPO / "scripts" / "matrix-rescue.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    text = script.read_text(encoding="utf-8")
    for word in ("lan", "restore", "full", "rollback", "/var/lib/quota-gateway/rollback"):
        assert word in text
    post = (REPO / "scripts" / "post_install.sh").read_text(encoding="utf-8")
    assert "/usr/local/sbin/matrix-rescue" in post



def test_rescue_command_is_a_copy_not_a_symlink_into_the_app():
    """`restore` puts back older code; a version without the script took the
    command with it ("matrix-rescue: command not found" while offline)."""
    post = (REPO / "scripts" / "post_install.sh").read_text(encoding="utf-8")
    assert 'install -m 755 "$APP_DIR/scripts/matrix-rescue.sh" /usr/local/sbin/matrix-rescue' in post
    assert "ln -sf \"$APP_DIR/scripts/matrix-rescue.sh\"" not in post


def test_lan_rescue_works_without_the_apps_rescue_module(tmp_path):
    """After a rollback to a version with no quota/rescue.py, `lan` switches
    directly: dial off, addresses + default route via the router, topology=lan
    saved in config.yaml and the DB."""
    import sqlite3
    stubs = tmp_path / "bin"
    stubs.mkdir()
    log = tmp_path / "calls"
    for name in ("systemctl", "pkill", "nmcli", "ip", "ping"):
        body = 'echo "%s $*" >> "$CALLS"\n' % name
        if name == "nmcli":
            body += 'case "$*" in *GENERAL.CON-UUID*) echo uuid-1 ;; esac\n'
        if name == "ping":
            body += "exit 0\n"
        (stubs / name).write_text("#!/bin/bash\n" + body)
        (stubs / name).chmod(0o755)
    conf = tmp_path / "config.yaml"
    conf.write_text("dhcp:\n  interface: ens33\n  gateway_ip: 192.168.2.1\n"
                    "  lan_router_ip: 192.168.1.1\n  uplink_ip: 192.168.1.110\n"
                    "  lan_cidr: 24\nengine:\n  topology: wan\n")
    db = tmp_path / "quota.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)")
    con.commit()
    con.close()
    app = tmp_path / "app"
    (app / "quota").mkdir(parents=True)          # old code: no rescue.py
    script = (REPO / "scripts" / "matrix-rescue.sh").read_text(encoding="utf-8")
    script = script.replace('[ "$(id -u)" -eq 0 ] ||', "true ||").replace("sleep 5", ":")
    (tmp_path / "rescue.sh").write_text(script)
    env = dict(os.environ, PATH=f"{stubs}:{os.environ['PATH']}", CALLS=str(log),
               APP_DIR=str(app), CONF=str(conf), QUOTA_DB=str(db))
    r = subprocess.run(["bash", str(tmp_path / "rescue.sh"), "lan"], env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text()
    assert "systemctl disable --now quota-wan-ppp" in calls
    assert "ip route replace default via 192.168.1.1 dev ens33" in calls
    assert "ip addr add 192.168.1.110/24 dev ens33" in calls
    assert "nmcli con mod uuid-1 ipv4.method manual" in calls
    assert "topology: lan" in conf.read_text()
    con = sqlite3.connect(db)
    assert dict(con.execute("SELECT key, value FROM settings"))["topology"] == "lan"
    con.close()

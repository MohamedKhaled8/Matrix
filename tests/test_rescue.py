"""netrex-rescue: the emergency switch back to LAN mode must work with the app down."""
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
    script = REPO / "scripts" / "netrex-rescue.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    text = script.read_text(encoding="utf-8")
    for word in ("lan", "restore", "full", "rollback", "/var/lib/quota-gateway/rollback"):
        assert word in text
    post = (REPO / "scripts" / "post_install.sh").read_text(encoding="utf-8")
    assert "/usr/local/sbin/netrex-rescue" in post

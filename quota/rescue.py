"""Emergency switch back to LAN mode, usable when the dashboard is not reachable.

``python3 -m quota.rescue lan`` does what the dashboard's WAN switch does when it is
turned off, but from the box itself and without needing the web app to be up:
it runs ``scripts/topology.sh`` in LAN mode with the values taken from
``config.yaml`` (the LAN snapshot kept there), and only when that worked it writes
``config.yaml`` and the saved topology setting so the next start stays in LAN mode.
If the applier fails it still stops and disables the PPPoE dial, so the box can use
the router again, and exits non-zero.

Run it through ``netrex-rescue lan`` (scripts/netrex-rescue.sh), which also stops
and restarts the service around it.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from core import config as cfg_mod
from quota.netmgr import TopologyManager

DEFAULT_DB = "/var/lib/quota-gateway/quota.db"


def _sh(*cmd: str) -> None:
    try:
        subprocess.run(list(cmd), capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def stop_dial() -> None:
    """Hang up PPPoE and make sure it does not come back at boot."""
    _sh("systemctl", "disable", "--now", "quota-wan-ppp")
    _sh("pkill", "-x", "pppd")


def save_lan_flags(db_path: str) -> bool:
    """Persist topology=lan in the database, as the dashboard does."""
    try:
        con = sqlite3.connect(db_path, timeout=10)
        try:
            for key, value in (("topology_source", "dashboard"), ("topology", "lan")):
                con.execute(
                    "INSERT INTO settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            con.commit()
        finally:
            con.close()
        return True
    except sqlite3.Error as exc:
        print(f"could not save the setting in {db_path}: {exc}", file=sys.stderr)
        return False


def go_lan(config_path: str, db_path: str) -> int:
    cfg = cfg_mod.load_config(config_path)
    root = cfg_mod.PROJECT_ROOT
    mgr = TopologyManager(cfg, None, config_path=config_path,
                          script_path=root / "scripts" / "topology.sh")
    lan = mgr.lan_values()
    env = mgr.applier_env("lan", lan)
    text = mgr.render_config("lan", lan)
    print("switching to LAN mode (the box goes back behind the router)...")
    rc, out = mgr._run_applier(env)
    print(out.strip())
    if rc != 0:
        stop_dial()
        print(f"\nThe LAN applier failed (exit {rc}). The PPPoE dial was stopped "
              "and disabled; config.yaml was NOT changed.", file=sys.stderr)
        return rc or 1
    mgr._write_config(text)
    if not save_lan_flags(db_path):
        return 3
    print("LAN mode saved.")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m quota.rescue")
    p.add_argument("action", choices=["lan"])
    p.add_argument("--config", default=os.environ.get(
        "QUOTA_CONFIG", "/etc/quota-gateway/config.yaml"))
    p.add_argument("--db", default=os.environ.get("QUOTA_DB", DEFAULT_DB))
    a = p.parse_args(argv)
    if not Path(a.config).is_file():
        print(f"config not found: {a.config}", file=sys.stderr)
        return 2
    return go_lan(a.config, a.db)


if __name__ == "__main__":
    sys.exit(main())

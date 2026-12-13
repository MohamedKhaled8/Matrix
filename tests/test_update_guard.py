"""scripts/update_guard.sh against a fake root with stub binaries.

These run the REAL shell script (snapshot, watch, rollback) - nothing is
mocked in Python - with `systemctl`, `ip`, `nmcli`, ... replaced by stubs that
record every call. A "bad update" is simulated by planting BAD in the app's
version file: the stub systemctl then refuses to start the service, or the
internet probe fails, exactly like a broken release would.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parent.parent / "scripts" / "update_guard.sh"

SYSTEMCTL = r"""#!/bin/bash
echo "systemctl $*" >> "$STATE/calls.log"
cmd="$1"; shift
quiet=0
[ "$1" = "--quiet" ] && { quiet=1; shift; }
unit="${1:-}"; unit="${unit%.service}"
bad() { grep -q BAD "$APP_DIR/quota/version.py" 2>/dev/null; }
case "$cmd" in
  start|restart)
    case "$unit" in
      netrex|quota-gateway)
        if bad && [ -z "$ROLLBACK_STILL_BAD" ] || [ -n "$ALWAYS_BAD" ]; then echo inactive > "$STATE/$unit"; exit 1; fi
        [ -f "$STATE/svc_dead" ] && { echo inactive > "$STATE/$unit"; exit 1; }
        echo active > "$STATE/$unit" ;;
      *) echo active > "$STATE/$unit" ;;
    esac ;;
  stop) echo inactive > "$STATE/$unit" ;;
  is-active)
    s="$(cat "$STATE/$unit" 2>/dev/null || echo inactive)"
    [ "$s" = active ]; exit $? ;;
  *) : ;;
esac
exit 0
"""

IP = r"""#!/bin/bash
echo "ip $*" >> "$STATE/calls.log"
case "$*" in
  *"addr show"*) [ -f "$STATE/lan_down" ] || echo "    inet 192.168.2.1/24 scope global lan0" ;;
  *"link show ppp0"*) [ -f "$STATE/ppp_up" ] || exit 1 ;;
esac
exit 0
"""

LOGGER_ETC = r"""#!/bin/bash
echo "$(basename "$0") $*" >> "$STATE/calls.log"
exit 0
"""


@pytest.fixture()
def box(tmp_path):
    root = tmp_path / "root"
    stubs = tmp_path / "stubs"
    state = tmp_path / "state"
    for d in (root, stubs, state):
        d.mkdir()
    for name, body in (("systemctl", SYSTEMCTL), ("ip", IP), ("nmcli", LOGGER_ETC),
                       ("nft", LOGGER_ETC), ("systemd-run", LOGGER_ETC),
                       ("sysctl", LOGGER_ETC), ("logger", LOGGER_ETC)):
        p = stubs / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
    app = root / "opt/quota-manager"
    (app / "quota").mkdir(parents=True)
    (app / "quota/version.py").write_text('__version__ = "0.6.6"\n')
    (app / "run.py").write_text("print('old')\n")
    (app / ".venv/bin").mkdir(parents=True)
    (app / ".venv/bin/python").write_text("venv")
    (app / "data").mkdir()
    (app / "data/keep.txt").write_text("keep")
    etc = root / "etc"
    (etc / "quota-gateway").mkdir(parents=True)
    (etc / "quota-gateway/config.yaml").write_text(
        "dhcp:\n  gateway_ip: 192.168.2.1\n  topology: lan\nshaping: {enabled: true, interface: lan0}\n"
        "web:\n  host: 0.0.0.0\n  port: 8080\n")
    (etc / "systemd/system").mkdir(parents=True)
    (etc / "systemd/system/netrex.service").write_text("[Service]\nExecStart=old\n")
    (etc / "systemd/system/quota-wan-ppp.service").write_text("[Service]\nExecStart=pppd old\n")
    (etc / "dnsmasq.d").mkdir()
    (etc / "dnsmasq.d/quota-gateway.conf").write_text("interface=lan0\n")
    (etc / "ppp/peers").mkdir(parents=True)
    (etc / "ppp/peers/quota-wan").write_text('user "u1"\n')
    (etc / "NetworkManager/system-connections").mkdir(parents=True)
    (etc / "NetworkManager/system-connections/lan.nmconnection").write_text("[ipv4]\naddress1=192.168.2.1/24\n")
    (root / "var/lib/quota-gateway").mkdir(parents=True)
    for unit in ("netrex", "dnsmasq"):
        (state / unit).write_text("active")

    env = dict(os.environ)
    env.update({
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "STATE": str(state),
        "GUARD_ROOTFS": str(root),
        "APP_DIR": str(app),
        "CONF_DIR": str(etc / "quota-gateway"),
        "GUARD_SERVICES": "netrex",
        "GUARD_SERVICE_WAIT": "2", "GUARD_INTERNET_WAIT": "3",
        "GUARD_STABLE_SECS": "0", "GUARD_POLL": "1", "GUARD_PKG_WAIT": "0",
        "GUARD_DASH_CMD": "true",
        # the internet works while the app is not BAD (a broken release breaks it)
        "GUARD_PROBE_CMD": f"! grep -q BAD {app}/quota/version.py",
    })

    class Box:
        pass
    b = Box()
    b.root, b.app, b.etc, b.state, b.env = root, app, etc, state, env
    b.guard_root = root / "var/lib/quota-gateway/rollback"
    b.result = root / "var/lib/quota-gateway/update-result.json"

    def run(*args, extra=None):
        e = dict(env)
        e.update(extra or {})
        return subprocess.run(["bash", str(GUARD), *args], env=e, capture_output=True,
                              text=True, timeout=120)
    b.run = run
    b.calls = lambda: (state / "calls.log").read_text() if (state / "calls.log").exists() else ""
    b.res = lambda: json.loads(b.result.read_text())

    def restart():
        """what the postinst does at the end: start the new version"""
        subprocess.run(["systemctl", "stop", "netrex"], env=env)
        subprocess.run(["systemctl", "start", "netrex"], env=env)

    def bad_update():
        """what a broken release does: new code, new config, a new unit"""
        (app / "quota/version.py").write_text('__version__ = "0.6.7" # BAD\n')
        (app / "run.py").write_text("print('new')\n")
        (app / "new_file.py").write_text("x")
        (etc / "quota-gateway/config.yaml").write_text("dhcp:\n  gateway_ip: 192.168.2.1\nshaping: {interface: lan0}\n")
        (etc / "systemd/system/netrex.service").write_text("[Service]\nExecStart=new\n")
        (etc / "dnsmasq.d/quota-new.conf").write_text("new\n")
        restart()
    b.bad_update = bad_update

    def good_update():
        (app / "quota/version.py").write_text('__version__ = "0.6.7"\n')
        (app / "run.py").write_text("print('new')\n")
        restart()
    b.good_update = good_update
    return b


def test_healthy_update_is_committed(box):
    assert box.run("snapshot", "all").returncode == 0
    assert (box.guard_root / "pending/armed").exists()
    assert (box.guard_root / "guard.sh").exists()           # copy outside the app folder
    box.good_update()
    r = box.run("watch")
    assert r.returncode == 0, r.stderr
    res = box.res()
    assert res["status"] == "ok" and res["from"] == "0.6.6" and res["to"] == "0.6.7"
    assert not (box.guard_root / "pending").exists()
    assert (box.guard_root / "last-good/app.tar.gz").exists()
    assert (box.app / "run.py").read_text() == "print('new')\n"   # nothing rolled back
    assert "quota-wan-ppp" not in box.calls()                    # PPPoE never touched


def test_snapshot_contents(box):
    box.run("snapshot", "all")
    p = box.guard_root / "pending"
    names = subprocess.run(["tar", "-tzf", str(p / "app.tar.gz")], capture_output=True, text=True).stdout
    assert "run.py" in names and ".venv" not in names and "data/keep.txt" not in names
    etc = subprocess.run(["tar", "-tzf", str(p / "etc.tar.gz")], capture_output=True, text=True).stdout
    for want in ("etc/quota-gateway/config.yaml", "etc/ppp/peers/quota-wan",
                 "etc/systemd/system/quota-wan-ppp.service", "etc/dnsmasq.d/quota-gateway.conf",
                 "etc/NetworkManager/system-connections/lan.nmconnection"):
        assert want in etc, want
    meta = (p / "meta.env").read_text()
    assert "had_internet=yes" in meta and "from_version=0.6.6" in meta
    # armed safety timer
    assert "systemd-run --quiet --unit=netrex-update-deadman" in box.calls()


def test_service_down_rolls_back_code_config_and_units(box):
    box.run("snapshot", "all")
    box.bad_update()
    r = box.run("watch")
    assert r.returncode == 0, r.stderr
    res = box.res()
    assert res["status"] == "rolled_back" and res["reason"] == "service-not-running"
    assert res["from"] == "0.6.6"
    # code back, new file gone, venv + data untouched
    assert (box.app / "run.py").read_text() == "print('old')\n"
    assert not (box.app / "new_file.py").exists()
    assert (box.app / ".venv/bin/python").exists() and (box.app / "data/keep.txt").read_text() == "keep"
    # config + unit restored, file added by the update removed
    assert "topology: lan" in (box.etc / "quota-gateway/config.yaml").read_text()
    assert "ExecStart=old" in (box.etc / "systemd/system/netrex.service").read_text()
    assert not (box.etc / "dnsmasq.d/quota-new.conf").exists()
    assert "systemctl daemon-reload" in box.calls()
    assert (box.state / "netrex").read_text().strip() == "active"
    # the PPPoE unit and the LAN profile were unchanged -> never restarted/reloaded
    assert "restart quota-wan-ppp" not in box.calls()
    assert "nmcli connection reload" not in box.calls()


def test_no_internet_reason_when_only_internet_breaks(box, tmp_path):
    box.run("snapshot", "all")
    box.good_update()
    flag = tmp_path / "net_broken"
    flag.write_text("x")
    # the "new version" breaks the internet; rolling back (old run.py) fixes it
    probe = f'[ "$(cat {box.app}/run.py)" = "print(\'old\')" ]'
    r = box.run("watch", extra={"GUARD_PROBE_CMD": probe})
    assert r.returncode == 0, r.stderr
    res = box.res()
    assert res["status"] == "rolled_back" and res["reason"] == "no-internet"
    assert res["internet_after"] == "yes" and res["rollback_ok"] == "yes"
    assert (box.app / "run.py").read_text() == "print('old')\n"


def test_internet_not_required_when_it_was_down_before(box):
    box.run("snapshot", "all", extra={"GUARD_PROBE_CMD": "false"})   # ISP outage during the update
    assert "had_internet=no" in (box.guard_root / "pending/meta.env").read_text()
    box.good_update()
    r = box.run("watch", extra={"GUARD_PROBE_CMD": "false"})
    assert r.returncode == 0, r.stderr
    assert box.res()["status"] == "ok"                              # no pointless rollback


def test_internet_still_down_after_rollback_is_reported_not_blamed(box):
    box.run("snapshot", "all")
    box.good_update()
    box.run("watch", extra={"GUARD_PROBE_CMD": "false"})        # the line is dead for real
    res = box.res()
    assert res["status"] == "rolled_back" and res["internet_after"] == "no"
    assert "still down" in res["detail"]


def test_rollback_failed_is_reported_and_snapshot_kept(box):
    box.run("snapshot", "all")
    box.bad_update()
    r = box.run("watch", extra={"ALWAYS_BAD": "1"})
    assert r.returncode == 1
    assert box.res()["status"] == "rollback_failed"
    assert (box.guard_root / "pending/app.tar.gz").exists()


def test_lan_address_missing_is_a_failure(box):
    box.run("snapshot", "all")
    box.good_update()
    (box.state / "lan_down").write_text("x")
    box.run("watch")
    assert box.res()["reason"] == "lan-down"


def test_changed_network_files_are_restored_and_reloaded(box):
    box.run("snapshot", "all")
    box.bad_update()
    (box.etc / "ppp/peers/quota-wan").write_text('user "changed"\n')
    (box.etc / "NetworkManager/system-connections/lan.nmconnection").write_text("[ipv4]\naddress1=10.0.0.1/24\n")
    box.run("watch")
    assert (box.etc / "ppp/peers/quota-wan").read_text() == 'user "u1"\n'
    assert "address1=192.168.2.1/24" in (box.etc / "NetworkManager/system-connections/lan.nmconnection").read_text()
    calls = box.calls()
    assert "nmcli connection reload" in calls and "restart quota-wan-ppp" in calls


def test_watch_without_pending_does_nothing(box):
    r = box.run("watch")
    assert r.returncode == 0 and not box.result.exists()
    assert "systemctl" not in box.calls()


def test_second_snapshot_in_one_transaction_keeps_the_first_code(box):
    """preinst takes the code snapshot with the OLD tree, the postinst adds the
    state snapshot later - the second call must not re-snapshot the new code."""
    box.run("snapshot", "code")
    box.good_update()
    box.run("snapshot", "all")
    names = subprocess.run(["tar", "-xzOf", str(box.guard_root / "pending/app.tar.gz"), "./run.py"],
                           capture_output=True, text=True).stdout
    assert names == "print('old')\n"
    assert "from_version=0.6.6" in (box.guard_root / "pending/meta.env").read_text()


def test_manual_rollback_uses_last_good(box):
    box.run("snapshot", "all")
    box.good_update()
    box.run("watch")                                   # committed
    assert (box.app / "run.py").read_text() == "print('new')\n"
    r = box.run("rollback", "manual")
    assert r.returncode == 0, r.stderr
    assert (box.app / "run.py").read_text() == "print('old')\n"


def test_kick_starts_detached_watch_only_when_armed(box):
    box.run("kick")
    assert "systemd-run" not in box.calls()
    box.run("snapshot", "all")
    (box.root / "run/systemd/system").mkdir(parents=True)
    box.run("kick")
    assert "--unit=netrex-update-watch" in box.calls()


def test_install_unit_is_conditional_on_pending(box):
    (box.etc / "systemd/system").mkdir(exist_ok=True)
    box.run("snapshot", "all")
    box.run("install-unit")
    unit = (box.etc / "systemd/system/netrex-update-guard.service").read_text()
    assert "ConditionPathExists=" in unit and "pending/armed" in unit and "guard.sh watch" in unit
    assert "enable netrex-update-guard.service" in box.calls()


def test_script_is_valid_bash():
    assert subprocess.run(["bash", "-n", str(GUARD)]).returncode == 0
    assert shutil.which("tar")

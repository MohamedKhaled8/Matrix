"""Update safety: the updater's side of the guard (result -> event/banner/
auto-install block, snapshot before install, no overlapping updates), the
packaging hooks, and the "do not re-apply what did not change" setup helpers
run as real shell against stub nmcli/systemctl."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from quota.updater import Updater, read_guard_result, update_pending
from tests.test_updater import FakeDb, run

REPO = Path(__file__).resolve().parent.parent


def _updater(tmp_path, db=None, **kw):
    return Updater(db or FakeDb(), current_version="0.6.6", install_kind="deb",
                   result_file=tmp_path / "result.json", guard_root=tmp_path / "guard",
                   snapshot=kw.pop("snapshot", lambda: True), **kw)


def _result(tmp_path, **kw):
    data = {"status": "rolled_back", "from": "0.6.6", "to": "0.6.7", "reason": "no-internet",
            "detail": "x", "internet_after": "yes", "at": "2026-12-13T15:00:00+02:00"}
    data.update(kw)
    (tmp_path / "result.json").write_text(json.dumps(data))


def test_rollback_result_becomes_event_and_blocks_that_version(tmp_path):
    db = FakeDb()
    up = _updater(tmp_path, db)
    _result(tmp_path)
    run(up.absorb_result())
    run(up.absorb_result())                                   # once only
    assert len(db.events) == 1 and "rolled back to v0.6.6" in db.events[0]
    assert "internet did not come back" in db.events[0]
    st = run(up.state())
    assert st["blocked_version"] == "0.6.7"
    assert st["last_result"]["status"] == "rolled_back" and st["last_result"]["acked"] is False
    run(up.ack_result())
    assert run(up.state())["last_result"]["acked"] is True


def test_internet_still_down_after_rollback_does_not_blacklist_the_version(tmp_path):
    up = _updater(tmp_path)
    _result(tmp_path, internet_after="no")
    run(up.absorb_result())
    assert run(up.state())["blocked_version"] == ""


def test_failed_rollback_is_an_error_event(tmp_path):
    db = FakeDb()
    up = _updater(tmp_path, db)
    _result(tmp_path, status="rollback_failed", reason="service-not-running")
    run(up.absorb_result())
    assert "could not restore" in db.events[0]


def test_ok_result_is_logged(tmp_path):
    db = FakeDb()
    up = _updater(tmp_path, db)
    _result(tmp_path, status="ok", reason="")
    run(up.absorb_result())
    assert "verified" in db.events[0] and run(up.state())["blocked_version"] == ""


def test_unreadable_result_is_ignored(tmp_path):
    (tmp_path / "result.json").write_text("{not json")
    assert read_guard_result(tmp_path / "result.json") is None
    run(_updater(tmp_path).absorb_result())                    # must not raise


def test_rolled_back_version_is_not_auto_installed_again(tmp_path):
    db = FakeDb()
    db.settings["updates_auto_install"] = "1"
    installs = []
    up = _updater(tmp_path, db, fetch_json=lambda _u: {"tag_name": "v0.6.7", "assets": []},
                  fetch_text=lambda _u: "", download=lambda *a, **k: None,
                  run_command=lambda *a, **k: installs.append(1) or (0, ""))
    _result(tmp_path)
    run(up.absorb_result())

    async def go():
        await up.check_now()
        await asyncio.sleep(0.2)
    run(go())
    assert installs == [] and not up._installing


def test_snapshot_is_taken_before_the_installer_runs(tmp_path):
    order = []
    release = {"tag_name": "v0.6.7", "assets": []}
    up = _updater(tmp_path, snapshot=lambda: order.append("snapshot") or True,
                  fetch_json=lambda _u: release)
    up._install_verified = lambda rel, latest, kind: order.append("install") or (True, "")
    st = {"latest_version": "0.6.7"}
    db = up.database
    db.settings["updates_state"] = json.dumps(st)
    out = run(up.install_latest())
    assert out["ok"] is True and order == ["snapshot", "install"]


def test_install_refused_while_previous_update_is_verified(tmp_path):
    up = _updater(tmp_path)
    (tmp_path / "guard/pending").mkdir(parents=True)
    (tmp_path / "guard/pending/armed").write_text("")
    assert update_pending(tmp_path / "guard") is True
    up.database.settings["updates_state"] = json.dumps({"latest_version": "0.6.7"})
    assert run(up.install_latest()) == {"ok": False, "reason": "update-in-progress"}


# --- packaging hooks ---------------------------------------------------------

def _read(p):
    return (REPO / p).read_text()


def test_upgrade_no_longer_stops_the_gateway_in_prerm():
    prerm = _read("packaging/DEBIAN/prerm")
    stop = prerm[prerm.index("systemctl stop"):]
    assert 'if [ "$1" = "remove" ]; then' in prerm and '"upgrade"' not in prerm.split("if [")[1]
    assert prerm.index('"remove"') < prerm.index("systemctl stop")
    assert stop


def test_preinst_snapshots_code_before_unpack():
    pre = _read("packaging/DEBIAN/preinst")
    assert '"upgrade"' in pre and "update_guard.sh" in pre and "snapshot code" in pre
    assert pre.rstrip().endswith("exit 0")
    assert "preinst" in _read("packaging/build_packages.sh")
    assert subprocess.run(["bash", "-n", str(REPO / "packaging/DEBIAN/preinst")]).returncode == 0
    assert stat.S_IMODE(os.stat(REPO / "packaging/DEBIAN/preinst").st_mode) & stat.S_IXUSR


def test_other_package_formats_snapshot_too():
    assert "%pre" in _read("packaging/rpm/matrix.spec.template") and "update_guard.sh" in _read("packaging/rpm/matrix.spec.template")
    arch = _read("packaging/arch/matrix.install")
    assert "update_guard.sh" in arch and "systemctl stop matrix quota-gateway" not in arch.split("pre_remove")[0]
    assert "update_guard.sh" in _read("packaging/generic/install.sh")


def test_post_install_arms_guard_and_survives_a_failed_pip():
    pi = _read("scripts/post_install.sh")
    assert "snapshot state" in pi and "install-unit" in pi and "kick" in pi
    assert "trap finish_upgrade EXIT" in pi
    assert "keep_installed_deps" in pi                      # PyPI down != gateway down
    assert subprocess.run(["bash", "-n", str(REPO / "scripts/post_install.sh")]).returncode == 0


def test_release_workflow_ships_the_guard_script():
    # the script is part of scripts/, which every package format copies whole
    assert (REPO / "scripts/update_guard.sh").is_file()
    assert "cp -r core quota api web scripts" in _read("packaging/build_packages.sh")


# --- setup script: no re-apply of unchanged state ------------------------------

def _setup_helpers() -> str:
    text = _read("scripts/setup_gateway_kali.sh")
    start = text.index("nm_snap() {")
    end = text.index("DNSMASQ_SUM_BEFORE=\"$(dnsmasq_files_sum)\"\n# restart dnsmasq only")
    tail_start = text.index("dnsmasq_restart_if_needed() {")
    tail_end = text.index("\n}\n", tail_start) + 3
    return text[start:end] + 'DNSMASQ_SUM_BEFORE="$(dnsmasq_files_sum)"\n' + text[tail_start:tail_end]


@pytest.fixture()
def stubs(tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    (d / "nmcli").write_text(
        '#!/bin/bash\necho "nmcli $*" >> "$LOG"\n'
        'case "$*" in\n'
        '  *"-f ipv4"*) cat "$NMSTATE" ;;\n'
        '  *GENERAL.STATE*) cat "$NMACTIVE" ;;\nesac\nexit 0\n')
    (d / "systemctl").write_text(
        '#!/bin/bash\necho "systemctl $*" >> "$LOG"\n'
        'if [ "$1" = is-active ]; then [ -f "$DNSMASQ_UP" ]; exit $?; fi\nexit 0\n')
    (d / "md5sum").write_text('#!/bin/bash\ncat "$SUMFILE"\n')
    for f in d.iterdir():
        f.chmod(0o755)
    env = dict(os.environ, PATH=f"{d}:{os.environ['PATH']}", LOG=str(tmp_path / "log"),
               NMSTATE=str(tmp_path / "nm"), NMACTIVE=str(tmp_path / "act"),
               DNSMASQ_UP=str(tmp_path / "dnsup"), SUMFILE=str(tmp_path / "sum"))
    (tmp_path / "nm").write_text("ipv4.method:manual\nipv4.addresses:192.168.2.1/24\n")
    (tmp_path / "act").write_text("activated\n")
    (tmp_path / "dnsup").write_text("")
    (tmp_path / "sum").write_text("abc")
    (tmp_path / "log").write_text("")
    return env, tmp_path


def _sh(env, body):
    script = ('log(){ :; }; warn(){ :; }\nqgrep() { grep "$@" >/dev/null; }\n'
              + _setup_helpers() + "\n" + body)
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)


def test_unchanged_nm_profile_is_not_reactivated(stubs):
    env, tmp = stubs
    before = '"$(nm_snap lan0 ipv4.method,ipv4.addresses)"'
    _sh(env, f'b={before}; nm_up_if_needed lan0 "$b" ipv4.method,ipv4.addresses')
    assert "con up" not in (tmp / "log").read_text()


def test_changed_or_inactive_nm_profile_is_reactivated(stubs):
    env, tmp = stubs
    _sh(env, 'nm_up_if_needed lan0 "different|" ipv4.method,ipv4.addresses')
    assert "con up lan0" in (tmp / "log").read_text()
    (tmp / "log").write_text("")
    (tmp / "act").write_text("deactivated\n")
    _sh(env, 'b="$(nm_snap lan0 ipv4.method,ipv4.addresses)"; nm_up_if_needed lan0 "$b" ipv4.method,ipv4.addresses')
    assert "con up lan0" in (tmp / "log").read_text()


def test_dnsmasq_restarts_only_when_its_files_changed_or_it_is_down(stubs):
    env, tmp = stubs
    _sh(env, "dnsmasq_restart_if_needed")
    assert "restart dnsmasq" not in (tmp / "log").read_text()        # same files, running
    _sh(env, 'echo changed > "$SUMFILE"; dnsmasq_restart_if_needed')
    assert "restart dnsmasq" in (tmp / "log").read_text()
    (tmp / "log").write_text("")
    (tmp / "dnsup").unlink()
    _sh(env, "dnsmasq_restart_if_needed")                             # down -> start it
    assert "restart dnsmasq" in (tmp / "log").read_text()


def test_setup_script_uses_the_helpers_everywhere():
    s = _read("scripts/setup_gateway_kali.sh")
    assert s.count("nm_up_if_needed ") >= 3
    assert "nmcli con up \"$profile\" >/dev/null 2>&1 || true\n        else" not in s
    assert s.count("dnsmasq_restart_if_needed\n") == 2
    assert subprocess.run(["bash", "-n", str(REPO / "scripts/setup_gateway_kali.sh")]).returncode == 0

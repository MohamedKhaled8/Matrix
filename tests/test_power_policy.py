"""Tests for quota/power_policy.py (fake systemctl, tmp drop-in dir)."""

from __future__ import annotations

import re
from pathlib import Path

from quota import power_policy as pp


class FakeSystemctl:
    def __init__(self, masked=(), missing=False):
        self.masked = set(masked)
        self.missing = missing
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(argv)
        if self.missing:
            return 127, "systemctl: not found"
        if argv[:2] == ["systemctl", "is-enabled"]:
            return (1, "masked\n") if argv[2] in self.masked else (0, "static\n")
        if argv[:2] == ["systemctl", "mask"]:
            self.masked.update(argv[2:])
            return 0, ""
        return 0, ""


def test_first_run_masks_targets_and_writes_dropin(tmp_path):
    run = FakeSystemctl()
    res = pp.ensure_no_sleep(run, tmp_path)
    assert res == {"supported": True, "changed": True, "blocked": True}
    assert run.masked == set(pp.SLEEP_TARGETS)
    assert (tmp_path / pp.DROPIN_NAME).read_text() == pp.DROPIN_CONTENT
    assert ["systemctl", "kill", "-s", "HUP", "systemd-logind"] in run.calls


def test_second_run_is_a_no_op(tmp_path):
    run = FakeSystemctl()
    pp.ensure_no_sleep(run, tmp_path)
    run.calls.clear()
    res = pp.ensure_no_sleep(run, tmp_path)
    assert res == {"supported": True, "changed": False, "blocked": True}
    assert not [c for c in run.calls
                if c[:2] in (["systemctl", "mask"], ["systemctl", "kill"])]


def test_a_drifted_dropin_is_rewritten_and_logind_reloaded(tmp_path):
    run = FakeSystemctl(masked=pp.SLEEP_TARGETS)
    (tmp_path / pp.DROPIN_NAME).write_text("[Login]\nHandleLidSwitch=suspend\n")
    res = pp.ensure_no_sleep(run, tmp_path)
    assert res["changed"] and res["blocked"]
    assert (tmp_path / pp.DROPIN_NAME).read_text() == pp.DROPIN_CONTENT
    assert ["systemctl", "kill", "-s", "HUP", "systemd-logind"] in run.calls


def test_host_without_systemd_is_skipped_quietly(tmp_path):
    res = pp.ensure_no_sleep(FakeSystemctl(missing=True), tmp_path)
    assert res["supported"] is False and res["changed"] is False
    assert not list(tmp_path.iterdir())


def test_unwritable_dropin_dir_never_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    res = pp.ensure_no_sleep(FakeSystemctl(), blocker / "sub")
    assert res["blocked"] is False


def test_setup_script_writes_the_same_dropin():
    script = Path(__file__).resolve().parent.parent / "scripts" / "setup_gateway_kali.sh"
    text = script.read_text()
    m = re.search(r"matrix-nosleep\.conf <<EOF\n(.*?)\nEOF", text, re.S)
    assert m, "setup script must write the no-sleep drop-in"
    assert m.group(1) + "\n" == pp.DROPIN_CONTENT
    assert "mask sleep.target suspend.target hibernate.target hybrid-sleep.target" in text


def test_config_default_is_on():
    from core.config import EngineConfig
    assert EngineConfig().prevent_sleep is True

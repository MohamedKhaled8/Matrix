"""Keep the gateway awake (never suspend / hibernate).

A gateway that goes to sleep takes the internet down for every device and
stops all accounting. The default ``systemd-logind`` policy suspends a laptop
when its lid is closed, so an old laptop used as a gateway silently went to
sleep for days (DNS history, usage and DHCP all stopped until it woke up).

This module is the app-owned, idempotent fix (CLAUDE.md rule 8): at start the
app writes one logind drop-in and masks the sleep targets, exactly as
``scripts/setup_gateway_kali.sh`` does. A second run changes nothing. It never
raises: a host without systemd just reports ``supported=False``.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Callable

log = logging.getLogger("quota.power_policy")

RunCommand = Callable[[list[str]], tuple[int, str]]

LOGIND_DROPIN_DIR = Path("/etc/systemd/logind.conf.d")
DROPIN_NAME = "matrix-nosleep.conf"

#: Identical to what scripts/setup_gateway_kali.sh writes (kept in sync by a test).
DROPIN_CONTENT = (
    "[Login]\n"
    "HandleLidSwitch=ignore\n"
    "HandleLidSwitchExternalPower=ignore\n"
    "HandleLidSwitchDocked=ignore\n"
    "HandleSuspendKey=ignore\n"
    "HandleHibernateKey=ignore\n"
    "IdleAction=ignore\n"
)

SLEEP_TARGETS = ("sleep.target", "suspend.target",
                 "hibernate.target", "hybrid-sleep.target")


def _default_run(argv: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out"
    return proc.returncode, (proc.stdout or proc.stderr or "")


def _is_masked(run: RunCommand, unit: str) -> bool | None:
    """True/False, or None when systemd can't be asked."""
    rc, out = run(["systemctl", "is-enabled", unit])
    first = (out or "").strip().splitlines()[:1]
    state = first[0].strip() if first else ""
    if state == "masked":
        return True
    if rc == 127 or "not found" in state or "System has not been booted" in (out or ""):
        return None
    return False


def ensure_no_sleep(run: RunCommand = _default_run,
                    dropin_dir: Path = LOGIND_DROPIN_DIR) -> dict:
    """Make the host unable to suspend. Returns ``{"supported", "changed",
    "blocked"}``; ``blocked`` is True when every sleep target is masked and the
    logind drop-in is in place. Idempotent and never raises."""
    result = {"supported": True, "changed": False, "blocked": False}
    try:
        masked = {u: _is_masked(run, u) for u in SLEEP_TARGETS}
        if any(v is None for v in masked.values()):
            result["supported"] = False
            return result

        to_mask = [u for u, v in masked.items() if not v]
        if to_mask:
            rc, out = run(["systemctl", "mask", *to_mask])
            if rc == 0:
                result["changed"] = True
            else:
                log.warning("could not mask sleep targets: %s", (out or "").strip()[:200])

        path = dropin_dir / DROPIN_NAME
        try:
            current = path.read_text(encoding="utf-8")
        except OSError:
            current = None
        dropin_ok = current == DROPIN_CONTENT
        if not dropin_ok:
            try:
                dropin_dir.mkdir(parents=True, exist_ok=True)
                path.write_text(DROPIN_CONTENT, encoding="utf-8")
                dropin_ok = True
                result["changed"] = True
                # HUP re-reads logind.conf without ending the login sessions.
                run(["systemctl", "kill", "-s", "HUP", "systemd-logind"])
            except OSError as exc:
                log.warning("could not write %s: %s", path, exc)

        result["blocked"] = dropin_ok and all(
            _is_masked(run, u) for u in SLEEP_TARGETS)
        if result["changed"]:
            log.info("sleep protection applied (blocked=%s)", result["blocked"])
    except Exception:  # noqa: BLE001 - self-heal must never break startup
        log.exception("sleep protection check failed")
    return result

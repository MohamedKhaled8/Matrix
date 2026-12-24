"""Keep the PPPoE peer and systemd unit aligned with the selected WAN link."""

from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Callable

log = logging.getLogger("quota.ppp_binding")
RunCommand = Callable[[list[str]], tuple[int, str]]
_IFACE = re.compile(r"^[A-Za-z0-9_.:-]{1,15}$")


def _write_atomic(path: Path, content: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _peer_text(text: str, interface: str) -> str:
    lines = text.splitlines()
    plugin = next((i for i, line in enumerate(lines)
                   if line.strip() == "plugin pppoe.so"), None)
    if plugin is None:
        raise ValueError("PPPoE peer has no plugin pppoe.so directive")
    target = next((i for i in range(plugin + 1, len(lines))
                  if lines[i].strip() and not lines[i].lstrip().startswith("#")), None)
    if target is None or not _IFACE.fullmatch(lines[target].strip()):
        raise ValueError("PPPoE peer has no valid interface line")
    lines[target] = interface
    return "\n".join(lines) + "\n"


def _redial(run: RunCommand, settle_s: float | None,
            sleep: Callable[[float], None] | None) -> tuple[int, str]:
    """stop -> wait for pppd to exit -> settle -> start (never an instant
    ``systemctl restart``: the ISP allows ONE session per username and keeps the
    old one for a few seconds, so an instant re-dial lands as a second, dead
    session or gets no PADO at all)."""
    from quota.topology import PPPOE_SETTLE_S, restart_pppoe
    kwargs: dict[str, object] = {"run_command": run,
                                 "settle_s": PPPOE_SETTLE_S if settle_s is None else settle_s}
    if sleep is not None:
        kwargs["sleep"] = sleep
    result = restart_pppoe(**kwargs)  # type: ignore[arg-type]
    if result.get("restarted"):
        return 0, ""
    return 1, str(result.get("detail") or "PPPoE service restart failed")


def reconcile_ppp_interface(
    *,
    wan_interface: str,
    run: RunCommand,
    peer_path: Path = Path("/etc/ppp/peers/quota-wan"),
    service_path: Path = Path("/etc/systemd/system/quota-wan-ppp.service"),
    settle_s: float | None = None,
    sleep: Callable[[float], None] | None = None,
) -> bool:
    """Update PPPoE's bare peer interface and reload its unit when necessary."""
    if not _IFACE.fullmatch(wan_interface):
        log.error("refusing invalid PPPoE interface name")
        return False
    if not peer_path.exists():
        log.warning("PPPoE peer file is missing; cannot bind WAN interface %s",
                    wan_interface)
        return False

    old_peer = peer_path.read_text(encoding="utf-8")
    try:
        new_peer = _peer_text(old_peer, wan_interface)
    except ValueError as exc:
        log.error("cannot update PPPoE peer for %s: %s", wan_interface, exc)
        return False
    old_service = service_path.read_text(encoding="utf-8") if service_path.exists() else None
    new_service = old_service
    if old_service is not None:
        new_service = re.sub(
            r"(?m)^Description=(?:Quota Manager|Netrex|Matrix) PPPoE WAN \(dial .+? -> ppp0\)$",
            f"Description=Matrix PPPoE WAN (dial {wan_interface} -> ppp0)",
            old_service,
        )
    peer_changed = new_peer != old_peer
    service_changed = new_service != old_service
    if not peer_changed and not service_changed:
        return True

    peer_mode = peer_path.stat().st_mode & 0o777
    service_mode = service_path.stat().st_mode & 0o777 if service_path.exists() else 0o644
    try:
        if peer_changed:
            _write_atomic(peer_path, new_peer, peer_mode)
        if service_changed and new_service is not None:
            _write_atomic(service_path, new_service, service_mode)
        if service_changed:
            code, output = run(["systemctl", "daemon-reload"])
            if code != 0:
                raise RuntimeError(output.strip() or "systemd daemon-reload failed")
        if service_path.exists():
            code, output = _redial(run, settle_s, sleep)
            if code != 0:
                raise RuntimeError(output.strip() or "PPPoE service restart failed")
            code, output = run(["systemctl", "is-active", "--quiet",
                                "quota-wan-ppp"])
            if code != 0:
                raise RuntimeError(output.strip() or "PPPoE service is not active")
    except Exception as exc:  # noqa: BLE001 — restore both managed files
        try:
            if peer_changed:
                _write_atomic(peer_path, old_peer, peer_mode)
            if service_changed and old_service is not None:
                _write_atomic(service_path, old_service, service_mode)
            if service_changed:
                run(["systemctl", "daemon-reload"])
            if service_path.exists():
                _redial(run, settle_s, sleep)
        except OSError:
            log.exception("could not roll back the PPPoE interface update")
        log.error("PPPoE interface update to %s failed: %s", wan_interface, exc)
        return False

    log.info("PPPoE peer bound to %s", wan_interface)
    return True


def harden_service_text(text: str, interface: str) -> str:
    """Add the power-cut hardening lines to an existing dial unit (idempotent).

    ``StartLimitIntervalSec=0`` (systemd never stops restarting the dial) and an
    ``ExecStartPre`` that brings the WAN card up (pppd aborts on a down card).
    Units written by older builds lack them. Text without both sections is
    returned unchanged.
    """
    if "[Unit]" not in text or "[Service]" not in text:
        return text
    if "StartLimitIntervalSec" not in text:
        text = text.replace("[Unit]\n", "[Unit]\nStartLimitIntervalSec=0\n", 1)
    if "SuccessExitStatus" not in text:
        text = text.replace("[Service]\n", "[Service]\nSuccessExitStatus=5\n", 1)
    if "ip link set dev" not in text and _IFACE.fullmatch(interface):
        text = text.replace(
            "[Service]\n",
            "[Service]\nExecStartPre=-/bin/sh -c 'ip link set dev "
            f"{interface} up'\n", 1)
    return text


def ensure_service_hardening(
    *,
    wan_interface: str,
    run: RunCommand,
    service_path: Path = Path("/etc/systemd/system/quota-wan-ppp.service"),
) -> bool:
    """Upgrade the installed dial unit in place (golden rule 8). Writes + reloads
    systemd only: the running session is NOT restarted, the new lines apply at
    the next start. Returns True when the file changed. Never raises."""
    try:
        old = service_path.read_text(encoding="utf-8")
    except OSError:
        return False
    new = harden_service_text(old, wan_interface)
    if new == old:
        return False
    try:
        _write_atomic(service_path, new, service_path.stat().st_mode & 0o777)
        run(["systemctl", "daemon-reload"])
    except OSError as exc:
        log.warning("could not harden %s: %s", service_path, exc)
        return False
    log.info("hardened %s for power-cut boots", service_path)
    return True

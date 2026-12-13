"""Backup uplink with automatic failover (issue #112, stage 1).

The gateway keeps using its normal line (the *primary*: whatever interface owns
the default route — the provider's router or ``ppp0``). A second line that is
already configured on the host (another NIC that gets its address from DHCP or
has a static one) stands by. A health probe per line decides:

* primary fails ``fail_count`` checks in a row AND the backup answers -> a
  lower-metric default route via the backup is added (``metric 5``); new
  connections leave through it at once (existing TCP sessions break, as in any
  failover);
* primary answers again for ``failback_delay_s`` without a gap -> that route is
  removed and traffic goes back, with no manual step.

Failover only (no load balancing). One route with a fixed metric is the whole
kernel footprint, so removing the feature (or disabling it) leaves nothing
behind, and a gateway without a backup configured never runs any of this.
NAT needs no change: the client masquerade is not tied to an output interface.

The probe is a raw UDP DNS query bound to the line's interface
(``SO_BINDTODEVICE``): it works while the box's own TCP egress is cut for quota
(UDP 53 is exempt) and a reply proves both the gateway and the path.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import struct
import subprocess
import time
from typing import Any, Callable

log = logging.getLogger("quota.uplinks")

RunCommand = Callable[[list[str]], tuple[int, str]]
Probe = Callable[[str, list[str], float], bool]

SETTING_KEY = "uplink_failover"
FAILOVER_METRIC = 5
DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "backup_interface": "",
    "backup_gateway": "",
    "primary_interface": "",
    "check_hosts": ["8.8.8.8", "1.1.1.1"],
    "interval_s": 10,
    "fail_count": 3,
    "failback_delay_s": 60,
}
_IF_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")


def _default_run(argv: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out"
    return proc.returncode, (proc.stdout or proc.stderr or "")


def _probe_query() -> tuple[int, bytes]:
    txid = int.from_bytes(os.urandom(2), "big")
    header = struct.pack(">HHHHHH", txid, 0x0100, 1, 0, 0, 0)
    question = b"\x07example\x03com\x00" + struct.pack(">HH", 1, 1)
    return txid, header + question


def valid_probe_reply(txid: int, data: bytes) -> bool:
    """A reply counts as proof of health only when it is a DNS *response*
    to OUR query (same id) with RCODE 0. A captive portal answering
    SERVFAIL/REFUSED, a stray packet or a spoofed blind reply does not."""
    if len(data) < 12:
        return False
    rid, flags = struct.unpack(">HH", data[:4])
    return rid == txid and bool(flags & 0x8000) and (flags & 0x000F) == 0


def dns_probe_via(iface: str, hosts: list[str], timeout: float) -> bool:
    """True when ANY host answers a DNS query sent out of ``iface``."""
    for host in hosts:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, iface.encode())
            sock.settimeout(timeout)
            txid, packet = _probe_query()
            sock.sendto(packet, (host, 53))
            deadline = time.monotonic() + timeout
            while True:
                data, addr = sock.recvfrom(512)
                if addr[0] == host and valid_probe_reply(txid, data):
                    return True
                if time.monotonic() >= deadline:
                    break
        except OSError:
            continue
        finally:
            sock.close()
    return False


def normalize(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate a saved/posted config; ``ValueError`` with a plain message."""
    src = dict(DEFAULTS)
    src.update({k: v for k, v in (raw or {}).items() if k in DEFAULTS})
    out: dict[str, Any] = {"enabled": bool(src["enabled"])}
    for key in ("backup_interface", "primary_interface"):
        val = str(src[key] or "").strip()
        if val and not _IF_RE.match(val):
            raise ValueError(f"{key.replace('_', ' ')} is not a valid interface name")
        out[key] = val
    gw = str(src["backup_gateway"] or "").strip()
    if gw:
        try:
            if not ipaddress.IPv4Address(gw).is_private:
                raise ValueError("the backup gateway must be a private address")
        except ipaddress.AddressValueError:
            raise ValueError("the backup gateway is not a valid IPv4 address") from None
    out["backup_gateway"] = gw
    hosts = src["check_hosts"]
    if isinstance(hosts, str):
        hosts = [h for h in re.split(r"[\s,]+", hosts) if h]
    clean: list[str] = []
    for h in hosts or []:
        try:
            clean.append(str(ipaddress.IPv4Address(str(h).strip())))
        except ValueError:
            raise ValueError(f"check address {h!r} is not a valid IPv4 address") from None
    if not clean:
        raise ValueError("at least one check address is needed")
    out["check_hosts"] = clean[:4]
    for key, lo, hi, label in (("interval_s", 5, 300, "check interval (5-300 s)"),
                               ("fail_count", 1, 10, "failed checks before switching (1-10)"),
                               ("failback_delay_s", 0, 3600, "failback delay (0-3600 s)")):
        try:
            val = int(src[key])
        except (TypeError, ValueError):
            raise ValueError(f"{label} must be a number") from None
        if not lo <= val <= hi:
            raise ValueError(f"{label} is out of range")
        out[key] = val
    if out["enabled"]:
        if not out["backup_interface"]:
            raise ValueError("choose the backup interface")
        if out["backup_interface"] == out["primary_interface"]:
            raise ValueError("the backup and primary lines cannot be the same interface")
    return out


def parse_default_routes(text: str) -> list[dict[str, Any]]:
    """``ip -4 route show default`` -> [{via, dev, metric}]."""
    rows = []
    for line in (text or "").splitlines():
        if not line.startswith("default"):
            continue
        via = re.search(r"\bvia (\S+)", line)
        dev = re.search(r"\bdev (\S+)", line)
        met = re.search(r"\bmetric (\d+)", line)
        rows.append({"via": via.group(1) if via else "",
                     "dev": dev.group(1) if dev else "",
                     "metric": int(met.group(1)) if met else 0})
    return rows


class UplinkMonitor:
    """Failover state machine. ``check_once`` is synchronous (run it in a
    thread) and returns the events to log: ``[(text, level)]``."""

    def __init__(self, *, run: RunCommand | None = None, probe: Probe | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        self.run = run or _default_run
        self.probe = probe or dns_probe_via
        self.clock = clock or time.monotonic
        self.active = "primary"
        self.fails = 0
        self.ok_since: float | None = None
        self.primary_dev = ""
        self.health: dict[str, bool | None] = {"primary": None, "backup": None}
        self.last_event = ""
        self.last_change = ""        # wall-clock ISO of the last switch
        self.error = ""
        self._both_down_logged = False

    # -- helpers ----------------------------------------------------------
    def _routes(self) -> list[dict[str, Any]]:
        code, out = self.run(["ip", "-4", "route", "show", "default"])
        return parse_default_routes(out) if code == 0 else []

    def _backup_gateway(self, cfg: dict[str, Any], routes: list[dict[str, Any]]) -> str:
        if cfg["backup_gateway"]:
            return cfg["backup_gateway"]
        for r in routes:
            if r["dev"] == cfg["backup_interface"] and r["via"] and r["metric"] != FAILOVER_METRIC:
                return r["via"]
        code, out = self.run(["ip", "-4", "route", "show", "dev", cfg["backup_interface"]])
        m = re.search(r"\bvia (\d+\.\d+\.\d+\.\d+)", out or "") if code == 0 else None
        return m.group(1) if m else ""

    def _route_args(self, gw: str, dev: str) -> list[str]:
        return ["default", "via", gw, "dev", dev, "metric", str(FAILOVER_METRIC)]

    def _our_route(self, routes: list[dict[str, Any]], dev: str) -> dict[str, Any] | None:
        for r in routes:
            if r["metric"] == FAILOVER_METRIC and r["dev"] == dev:
                return r
        return None

    def status(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return {"enabled": bool(cfg.get("enabled")), "active": self.active,
                "primary": {"interface": self.primary_dev or cfg.get("primary_interface", ""),
                            "healthy": self.health["primary"]},
                "backup": {"interface": cfg.get("backup_interface", ""),
                           "healthy": self.health["backup"]},
                "failed_checks": self.fails, "last_event": self.last_event,
                "last_change": self.last_change, "error": self.error}

    # -- one cycle --------------------------------------------------------
    def check_once(self, cfg: dict[str, Any], now_iso: str = "") -> list[tuple[str, str]]:
        events: list[tuple[str, str]] = []
        try:
            return self._cycle(cfg, now_iso, events)
        except Exception as exc:  # noqa: BLE001 — never stalls anything else
            self.error = str(exc)
            log.exception("uplink check failed")
            return events

    def _cycle(self, cfg: dict[str, Any], now_iso: str,
               events: list[tuple[str, str]]) -> list[tuple[str, str]]:
        backup = cfg.get("backup_interface", "")
        routes = self._routes()
        if not cfg.get("enabled") or not backup:
            # disabled: leave nothing behind
            ours = self._our_route(routes, backup) if backup else None
            if ours:
                self.run(["ip", "route", "del"] + self._route_args(ours["via"], ours["dev"]))
            self.active, self.fails, self.ok_since, self.error = "primary", 0, None, ""
            self.health = {"primary": None, "backup": None}
            return events

        ours = self._our_route(routes, backup)
        if ours and self.active == "primary":
            self.active = "backup"            # restart/reload mid-failover: adopt it
        if not ours and self.active == "backup":
            self.active = "primary"           # someone removed the route
        # remember the primary line (it owns the default route while healthy)
        if cfg.get("primary_interface"):
            self.primary_dev = cfg["primary_interface"]
        else:
            for r in sorted(routes, key=lambda r: r["metric"]):
                if r["dev"] not in ("", backup) and r["metric"] != FAILOVER_METRIC:
                    self.primary_dev = r["dev"]
                    break
        if not self.primary_dev:
            self.error = "the primary line is not known yet (no default route)"
            return events

        hosts, interval = cfg["check_hosts"], max(2.0, min(3.0, cfg["interval_s"] / 3))
        p_ok = bool(self.probe(self.primary_dev, hosts, interval))
        b_ok = bool(self.probe(backup, hosts, interval))
        self.health = {"primary": p_ok, "backup": b_ok}
        self.error = ""
        now = self.clock()

        if self.active == "primary":
            self.fails = 0 if p_ok else self.fails + 1
            if self.fails < cfg["fail_count"]:
                return events
            if not b_ok:
                if not self._both_down_logged:
                    self._both_down_logged = True
                    self._log(events, f"Both internet lines are down ({self.primary_dev} and "
                                      f"{backup}) — staying on the primary line", "warn", now_iso)
                return events
            gw = self._backup_gateway(cfg, routes)
            if not gw:
                self.error = f"no gateway known for {backup} — set it in the backup line settings"
                return events
            code, out = self.run(["ip", "route", "replace"] + self._route_args(gw, backup))
            if code != 0:
                self.error = f"could not switch the default route: {(out or '').strip()}"
                return events
            self.active, self.ok_since, self._both_down_logged = "backup", None, False
            self._log(events, f"Primary line {self.primary_dev} failed {self.fails} checks — "
                              f"switched to the backup line {backup}. Open connections reset once.",
                      "warn", now_iso, change=True)
            return events

        # on the backup line: wait for a steady primary, then fail back
        if not p_ok:
            self.ok_since = None
            return events
        if self.ok_since is None:
            self.ok_since = now
        if now - self.ok_since < cfg["failback_delay_s"]:
            return events
        ours = self._our_route(routes, backup)
        if ours:
            code, out = self.run(["ip", "route", "del"] + self._route_args(ours["via"], backup))
            if code != 0:
                self.error = f"could not remove the backup route: {(out or '').strip()}"
                return events
        self.active, self.fails, self.ok_since = "primary", 0, None
        self._log(events, f"Primary line {self.primary_dev} is back — traffic returned from "
                          f"{backup}. Open connections reset once.", "info", now_iso, change=True)
        return events

    def _log(self, events: list[tuple[str, str]], text: str, level: str,
             now_iso: str, change: bool = False) -> None:
        events.append((text, level))
        self.last_event = text
        if change:
            self.last_change = now_iso


def dumps(cfg: dict[str, Any]) -> str:
    return json.dumps(cfg)

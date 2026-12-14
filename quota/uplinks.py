"""Backup uplink with automatic failover (issue #112, stage 1).

The gateway keeps using its normal line (the *primary*: whatever interface owns
the default route — the provider's router or ``ppp0``). A second line that is
already configured on the host (another NIC that gets its address from DHCP or
has a static one) stands by. A health probe per line decides:

* primary fails ``fail_count`` checks in a row AND the backup answers -> the
  backup line takes over (see below); new connections leave through it at
  once (existing TCP sessions break, as in any failover);
* primary answers again for ``failback_delay_s`` without a gap -> traffic
  goes back, with no manual step. If the backup itself dies while the
  primary is already answering, traffic returns at once instead of waiting
  out the delay.

Two ways to switch, chosen by ``policy_routing`` (off by default):

* default: one ``metric 5`` default route via the backup (the 0.6.x behaviour).
  It does NOT win against a PPPoE primary (pppd's default is metric 0);
* ``policy_routing`` (EXPERIMENTAL, not yet tested on a real two-card box):
  a dedicated routing table (``FAILOVER_TABLE``) holds ``default via <backup gateway> dev <backup>`` plus
copies of the directly-connected routes (so LAN/uplink subnets stay local),
and one ``ip rule`` at ``FAILOVER_RULE_PREF`` points at it. The rule is
consulted before the main table, so the switch works whatever metric the
primary default route has — in particular a PPPoE primary, whose default
route is metric 0 and beat the old metric-5 failover route, making failover
a silent no-op (issue #127). The preference sits after the VPN-share divert
rule (pref 1000, table 200), so VPN-shared clients still enter the tunnel
first and the tunnel's own egress rides whichever line is active. Removing
the rule + flushing the table restores the primary exactly; disabling the
feature leaves nothing behind, and a gateway without a backup configured
never runs any of this. NAT needs no change: the client masquerade is not
tied to an output interface.

Failover only (no load balancing).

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
#: The default switch is a metric-5 default route in the main table. Only
#: routes with this metric ON THE BACKUP CARD (or the card Netrex recorded
#: installing it on) are ever treated as ours; anything else is left alone.
FAILOVER_METRIC = 5
#: Dedicated routing table + rule preference for the backup line. The VPN
#: share divert rule is pref 1000 / table 200 (quota/vpnshare.py) and the
#: main table is pref 32766, so 2000/201 slots between them: VPN clients
#: divert first, everything else follows the backup while failed over.
FAILOVER_TABLE = 201
FAILOVER_RULE_PREF = 2000
DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "backup_interface": "",
    "backup_gateway": "",
    "primary_interface": "",
    "check_hosts": ["8.8.8.8", "1.1.1.1"],
    "interval_s": 10,
    "fail_count": 3,
    "failback_delay_s": 60,
    "policy_routing": False,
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


def normalize(raw: dict[str, Any] | None, lan_interface: str = "") -> dict[str, Any]:
    """Validate a saved/posted config; ``ValueError`` with a plain message.

    ``lan_interface`` (when the caller knows it) may not be picked as either
    line: the LAN card as backup would probe out of the client segment and
    install a default route into it, and as primary it would always look
    healthy so failover would never fire (issue #127)."""
    src = dict(DEFAULTS)
    src.update({k: v for k, v in (raw or {}).items() if k in DEFAULTS})
    out: dict[str, Any] = {"enabled": bool(src["enabled"]),
                           "policy_routing": bool(src["policy_routing"])}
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
        lan = (lan_interface or "").strip()
        if lan and lan in (out["backup_interface"], out["primary_interface"]):
            raise ValueError(f"{lan} is the LAN interface — it cannot be the "
                             "primary or backup internet line")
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


def parse_rules(text: str) -> list[dict[str, Any]]:
    """``ip -4 rule show`` -> [{pref, lookup}] for plain lookup rules."""
    rows = []
    for line in (text or "").splitlines():
        m = re.match(r"(\d+):\s+.*\blookup (\S+)", line.strip())
        if m:
            rows.append({"pref": int(m.group(1)), "lookup": m.group(2)})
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
        self._seen_primary = False
        # What Netrex itself installed (mode/dev/via): cleanup is limited to this.
        self._installed: dict[str, Any] | None = None

    # -- kernel state ------------------------------------------------------
    def _routes(self) -> list[dict[str, Any]]:
        code, out = self.run(["ip", "-4", "route", "show", "default"])
        return parse_default_routes(out) if code == 0 else []

    def _rule_present(self) -> bool:
        code, out = self.run(["ip", "-4", "rule", "show"])
        if code != 0:
            return False
        return any(r["pref"] == FAILOVER_RULE_PREF
                   and r["lookup"] == str(FAILOVER_TABLE)
                   for r in parse_rules(out))

    def _table_default(self) -> dict[str, Any] | None:
        code, out = self.run(["ip", "-4", "route", "show", "table",
                              str(FAILOVER_TABLE), "default"])
        rows = parse_default_routes(out) if code == 0 else []
        return rows[0] if rows else None

    def _legacy_routes(self, routes: list[dict[str, Any]],
                       devs: set[str]) -> list[dict[str, Any]]:
        """Metric-5 defaults on the given devices ONLY. A metric-5 default on
        any other card (an admin's or NetworkManager's static route, the
        LAN card, ...) is never ours and is never touched."""
        return [r for r in routes
                if r["metric"] == FAILOVER_METRIC and r["dev"] and r["dev"] in devs]

    def _owned_devs(self, backup: str) -> set[str]:
        devs = {backup} if backup else set()
        if self._installed and self._installed.get("dev"):
            devs.add(self._installed["dev"])
        return devs

    def _backup_gateway(self, cfg: dict[str, Any], routes: list[dict[str, Any]]) -> str:
        if cfg["backup_gateway"]:
            return cfg["backup_gateway"]
        for r in routes:
            if r["dev"] == cfg["backup_interface"] and r["via"] and r["metric"] != FAILOVER_METRIC:
                return r["via"]
        code, out = self.run(["ip", "-4", "route", "show", "dev", cfg["backup_interface"]])
        m = re.search(r"\bvia (\d+\.\d+\.\d+\.\d+)", out or "") if code == 0 else None
        return m.group(1) if m else ""

    def _switch_to_backup(self, cfg: dict[str, Any], gw: str, backup: str) -> str:
        """Switch traffic to the backup line with the configured mechanism.
        '' or an error. Records what was installed, so cleanup can prove it."""
        policy = bool(cfg.get("policy_routing"))
        err = self._policy_switch(gw, backup) if policy else self._metric_switch(gw, backup)
        if not err:
            self._installed = {"mode": "policy" if policy else "metric",
                               "dev": backup, "via": gw}
        return err

    def _metric_switch(self, gw: str, backup: str) -> str:
        # `ip route replace` would silently overwrite ANOTHER card's metric-5
        # default (same destination + metric): refuse instead of taking
        # over a route that is not ours.
        for r in self._routes():
            if r["metric"] == FAILOVER_METRIC and r["dev"] not in ("", backup):
                return (f"another default route with metric {FAILOVER_METRIC} exists on "
                        f"{r['dev']} — enable policy routing or change that route")
        code, out = self.run(["ip", "route", "replace", "default", "via", gw,
                              "dev", backup, "metric", str(FAILOVER_METRIC)])
        return f"could not switch the default route: {(out or '').strip()}" if code else ""

    def _policy_switch(self, gw: str, backup: str) -> str:
        """Experimental: install table + rule (table first, rule last)."""
        code, out = self.run(["ip", "route", "replace", "table", str(FAILOVER_TABLE),
                              "default", "via", gw, "dev", backup])
        if code != 0:
            return f"could not set the backup route: {(out or '').strip()}"
        # Keep directly-connected subnets (LAN, uplink, guest VLAN) local:
        # without these, the failover table's default would send traffic for
        # them out of the backup line.
        code, out = self.run(["ip", "-4", "route", "show", "scope", "link"])
        if code == 0:
            for line in (out or "").splitlines():
                m = re.match(r"(\S+)\s+dev\s+(\S+)", line.strip())
                if m and "/" in m.group(1):
                    self.run(["ip", "route", "replace", "table", str(FAILOVER_TABLE),
                              m.group(1), "dev", m.group(2)])
        if not self._rule_present():
            code, out = self.run(["ip", "rule", "add", "pref", str(FAILOVER_RULE_PREF),
                                  "lookup", str(FAILOVER_TABLE)])
            if code != 0 and not self._rule_present():
                return f"could not switch to the backup line: {(out or '').strip()}"
        return ""

    def _policy_teardown(self) -> str:
        """Remove OUR rule (pref 2000 -> table 201 only) and, only when that
        rule was present or we installed the table ourselves, the table."""
        err = ""
        ours = self._rule_present()
        for _ in range(4):                      # in case duplicates piled up
            if not self._rule_present():
                break
            code, out = self.run(["ip", "rule", "del", "pref", str(FAILOVER_RULE_PREF),
                                  "lookup", str(FAILOVER_TABLE)])
            if code != 0:
                err = f"could not remove the backup routing rule: {(out or '').strip()}"
                break
        installed = bool(self._installed and self._installed.get("mode") == "policy")
        if not err and (ours or installed) and self._table_default() is not None:
            code, out = self.run(["ip", "route", "flush", "table", str(FAILOVER_TABLE)])
            if code != 0:
                err = f"could not clear the backup routing table: {(out or '').strip()}"
        return err

    def _metric_teardown(self, routes: list[dict[str, Any]], backup: str) -> str:
        """Remove the metric-5 default, only on the configured backup device
        or the one we recorded installing it on."""
        err = ""
        for r in self._legacy_routes(routes, self._owned_devs(backup)):
            args = ["default"] + (["via", r["via"]] if r["via"] else []) + \
                   ["dev", r["dev"], "metric", str(FAILOVER_METRIC)]
            code, out = self.run(["ip", "route", "del"] + args)
            if code != 0 and not err:
                err = f"could not remove the old backup route: {(out or '').strip()}"
        return err

    def _teardown(self, routes: list[dict[str, Any]], backup: str) -> str:
        """Undo a switch made by Netrex. '' when clean, else an error (the
        caller keeps its state and retries next cycle)."""
        err = self._policy_teardown() or self._metric_teardown(routes, backup)
        if not err:
            self._installed = None
        return err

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
            # disabled (or backup cleared): leave nothing behind, even if
            # the failover state points at a device no longer configured.
            err = self._teardown(routes, backup)
            self.error = err
            if not err:
                self.active, self.fails, self.ok_since = "primary", 0, None
                self.health = {"primary": None, "backup": None}
            return events

        # Reconcile with the kernel: adopt a switch we (or a previous
        # version / process) already made; drop state that no longer
        # matches the configured backup line.
        policy = bool(cfg.get("policy_routing"))
        rule = self._rule_present()
        table_default = self._table_default() if rule else None
        # Only a metric-5 default on the configured backup card can be ours.
        legacy = [r for r in self._legacy_routes(routes, {backup}) if r["via"]]
        live_policy = bool(rule and table_default and table_default["dev"] == backup)
        if policy and live_policy:
            self.active = "backup"            # restart/reload mid-failover
            self._installed = self._installed or {"mode": "policy", "dev": backup,
                                                  "via": table_default["via"]}
        elif not policy and legacy and (self.active == "backup" or not self._seen_primary
                                        or self._installed):
            self.active = "backup"            # restart/reload mid-failover
            self._installed = self._installed or {"mode": "metric", "dev": backup,
                                                  "via": legacy[0]["via"]}
        elif policy and legacy and (self.active == "backup" or not self._seen_primary):
            # A live switch made by <=0.6.6 (or adopted after a restart):
            # migrate it to policy routing in place, then drop the old route.
            err = self._switch_to_backup(cfg, legacy[0]["via"], backup)
            if not err:
                err = self._metric_teardown(routes, backup)
            self.error = err
            if err:
                return events
            self.active = "backup"
        elif not policy and live_policy:
            # The experimental mode was switched off while failed over:
            # move to the plain route first, then remove our rule + table.
            err = self._switch_to_backup(cfg, table_default["via"], backup)
            if not err:
                err = self._policy_teardown()
            self.error = err
            if err:
                return events
            self.active = "backup"
        elif rule or (self._installed and self.active != "backup"):
            # Our rule without a usable table, a switch to a card no longer
            # configured, or a stale record: remove what we can prove is ours.
            err = self._teardown(routes, backup)
            self.error = err
            if err:
                return events
            self.active = "primary"
        elif self.active == "backup":
            self.active = "primary"           # someone removed the switch
            self._installed = None

        # remember the primary line (it owns the default route while healthy)
        if cfg.get("primary_interface"):
            self.primary_dev = cfg["primary_interface"]
        else:
            for r in sorted(routes, key=lambda r: r["metric"]):
                if r["dev"] not in ("", backup) and r["metric"] != FAILOVER_METRIC:
                    self.primary_dev = r["dev"]
                    break
        if self.primary_dev:
            self._seen_primary = True

        hosts, interval = cfg["check_hosts"], max(2.0, min(3.0, cfg["interval_s"] / 3))
        # No primary default route at boot (e.g. PPPoE down, auto primary):
        # the primary counts as down and the backup is still probed, so
        # failover arms instead of waiting for the primary to return once
        # (issue #127). primary_dev fills in when its route appears.
        p_ok = bool(self.probe(self.primary_dev, hosts, interval)) if self.primary_dev else False
        b_ok = bool(self.probe(backup, hosts, interval))
        self.health = {"primary": p_ok, "backup": b_ok}
        self.error = ""
        now = self.clock()
        primary_name = self.primary_dev or "the primary line"

        if self.active == "primary":
            self.fails = 0 if p_ok else self.fails + 1
            if self.fails < cfg["fail_count"]:
                return events
            if not b_ok:
                if not self._both_down_logged:
                    self._both_down_logged = True
                    self._log(events, f"Both internet lines are down ({primary_name} and "
                                      f"{backup}) — staying on the primary line", "warn", now_iso)
                return events
            gw = self._backup_gateway(cfg, routes)
            if not gw:
                self.error = f"no gateway known for {backup} — set it in the backup line settings"
                return events
            err = self._switch_to_backup(cfg, gw, backup)
            if err:
                self.error = err
                return events
            self.active, self.ok_since, self._both_down_logged = "backup", None, False
            self._log(events, f"Primary line {primary_name} failed {self.fails} checks — "
                              f"switched to the backup line {backup}. Open connections reset once.",
                      "warn", now_iso, change=True)
            return events

        # on the backup line
        if not b_ok and p_ok:
            # Backup died while the primary is already answering: go back
            # now instead of blackholing for the whole failback delay.
            err = self._teardown(routes, backup)
            if err:
                self.error = err
                return events
            self.active, self.fails, self.ok_since = "primary", 0, None
            self._log(events, f"Backup line {backup} failed — traffic returned to "
                              f"{primary_name}. Open connections reset once.",
                      "warn", now_iso, change=True)
            return events
        if not p_ok:
            self.ok_since = None
            return events
        if self.ok_since is None:
            self.ok_since = now
        if now - self.ok_since < cfg["failback_delay_s"]:
            return events
        err = self._teardown(routes, backup)
        if err:
            self.error = err
            return events
        self.active, self.fails, self.ok_since = "primary", 0, None
        self._log(events, f"Primary line {primary_name} is back — traffic returned from "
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

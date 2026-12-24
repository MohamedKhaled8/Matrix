"""Isolated guest VLAN (802.1Q) — issue #113.

One optional guest VLAN on top of the LAN NIC: its own subnet, DHCP pool and DNS
(dnsmasq), reaching the internet only. Everything is rendered by pure functions
(testable) and applied by :class:`GuestVlan` through an injectable ``run``.

Kernel pieces (all idempotent, app-owned, removed cleanly when disabled):

* a VLAN link ``qvlan<id>`` on the LAN NIC with the gateway address;
* ``/etc/dnsmasq.d/quota-guest-vlan.conf`` — one DHCP scope (validated; the
  fragment is rolled back if dnsmasq does not come up, CLAUDE.md rule 5);
* ``inet quota_guest_vlan`` — a ``forward`` chain (guest -> RFC1918 dropped,
  nothing may start a connection INTO the guest VLAN, guest IPv6 dropped), an
  ``input`` chain (the box answers guests only for DNS, DHCP, ping and the
  dashboard port that serves the waiting page) and the guest masquerade.

IPv4 only (the guest VLAN carries no IPv6); a gateway with the feature off has
none of the above and behaves exactly as before. Per-person speed shaping hangs
off the LAN NIC and does not see tagged guest frames; usage counting does.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import time
import subprocess
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("quota.guest_vlan")

RunCommand = Callable[[list[str]], tuple[int, str]]

SETTING_KEY = "guest_vlan"
TABLE = "quota_guest_vlan"
DNSMASQ_FRAGMENT = Path("/etc/dnsmasq.d/quota-guest-vlan.conf")
NFT_FILE = Path("/run/quota-guest-vlan.nft")
DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "vlan_id": 20,
    "gateway_ip": "10.255.1.1",
    "prefix": 24,
    "pool_start": "",
    "pool_end": "",
}
_RFC1918 = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")
#: Other ranges a guest has no business reaching: CGNAT (also Tailscale
#: peers and an ISP-side admin network), IETF protocol assignments,
#: benchmarking, multicast and reserved/broadcast space (issue #126).
_NOT_FOR_GUESTS = ("100.64.0.0/10", "192.0.0.0/24", "198.18.0.0/15",
                   "224.0.0.0/4", "240.0.0.0/4")
#: A failed dnsmasq start is not retried every tick (that restarts household
#: DHCP/DNS in a loop); the next try waits this long unless the config changes.
DNSMASQ_RETRY_S = 300.0
_IF_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")


def _default_run(argv: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out"
    return proc.returncode, (proc.stdout or proc.stderr or "")


def iface_name(vlan_id: int) -> str:
    return f"qvlan{int(vlan_id)}"


def default_pool(net: ipaddress.IPv4Network, gateway: ipaddress.IPv4Address
                 ) -> tuple[str, str]:
    """First/last usable host after the gateway, leaving room at both ends."""
    hosts = [h for h in net.hosts() if h != gateway]
    if not hosts:
        raise ValueError("the guest subnet has no room for clients")
    if len(hosts) >= 60:
        return str(net.network_address + 50), str(net.broadcast_address - 5)
    return str(hosts[len(hosts) // 4]), str(hosts[-1])


def normalize(raw: dict[str, Any] | None,
              lan_networks: list[str] | None = None) -> dict[str, Any]:
    """Validate a saved/posted config and return the full normalized dict.

    Raises ``ValueError`` with a plain message. ``lan_networks`` are the LAN
    subnets the guest subnet must not overlap."""
    src = dict(DEFAULTS)
    src.update({k: v for k, v in (raw or {}).items() if k in DEFAULTS})
    try:
        vlan_id = int(src["vlan_id"])
        prefix = int(src["prefix"])
    except (TypeError, ValueError):
        raise ValueError("VLAN id and prefix must be numbers") from None
    if not 2 <= vlan_id <= 4094:
        raise ValueError("VLAN id must be between 2 and 4094")
    if not 16 <= prefix <= 29:
        raise ValueError("the subnet prefix must be between /16 and /29")
    try:
        gw = ipaddress.IPv4Address(str(src["gateway_ip"]).strip())
    except ValueError:
        raise ValueError("the gateway address is not a valid IPv4 address") from None
    if not gw.is_private:
        raise ValueError("the guest gateway must be a private address")
    net = ipaddress.ip_network(f"{gw}/{prefix}", strict=False)
    if gw in (net.network_address, net.broadcast_address):
        raise ValueError("the gateway cannot be the network or broadcast address")
    for other in lan_networks or []:
        try:
            if net.overlaps(ipaddress.ip_network(other, strict=False)):
                raise ValueError(f"the guest subnet {net} overlaps the LAN {other}")
        except ValueError as exc:
            if "overlaps" in str(exc):
                raise
    start = str(src.get("pool_start") or "").strip()
    end = str(src.get("pool_end") or "").strip()
    if not start or not end:
        start, end = default_pool(net, gw)
    try:
        a, b = ipaddress.IPv4Address(start), ipaddress.IPv4Address(end)
    except ValueError:
        raise ValueError("the DHCP range is not valid IPv4") from None
    if a not in net or b not in net or a > b:
        raise ValueError("the DHCP range must sit inside the guest subnet, start <= end")
    if a <= gw <= b:
        raise ValueError("the DHCP range must not contain the gateway address")
    return {"enabled": bool(src["enabled"]), "vlan_id": vlan_id,
            "gateway_ip": str(gw), "prefix": prefix,
            "pool_start": start, "pool_end": end}


def subnet_of(cfg: dict[str, Any]) -> str:
    return str(ipaddress.ip_network(f"{cfg['gateway_ip']}/{cfg['prefix']}", strict=False))


def in_subnet(ip: str, cfg: dict[str, Any]) -> bool:
    """Is ``ip`` inside the guest subnet? (only meaningful when enabled)"""
    if not cfg.get("enabled"):
        return False
    try:
        return ipaddress.ip_address(ip) in ipaddress.ip_network(subnet_of(cfg))
    except ValueError:
        return False


def dnsmasq_fragment(cfg: dict[str, Any],
                     dns_servers: list[str] | None = None) -> str:
    """Guest DHCP scope. ``dns_servers`` is the external-DNS list (issue #125);
    None/empty keeps the gateway itself as the guests' resolver."""
    net = ipaddress.ip_network(subnet_of(cfg))
    gw = cfg["gateway_ip"]
    dns = ",".join(dns_servers) if dns_servers else gw
    return (
        "# Matrix guest VLAN (generated, do not edit by hand).\n"
        f"interface={iface_name(cfg['vlan_id'])}\n"
        f"dhcp-range=set:guestvlan,{cfg['pool_start']},{cfg['pool_end']},"
        f"{net.netmask},2h\n"
        f"dhcp-option=tag:guestvlan,option:router,{gw}\n"
        f"dhcp-option=tag:guestvlan,option:dns-server,{dns}\n"
    )


def nft_ruleset(cfg: dict[str, Any], web_port: int,
                portal_port: int = 0, dns_servers: list[str] | None = None) -> str:
    """The whole ``inet quota_guest_vlan`` table, replaced atomically.

    In external-DNS mode the resolver usually sits on the LAN (RFC1918), which
    the isolation drop would otherwise eat: guests may reach exactly the
    configured DNS servers on port 53, nothing else private.

    ``portal_port`` is the plain-HTTP side door pending guests are sent to in
    HTTPS mode (0 = none): without it their redirect is dropped here."""
    ifn = iface_name(cfg["vlan_id"])
    net = subnet_of(cfg)
    gw = cfg["gateway_ip"]
    private = ", ".join(_RFC1918)
    dns_allow = "".join(
        f'    iifname "{ifn}" ip daddr {ip} {proto} dport 53 accept\n'
        for ip in (dns_servers or []) if ip != cfg["gateway_ip"]
        for proto in ("udp", "tcp"))
    other = ", ".join(_NOT_FOR_GUESTS)
    ports = f"53, {int(web_port)}"
    if portal_port and int(portal_port) != int(web_port):
        ports += f", {int(portal_port)}"
    return (
        f"table inet {TABLE}\n"
        f"delete table inet {TABLE}\n"
        f"table inet {TABLE} {{\n"
        "  chain forward {\n"
        "    type filter hook forward priority -110; policy accept;\n"
        f'    oifname "{ifn}" ct state new counter drop\n'
        f'    iifname "{ifn}" meta nfproto ipv6 counter drop\n'
        + dns_allow +
        f'    iifname "{ifn}" ip daddr {{ {private} }} counter drop\n'
        f'    iifname "{ifn}" ip daddr {{ {other} }} counter drop\n'
        "  }\n"
        # Guests always use the gateway's resolver: queries to any other
        # DNS server are redirected, so domain rules, per-device DNS rules
        # and browsing history apply to them like to LAN clients.
        "  chain dns_redirect {\n"
        "    type nat hook prerouting priority -100; policy accept;\n"
        f'    iifname "{ifn}" ip daddr != {gw} udp dport 53 dnat ip to {gw}:53\n'
        f'    iifname "{ifn}" ip daddr != {gw} tcp dport 53 dnat ip to {gw}:53\n'
        "  }\n"
        "  chain input {\n"
        "    type filter hook input priority -110; policy accept;\n"
        f'    iifname != "{ifn}" accept\n'
        "    ct state established,related accept\n"
        "    meta nfproto ipv6 icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } accept\n"
        "    udp dport { 53, 67 } accept\n"
        f"    tcp dport {{ {ports} }} accept\n"
        "    icmp type echo-request accept\n"
        "    counter drop\n"
        "  }\n"
        "  chain nat_post {\n"
        "    type nat hook postrouting priority 100; policy accept;\n"
        f'    ip saddr {net} oifname != "{ifn}" masquerade\n'
        "  }\n"
        "}\n"
    )


class GuestVlan:
    """Applies the normalized config to the host. Never raises."""

    def __init__(self, *, run: RunCommand | None = None,
                 dnsmasq_path: Path | None = None,
                 nft_path: Path | None = None) -> None:
        self.run = run or _default_run
        self.dnsmasq_path = dnsmasq_path or DNSMASQ_FRAGMENT
        self.nft_path = nft_path or NFT_FILE
        self._applied: str = ""        # cache key of the last good apply
        self._clean = False            # disabled and verified clean (skip probing)
        self._dns_failed_key = ""      # config whose dnsmasq start failed
        self._dns_retry_at = 0.0       # monotonic time of the next allowed retry
        self.last_error: str = ""

    # -- helpers ----------------------------------------------------------
    def _link_id(self, ifn: str) -> int | None:
        code, out = self.run(["ip", "-d", "-o", "link", "show", ifn])
        if code != 0:
            return None
        m = re.search(r"vlan protocol 802\.1Q id (\d+)", out)
        return int(m.group(1)) if m else -1

    @staticmethod
    def _parent_ok(link_out: str, parent: str) -> bool:
        """``qvlan20@eth0`` hangs off ``parent`` (unknown parent = ok)."""
        parts = link_out.split(":", 2)
        head = parts[1].strip() if len(parts) > 1 else ""
        return "@" not in head or head.split("@", 1)[1].strip() == parent

    def _link_healthy(self, ifn: str, cfg: dict[str, Any], parent: str) -> bool:
        """The link is up, hangs off the configured LAN card and carries the
        gateway address (a half-configured link used to pass as healthy)."""
        code, out = self.run(["ip", "-d", "-o", "link", "show", ifn])
        if code != 0 or not self._parent_ok(out, parent):
            return False
        m = re.search(r"<([^>]*)>", out)
        if not m or "UP" not in m.group(1).split(","):
            return False
        code, out = self.run(["ip", "-o", "-4", "addr", "show", "dev", ifn])
        return code == 0 and f"{cfg['gateway_ip']}/{cfg['prefix']}" in out

    def _table_present(self) -> bool:
        code, _ = self.run(["nft", "list", "table", "inet", TABLE])
        return code == 0

    def _guest_links(self) -> list[str]:
        """Every ``qvlan<id>`` link on the box, ours or left over from an
        earlier config. The ``qvlan`` name space is app-owned, so any such
        link that is not the configured one is a leak waiting to happen."""
        code, out = self.run(["ip", "-o", "link", "show"])
        if code != 0:
            return []
        names = []
        for line in out.splitlines():
            m = re.match(r"\d+:\s+(qvlan\d+)(?:@\S+)?:", line)
            if m:
                names.append(m.group(1))
        return names

    def _del_link(self, ifn: str) -> bool:
        """Delete a link; True only when it is really gone afterwards."""
        code, _ = self.run(["ip", "link", "del", ifn])
        return code == 0 or self._link_id(ifn) is None

    def _dnsmasq_active(self) -> bool:
        return self.run(["systemctl", "is-active", "--quiet", "dnsmasq"])[0] == 0

    def _write(self, path: Path, text: str) -> bool:
        try:
            if path.exists() and path.read_text(encoding="utf-8") == text:
                return False
            path.write_text(text, encoding="utf-8")
            return True
        except OSError as exc:
            raise RuntimeError(f"cannot write {path}: {exc}") from exc

    # -- public -----------------------------------------------------------
    def apply(self, cfg: dict[str, Any], parent: str, web_port: int,
              portal_port: int = 0, dns_servers: list[str] | None = None) -> bool:
        """Make the host match ``cfg`` (enabled) or tear it down (disabled).
        Cache-gated: a second call with the same input and a healthy kernel is
        a no-op. Returns True when the host matches the request."""
        if not cfg.get("enabled"):
            return self.remove(cfg)
        key = json.dumps([cfg, parent, web_port, dns_servers or [], portal_port], sort_keys=True)
        ifn = iface_name(cfg["vlan_id"])
        try:
            if not _IF_RE.match(parent or ""):
                raise RuntimeError("the LAN interface is not known yet")
            if (key == self._applied and self._link_id(ifn) == cfg["vlan_id"]
                    and self._table_present()
                    and self._guest_links() == [ifn]
                    and self._link_healthy(ifn, cfg, parent)):
                return True
            if (key == self._dns_failed_key
                    and time.monotonic() < self._dns_retry_at):
                # dnsmasq refused this scope a moment ago: do not restart
                # household DHCP/DNS every tick; wait or a config change.
                return False
            # Stale guest links first: an old qvlan<id> left up is not covered
            # by the new ruleset, so it must go before anything else changes.
            # If one cannot be deleted, stop here — the old table still
            # isolates it and the next tick retries.
            for stale in self._guest_links():
                if stale != ifn and not self._del_link(stale):
                    raise RuntimeError(f"cannot remove the old guest link {stale}")
            changed_dns = False
            cur = self._link_id(ifn)
            if cur == cfg["vlan_id"] and not self._parent_ok(
                    self.run(["ip", "-d", "-o", "link", "show", ifn])[1], parent):
                cur = -1                  # right id, wrong LAN card: rebuild
            if cur is not None and cur != cfg["vlan_id"]:
                if not self._del_link(ifn):
                    raise RuntimeError(f"cannot remove the old guest link {ifn}")
                cur = None
            # Firewall before the link comes up: the guest must never be up
            # without its isolation. The rules match by interface name, so
            # they can be installed before the link exists; a rejected
            # ruleset leaves the previous table (and a down/absent link).
            self.nft_path.write_text(nft_ruleset(cfg, web_port, portal_port, dns_servers), encoding="utf-8")
            code, out = self.run(["nft", "-f", str(self.nft_path)])
            if code != 0:
                raise RuntimeError(f"nft rejected the guest rules: {out.strip()}")
            if cur is None:
                code, out = self.run(["ip", "link", "add", "link", parent, "name",
                                      ifn, "type", "vlan", "id", str(cfg["vlan_id"])])
                if code != 0:
                    raise RuntimeError(f"cannot create the VLAN link: {out.strip()}")
                changed_dns = True       # bind-interfaces: dnsmasq must re-bind
            self.run(["ip", "addr", "flush", "dev", ifn])
            code, out = self.run(["ip", "addr", "add",
                                  f"{cfg['gateway_ip']}/{cfg['prefix']}", "dev", ifn])
            if code != 0:
                raise RuntimeError(f"cannot address {ifn}: {out.strip()}")
            code, out = self.run(["ip", "link", "set", ifn, "up"])
            if code != 0:
                raise RuntimeError(f"cannot bring {ifn} up: {out.strip()}")
            changed_dns |= self._write(self.dnsmasq_path, dnsmasq_fragment(cfg, dns_servers))
            if changed_dns:
                try:
                    self._restart_dnsmasq()
                except RuntimeError:
                    self._dns_failed_key = key
                    self._dns_retry_at = time.monotonic() + DNSMASQ_RETRY_S
                    raise
            self._dns_failed_key = ""
            self._applied = key
            self._clean = False
            self.last_error = ""
            log.info("guest VLAN %s up (%s)", ifn, subnet_of(cfg))
            return True
        except Exception as exc:  # noqa: BLE001 — optional feature, never kills a tick
            self._applied = ""
            self.last_error = str(exc)
            log.error("guest VLAN apply failed: %s", exc)
            return False

    def _restart_dnsmasq(self) -> None:
        self.run(["systemctl", "restart", "dnsmasq"])
        if not self._dnsmasq_active():
            # rule 5: a bad fragment must never leave the household without DHCP/DNS
            try:
                self.dnsmasq_path.unlink()
            except OSError:
                pass
            self.run(["systemctl", "restart", "dnsmasq"])
            raise RuntimeError("dnsmasq did not start with the guest scope; rolled back")

    def remove(self, cfg: dict[str, Any] | None = None) -> bool:
        """Remove every guest link, the DHCP scope and the firewall zone
        (idempotent). Links go first and the table last: if a link cannot be
        deleted, its isolation stays in place and the next tick retries —
        never an addressed interface without its rules."""
        if self._clean:
            return True
        try:
            links = self._guest_links()
            had_frag = self.dnsmasq_path.exists()
            if (not had_frag and not links
                    and not self._table_present() and not self._applied):
                self._clean = True
                return True
            for ifn in links:
                if not self._del_link(ifn):
                    raise RuntimeError(f"cannot remove the guest link {ifn}")
            code, out = self.run(["nft", "delete", "table", "inet", TABLE])
            if code != 0 and self._table_present():
                raise RuntimeError(f"cannot remove the guest firewall: {out.strip()}")
            if had_frag:
                self.dnsmasq_path.unlink()
                self.run(["systemctl", "restart", "dnsmasq"])
            self._applied = ""
            self._clean = True
            self.last_error = ""
            return True
        except Exception as exc:  # noqa: BLE001
            self._clean = False
            self.last_error = str(exc)
            log.error("guest VLAN removal failed: %s", exc)
            return False

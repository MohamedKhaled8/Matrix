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


def dnsmasq_fragment(cfg: dict[str, Any]) -> str:
    net = ipaddress.ip_network(subnet_of(cfg))
    gw = cfg["gateway_ip"]
    return (
        "# Netrex guest VLAN (generated, do not edit by hand).\n"
        f"interface={iface_name(cfg['vlan_id'])}\n"
        f"dhcp-range=set:guestvlan,{cfg['pool_start']},{cfg['pool_end']},"
        f"{net.netmask},2h\n"
        f"dhcp-option=tag:guestvlan,option:router,{gw}\n"
        f"dhcp-option=tag:guestvlan,option:dns-server,{gw}\n"
    )


def nft_ruleset(cfg: dict[str, Any], web_port: int) -> str:
    """The whole ``inet quota_guest_vlan`` table, replaced atomically."""
    ifn = iface_name(cfg["vlan_id"])
    net = subnet_of(cfg)
    private = ", ".join(_RFC1918)
    return (
        f"table inet {TABLE}\n"
        f"delete table inet {TABLE}\n"
        f"table inet {TABLE} {{\n"
        "  chain forward {\n"
        "    type filter hook forward priority -110; policy accept;\n"
        f'    oifname "{ifn}" ct state new counter drop\n'
        f'    iifname "{ifn}" meta nfproto ipv6 counter drop\n'
        f'    iifname "{ifn}" ip daddr {{ {private} }} counter drop\n'
        "  }\n"
        "  chain input {\n"
        "    type filter hook input priority -110; policy accept;\n"
        f'    iifname != "{ifn}" accept\n'
        "    ct state established,related accept\n"
        "    meta nfproto ipv6 icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } accept\n"
        "    udp dport { 53, 67 } accept\n"
        f"    tcp dport {{ 53, {int(web_port)} }} accept\n"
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
        self.last_error: str = ""

    # -- helpers ----------------------------------------------------------
    def _link_id(self, ifn: str) -> int | None:
        code, out = self.run(["ip", "-d", "-o", "link", "show", ifn])
        if code != 0:
            return None
        m = re.search(r"vlan protocol 802\.1Q id (\d+)", out)
        return int(m.group(1)) if m else -1

    def _table_present(self) -> bool:
        code, _ = self.run(["nft", "list", "table", "inet", TABLE])
        return code == 0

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
    def apply(self, cfg: dict[str, Any], parent: str, web_port: int) -> bool:
        """Make the host match ``cfg`` (enabled) or tear it down (disabled).
        Cache-gated: a second call with the same input and a healthy kernel is
        a no-op. Returns True when the host matches the request."""
        if not cfg.get("enabled"):
            return self.remove(cfg)
        key = json.dumps([cfg, parent, web_port], sort_keys=True)
        ifn = iface_name(cfg["vlan_id"])
        try:
            if not _IF_RE.match(parent or ""):
                raise RuntimeError("the LAN interface is not known yet")
            if (key == self._applied and self._link_id(ifn) == cfg["vlan_id"]
                    and self._table_present()):
                return True
            changed_dns = False
            cur = self._link_id(ifn)
            if cur is not None and cur != cfg["vlan_id"]:
                self.run(["ip", "link", "del", ifn])
                cur = None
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
            self.run(["ip", "link", "set", ifn, "up"])
            # firewall first: the guest must never be up without its isolation
            self.nft_path.write_text(nft_ruleset(cfg, web_port), encoding="utf-8")
            code, out = self.run(["nft", "-f", str(self.nft_path)])
            if code != 0:
                raise RuntimeError(f"nft rejected the guest rules: {out.strip()}")
            changed_dns |= self._write(self.dnsmasq_path, dnsmasq_fragment(cfg))
            if changed_dns:
                self._restart_dnsmasq()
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
        """Remove the VLAN link, DHCP scope and firewall zone (idempotent)."""
        if self._clean:
            return True
        try:
            vid = int((cfg or {}).get("vlan_id") or DEFAULTS["vlan_id"])
            ifn = iface_name(vid)
            had_frag = self.dnsmasq_path.exists()
            if (not had_frag and self._link_id(ifn) is None
                    and not self._table_present() and not self._applied):
                self._clean = True
                return True
            self.run(["nft", "delete", "table", "inet", TABLE])
            if self._link_id(ifn) is not None:
                self.run(["ip", "link", "del", ifn])
            if had_frag:
                self.dnsmasq_path.unlink()
                self.run(["systemctl", "restart", "dnsmasq"])
            self._applied = ""
            self._clean = True
            self.last_error = ""
            return True
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            log.error("guest VLAN removal failed: %s", exc)
            return False

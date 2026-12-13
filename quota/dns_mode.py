"""External DNS / DHCP-only mode (issue #125).

By default Netrex is the clients' DNS server: DHCP hands out the gateway
(``dhcp-option=6`` in the setup-owned ``quota-gateway.conf``), dnsmasq
forwards upstream, and the NAT table force-redirects every client port-53
packet to the box so filtering/history always apply.

In *external* mode a separate resolver (AdGuard Home, Pi-hole, …) does DNS
while Netrex keeps DHCP, routing, quota, shaping and the firewall:

* DHCP hands clients the configured external server(s) instead — via the
  app-owned fragment ``/etc/dnsmasq.d/quota-dns-mode.conf``; the untagged
  ``dhcp-option=6`` line is removed from ``quota-gateway.conf`` (the setup /
  topology scripts also omit it while the fragment exists) so the gateway is
  never advertised as a DNS server;
* dnsmasq's own DNS listener is off (``port=0`` in the fragment) — DHCP,
  RA/SLAAC and DHCPv6 keep working;
* the forced port-53 redirects in ``inet quota_nat prerouting`` are removed
  (otherwise queries to the external server would be hijacked to the box's
  now-dead listener) and restored when switching back;
* the IPv6 fragment advertises the configured IPv6 DNS servers (or none),
  independently of RA/SLAAC;
* guest-VLAN clients get the external servers too (see ``quota.guest_vlan``).

What stops working in external mode (the UI says so): browsing history,
domain blocklists and per-device DNS rules — all need the built-in resolver.
Quota, shaping and the firewall are IP-based and keep working. The box's own
resolver is untouched (it never used the client-facing listener).

Everything is reconciled on the maintenance tick (and immediately on save),
so the mode survives reboots, updates and LAN/WAN topology switches. In
built-in mode with no fragment present nothing here writes anything: an
existing install sees zero change.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("quota.dns_mode")

RunCommand = Callable[[list[str]], tuple[int, str]]

SETTING_KEY = "dns_mode"
FRAGMENT = Path("/etc/dnsmasq.d/quota-dns-mode.conf")
GATEWAY_CONF = Path("/etc/dnsmasq.d/quota-gateway.conf")
NFT_TABLE = "inet quota_nat"
DEFAULTS: dict[str, Any] = {
    "mode": "builtin",
    "primary": "",
    "secondary": "",
    "ipv6_servers": [],
    "ipv6_advertise": True,
}


def _default_run(argv: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out"
    return proc.returncode, (proc.stdout or proc.stderr or "")


def _ipv4(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        raise ValueError(f"the {label} DNS server is not a valid IPv4 address") from None


def normalize(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate a saved/posted config; ``ValueError`` with a plain message."""
    src = dict(DEFAULTS)
    src.update({k: v for k, v in (raw or {}).items() if k in DEFAULTS})
    mode = str(src["mode"] or "builtin").strip().lower()
    if mode not in ("builtin", "external"):
        raise ValueError("DNS mode must be 'builtin' or 'external'")
    primary = _ipv4(src["primary"], "primary")
    secondary = _ipv4(src["secondary"], "secondary")
    if secondary == primary:
        secondary = ""
    if mode == "external" and not primary:
        raise ValueError("enter the external DNS server address")
    servers = src["ipv6_servers"]
    if isinstance(servers, str):
        servers = [s for s in re.split(r"[\s,]+", servers) if s]
    clean6: list[str] = []
    for item in servers or []:
        try:
            addr = str(ipaddress.IPv6Address(str(item).strip()))
        except ValueError:
            raise ValueError(f"IPv6 DNS server {item!r} is not a valid IPv6 address") from None
        if addr not in clean6:
            clean6.append(addr)
    return {"mode": mode, "primary": primary, "secondary": secondary,
            "ipv6_servers": clean6[:3],
            "ipv6_advertise": bool(src["ipv6_advertise"])}


def is_external(cfg: dict[str, Any]) -> bool:
    return cfg.get("mode") == "external"


def external_servers(cfg: dict[str, Any]) -> list[str]:
    """The IPv4 servers clients are handed in external mode (primary first)."""
    return [s for s in (cfg.get("primary", ""), cfg.get("secondary", "")) if s]


def ipv6_dns_servers(cfg: dict[str, Any], gateway6: str) -> list[str]:
    """Servers the IPv6 fragment advertises (empty = advertise none)."""
    if not cfg.get("ipv6_advertise", True):
        return []
    if is_external(cfg):
        return list(cfg.get("ipv6_servers") or [])
    return [gateway6] if gateway6 else []


def warnings(cfg: dict[str, Any], *, gateway_ip: str = "",
             pool_start: str = "", pool_end: str = "") -> list[str]:
    """Non-blocking configuration warnings for the dashboard."""
    out: list[str] = []
    if not is_external(cfg):
        return out
    for server in external_servers(cfg):
        if gateway_ip and server == gateway_ip:
            out.append("The external DNS address is this gateway itself — "
                       "its DNS listener is off in external mode, so clients "
                       "would have no DNS.")
        try:
            if pool_start and pool_end and \
                    ipaddress.IPv4Address(pool_start) <= ipaddress.IPv4Address(server) \
                    <= ipaddress.IPv4Address(pool_end):
                out.append(f"The external DNS server {server} sits inside the "
                           "DHCP pool — reserve it as a static lease so it is "
                           "never handed to another device.")
        except ValueError:
            pass
    return out


def fragment(cfg: dict[str, Any]) -> str:
    """The app-owned dnsmasq fragment (external mode only; "" in built-in)."""
    if not is_external(cfg):
        return ""
    servers = ",".join(external_servers(cfg))
    return (
        "# Netrex external DNS mode (generated, do not edit by hand).\n"
        "# DHCP-only: the built-in DNS listener is off and clients are handed\n"
        "# the external resolver. Removing this file (built-in mode) restores\n"
        "# the gateway as the DNS server.\n"
        "port=0\n"
        f"dhcp-option=6,{servers}\n"
    )


_OPTION6_RE = re.compile(
    r"^\s*dhcp-option\s*=\s*(?:6|option:dns-server)\s*,.*$")


def patch_gateway_conf(text: str, cfg: dict[str, Any], gateway_ip: str) -> str:
    """Make the setup-owned fragment agree with the mode.

    External: drop its untagged ``dhcp-option=6`` (the app fragment hands out
    the external servers; two untagged option-6 lines would advertise the
    gateway too). Built-in: ensure exactly one ``dhcp-option=6,<gateway>``.
    Tagged per-device lines are never touched here."""
    existing = [l for l in text.splitlines() if _OPTION6_RE.match(l)]
    if not is_external(cfg) and len(existing) == 1 and re.match(
            rf"^\s*dhcp-option\s*=\s*(?:6|option:dns-server)\s*,\s*"
            rf"{re.escape(gateway_ip)}\s*(?:#.*)?$", existing[0]):
        return text if text.endswith("\n") else text + "\n"
    lines = [l for l in text.splitlines() if not _OPTION6_RE.match(l)]
    if not is_external(cfg) and gateway_ip:
        line = f"dhcp-option=6,{gateway_ip}"
        at = next((i + 1 for i, l in enumerate(lines)
                   if l.strip().startswith("dhcp-option=3,")), len(lines))
        lines.insert(at, line)
    return "\n".join(lines) + "\n"


# -- forced-DNS redirects -----------------------------------------------------

def _redirect_rules(client_subnet: str, ipv6_prefix: str) -> list[tuple[str, str]]:
    """(family marker, rule) for the four forced-DNS redirect rules."""
    rules = []
    if client_subnet:
        for proto in ("udp", "tcp"):
            rules.append(("ip saddr", f"ip saddr {client_subnet} {proto} "
                                      "dport 53 redirect to :53"))
    if ipv6_prefix:
        for proto in ("udp", "tcp"):
            rules.append(("ip6 saddr", f"ip6 saddr {ipv6_prefix} {proto} "
                                       "dport 53 redirect to :53"))
    return rules


def sync_redirects(run: RunCommand, *, external: bool,
                   client_subnet: str = "", ipv6_prefix: str = "") -> bool:
    """External: delete every port-53 redirect from the NAT prerouting chain.
    Built-in: make sure the redirect rules exist (the setup script's state).
    A missing table/chain (non-setup deployment) is left alone. Never raises;
    returns True when the chain matches the mode afterwards."""
    try:
        code, out = run(["nft", "-a", "list", "chain", NFT_TABLE, "prerouting"])
        if code != 0:
            return True
        if external:
            ok = True
            for line in out.splitlines():
                m = re.search(r"#\s*handle\s+(\d+)\s*$", line)
                if not m or "dport 53" not in line or "redirect" not in line:
                    continue
                dcode, dout = run(["nft", "delete", "rule", *NFT_TABLE.split(),
                                   "prerouting", "handle", m.group(1)])
                if dcode != 0:
                    ok = False
                    log.warning("could not remove a DNS redirect rule: %s",
                                dout.strip())
            return ok
        ok = True
        for marker, rule in _redirect_rules(client_subnet, ipv6_prefix):
            proto = "udp" if " udp " in rule else "tcp"
            has = any(marker in l and f"{proto} dport 53" in l and "redirect" in l
                      for l in out.splitlines())
            if not has:
                acode, aout = run(["nft", "add", "rule", NFT_TABLE,
                                   "prerouting", rule])
                if acode != 0:
                    ok = False
                    log.warning("could not restore a DNS redirect rule: %s",
                                aout.strip())
        return ok
    except Exception:  # noqa: BLE001 — never stalls a tick
        log.exception("DNS redirect sync failed")
        return False


class DnsMode:
    """Applies the normalized config to the host. Never raises."""

    def __init__(self, *, run: RunCommand | None = None,
                 fragment_path: Path | None = None,
                 gateway_conf_path: Path | None = None,
                 ipv6_fragment_path: Path | None = None) -> None:
        self.run = run or _default_run
        self.fragment_path = fragment_path or FRAGMENT
        self.gateway_conf_path = gateway_conf_path or GATEWAY_CONF
        self.ipv6_fragment_path = ipv6_fragment_path
        self.last_error = ""

    def _dnsmasq_active(self) -> bool:
        return self.run(["systemctl", "is-active", "--quiet", "dnsmasq"])[0] == 0

    @staticmethod
    def _read(path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return None

    def apply(self, cfg: dict[str, Any], *, gateway_ip: str,
              client_subnet: str = "", ipv6_prefix: str = "",
              ipv6_gateway: str = "", ipv6_enabled: bool = False) -> bool:
        """Make the host match ``cfg``. Idempotent; only restarts dnsmasq when
        a fragment actually changed. Returns True when the host matches."""
        external = is_external(cfg)
        try:
            # Desired dnsmasq files: path -> content (None = must not exist).
            desired: dict[Path, str | None] = {
                self.fragment_path: fragment(cfg) or None}
            gateway_text = self._read(self.gateway_conf_path)
            if gateway_text is not None:
                desired[self.gateway_conf_path] = patch_gateway_conf(
                    gateway_text, cfg, gateway_ip)
            if ipv6_enabled and ipv6_prefix:
                from quota.ipv6_setup import DNSMASQ_FRAGMENT, dnsmasq_fragment
                path = self.ipv6_fragment_path or DNSMASQ_FRAGMENT
                desired[path] = dnsmasq_fragment(
                    ipv6_prefix, ipv6_gateway,
                    dns_servers=ipv6_dns_servers(cfg, ipv6_gateway))
            before = {p: self._read(p) for p in desired}
            changed = {p: c for p, c in desired.items() if before[p] != c}

            # Order matters: going external, drop the hijack before the
            # listener goes away; going built-in, bring the listener back
            # before re-arming the hijack.
            if external:
                sync_redirects(self.run, external=True,
                               client_subnet=client_subnet,
                               ipv6_prefix=ipv6_prefix)
            if changed:
                for path, content in changed.items():
                    if content is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(content, encoding="utf-8")
                if not self._restart_dnsmasq():
                    for path, content in before.items():
                        if content is None:
                            path.unlink(missing_ok=True)
                        else:
                            path.write_text(content, encoding="utf-8")
                    self.run(["systemctl", "restart", "dnsmasq"])
                    raise RuntimeError(
                        "dnsmasq did not start with the DNS-mode config; "
                        "rolled back")
            if not external:
                sync_redirects(self.run, external=False,
                               client_subnet=client_subnet,
                               ipv6_prefix=ipv6_prefix)
            self.last_error = ""
            return True
        except Exception as exc:  # noqa: BLE001 — optional feature, never kills a tick
            self.last_error = str(exc)
            log.error("DNS mode apply failed: %s", exc)
            return False

    def _restart_dnsmasq(self) -> bool:
        code, out = self.run(["dnsmasq", "--test"])
        if code not in (0, 127):        # 127: no binary (dev box) — restart anyway
            log.error("dnsmasq config rejected: %s", out.strip())
            return False
        self.run(["systemctl", "restart", "dnsmasq"])
        return self._dnsmasq_active()

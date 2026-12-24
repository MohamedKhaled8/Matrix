"""What a box does on the LAN when it gives the network up or takes it.

Release (old box), in this order: DHCP off (dnsmasq standby fragment +
restart), PPPoE down (WAN mode), client gateway IP removed.
Take (new box), in this order: check the gateway IP is free (ARP), add it,
gratuitous ARP, DHCP on (fragment removed + restart), PPPoE up.

Every step logs and returns; nothing here raises (golden rule: one failing
step must not leave the box half-configured without saying so).
"""

from __future__ import annotations

import ipaddress
import logging
import os
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from quota.migration import probes

log = logging.getLogger("quota.migration")

STANDBY_FRAGMENT = "/etc/dnsmasq.d/quota-standby.conf"


def _default_run(argv: list[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)


@dataclass
class HostNetwork:
    lan_iface: str
    gateway_ip: str
    prefix: int = 24
    topology: str = "lan"
    standby_fragment: str = STANDBY_FRAGMENT
    dnsmasq_restart: str = "systemctl restart dnsmasq"
    dnsmasq_check: str = "systemctl is-active --quiet dnsmasq"
    ppp_start: str = "systemctl start quota-wan-ppp"
    ppp_stop: str = "systemctl stop quota-wan-ppp"
    run: Callable[[list[str]], tuple[int, str]] = field(default=_default_run)

    @classmethod
    def from_config(cls, cfg, mcfg=None) -> "HostNetwork":
        dhcp = getattr(cfg, "dhcp", None)
        mask = getattr(dhcp, "subnet", "255.255.255.0") or "255.255.255.0"
        try:
            prefix = ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen
        except ValueError:
            prefix = 24
        lan = (getattr(dhcp, "interface", "") or getattr(getattr(cfg, "shaping", None), "interface", "")
               or "")
        hn = cls(lan_iface=lan, gateway_ip=getattr(dhcp, "gateway_ip", "") or "",
                 prefix=prefix, topology=getattr(getattr(cfg, "engine", None), "topology", "lan"))
        if mcfg is not None:
            for k in ("standby_fragment", "dnsmasq_restart", "dnsmasq_check", "ppp_start", "ppp_stop"):
                v = getattr(mcfg, k, "")
                if v:
                    setattr(hn, k, v)
        if not hn.lan_iface:
            hn.lan_iface = hn.detect_lan_iface()
        return hn

    def detect_lan_iface(self) -> str:
        """The NIC that carries the gateway IP, else the default-route NIC."""
        rc, out = self.run(["ip", "-o", "-4", "addr", "show"])
        if rc == 0:
            for line in out.splitlines():
                parts = line.split()
                if len(parts) > 3 and parts[3].split("/")[0] == self.gateway_ip:
                    return parts[1]
        rc, out = self.run(["ip", "-o", "route", "show", "default"])
        if rc == 0 and " dev " in out:
            return out.split(" dev ", 1)[1].split()[0]
        return ""

    # -- state ---------------------------------------------------------------
    def has_gateway_ip(self) -> bool:
        rc, out = self.run(["ip", "-o", "-4", "addr", "show", "dev", self.lan_iface])
        return rc == 0 and f" {self.gateway_ip}/" in out

    def dhcp_running(self) -> bool:
        rc, _ = self.run(shlex.split(self.dnsmasq_check))
        return rc == 0 and not os.path.exists(self.standby_fragment)

    # -- standby gate on dnsmasq ----------------------------------------------
    def write_standby_fragment(self) -> bool:
        body = ("# Matrix STANDBY - another server owns this network.\n"
                "# Written by the app; removed when this box takes the network over.\n"
                f"no-dhcp-interface={self.lan_iface}\n")
        try:
            p = Path(self.standby_fragment)
            p.parent.mkdir(parents=True, exist_ok=True)
            if p.exists() and p.read_text() == body:
                return False
            p.write_text(body)
            return True
        except OSError as e:
            log.error("migration: cannot write %s: %s", self.standby_fragment, e)
            return False

    def remove_standby_fragment(self) -> bool:
        try:
            os.unlink(self.standby_fragment)
            return True
        except FileNotFoundError:
            return False
        except OSError as e:
            log.error("migration: cannot remove %s: %s", self.standby_fragment, e)
            return False

    def restart_dnsmasq(self) -> bool:
        rc, out = self.run(shlex.split(self.dnsmasq_restart))
        if rc != 0:
            log.error("migration: dnsmasq restart failed: %s", out)
        return rc == 0

    # -- release / take --------------------------------------------------------
    def no_redirects(self) -> None:
        """Never send ICMP redirects to clients. With the uplink and the client
        subnet on one NIC, a box that forwards a packet back out the same NIC
        may tell the client "use the router directly"; the client then skips
        the gateway (no NAT, no accounting) and loses the internet for minutes
        (the redirect is cached). Seen in the take-over test bench while the
        gateway address moved between boxes."""
        for name in ("all", "default", self.lan_iface):
            if not name:
                continue
            try:
                Path(f"/proc/sys/net/ipv4/conf/{name}/send_redirects").write_text("0")
            except OSError:
                pass

    def release(self) -> list[str]:
        steps: list[str] = []
        self.no_redirects()
        self.write_standby_fragment()
        steps.append("DHCP off" + ("" if self.restart_dnsmasq() else " (dnsmasq restart failed)"))
        if self.topology == "wan":
            rc, _ = self.run(shlex.split(self.ppp_stop))
            steps.append("PPPoE hung up" if rc == 0 else "PPPoE stop failed")
        rc, out = self.run(["ip", "addr", "del", f"{self.gateway_ip}/{self.prefix}",
                            "dev", self.lan_iface])
        steps.append(f"removed {self.gateway_ip} from {self.lan_iface}"
                     if rc == 0 or "Cannot assign" in out else f"remove IP failed: {out}")
        for s in steps:
            log.info("migration: release: %s", s)
        return steps

    def take(self) -> tuple[bool, list[str]]:
        steps: list[str] = []
        self.no_redirects()
        owner = "" if self.has_gateway_ip() else probes.arp_probe(self.lan_iface, self.gateway_ip)
        if owner:
            steps.append(f"{self.gateway_ip} is still used by {owner} - not taking it")
            log.error("migration: take: %s", steps[-1])
            return False, steps
        if not self.has_gateway_ip():
            rc, out = self.run(["ip", "addr", "add", f"{self.gateway_ip}/{self.prefix}",
                                "dev", self.lan_iface])
            if rc != 0:
                steps.append(f"add IP failed: {out}")
                log.error("migration: take: %s", steps[-1])
                return False, steps
        steps.append(f"added {self.gateway_ip} to {self.lan_iface}")
        probes.gratuitous_arp(self.lan_iface, self.gateway_ip)
        steps.append("gratuitous ARP sent")
        self.remove_standby_fragment()
        steps.append("DHCP on" + ("" if self.restart_dnsmasq() else " (dnsmasq restart failed)"))
        if self.topology == "wan":
            rc, _ = self.run(shlex.split(self.ppp_start))
            steps.append("PPPoE dialing" if rc == 0 else "PPPoE start failed")
        for s in steps:
            log.info("migration: take: %s", s)
        return True, steps

    def ensure_standby(self) -> None:
        """Boot in standby: DHCP must be off and the gateway IP must not be ours."""
        self.no_redirects()
        if self.write_standby_fragment():
            self.restart_dnsmasq()
        if self.gateway_ip and self.lan_iface and self.has_gateway_ip():
            self.run(["ip", "addr", "del", f"{self.gateway_ip}/{self.prefix}", "dev", self.lan_iface])
            log.warning("migration: standby box carried %s - removed", self.gateway_ip)

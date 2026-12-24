"""Before a FRESH box may serve: is anything already serving this network?

Three independent checks, any hit keeps the box in standby:
1. Matrix discovery (a peer that says it is serving),
2. DHCP probe (any DHCP server answering on the LAN NIC),
3. ARP duplicate-address probe for the client gateway IP.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from quota.migration import probes
from quota.migration.discovery import PORT as DISCO_PORT, scan_once

log = logging.getLogger("quota.migration")


@dataclass
class PreflightResult:
    matrix_peers: list[dict] = field(default_factory=list)
    dhcp_offers: list[dict] = field(default_factory=list)
    gateway_ip_owner: str = ""

    @property
    def conflict(self) -> bool:
        return bool(any(p.get("serving") for p in self.matrix_peers)
                    or self.dhcp_offers or self.gateway_ip_owner)

    def lines(self) -> list[str]:
        out = []
        for p in self.matrix_peers:
            out.append(f"Matrix '{p['hostname']}' at {p['addr']} - role {p['role']}, "
                       f"installed {p['installed_at'] or 'unknown'}, "
                       f"{'SERVING' if p['serving'] else 'not serving'}")
        for o in self.dhcp_offers:
            out.append(f"DHCP server {o['server_ip']} ({o['server_mac']}) offered {o['offered_ip']}")
        if self.gateway_ip_owner:
            out.append(f"gateway address already used by {self.gateway_ip_owner}")
        return out


async def run_preflight(store, *, lan_iface: str, gateway_ip: str, version: str = "",
                        seconds: float = 6.0, disco_port: int = DISCO_PORT) -> PreflightResult:
    res = PreflightResult()
    info = lambda: {"version": version, "pair_port": 47821, "serving": False}  # noqa: E731
    peers_task = asyncio.create_task(scan_once(store, info, seconds=seconds, port=disco_port))
    if lan_iface:
        offers = await asyncio.to_thread(probes.dhcp_probe, lan_iface, timeout=4.0)
        res.dhcp_offers = [o.__dict__ for o in offers]
        if gateway_ip:
            res.gateway_ip_owner = await asyncio.to_thread(probes.arp_probe, lan_iface, gateway_ip)
    res.matrix_peers = [p.public() for p in await peers_task]
    for line in res.lines():
        log.warning("preflight: %s", line)
    return res

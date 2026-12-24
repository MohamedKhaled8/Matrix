"""Conflict probes run before a box may serve the network.

* ``dhcp_probe``  — broadcast a DHCPDISCOVER on the LAN NIC and collect every
  DHCPOFFER (any DHCP server: another Matrix, a router with DHCP left on...).
  Uses a raw packet socket, so it works before the NIC has an IPv4 address.
* ``arp_probe``   — duplicate-address check: does anyone answer ARP for an IP?
* ``gratuitous_arp`` — after taking the gateway IP, tell every client the new
  MAC at once (their ARP caches would otherwise keep the old box's MAC).

Need root (CAP_NET_RAW). Every function returns a result, never raises.
"""

from __future__ import annotations

import logging
import os
import select
import socket
import struct
import time
from dataclasses import dataclass

from quota.arp_scan import (ETH_P_ARP, arp_request_frame, parse_arp_reply)

log = logging.getLogger("quota.migration")

ETH_P_IP = 0x0800
_MAGIC = b"\x63\x82\x53\x63"


@dataclass
class DhcpOffer:
    server_ip: str
    server_mac: str
    offered_ip: str


def iface_mac(iface: str) -> str:
    try:
        with open(f"/sys/class/net/{iface}/address", encoding="ascii") as fh:
            return fh.read().strip().lower()
    except OSError:
        return ""


def _checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack(f"!{len(data) // 2}H", data))
    s = (s >> 16) + (s & 0xFFFF)
    s += s >> 16
    return ~s & 0xFFFF


def build_discover(mac: str, xid: int) -> bytes:
    """Ethernet + IPv4 + UDP 68->67 DHCPDISCOVER, broadcast flag set."""
    chaddr = bytes.fromhex(mac.replace(":", ""))
    bootp = struct.pack("!BBBBIHH4s4s4s4s16s64s128s", 1, 1, 6, 0, xid, 0, 0x8000,
                        b"\0" * 4, b"\0" * 4, b"\0" * 4, b"\0" * 4,
                        chaddr + b"\0" * 10, b"\0" * 64, b"\0" * 128)
    opts = _MAGIC + bytes([53, 1, 1]) + bytes([55, 3, 1, 3, 6]) + b"\xff"
    payload = bootp + opts
    udp = struct.pack("!HHHH", 68, 67, 8 + len(payload), 0) + payload
    ip_hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0,
                         b"\0" * 4, b"\xff" * 4)
    ip_hdr = ip_hdr[:10] + struct.pack("!H", _checksum(ip_hdr)) + ip_hdr[12:]
    return b"\xff" * 6 + chaddr + struct.pack("!H", ETH_P_IP) + ip_hdr + udp


def parse_offer(frame: bytes, xid: int) -> DhcpOffer | None:
    if len(frame) < 14 + 20 + 8 + 240 or struct.unpack("!H", frame[12:14])[0] != ETH_P_IP:
        return None
    ihl = (frame[14] & 0x0F) * 4
    if frame[23] != 17:
        return None
    udp = 14 + ihl
    sport, dport = struct.unpack("!HH", frame[udp:udp + 4])
    if sport != 67 or dport != 68:
        return None
    b = frame[udp + 8:]
    if len(b) < 240 or b[0] != 2 or struct.unpack("!I", b[4:8])[0] != xid or b[236:240] != _MAGIC:
        return None
    yiaddr = socket.inet_ntoa(b[16:20])
    server = socket.inet_ntoa(frame[14 + 12:14 + 16])
    msg_type = None
    i = 240
    while i < len(b):
        code = b[i]
        if code == 255:
            break
        if code == 0:
            i += 1
            continue
        if i + 1 >= len(b):
            break
        ln = b[i + 1]
        val = b[i + 2:i + 2 + ln]
        if code == 53 and ln == 1:
            msg_type = val[0]
        elif code == 54 and ln == 4:
            server = socket.inet_ntoa(val)
        i += 2 + ln
    if msg_type != 2:
        return None
    smac = ":".join(f"{x:02x}" for x in frame[6:12])
    return DhcpOffer(server_ip=server, server_mac=smac, offered_ip=yiaddr)


def dhcp_probe(iface: str, *, timeout: float = 4.0, ignore_macs: set[str] | None = None) -> list[DhcpOffer]:
    """Every DHCP server answering on ``iface`` (excluding our own MACs)."""
    mac = iface_mac(iface)
    if not mac:
        return []
    ignore = {m.lower() for m in (ignore_macs or set())} | {mac}
    xid = struct.unpack("!I", os.urandom(4))[0]
    offers: dict[str, DhcpOffer] = {}
    try:
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_IP))
    except OSError as e:
        log.warning("dhcp probe: raw socket unavailable on %s (%s)", iface, e)
        return []
    try:
        s.bind((iface, 0))
        frame = build_discover(mac, xid)
        deadline = time.monotonic() + timeout
        next_send = 0.0
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            if now >= next_send:
                s.send(frame)
                next_send = now + 1.5
            r, _, _ = select.select([s], [], [], min(0.25, deadline - now))
            if not r:
                continue
            data = s.recv(4096)
            offer = parse_offer(data, xid)
            if offer and offer.server_mac not in ignore:
                offers[offer.server_mac] = offer
    except OSError as e:
        log.warning("dhcp probe on %s failed: %s", iface, e)
    finally:
        s.close()
    return list(offers.values())


def arp_probe(iface: str, ip: str, *, tries: int = 3, wait: float = 0.6) -> str:
    """MAC of whoever owns ``ip`` on ``iface`` ('' = the address is free)."""
    mac = iface_mac(iface)
    if not mac:
        return ""
    try:
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ARP))
    except OSError as e:
        log.warning("arp probe: raw socket unavailable on %s (%s)", iface, e)
        return ""
    try:
        s.bind((iface, 0))
        req = arp_request_frame(mac, "0.0.0.0", ip)   # RFC 5227 probe
        for _ in range(tries):
            s.send(req)
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                r, _, _ = select.select([s], [], [], max(0.0, deadline - time.monotonic()))
                if not r:
                    break
                got = parse_arp_reply(s.recv(2048))
                if got and got[0] == ip and got[1] != mac:
                    return got[1]
    except OSError as e:
        log.warning("arp probe on %s failed: %s", iface, e)
    finally:
        s.close()
    return ""


def gratuitous_arp(iface: str, ip: str, *, count: int = 3) -> bool:
    mac = iface_mac(iface)
    if not mac:
        return False
    try:
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ARP))
        try:
            s.bind((iface, 0))
            for _ in range(count):
                s.send(arp_request_frame(mac, ip, ip))
                time.sleep(0.2)
        finally:
            s.close()
        return True
    except OSError as e:
        log.warning("gratuitous ARP on %s failed: %s", iface, e)
        return False

"""LAN discovery between Matrix boxes (UDP 47820).

Two transports, so it works even when a standby box has no IPv4 address on
the client LAN yet:

* IPv6 link-local multicast to ``ff02::4e58`` on every LAN-side interface
  (every NIC has an fe80:: address without DHCP);
* IPv4 directed broadcast on every interface that has an IPv4 address.

Never sent on WAN/tunnel interfaces (ppp*, tun*, wg*, tailscale*, the VPN TUN).
Messages are small signed JSON: ``hello`` (who is there?) and ``here`` (I am).
Discovery is informational only: it can keep a box passive, it never makes a
box hand out data or change its network.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
import struct
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from quota.migration.crypto import b64d, b64e, sign_message, verify_message
from quota.migration.identity import IdentityStore, key_fingerprint, public_raw

log = logging.getLogger("quota.migration")

PORT = 47820
GROUP6 = "ff02::4e58"
PROTO = "matrix-disco/1"
MAX_DATAGRAM = 1400
_SKIP_PREFIXES = ("lo", "ppp", "tun", "tap", "wg", "tailscale", "quota-vpn",
                  "ifb", "docker", "veth", "virbr", "sing")
_ANSWERS_PER_SEC = 5


@dataclass
class Interface:
    name: str
    index: int
    ipv4: list[tuple[str, int]] = field(default_factory=list)   # (addr, prefix)


def _default_run(argv: list[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=5)
        return p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)


def lan_interfaces(run: Callable[[list[str]], tuple[int, str]] = _default_run) -> list[Interface]:
    rc, out = run(["ip", "-j", "addr", "show", "up"])
    if rc != 0:
        return []
    try:
        data = json.loads(out or "[]")
    except ValueError:
        return []
    result: list[Interface] = []
    for item in data:
        name = str(item.get("ifname") or "")
        if not name or name.startswith(_SKIP_PREFIXES) or "LOOPBACK" in (item.get("flags") or []):
            continue
        iface = Interface(name=name, index=int(item.get("ifindex") or 0))
        for a in item.get("addr_info") or []:
            if a.get("family") == "inet" and a.get("local"):
                iface.ipv4.append((a["local"], int(a.get("prefixlen") or 32)))
        if iface.index:
            result.append(iface)
    return result


@dataclass
class Peer:
    instance_id: str
    hostname: str
    version: str
    role: str
    epoch: int
    serving: bool
    installed_at: str
    network_id: str
    pair_port: int
    key_fp: str
    public_key: str
    addr: str                     # where to reach its pair port
    iface: str
    users: int = 0
    devices: int = 0
    last_seen: float = 0.0

    def public(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        d.pop("public_key", None)
        d["age_s"] = round(time.monotonic() - self.last_seen, 1)
        return d


def parse_message(raw: bytes) -> dict | None:
    """Validate an incoming datagram; None for anything malformed or unsigned."""
    if not raw or len(raw) > MAX_DATAGRAM:
        return None
    try:
        msg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(msg, dict) or msg.get("proto") != PROTO \
            or msg.get("type") not in ("hello", "here"):
        return None
    try:
        pub = b64d(msg.get("pub", ""), size=32)
    except (ValueError, TypeError):
        return None
    if not verify_message(msg, pub):
        return None
    for k in ("instance_id", "hostname", "version", "role", "installed_at", "network_id"):
        if not isinstance(msg.get(k, ""), str) or len(str(msg.get(k, ""))) > 128:
            return None
    try:
        msg["epoch"] = int(msg.get("epoch", 0))
        msg["pair_port"] = int(msg.get("pair_port", 0))
        msg["users"] = int(msg.get("users", 0))
        msg["devices"] = int(msg.get("devices", 0))
    except (TypeError, ValueError):
        return None
    if not 0 < msg["pair_port"] < 65536:
        return None
    msg["key_fp"] = key_fingerprint(pub)
    return msg


class _Proto(asyncio.DatagramProtocol):
    def __init__(self, owner: "DiscoveryService", family: int):
        self.owner = owner
        self.family = family

    def datagram_received(self, data: bytes, addr: Any) -> None:
        try:
            self.owner._on_datagram(data, addr, self.family)
        except Exception:  # noqa: BLE001 - one bad packet must not kill discovery
            log.exception("discovery: bad datagram from %s", addr)


class DiscoveryService:
    """Answers ``hello`` and announces itself; keeps a table of peers."""

    def __init__(self, store: IdentityStore, info: Callable[[], dict[str, Any]], *,
                 port: int = PORT, run: Callable[[list[str]], tuple[int, str]] = _default_run,
                 announce_every: float = 60.0):
        self.store = store
        self.info = info
        self.port = port
        self.run = run
        self.announce_every = announce_every
        self.peers: dict[str, Peer] = {}
        self._t4: asyncio.DatagramTransport | None = None
        self._t6: asyncio.DatagramTransport | None = None
        self._task: asyncio.Task | None = None
        self._answers: dict[str, list[float]] = {}
        self.on_peer: Callable[[Peer], None] | None = None

    # -- lifecycle -------------------------------------------------------------
    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        s4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s4.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s4.bind(("0.0.0.0", self.port))
        s4.setblocking(False)
        self._t4, _ = await loop.create_datagram_endpoint(
            lambda: _Proto(self, socket.AF_INET), sock=s4)
        try:
            s6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            s6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            s6.bind(("::", self.port))
            s6.setblocking(False)
            self._join_groups(s6)
            self._t6, _ = await loop.create_datagram_endpoint(
                lambda: _Proto(self, socket.AF_INET6), sock=s6)
        except OSError as e:
            log.warning("discovery: IPv6 multicast unavailable (%s) - IPv4 only", e)
        self._task = asyncio.create_task(self._announce_loop())
        log.info("discovery: listening on UDP %d (v4 broadcast + %s)", self.port, GROUP6)

    def _join_groups(self, s6: socket.socket) -> None:
        group = socket.inet_pton(socket.AF_INET6, GROUP6)
        for iface in lan_interfaces(self.run):
            try:
                s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP,
                              group + struct.pack("@I", iface.index))
            except OSError:
                pass   # already joined / no IPv6 on that NIC

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        for t in (self._t4, self._t6):
            if t is not None:
                t.close()

    # -- messages --------------------------------------------------------------
    def _message(self, kind: str, nonce: str = "") -> bytes:
        ident = self.store.identity
        assert ident is not None
        info = self.info()
        body = {
            "proto": PROTO, "type": kind, "nonce": nonce or b64e(os.urandom(12)),
            "ts": int(time.time()),
            "instance_id": ident.instance_id, "installed_at": ident.installed_at,
            "role": ident.role, "epoch": ident.epoch, "network_id": ident.network_id,
            "hostname": socket.gethostname()[:64], "pub": b64e(public_raw(self.store.key())),
            "version": str(info.get("version", "")), "serving": bool(info.get("serving")),
            "pair_port": int(info.get("pair_port", 0)),
            "users": int(info.get("users", 0)), "devices": int(info.get("devices", 0)),
        }
        return json.dumps(sign_message(self.store.key(), body)).encode()

    def send_hello(self) -> None:
        self._broadcast(self._message("hello"))

    def _broadcast(self, payload: bytes) -> None:
        for iface in lan_interfaces(self.run):
            if self._t6 is not None:
                try:
                    self._t6.sendto(payload, (GROUP6, self.port, 0, iface.index))
                except OSError:
                    pass
            if self._t4 is not None:
                for addr, prefix in iface.ipv4:
                    bcast = str(ipaddress.ip_interface(f"{addr}/{prefix}").network.broadcast_address)
                    try:
                        self._t4.sendto(payload, (bcast, self.port))
                    except OSError:
                        pass

    async def _announce_loop(self) -> None:
        # a few fast hellos at start, then a periodic announcement
        for _ in range(3):
            self.send_hello()
            await asyncio.sleep(2)
        while True:
            try:
                self._broadcast(self._message("here"))
            except Exception:  # noqa: BLE001
                log.exception("discovery: announce failed")
            await asyncio.sleep(self.announce_every)

    def _allow_answer(self, src: str) -> bool:
        now = time.monotonic()
        hist = [t for t in self._answers.get(src, []) if now - t < 1.0]
        if len(hist) >= _ANSWERS_PER_SEC:
            self._answers[src] = hist
            return False
        hist.append(now)
        self._answers[src] = hist
        return True

    def _on_datagram(self, data: bytes, addr: Any, family: int) -> None:
        msg = parse_message(data)
        ident = self.store.identity
        if msg is None or ident is None or msg["instance_id"] == ident.instance_id:
            return
        src = addr[0]
        iface = ""
        if family == socket.AF_INET6:
            scope = addr[3] if len(addr) > 3 else 0
            try:
                iface = socket.if_indextoname(scope) if scope else ""
            except OSError:
                iface = ""
            if src.startswith("fe80") and iface and "%" not in src:
                src = f"{src}%{iface}"
        self._remember(msg, src, iface, family)
        if msg["type"] == "hello" and self._allow_answer(addr[0]):
            reply = self._message("here", nonce=str(msg.get("nonce", "")))
            transport = self._t6 if family == socket.AF_INET6 else self._t4
            if transport is not None:
                transport.sendto(reply, addr)

    def _remember(self, msg: dict, src: str, iface: str, family: int) -> None:
        old = self.peers.get(msg["instance_id"])
        # prefer an IPv4 address to reach the pair port when we have one
        if old and family == socket.AF_INET6 and ":" not in old.addr \
                and time.monotonic() - old.last_seen < 180:
            src, iface = old.addr, old.iface or iface
        peer = Peer(instance_id=msg["instance_id"], hostname=msg["hostname"],
                    version=msg["version"], role=msg["role"], epoch=msg["epoch"],
                    serving=bool(msg.get("serving")), installed_at=msg["installed_at"],
                    network_id=msg["network_id"], pair_port=msg["pair_port"],
                    key_fp=msg["key_fp"], public_key=msg["pub"], addr=src, iface=iface,
                    users=msg["users"], devices=msg["devices"], last_seen=time.monotonic())
        is_new = old is None
        self.peers[peer.instance_id] = peer
        if is_new:
            log.info("discovery: found Matrix %s (%s) at %s - role %s, epoch %d, installed %s",
                     peer.hostname, peer.key_fp, peer.addr, peer.role, peer.epoch,
                     peer.installed_at)
        if self.on_peer is not None:
            self.on_peer(peer)

    def live_peers(self, max_age: float = 180.0) -> list[Peer]:
        now = time.monotonic()
        return [p for p in self.peers.values() if now - p.last_seen <= max_age]


async def scan_once(store: IdentityStore, info: Callable[[], dict[str, Any]], *,
                    seconds: float = 6.0, port: int = PORT,
                    run: Callable[[list[str]], tuple[int, str]] = _default_run) -> list[Peer]:
    """Preflight: send hellos for ``seconds`` and return who answered."""
    svc = DiscoveryService(store, info, port=port, run=run, announce_every=3600)
    await svc.start()
    try:
        await asyncio.sleep(seconds)
    finally:
        await svc.stop()
    return svc.live_peers()

"""Runs discovery, the pairing server and the take-over state machine.

New box (standby) drives it: pick the old server -> TLS connect -> commit /
reveal -> the old box SHOWS an 8-digit code, the engineer TYPES it here ->
the old box's admin clicks Approve -> "Take over now" -> the old box freezes
edits, sends the bundle, releases the network -> this box installs the data,
restarts, takes the network, checks its health and reports back. If the
health check fails the new box lets go again and the old box takes the
network back with its frozen copy.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import ipaddress
import json
import logging
import os
import shlex
import socket
import ssl
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import NameOID

from quota.migration import bundle as _bundle
from quota.migration import crypto as C
from quota.migration import probes
from quota.migration.discovery import PORT as DISCO_PORT, DiscoveryService, Peer
from quota.migration.hostnet import HostNetwork
from quota.migration.identity import (ROLE_ACTIVE, ROLE_STANDBY, IdentityStore,
                                      key_fingerprint, public_raw)

log = logging.getLogger("quota.migration")

PAIR_PORT = 47821
MAX_FRAME = 4 * 1024 * 1024
CHUNK = 1024 * 1024
CODE_TTL = 300.0
APPROVE_TTL = 600.0
HEALTH_WAIT = 180.0
MAX_FAILED = 3
FAIL_WINDOW = 600.0


class MigrationError(RuntimeError):
    pass


# -- framing ----------------------------------------------------------------
async def send_frame(w: asyncio.StreamWriter, payload: bytes, kind: bytes = b"J") -> None:
    w.write(struct.pack("!cI", kind, len(payload)) + payload)
    await w.drain()


async def recv_frame(r: asyncio.StreamReader, timeout: float = 30.0) -> tuple[bytes, bytes]:
    head = await asyncio.wait_for(r.readexactly(5), timeout)
    kind, n = struct.unpack("!cI", head)
    if n > MAX_FRAME:
        raise MigrationError("frame too large")
    return kind, await asyncio.wait_for(r.readexactly(n), timeout)


async def send_json(w, obj: dict) -> None:
    await send_frame(w, json.dumps(obj).encode())


async def recv_json(r, timeout: float = 30.0) -> dict:
    kind, data = await recv_frame(r, timeout)
    if kind != b"J":
        raise MigrationError("expected a JSON frame")
    obj = json.loads(data)
    if not isinstance(obj, dict):
        raise MigrationError("bad message")
    return obj


async def send_sealed(w, sealer: C.Sealer, obj: dict | bytes) -> None:
    if isinstance(obj, dict):
        await send_frame(w, sealer.seal(json.dumps(obj).encode()), b"S")
    else:
        await send_frame(w, sealer.seal(obj), b"B")


async def recv_sealed(r, sealer: C.Sealer, peer_dir: bytes, timeout: float = 60.0) -> dict | bytes:
    kind, data = await recv_frame(r, timeout)
    if kind not in (b"S", b"B"):
        raise MigrationError("expected a sealed frame")
    plain = sealer.open(data, peer_dir)
    return json.loads(plain) if kind == b"S" else plain


# -- TLS with the identity key ------------------------------------------------
def make_tls(store: IdentityStore, folder: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    key = store.key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "netrex-" + store.fingerprint())])
    now = _dt.datetime.now(_dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - _dt.timedelta(days=1))
            .not_valid_after(now + _dt.timedelta(days=3650)).sign(key, None))
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    cpath, kpath = folder / "pair-cert.pem", folder / "pair-key.pem"
    cpath.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    kpath.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                        serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()))
    os.chmod(kpath, 0o600)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.minimum_version = ssl.TLSVersion.TLSv1_3
    server.load_cert_chain(str(cpath), str(kpath))
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.minimum_version = ssl.TLSVersion.TLSv1_3
    client.check_hostname = False
    client.verify_mode = ssl.CERT_NONE      # pinned by key fingerprint below
    return server, client


def peer_cert_fp(writer: asyncio.StreamWriter) -> str:
    ssl_obj = writer.get_extra_info("ssl_object")
    der = ssl_obj.getpeercert(binary_form=True) if ssl_obj else None
    if not der:
        return ""
    pub = x509.load_der_x509_certificate(der).public_key()
    raw = pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return key_fingerprint(raw)


def _local_source(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_link_local or ip.is_loopback


@dataclass
class Session:
    side: str                      # "new" | "old"
    state: str
    peer: dict[str, Any] = field(default_factory=dict)
    code: str = ""
    error: str = ""
    steps: list[dict] = field(default_factory=list)
    created: float = field(default_factory=time.monotonic)
    summary: dict[str, Any] = field(default_factory=dict)
    # runtime only
    secrets: C.SessionSecrets | None = None
    sealer: C.Sealer | None = None
    reader: Any = None
    writer: Any = None
    peer_pub: bytes = b""
    approve_evt: asyncio.Event = field(default_factory=asyncio.Event)
    code_evt: asyncio.Event = field(default_factory=asyncio.Event)
    go_evt: asyncio.Event = field(default_factory=asyncio.Event)
    health_evt: asyncio.Event = field(default_factory=asyncio.Event)
    health: dict = field(default_factory=dict)
    typed_code: str = ""
    approved: bool = False

    def step(self, text: str, level: str = "info") -> None:
        self.steps.append({"t": _dt.datetime.now().strftime("%H:%M:%S"), "text": text,
                           "level": level})
        (log.warning if level == "warn" else log.error if level == "error" else log.info)(
            "migration[%s]: %s", self.side, text)

    def public(self) -> dict[str, Any]:
        out = {"side": self.side, "state": self.state, "peer": self.peer, "error": self.error,
               "steps": self.steps[-40:], "summary": self.summary}
        if self.side == "old" and self.state == "code_shown" and self.code:
            out["code"] = C.format_code(self.code)
        return out


class MigrationManager:
    def __init__(self, cfg, *, config_path: str, store: IdentityStore,
                 hostnet: HostNetwork, version: str,
                 counts: Callable[[], Awaitable[dict[str, int]]] | None = None,
                 on_restart: Callable[[], None] | None = None,
                 before_snapshot: Callable[[], Awaitable[None]] | None = None,
                 on_event: Callable[[str, str], Awaitable[None]] | None = None,
                 pair_port: int = PAIR_PORT, disco_port: int = DISCO_PORT,
                 health_cmd: str = ""):
        self.cfg = cfg
        self.config_path = config_path
        self.store = store
        self.hostnet = hostnet
        self.version = version
        self._counts = counts
        self._on_restart = on_restart
        self._before_snapshot = before_snapshot
        self._on_event = on_event
        self.pair_port = pair_port
        self.health_cmd = health_cmd
        self.session: Session | None = None
        self.frozen = False
        self.cached_counts: dict[str, int] = {}
        self.disco = DiscoveryService(store, self._disco_info, port=disco_port)
        self._server: asyncio.base_events.Server | None = None
        self._tls_server: ssl.SSLContext | None = None
        self._tls_client: ssl.SSLContext | None = None
        self._failed: list[float] = []
        self._tasks: set[asyncio.Task] = set()

    # -- basics -------------------------------------------------------------------
    @property
    def identity(self):
        assert self.store.identity is not None
        return self.store.identity

    def may_serve(self) -> bool:
        return self.identity.role == ROLE_ACTIVE

    def _disco_info(self) -> dict[str, Any]:
        return {"version": self.version, "pair_port": self.pair_port,
                "serving": self.may_serve() and not self.frozen,
                "users": self.cached_counts.get("users", 0),
                "devices": self.cached_counts.get("devices", 0)}

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    async def _event(self, text: str, level: str = "info") -> None:
        if self._on_event is not None:
            try:
                await self._on_event(text, level)
            except Exception:  # noqa: BLE001
                log.exception("migration: event log failed")

    async def start(self) -> None:
        self._tls_server, self._tls_client = make_tls(self.store, self.store.dir / "migration")
        if self._counts is not None:
            try:
                self.cached_counts = await self._counts()
            except Exception:  # noqa: BLE001
                pass
        await self.disco.start()
        self._spawn(self._counts_loop())
        self._server = await asyncio.start_server(
            self._handle_conn, host=None, port=self.pair_port, ssl=self._tls_server)
        log.info("migration: pairing server on TCP %d (role %s, epoch %d, key %s)",
                 self.pair_port, self.identity.role, self.identity.epoch, self.store.fingerprint())

    async def _counts_loop(self) -> None:
        """Keep the people/device counts that discovery advertises current."""
        while self._counts is not None:
            await asyncio.sleep(30)
            try:
                self.cached_counts = await self._counts()
            except Exception:  # noqa: BLE001
                pass

    async def stop(self) -> None:
        await self.disco.stop()
        if self._server is not None:
            self._server.close()
        for t in list(self._tasks):
            t.cancel()

    def status(self) -> dict[str, Any]:
        ident = self.identity
        return {
            "role": ident.role, "epoch": ident.epoch, "instance_id": ident.instance_id,
            "installed_at": ident.installed_at, "network_id": ident.network_id,
            "hostname": socket.gethostname(), "key_fp": self.store.fingerprint(),
            "frozen": self.frozen, "serving": self.may_serve(),
            "last_handover": ident.last_handover,
            "takeover_pending": bool(ident.takeover),
            "peers": [p.public() for p in sorted(self.disco.live_peers(),
                                                 key=lambda p: (not p.serving, p.installed_at))],
            "session": self.session.public() if self.session else None,
        }

    def scan(self) -> None:
        self.disco.send_hello()

    def _busy(self) -> bool:
        s = self.session
        return bool(s and s.state not in ("done", "failed", "cancelled", "rolled_back", "moved"))

    def cancel(self) -> None:
        s = self.session
        if s and self._busy() and s.state in ("connecting", "enter_code", "code_shown",
                                               "awaiting_approval", "ready"):
            s.state, s.error = "cancelled", "cancelled by the admin"
            s.step("cancelled by the admin", "warn")
            for ev in (s.code_evt, s.approve_evt, s.go_evt):
                ev.set()
            if s.writer is not None:
                s.writer.close()

    # =========================== NEW BOX side ======================================
    async def connect(self, instance_id: str = "", addr: str = "", port: int = 0) -> dict:
        if self.may_serve():
            raise MigrationError("this box is already serving the network")
        if self._busy():
            raise MigrationError("a migration is already in progress")
        peer: Peer | None = self.disco.peers.get(instance_id) if instance_id else None
        host = peer.addr if peer else addr
        port = peer.pair_port if peer else (port or PAIR_PORT)
        if not host:
            raise MigrationError("choose a server or type its IP address")
        s = Session(side="new", state="connecting",
                    peer={"hostname": peer.hostname if peer else host, "addr": host, "port": port,
                          "key_fp": peer.key_fp if peer else "",
                          "installed_at": peer.installed_at if peer else "",
                          "version": peer.version if peer else ""})
        self.session = s
        s.step(f"connecting to {s.peer['hostname']} at {host}:{port}")
        self._spawn(self._run_new(s, host, port, peer.key_fp if peer else ""))
        return s.public()

    async def submit_code(self, typed: str) -> dict:
        s = self.session
        if not s or s.side != "new" or s.state != "enter_code":
            raise MigrationError("no pairing is waiting for a code")
        s.typed_code = typed
        s.code_evt.set()
        await asyncio.sleep(0.2)
        return s.public()

    async def takeover(self) -> dict:
        s = self.session
        if not s or s.side != "new" or s.state != "ready":
            raise MigrationError("the old server has not approved yet")
        s.go_evt.set()
        return s.public()

    async def _run_new(self, s: Session, host: str, port: int, expected_fp: str) -> None:
        try:
            await self._new_handshake(s, host, port, expected_fp)
            await self._new_transfer(s)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            if s.state not in ("cancelled",):
                s.state, s.error = "failed", str(e) or e.__class__.__name__
                s.step(f"stopped: {s.error}", "error")
            if s.writer is not None:
                s.writer.close()

    async def _new_handshake(self, s: Session, host: str, port: int, expected_fp: str) -> None:
        r, w = await asyncio.wait_for(asyncio.open_connection(
            host, port, ssl=self._tls_client), 10)
        s.reader, s.writer = r, w
        fp = peer_cert_fp(w)
        if expected_fp and fp != expected_fp:
            raise MigrationError(f"server key {fp} is not the one discovery showed ({expected_fp})")
        s.peer["key_fp"] = fp
        s.step(f"secure channel open, server key {fp}")
        eph = C.Ephemeral.new()
        my_pub = public_raw(self.store.key())
        commit = C.commitment(eph.pub, eph.nonce)
        await send_json(w, {"t": "commit", "proto": C.PAIR_PROTO, "id_pub": C.b64e(my_pub),
                            "commit": C.b64e(commit), "info": self._my_info()})
        m = await recv_json(r)
        if m.get("t") == "refused":
            raise MigrationError(m.get("reason", "refused"))
        if m.get("t") != "reveal_old":
            raise MigrationError("unexpected answer")
        old_pub = C.b64d(m["id_pub"], size=32)
        if key_fingerprint(old_pub) != fp:
            raise MigrationError("identity key differs from the TLS key")
        o_eph, o_nonce = C.b64d(m["eph"], size=32), C.b64d(m["nonce"], size=16)
        if not C.verify_message(m, old_pub):
            raise MigrationError("bad signature from the server")
        s.peer.update({k: m["info"].get(k) for k in ("hostname", "installed_at", "version",
                                                     "role", "epoch", "users", "devices",
                                                     "instance_id", "network_id")})
        await send_json(w, C.sign_message(self.store.key(), {
            "t": "reveal_new", "eph": C.b64e(eph.pub), "nonce": C.b64e(eph.nonce)}))
        sec = C.derive(eph, o_eph, new_id_pub=my_pub, old_id_pub=old_pub,
                       new_eph_pub=eph.pub, old_eph_pub=o_eph,
                       new_nonce=eph.nonce, old_nonce=o_nonce)
        s.secrets, s.peer_pub = sec, old_pub
        s.sealer = C.Sealer(sec.key, sec.session_id, b"N")
        s.state = "enter_code"
        s.step(f"type the code shown on {s.peer.get('hostname')}'s dashboard")
        try:
            await asyncio.wait_for(s.code_evt.wait(), CODE_TTL)
        except asyncio.TimeoutError:
            raise MigrationError("no code typed within 5 minutes") from None
        if s.state == "cancelled":
            await send_json(w, {"t": "abort", "reason": "cancelled"})
            raise MigrationError("cancelled")
        if not C.codes_match(sec.code, s.typed_code):
            await send_json(w, {"t": "abort", "reason": "wrong code"})
            raise MigrationError("wrong code - pairing ended. Start again to get a new code")
        await send_sealed(w, s.sealer, {"t": "confirm",
                                        "tag": C.confirm_tag(sec.key, "new-confirm", sec.session_id)})
        m = await recv_sealed(r, s.sealer, b"O")
        if not isinstance(m, dict) or m.get("tag") != C.confirm_tag(sec.key, "old-confirm", sec.session_id):
            raise MigrationError("server failed the key confirmation")
        s.state = "awaiting_approval"
        s.step("code matched - waiting for Approve on the old server")
        m = await recv_sealed(r, s.sealer, b"O", timeout=APPROVE_TTL)
        if not isinstance(m, dict) or m.get("t") != "approved":
            raise MigrationError("the old server's admin did not approve")
        s.summary = m.get("summary", {})
        s.state = "ready"
        s.step("old server approved - ready to take over")

    def _my_info(self) -> dict:
        ident = self.identity
        return {"hostname": socket.gethostname(), "instance_id": ident.instance_id,
                "installed_at": ident.installed_at, "version": self.version,
                "role": ident.role, "epoch": ident.epoch, "network_id": ident.network_id,
                "users": self.cached_counts.get("users", 0),
                "devices": self.cached_counts.get("devices", 0)}

    async def _new_transfer(self, s: Session) -> None:
        r, w, sealer = s.reader, s.writer, s.sealer
        await s.go_evt.wait()
        if s.state == "cancelled":
            raise MigrationError("cancelled")
        s.state = "transferring"
        s.step("take-over started: asking the old server for its data")
        await send_sealed(w, sealer, {"t": "takeover"})
        head = await recv_sealed(r, sealer, b"O", timeout=120)
        if not isinstance(head, dict) or head.get("t") != "bundle":
            raise MigrationError("server did not send its data")
        size, chunks = int(head["size"]), int(head["chunks"])
        buf = bytearray()
        for _ in range(chunks):
            part = await recv_sealed(r, sealer, b"O", timeout=120)
            if not isinstance(part, bytes):
                raise MigrationError("bad data chunk")
            buf += part
        if len(buf) != size:
            raise MigrationError("data size mismatch")
        s.step(f"received {size / 1024:.0f} KB (encrypted, {chunks} chunk(s))")
        staging = self.store.dir / "migration" / "staging"
        try:
            staged = await asyncio.to_thread(_bundle.stage_bundle, bytes(buf), staging)
        except _bundle.BundleError as e:
            await send_sealed(w, sealer, {"t": "staged", "ok": False, "error": str(e)})
            raise MigrationError(f"data check failed: {e}") from e
        s.summary = staged.summary
        s.step("data verified: hashes, integrity check, row counts "
               f"({staged.summary['users']} users, {staged.summary['devices']} devices, "
               f"{staged.summary['static_leases']} reservations)")
        for wmsg in staged.warnings:
            s.step(f"warning: {wmsg}", "warn")
        await send_sealed(w, sealer, {"t": "staged", "ok": True})
        m = await recv_sealed(r, sealer, b"O", timeout=120)
        if not isinstance(m, dict) or m.get("t") != "released":
            raise MigrationError("old server did not release the network")
        s.step("old server released the network: " + ", ".join(m.get("steps", [])))
        s.state = "installing"
        dhcp = getattr(self.cfg, "dhcp", None)
        done = await asyncio.to_thread(
            _bundle.install_staged, staged, db_path=self.cfg.db_path,
            config_path=self.config_path, lease_file=getattr(dhcp, "lease_file", "") or "")
        s.step("installed: " + ", ".join(sorted(done)))
        ident = self.identity
        ident.role = ROLE_ACTIVE
        ident.epoch = int(m.get("epoch", ident.epoch)) + 1
        ident.network_id = str(m.get("network_id") or ident.network_id)
        ident.takeover = {
            "peer_addr": s.peer.get("addr"), "peer_port": int(s.peer.get("port") or PAIR_PORT),
            "peer_pub": C.b64e(s.peer_pub), "session_id": C.b64e(s.secrets.session_id),
            "peer_hostname": s.peer.get("hostname"), "started": time.time(),
            "steps": s.steps[-30:], "summary": s.summary,
        }
        self.store.save()
        s.state = "restarting"
        s.step(f"restarting Matrix with the imported data (epoch {ident.epoch})")
        try:
            w.close()
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.5)
        if self._on_restart is not None:
            self._on_restart()

    # -- after the restart ---------------------------------------------------------
    def pending_takeover(self) -> bool:
        return bool(self.identity.takeover)

    def take_network_now(self) -> tuple[bool, list[str]]:
        """Called BEFORE the normal startup re-applies the network."""
        ok, steps = self.hostnet.take()
        self.identity.takeover.setdefault("take_steps", []).extend(steps)
        if not ok:
            self.identity.role = ROLE_STANDBY
            self.identity.epoch -= 1
            self.hostnet.ensure_standby()
        self.store.save()
        return ok, steps

    async def finish_takeover(self) -> None:
        """After startup: health check, then report to the old box."""
        tk = dict(self.identity.takeover)
        s = Session(side="new", state="health_check",
                    peer={"hostname": tk.get("peer_hostname"), "addr": tk.get("peer_addr")},
                    summary=tk.get("summary", {}))
        s.steps = list(tk.get("steps", []))
        self.session = s
        for st in tk.get("take_steps", []):
            s.step("network: " + st)
        healthy = self.identity.role == ROLE_ACTIVE
        problems: list[str] = [] if healthy else ["could not take the gateway address"]
        if healthy:
            s.step("health check (up to 60 s): gateway IP, DHCP, uplink")
            problems = await self._health_check()
            healthy = not problems
        if healthy:
            s.step("healthy: this box now serves the network")
        else:
            s.step("health check failed: " + "; ".join(problems), "error")
            if self.identity.role == ROLE_ACTIVE:
                await asyncio.to_thread(self.hostnet.release)
                self.identity.role = ROLE_STANDBY
                self.identity.epoch -= 1
        reported = await self._report_health(tk, healthy, problems)
        s.step("old server informed" if reported else "could not reach the old server to report",
               "info" if reported else "warn")
        self.identity.last_handover = {
            "direction": "in", "peer": tk.get("peer_hostname"), "ok": healthy,
            "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")}
        self.identity.takeover = {}
        self.store.save()
        s.state = "done" if healthy else "failed"
        s.error = "" if healthy else "; ".join(problems)
        await self._event(
            f"Take-over from {tk.get('peer_hostname')}: "
            + ("this box now serves the network" if healthy else "failed, old server takes it back"),
            "info" if healthy else "error")

    async def _health_check(self) -> list[str]:
        problems: list[str] = []
        deadline = time.monotonic() + 60
        while True:
            problems = []
            if not await asyncio.to_thread(self.hostnet.has_gateway_ip):
                problems.append("gateway IP missing")
            if not await asyncio.to_thread(self.hostnet.dhcp_running):
                problems.append("DHCP not running")
            cmd = self.health_cmd
            if not cmd:
                router = getattr(getattr(self.cfg, "dhcp", None), "router_ip", "") or ""
                cmd = f"ping -c1 -W2 {router}" if router else ""
            if cmd:
                rc, _ = await asyncio.to_thread(self.hostnet.run, shlex.split(cmd))
                if rc != 0:
                    problems.append("uplink not answering")
            if not problems or time.monotonic() > deadline:
                return problems
            await asyncio.sleep(3)

    async def _report_health(self, tk: dict, healthy: bool, problems: list[str]) -> bool:
        body = C.sign_message(self.store.key(), {
            "t": "health", "session_id": tk.get("session_id"), "ok": healthy,
            "problems": problems, "ts": int(time.time()),
            "id_pub": C.b64e(public_raw(self.store.key()))})
        for _ in range(5):
            try:
                r, w = await asyncio.wait_for(asyncio.open_connection(
                    tk["peer_addr"], int(tk.get("peer_port") or PAIR_PORT),
                    ssl=self._tls_client), 8)
                if key_fingerprint(C.b64d(tk["peer_pub"])) != peer_cert_fp(w):
                    w.close()
                    return False
                await send_json(w, body)
                ack = await recv_json(r, 10)
                w.close()
                return ack.get("t") == "ack"
            except Exception as exc:  # noqa: BLE001
                log.debug("health report attempt failed: %r", exc)
                await asyncio.sleep(2)
        return False

    # =========================== OLD BOX side ======================================
    def _locked_out(self) -> bool:
        now = time.monotonic()
        self._failed = [t for t in self._failed if now - t < FAIL_WINDOW]
        return len(self._failed) >= MAX_FAILED

    async def approve(self) -> dict:
        s = self.session
        if not s or s.side != "old" or s.state != "awaiting_approval":
            raise MigrationError("nothing is waiting for approval")
        s.approved = True
        s.approve_evt.set()
        await asyncio.sleep(0.1)
        return s.public()

    async def _handle_conn(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        host = (w.get_extra_info("peername") or ("",))[0]
        if not _local_source(str(host)):
            w.close()
            return
        try:
            first = await recv_json(r, 15)
            if first.get("t") == "health":
                await self._on_health(first, w)
                return
            if first.get("t") != "commit":
                return
            await self._run_old(first, r, w, str(host))
        except Exception as e:  # noqa: BLE001
            s = self.session
            if s and s.side == "old" and s.writer is w and s.state not in (
                    "moved", "rolled_back", "waiting_health", "done", "cancelled"):
                s.state, s.error = "failed", str(e) or e.__class__.__name__
                s.step(f"stopped: {s.error}", "error")
                if self.frozen and self.may_serve():
                    self.frozen = False
        finally:
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass

    async def _run_old(self, first: dict, r, w, host: str) -> None:
        if not self.may_serve():
            await send_json(w, {"t": "refused", "reason": "that box is not the active server"})
            return
        if self._busy() or self._locked_out():
            await send_json(w, {"t": "refused", "reason": "busy or locked after failed codes - try later"})
            return
        new_pub = C.b64d(first["id_pub"], size=32)
        commit = C.b64d(first["commit"], size=32)
        info = first.get("info") or {}
        s = Session(side="old", state="pairing", reader=r, writer=w, peer={
            "hostname": str(info.get("hostname", ""))[:64], "addr": host,
            "key_fp": key_fingerprint(new_pub), "version": str(info.get("version", ""))[:32],
            "installed_at": str(info.get("installed_at", ""))[:40],
            "instance_id": str(info.get("instance_id", ""))[:64]})
        s.peer_pub = new_pub
        self.session = s
        s.step(f"new Matrix {s.peer['hostname']} ({host}) wants to take over this network")
        eph = C.Ephemeral.new()
        my_pub = public_raw(self.store.key())
        await send_json(w, C.sign_message(self.store.key(), {
            "t": "reveal_old", "id_pub": C.b64e(my_pub), "eph": C.b64e(eph.pub),
            "nonce": C.b64e(eph.nonce), "commit": first["commit"], "info": self._my_info()}))
        m = await recv_json(r)
        if m.get("t") != "reveal_new" or not C.verify_message(m, new_pub):
            raise MigrationError("bad reveal")
        n_eph, n_nonce = C.b64d(m["eph"], size=32), C.b64d(m["nonce"], size=16)
        if C.commitment(n_eph, n_nonce) != commit:
            self._failed.append(time.monotonic())
            raise MigrationError("commitment mismatch (possible attack)")
        sec = C.derive(eph, n_eph, new_id_pub=new_pub, old_id_pub=my_pub, new_eph_pub=n_eph,
                       old_eph_pub=eph.pub, new_nonce=n_nonce, old_nonce=eph.nonce)
        s.secrets, s.code = sec, sec.code
        s.sealer = C.Sealer(sec.key, sec.session_id, b"O")
        s.state = "code_shown"
        s.step(f"pairing code {C.format_code(sec.code)} - type it on {s.peer['hostname']}")
        await self._event(f"Migration: {s.peer['hostname']} ({host}) asks to take over. "
                          "Pairing code shown on the dashboard.", "warn")
        kind, data = await recv_frame(r, CODE_TTL + 5)
        if kind == b"J":
            reason = json.loads(data).get("reason", "aborted")
            if reason == "wrong code":
                self._failed.append(time.monotonic())
            raise MigrationError(f"new box ended pairing: {reason}")
        m = json.loads(s.sealer.open(data, b"N"))
        if m.get("tag") != C.confirm_tag(sec.key, "new-confirm", sec.session_id):
            self._failed.append(time.monotonic())
            raise MigrationError("key confirmation failed")
        await send_sealed(w, s.sealer, {"t": "confirm",
                                        "tag": C.confirm_tag(sec.key, "old-confirm", sec.session_id)})
        s.state = "awaiting_approval"
        s.step("code matched on the new box - waiting for your Approve")
        try:
            await asyncio.wait_for(s.approve_evt.wait(), APPROVE_TTL)
        except asyncio.TimeoutError:
            raise MigrationError("not approved within 10 minutes") from None
        if not s.approved:
            raise MigrationError("cancelled")
        counts = self.cached_counts
        if self._counts is not None:
            counts = await self._counts()
        await send_sealed(w, s.sealer, {"t": "approved", "summary": counts})
        s.state = "approved"
        s.step("approved - waiting for the new box to start the take-over")
        m = await recv_sealed(r, s.sealer, b"N", timeout=APPROVE_TTL)
        if not isinstance(m, dict) or m.get("t") != "takeover":
            raise MigrationError("unexpected request")
        # -- freeze, snapshot, send --------------------------------------------------
        self.frozen = True
        s.state = "sending"
        s.step("edits frozen; taking the final snapshot")
        if self._before_snapshot is not None:
            try:
                await self._before_snapshot()
            except Exception:  # noqa: BLE001
                log.exception("migration: final counter drain failed")
        dhcp = getattr(self.cfg, "dhcp", None)
        extra = {}
        web = getattr(self.cfg, "web", None)
        for name in ("tls_certfile", "tls_keyfile"):
            p = getattr(web, name, "") if web else ""
            if p:
                extra[name] = p
        if os.path.isfile("/etc/quota-gateway/smb-credentials"):
            extra["smb"] = "/etc/quota-gateway/smb-credentials"
        src = _bundle.BundleSource(db_path=self.cfg.db_path, config_path=self.config_path,
                                   lease_file=getattr(dhcp, "lease_file", "") or "",
                                   extra_files=extra)
        blob = await asyncio.to_thread(_bundle.build_bundle, src,
                                       source_info=self._my_info())
        chunks = [blob[i:i + CHUNK] for i in range(0, len(blob), CHUNK)] or [b""]
        await send_sealed(w, s.sealer, {"t": "bundle", "size": len(blob), "chunks": len(chunks)})
        for c in chunks:
            await send_sealed(w, s.sealer, c)
        s.step(f"sent {len(blob) / 1024:.0f} KB to {s.peer['hostname']}")
        m = await recv_sealed(r, s.sealer, b"N", timeout=300)
        if not isinstance(m, dict) or not m.get("ok"):
            self.frozen = False
            raise MigrationError("new box rejected the data: " + str(m.get("error") if isinstance(m, dict) else ""))
        s.step("new box verified the data; releasing the network")
        steps = await asyncio.to_thread(self.hostnet.release)
        self.store.set_role(ROLE_STANDBY)
        await send_sealed(w, s.sealer, {"t": "released", "epoch": self.identity.epoch,
                                        "network_id": self.identity.network_id, "steps": steps})
        for st in steps:
            s.step("network: " + st)
        s.state = "waiting_health"
        s.step(f"waiting up to {int(HEALTH_WAIT)} s for {s.peer['hostname']} to report healthy")
        self._spawn(self._await_health(s))

    async def _on_health(self, m: dict, w) -> None:
        s = self.session
        if not s or s.side != "old" or s.state != "waiting_health" or not s.secrets:
            await send_json(w, {"t": "nack"})
            return
        if m.get("session_id") != C.b64e(s.secrets.session_id) \
                or not C.verify_message(m, s.peer_pub) \
                or abs(time.time() - int(m.get("ts", 0))) > 300:
            await send_json(w, {"t": "nack"})
            return
        s.health = m
        s.health_evt.set()
        await send_json(w, {"t": "ack"})

    async def _await_health(self, s: Session) -> None:
        try:
            await asyncio.wait_for(s.health_evt.wait(), HEALTH_WAIT)
            ok = bool(s.health.get("ok"))
        except asyncio.TimeoutError:
            ok = False
            s.step("no health report in time", "warn")
        if ok:
            s.state = "moved"
            s.step(f"{s.peer['hostname']} is healthy and serves the network. "
                   "This box is now standby (its data is kept as it was).")
            self.identity.last_handover = {
                "direction": "out", "peer": s.peer.get("hostname"), "ok": True,
                "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")}
            self.store.save()
            await self._event(f"Network moved to {s.peer['hostname']}. This box is standby.", "warn")
            return
        s.step("new box failed: " + "; ".join(s.health.get("problems", []) or ["no report"]), "error")
        await self._roll_back(s)

    async def _roll_back(self, s: Session) -> None:
        iface, ip = self.hostnet.lan_iface, self.hostnet.gateway_ip
        offers = await asyncio.to_thread(probes.dhcp_probe, iface, timeout=3)
        owner = await asyncio.to_thread(probes.arp_probe, iface, ip)
        if offers or owner:
            s.state = "failed"
            s.error = "another box still serves the network - not taking it back"
            s.step(s.error, "error")
            return
        ok, steps = await asyncio.to_thread(self.hostnet.take)
        for st in steps:
            s.step("network: " + st)
        if ok:
            self.store.set_role(ROLE_ACTIVE)
            self.frozen = False
            s.state = "rolled_back"
            s.step("this box serves the network again with its own data")
            await self._event("Take-over failed; this box took the network back.", "error")
        else:
            s.state, s.error = "failed", "could not take the network back"

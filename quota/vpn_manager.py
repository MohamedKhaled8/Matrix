"""Built-in VPN Subsystem Manager (sing-box engine).

Controls:
- sing-box process lifecycle (start, stop, auto-restart, health-check)
- Asynchronous stdout/stderr log capture into an in-memory ring buffer
- Clash API client on 127.0.0.1:9090 (real-time speeds, session traffic, per-device connections)
- Node latency / ping probing
- Reconciles policy routing with VpnShareManager
"""

from __future__ import annotations

import asyncio
import collections
import datetime as _dt
import json
import logging
import os
import shutil
import ssl
import subprocess
import socket
import tempfile
import time
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Callable
try:
    import httpx
except ImportError:
    httpx = None
import urllib.request
from urllib.parse import urlparse

from quota.db import Database, VpnNode
from quota.vpn_parser import (
    PinError,
    find_sing_box_binary,
    generate_sing_box_config,
    pin_server_hostnames,
    validate_sing_box_config,
)

log = logging.getLogger("quota.vpn_manager")

STATE_DISCONNECTED = "disconnected"
STATE_CONNECTING = "connecting"
STATE_CONNECTED = "connected"
STATE_ERROR = "error"

# P0-2 verification (Phase 2): end-to-end probe target (owner-confirmed) and
# the TUN address the sing-box config assigns (quota/vpn_parser.py).
PROBE_TARGET = "https://connectivitycheck.gstatic.com/generate_204"
# DNS-through-tunnel check target (gate 5): a generate_204 endpoint on a
# SECOND hostname, resolved only after the TUN is up (never pre-resolved).
# cp.cloudflare.com was chosen over example.com: it is a purpose-built
# connectivity check with the same empty-204 semantics as the verdict
# target (so the same probe code path applies), on a different provider's
# anycast — so a Google-specific egress block cannot false-negative the
# DNS check, and the check needs no separate 200/body handling.
DNS_CHECK_TARGET = "https://cp.cloudflare.com/generate_204"
# Gate 4 tries these probe targets IN ORDER (maintainer fix 2026-12-03):
# the primary first, then the fallback, before declaring failure. Both
# attempts share the 30 s verification budget — no budget increase. The
# fallback host doubles as the gate-5 DNS-through-tunnel target, but gate 4
# and gate 5 stay separate checks: gate 4 is the transport verdict, gate 5
# re-resolves the fallback hostname live after the TUN is up. Only the
# primary is pre-resolved before spawn; the fallback resolves live through
# the TUN (fresh_dns=True — the same mechanism gate 5 relies on).
PROBE_TARGETS: tuple[str, ...] = (PROBE_TARGET, DNS_CHECK_TARGET)
TUN_ADDRESS = "172.19.0.1/30"
TUN_SOURCE_IP = "172.19.0.1"
# Total verification budget in seconds (owner-confirmed 30 s); tunable per
# manager instance via the verify_budget constructor argument.
DEFAULT_VERIFY_BUDGET = 30.0
# Per-gate caps inside the budget (process 2 s, TUN 5 s, Clash 5 s, probe
# 10 s + one retry). The global deadline always wins over a gate cap.
PROCESS_ALIVE_TIMEOUT = 2.0
TUN_UP_TIMEOUT = 5.0
CLASH_UP_TIMEOUT = 5.0
PROBE_TIMEOUT = 10.0
# Monitor demotion: consecutive failed Clash polls before CONNECTED -> ERROR.
CLASH_MISS_LIMIT = 3


@dataclass
class ConnectedClientInfo:
    ip: str
    mac: str = ""
    device_name: str = ""
    user_name: str = ""
    active_connections: int = 0
    download_bytes: int = 0
    upload_bytes: int = 0
    routed: bool = True


@dataclass
class VpnManagerStatus:
    state: str = STATE_DISCONNECTED
    active_node_id: int | None = None
    active_node_name: str = ""
    protocol: str = ""
    uptime_seconds: int = 0
    speed_down_bps: int = 0
    speed_up_bps: int = 0
    total_down_bytes: int = 0
    total_up_bytes: int = 0
    active_connections: int = 0
    clients_count: int = 0
    clients: list[ConnectedClientInfo] = field(default_factory=list)
    last_error: str = ""
    interface: str = "quota-vpn"


def kill_stale_sing_box_processes() -> None:
    """Terminate any orphaned sing-box background processes left over from crashed / previous runs."""
    if os.name != "posix":
        return
    try:
        subprocess.run(["pkill", "-9", "-f", "sing-box run"], capture_output=True, timeout=2.0)
    except Exception:
        pass


def _resolve_ipv4_host(host: str) -> str | None:
    """Resolve a hostname to its first IPv4 address (None on failure)."""
    if not host:
        return None
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return None
    return infos[0][4][0] if infos else None


class VpnManager:
    """Manages the internal sing-box core, Clash API polling, and log capture."""

    def __init__(self, db: Database, vpn_share_manager: Any = None,
                 verify_budget: float = DEFAULT_VERIFY_BUDGET) -> None:
        self.db = db
        self.vpn_share_manager = vpn_share_manager
        self.state = STATE_DISCONNECTED
        self.active_node: VpnNode | None = None
        self.start_time: float = 0.0
        self.last_error: str = ""
        self.tun_interface: str = "quota-vpn"
        self.clash_controller: str = "127.0.0.1:9090"
        self.mixed_port: int = 2081
        # P0-2: total budget for the connect() verification sequence (§2.3).
        self.verify_budget: float = verify_budget
        # P0-2: True only after a connect() verification sequence has passed.
        # Auto-reconnect may only fire for a previously-verified tunnel.
        self._verified: bool = False
        # Probe target IP resolved before the TUN exists (connect() fills it);
        # the verdict probe uses it so it never depends on post-TUN DNS.
        self._probe_target_ip: str | None = None
        # Monitor demotion state (P0-2 §2.5).
        self._clash_miss_count: int = 0
        self._reconnect_attempts: int = 0
        self._reconnect_max_attempts: int = 5
        self._reconnect_task: asyncio.Task[None] | None = None
        # Injectable host-touching seams (CLAUDE.md §6): sysfs root for the
        # TUN check and the subprocess runner, so tests can fake the kernel.
        self._sysfs_root: str = "/sys/class/net"
        self._run: Callable[..., Any] = subprocess.run

        self._proc: asyncio.subprocess.Process | None = None
        self._config_file: str | None = None
        self._logs: collections.deque[dict[str, str]] = collections.deque(maxlen=400)
        self._append_log("[INFO] VPN subsystem initialized. Sing-box engine ready.")
        self._append_log(f"[INFO] Virtual interface: {self.tun_interface} | Local mixed port: {self.mixed_port}")
        self._monitor_task: asyncio.Task[None] | None = None
        self._log_reader_task: asyncio.Task[None] | None = None

        # Speed calculation
        self._last_traffic_poll: float = 0.0
        self._last_down_total: int = 0
        self._last_up_total: int = 0
        self._current_down_bps: int = 0
        self._current_up_bps: int = 0
        self._session_down_total: int = 0
        self._session_up_total: int = 0
        self._active_connections_count: int = 0
        self._cached_clients: list[ConnectedClientInfo] = []

    def get_logs(self, limit: int = 150) -> list[dict[str, str]]:
        """Return the most recent sing-box log lines."""
        all_logs = list(self._logs)
        return all_logs[-limit:] if limit > 0 else all_logs

    def _append_log(self, line: str) -> None:
        clean = line.strip()
        if not clean:
            return
        now_str = _dt.datetime.now().strftime("%H:%M:%S")
        self._logs.append({"time": now_str, "text": clean})
        if "FATAL" in clean or "panic" in clean.lower():
            # Store the message WITHOUT its log-level prefix. Callers such
            # as _handle_verified_drop log "[FATAL] <reason>" — last_error
            # must hold <reason> itself, not the log line (the old code
            # overwrote an explicitly set last_error with the prefixed
            # line). The explicit assignment in _handle_verified_drop is
            # kept as well; this makes the log side-effect safe generally.
            text = clean
            for prefix in ("[FATAL] ", "[ERROR] ", "[WARN] ", "[INFO] "):
                if text.startswith(prefix):
                    text = text[len(prefix):]
                    break
            self.last_error = text

    async def ping_node(self, host: str, port: int, timeout: float = 3.0) -> float:
        """Measure TCP connect latency to host:port in milliseconds."""
        clean_host = (host or "").strip()
        if not clean_host or not port:
            return -1.0
        start = time.perf_counter()
        target_ip = clean_host
        try:
            # Force IPv4 to prevent IPv6 network unreachable errors on systems with unrouted IPv6
            try:
                ip_address(clean_host)
            except ValueError:
                target_ip = await asyncio.to_thread(socket.gethostbyname, clean_host)

            _, writer = await asyncio.wait_for(
                asyncio.open_connection(target_ip, int(port)), timeout=timeout
            )
            writer.close()
            await writer.wait_closed()
            return round((time.perf_counter() - start) * 1000.0, 1)
        except Exception as e:
            log.warning("Ping failed for %s (%s):%d [%s]: %s", clean_host, target_ip, port, type(e).__name__, e)
            return -1.0

    async def auto_restore(self) -> None:
        """Auto-restore persistent VPN tunnel on boot/reload if enabled."""
        try:
            auto_conn = await self.db.get_setting("vpn_auto_connect", "0")
            node_id_str = await self.db.get_setting("vpn_active_node_id", "")
            if auto_conn == "1" and node_id_str and node_id_str.isdigit():
                node_id = int(node_id_str)
                log.info("Auto-restoring persistent VPN connection to node #%d...", node_id)
                self._append_log(f"[INFO] Auto-restoring persistent VPN connection to node #{node_id}...")
                ok, msg = await self.connect(node_id)
                if ok:
                    log.info("Persistent VPN connection restored to node #%d", node_id)
                else:
                    log.warning("Failed to auto-restore VPN connection: %s", msg)
                    # Follow-up 2026-12-05 (maintainer): a gateway that boots
                    # while the ISP is still down must not stay without VPN
                    # until the admin presses Connect — schedule the same
                    # capped, backed-off reconnect the verified-drop path
                    # uses (3 s doubling to 60 s, 5 attempts), re-checking
                    # vpn_auto_connect before each try. The saved settings
                    # survive the failure (maintainer override 2026-12-03),
                    # so the retry has a node to restore to.
                    self._schedule_reconnect(was_verified=False, boot=True)
        except Exception as e:
            log.warning("VPN auto_restore failed: %s", e)

    # -- P0-2 verification helpers -----------------------------------------

    @staticmethod
    def _config_server(config_dict: dict[str, Any]) -> str:
        """Server hostname/IP of the first proxy outbound (for error text)."""
        for ob in config_dict.get("outbounds", []):
            if isinstance(ob, dict) and ob.get("type") not in ("direct", "block", "dns"):
                server = ob.get("server")
                if isinstance(server, str) and server:
                    return server
        return ""

    async def _stop_process(self, cancel_monitor: bool = True) -> None:
        """Terminate the sing-box process + log reader and remove the temp
        config, without touching state, settings or the active node.
        Shared by disconnect() and the verification-failure path."""
        if self._log_reader_task and not self._log_reader_task.done():
            self._log_reader_task.cancel()
            self._log_reader_task = None
        if cancel_monitor and self._monitor_task and not self._monitor_task.done():
            self._monitor_task.cancel()
            self._monitor_task = None

        had_proc = self._proc is not None
        if self._proc:
            self._append_log("[INFO] Stopping VPN process...")
            try:
                self._proc.terminate()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except (asyncio.TimeoutError, TimeoutError):
                    self._proc.kill()
                    try:
                        await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                    except (asyncio.TimeoutError, TimeoutError):
                        log.warning("VPN process kill timed out")
            except Exception as e:
                log.debug("Error while stopping sing-box process: %s", e)
            finally:
                self._proc = None

        if had_proc:
            kill_stale_sing_box_processes()

        if self._config_file:
            try:
                Path(self._config_file).unlink(missing_ok=True)
            except Exception:
                pass
            self._config_file = None

    async def _clear_persisted_share_settings(self) -> None:
        """Clear share/auto-connect settings — used ONLY on user-initiated
        disconnect. A FAILED connect must NOT call this (maintainer
        override 2026-12-03): the admin's saved setup must survive a
        temporary outage; only the error state is recorded."""
        await self.db.set_setting("vpn_share_enabled", "0")
        await self.db.set_setting("vpn_share_interface", "")
        await self.db.set_setting("vpn_active_node_id", "")
        await self.db.set_setting("vpn_auto_connect", "0")

    async def _persist_share_settings(self, node: VpnNode) -> None:
        """Persist share settings — called ONLY after verification passes."""
        await self.db.set_setting("vpn_share_enabled", "1")
        await self.db.set_setting("vpn_share_interface", self.tun_interface)
        await self.db.set_setting("vpn_active_node_id", str(node.id))
        await self.db.set_setting("vpn_auto_connect", "1")

    async def _fail_connect(self, node: VpnNode | None, check: str,
                            detail: str) -> tuple[bool, str]:
        """Shared failure path for connect(): kill sing-box, STATE_ERROR +
        last_error naming check + value + node, persist nothing new. Never
        sets STATE_CONNECTED. The admin's saved share/auto-connect settings
        are KEPT (maintainer override 2026-12-03): a temporary outage must
        not silently disable the saved setup — only the error state is
        recorded, so _clear_persisted_share_settings() is NOT called here."""
        server = ""
        node_name = ""
        if node is not None:
            node_name = node.name
            try:
                server = self._config_server(json.loads(node.config_json))
            except Exception:
                server = ""
        if node_name:
            msg = (f"VPN verification failed at {check}: {detail} "
                   f"(node '{node_name}'{f', server {server}' if server else ''})")
        else:
            msg = f"VPN verification failed at {check}: {detail}"
        await self._stop_process()
        self._verified = False
        self._clash_miss_count = 0
        self.state = STATE_ERROR
        self.last_error = msg
        self._append_log(f"[ERROR] {msg}")
        return False, msg

    def _tun_interface_up(self) -> bool:
        """Gate 2: quota-vpn exists, is UP, and holds 172.19.0.1/30.

        A live TUN device reports operstate ``unknown``, not ``up``: the tun
        driver has no link-state detection, so the kernel never moves it to
        IF_OPER_UP (same as WireGuard/OpenVPN tun0; see #94). Requiring
        ``up`` failed every real connect. Accept ``up`` or ``unknown``; a
        TUN that is really down reports ``down`` (or is missing), and the
        address check below still has to pass."""
        try:
            with open(os.path.join(self._sysfs_root, self.tun_interface, "operstate"),
                      encoding="utf-8") as f:
                if f.read().strip() not in ("up", "unknown"):
                    return False
        except OSError:
            return False
        try:
            proc = self._run(["ip", "-o", "addr", "show", "dev", self.tun_interface],
                             capture_output=True, text=True, timeout=2.0)
        except Exception as e:
            log.debug("TUN address check failed: %s", e)
            return False
        return TUN_ADDRESS in (getattr(proc, "stdout", "") or "")

    async def _fetch_clash(self, url: str) -> dict[str, Any] | None:
        """GET a Clash control-plane URL; parsed JSON on HTTP 200, else None.

        trust_env=False: the Clash API is localhost and must never go
        through an environment proxy — and httpx client construction itself
        raises InvalidURL on some NO_PROXY values (e.g. bracketed '[::1]'),
        which would otherwise fail every poll silently."""
        if httpx is not None:
            try:
                async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        return resp.json()
            except Exception as e:
                log.debug("Clash API poll notice (httpx): %s", e)
            return None

        def _fetch_sync() -> dict[str, Any] | None:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(url, headers={"User-Agent": "Matrix/1.0"})
            with opener.open(req, timeout=2.0) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
            return None
        try:
            return await asyncio.to_thread(_fetch_sync)
        except Exception as e:
            log.debug("Clash API poll notice (urllib): %s", e)
            return None

    async def _clash_reachable(self) -> bool:
        """Gate 3: Clash control plane answers HTTP 200 (a gate, not the
        verdict — zero traffic on an idle line is normal)."""
        url = f"http://{self.clash_controller}/connections"
        return await self._fetch_clash(url) is not None

    async def _poll_until(self, check: Callable[[], Any], timeout: float,
                          deadline: float, interval: float = 0.25) -> bool:
        """Poll an async check until it passes, a gate cap, or the global
        verification deadline — whichever comes first."""
        end = min(time.monotonic() + timeout, deadline)
        while True:
            if await check():
                return True
            if time.monotonic() >= end:
                return False
            await asyncio.sleep(interval)

    def _probe_tunnel_sync(self, target: str, timeout: float,
                           fresh_dns: bool = False) -> tuple[bool, str]:
        """TUN-bound HTTPS GET to the probe target (blocking; run in a thread).

        Primary mechanism: a plain Python socket bound to the TUN source
        address 172.19.0.1 — source-address selection needs no privileges
        and the kernel routes the socket through the TUN. Fallback: curl
        --interface quota-vpn (SO_BINDTODEVICE; may need privileges on the
        box). Returns (ok, detail).

        With fresh_dns=True the hostname is resolved NOW, through whatever
        DNS the TUN provides — the pre-resolved verdict IP is ignored.
        That is the DNS-through-tunnel check (gate 5): post-TUN DNS must
        work, not just the transport to a pre-resolved address."""
        parsed = urlparse(target)
        host = parsed.hostname or ""
        port = parsed.port or 443
        path = parsed.path or "/generate_204"
        if not host:
            return False, f"bad probe target {target!r}"
        if fresh_dns:
            target_ip = _resolve_ipv4_host(host)
        else:
            target_ip = self._probe_target_ip or _resolve_ipv4_host(host)
        if not target_ip:
            return False, f"DNS resolution failed for {host}: no IPv4 address"
        try:
            raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            raw.settimeout(timeout)
            raw.bind((TUN_SOURCE_IP, 0))
            raw.connect((target_ip, port))
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw, server_hostname=host)
            try:
                req = (f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
                       "User-Agent: Matrix/1.0\r\nConnection: close\r\n\r\n")
                sock.sendall(req.encode("ascii"))
                # L-80-2: keep reading until the header block is complete.
                # A single recv(4096) can return a status line split across
                # packets ("HTTP/1.1 20" + "4 ..."), which parsed as a bogus
                # status and failed the connect on a healthy tunnel. Bounded
                # at 64 KiB so a response without a header terminator can
                # never grow the buffer without limit; the socket timeout
                # bounds the wait.
                data = b""
                while b"\r\n\r\n" not in data and len(data) < 65536:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            finally:
                sock.close()
            if not data:
                return False, f"no response from {target} (empty reply)"
            status = data.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
            if " 204" in status:
                return True, "HTTP 204"
            return False, f"unexpected HTTP status from {target}: {status}"
        except OSError as e:
            # Socket bind/connect failed (e.g. TUN address not assigned):
            # try curl --interface as a fallback before giving up.
            curl = shutil.which("curl")
            if not curl:
                return False, f"TUN-bound probe to {target} failed: {e} (no curl fallback available)"
            try:
                proc = self._run(
                    [curl, "-s", "-o", "/dev/null", "-w", "%{http_code}",
                     "--interface", self.tun_interface,
                     "--max-time", str(max(1, int(timeout))), target],
                    capture_output=True, text=True, timeout=timeout + 5)
                code = (getattr(proc, "stdout", "") or "").strip()
                if code == "204":
                    return True, "HTTP 204 (via curl --interface)"
                return False, (f"TUN-bound probe to {target} failed: {e}; "
                               f"curl --interface returned HTTP {code or 'n/a'}")
            except Exception as e2:
                return False, f"TUN-bound probe to {target} failed: {e}; curl fallback failed: {e2}"

    async def _probe_tunnel(self, target: str = PROBE_TARGET,
                            timeout: float = PROBE_TIMEOUT,
                            fresh_dns: bool = False) -> tuple[bool, str]:
        """Gate 4 (the verdict): TUN-bound HTTPS probe. Injectable seam —
        tests replace this method on the instance with a stub. With
        fresh_dns=True the hostname is resolved after the TUN is up (see
        _probe_tunnel_sync); that is the DNS-through-tunnel check."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._probe_tunnel_sync, target, timeout, fresh_dns),
                timeout=timeout + 5.0)
        except (asyncio.TimeoutError, TimeoutError):
            return False, f"no response from {target} in {timeout}s"

    async def _probe_dns_through_tunnel(self, timeout: float = PROBE_TIMEOUT,
                                        ) -> tuple[bool, str]:
        """Gate 5: DNS through the tunnel. A TUN-bound fetch to a second
        hostname (DNS_CHECK_TARGET) that is resolved ONLY after the TUN is
        up — never pre-resolved. The verdict probe (gate 4) uses a
        pre-resolved IP by design, so it proves TUN + routing + handshake
        but NOT post-TUN DNS; this gate closes exactly that hole (the
        P0-2/P0-3 failure class: DNS broken after the TUN comes up)."""
        ok, detail = await self._probe_tunnel(DNS_CHECK_TARGET, timeout=timeout,
                                              fresh_dns=True)
        if ok or "DNS resolution failed" in (detail or ""):
            return ok, detail
        # The lookup worked but the fetch to this SECOND host failed (a
        # local socket error such as [Errno 99], or a timeout to this one
        # host). Gate 4 already proved the transport to another host, so
        # that is not DNS evidence. Judge THIS gate on what it is about: a
        # fresh lookup after the TUN is up must return a real public
        # address (not empty, loopback, private, 0.0.0.0 or a fake-IP).
        host = urlparse(DNS_CHECK_TARGET).hostname or ""
        ip = await asyncio.to_thread(_resolve_ipv4_host, host)
        if not ip:
            return False, f"DNS resolution failed for {host}: no IPv4 address"
        try:
            public = ip_address(ip).is_global
        except ValueError:
            public = False
        if not public:
            return False, (f"DNS for {host} resolved to a non-public address "
                           f"{ip} after the TUN came up")
        log.warning("DNS-through-tunnel: %s resolved to %s but the TUN-bound "
                    "probe failed (%s); accepting DNS as working",
                    host, ip, detail)
        return True, f"DNS resolved {host} -> {ip} (fetch to this host failed)"

    async def _probe_mixed_in(self, target: str = PROBE_TARGET,
                              timeout: float = PROBE_TIMEOUT) -> tuple[bool, str]:
        """Diagnostic split (not a gate): same target via the mixed-in proxy
        (127.0.0.1:2081). Success here + TUN-bound failure = the outbound
        works and the TUN/routing is broken."""
        proxy = f"http://127.0.0.1:{self.mixed_port}"
        if httpx is not None:
            try:
                # Explicit proxy + trust_env=False (see _fetch_clash: env
                # NO_PROXY values can crash httpx client construction).
                async with httpx.AsyncClient(proxy=proxy, timeout=timeout,
                                             trust_env=False) as client:
                    resp = await client.get(target)
                    if resp.status_code == 204:
                        return True, "HTTP 204"
                    return False, f"mixed-in probe returned HTTP {resp.status_code}"
            except Exception as e:
                return False, f"mixed-in probe failed: {e}"

        def _fetch_sync() -> tuple[bool, str]:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            req = urllib.request.Request(target, headers={"User-Agent": "Matrix/1.0"})
            try:
                with opener.open(req, timeout=timeout) as resp:
                    if resp.status == 204:
                        return True, "HTTP 204"
                    return False, f"mixed-in probe returned HTTP {resp.status}"
            except Exception as e:
                return False, f"mixed-in probe failed: {e}"
        try:
            return await asyncio.to_thread(_fetch_sync)
        except Exception as e:
            return False, f"mixed-in probe failed: {e}"

    async def _probe_target_with_retry(self, target: str, deadline: float,
                                       *, fresh_dns: bool = False,
                                       ) -> tuple[bool, str]:
        """One probe target, one attempt + one retry, both capped by the
        shared verification deadline (which always wins over PROBE_TIMEOUT).
        Returns (ok, detail); detail always names the target tried."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, (
                f"verification deadline of {self.verify_budget:g}s expired "
                f"before tunnel probe to {target}")
        probe_timeout = max(1.0, min(PROBE_TIMEOUT, remaining))
        try:
            ok, detail = await asyncio.wait_for(
                self._probe_tunnel(target, timeout=probe_timeout,
                                   fresh_dns=fresh_dns),
                timeout=max(0.1, deadline - time.monotonic()))
        except (asyncio.TimeoutError, TimeoutError):
            return False, (
                f"no response from {target} in {probe_timeout:g}s "
                f"(verification deadline {self.verify_budget:g}s)")
        if not ok and (deadline - time.monotonic()) > 1.0:
            retry_timeout = max(1.0, min(PROBE_TIMEOUT, deadline - time.monotonic()))
            try:
                ok, detail = await asyncio.wait_for(
                    self._probe_tunnel(target, timeout=retry_timeout,
                                       fresh_dns=fresh_dns),
                    timeout=max(0.1, deadline - time.monotonic()))
            except (asyncio.TimeoutError, TimeoutError):
                ok, detail = False, (
                    f"no response from {target} in {retry_timeout:g}s "
                    f"(verification deadline {self.verify_budget:g}s)")
        return ok, detail

    async def _verify_connection(self, deadline: float) -> tuple[bool, str, str]:
        """Gates 1-5 (§2.3). Returns (ok, failed_check, detail). Every gate
        is capped both by its own per-gate timeout AND by the shared
        verification deadline (which starts at connect() entry, so gate 0
        counts too): a probe/diagnostic that would run past the deadline
        is cut short with the deadline named. On gate-4 failure, `detail`
        carries the diagnostic split."""
        # Gate 1: process alive — poll returncode for up to 2 s.
        async def _alive() -> bool:
            return self._proc is not None and self._proc.returncode is None
        if not await self._poll_until(_alive, PROCESS_ALIVE_TIMEOUT, deadline, interval=0.1):
            code = self._proc.returncode if self._proc else "n/a"
            err = self.last_error or f"Process exited with code {code}"
            return False, "process-alive", f"sing-box exited during startup: {err}"
        # Gate 2: TUN interface exists, UP, with 172.19.0.1/30.
        if not await self._poll_until(
                lambda: asyncio.to_thread(self._tun_interface_up),
                TUN_UP_TIMEOUT, deadline):
            return False, "tun-interface", (
                f"TUN interface {self.tun_interface} is not up with {TUN_ADDRESS}")
        # Gate 3: Clash control plane reachable (gate, not verdict).
        if not await self._poll_until(self._clash_reachable, CLASH_UP_TIMEOUT, deadline):
            return False, "clash-api", (
                f"Clash control plane http://{self.clash_controller}/connections "
                "did not answer HTTP 200")
        # Gate 4: end-to-end TUN-bound probe (the verdict), 10 s + one retry
        # PER TARGET. Targets are tried IN ORDER (PROBE_TARGETS): the
        # primary first, then the fallback, before declaring failure — all
        # inside the shared 30 s budget. Only the primary is pre-resolved
        # before spawn; the fallback resolves live through the TUN
        # (fresh_dns=True — the same mechanism gate 5 relies on).
        probe_details: list[str] = []
        ok = False
        detail = ""
        for target in PROBE_TARGETS:
            ok, detail = await self._probe_target_with_retry(
                target, deadline, fresh_dns=(target != PROBE_TARGET))
            if ok:
                break
            probe_details.append(detail)
        if not ok:
            detail = ("tunnel probe failed for all targets tried "
                      f"({'; '.join(probe_details)})")
            # Diagnostic split (not a gate): mixed-in probe names the failure.
            if deadline - time.monotonic() > 0.5:
                diag_timeout = max(1.0, min(PROBE_TIMEOUT, deadline - time.monotonic()))
                try:
                    mixed_ok, mixed_detail = await asyncio.wait_for(
                        self._probe_mixed_in(PROBE_TARGET, timeout=diag_timeout),
                        timeout=max(0.1, deadline - time.monotonic()))
                except (asyncio.TimeoutError, TimeoutError):
                    mixed_ok, mixed_detail = False, (
                        "mixed-in probe timed out "
                        f"(verification deadline {self.verify_budget:g}s)")
                if mixed_ok:
                    detail += " (diagnosis: outbound works, TUN/routing broken)"
                else:
                    detail += (" (diagnosis: outbound/handshake broken — "
                               f"mixed-in probe also failed: {mixed_detail})")
            return False, "tunnel-probe", detail
        # Gate 5: DNS through the tunnel (see _probe_dns_through_tunnel).
        # Runs AFTER the verdict probe, so a passing transport verdict can
        # still fail the connect when post-TUN DNS is broken.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, "dns-through-tunnel", (
                f"verification deadline of {self.verify_budget:g}s expired "
                "before DNS-through-tunnel check")
        dns_timeout = max(1.0, min(PROBE_TIMEOUT, remaining))
        try:
            dns_ok, dns_detail = await asyncio.wait_for(
                self._probe_dns_through_tunnel(timeout=dns_timeout),
                timeout=max(0.1, deadline - time.monotonic()))
        except (asyncio.TimeoutError, TimeoutError):
            return False, "dns-through-tunnel", (
                f"DNS-through-tunnel check to {DNS_CHECK_TARGET} timed out "
                f"after {dns_timeout:g}s "
                f"(verification deadline {self.verify_budget:g}s)")
        if not dns_ok:
            return False, "dns-through-tunnel", (
                f"DNS-through-tunnel check failed: {dns_detail}")
        return True, "", ""

    async def connect(self, node_id: int) -> tuple[bool, str]:
        """Start sing-box with the configuration from node_id.

        STATE_CONNECTED is set only after the verification sequence passes
        (P0-2 §2.3): pinning, process alive, TUN up, Clash reachable,
        TUN-bound end-to-end probe, DNS through the tunnel. Any failure
        kills sing-box, sets STATE_ERROR + last_error naming the check,
        keeps the saved share/auto-connect settings and returns (False, msg).

        The verification deadline starts HERE, at connect() entry, so
        gate 0 (pinning), config validation and probe-target pre-resolve
        share the same 30 s total wall-clock as the later gates — the UI
        promise "up to 30 s" covers the whole connect, not just the part
        after spawn."""
        # The shared verification deadline starts at connect() entry (T3).
        deadline = time.monotonic() + self.verify_budget
        # A manual connect supersedes any pending auto-reconnect — unless
        # this connect IS the auto-reconnect task itself (T1): cancelling
        # self._reconnect_task when it is the current task cancels the
        # very connect() now running, and the CancelledError then clobbers
        # the ERROR state into DISCONNECTED. disconnect() below has the
        # same skip-self guard for the same reason.
        if (self._reconnect_task and not self._reconnect_task.done()
                and self._reconnect_task is not asyncio.current_task()):
            self._reconnect_task.cancel()
            self._reconnect_task = None
        await self.disconnect(user_initiated=False)
        kill_stale_sing_box_processes()

        node = await self.db.get_vpn_node(node_id)
        if not node:
            return False, f"VPN Node #{node_id} not found"

        # STATE_CONNECTING from here on, including gate 0 (T6): the UI
        # must show "Connecting" through pinning/validation/pre-resolve
        # (up to ~20 s), not "Disconnected".
        self.state = STATE_CONNECTING
        self.active_node = node
        self.last_error = ""
        self._verified = False
        self._clash_miss_count = 0

        self._append_log("──────────────────────────────────────────────────")
        self._append_log(f"[INFO] Preparing connection to '{node.name}' ({node.protocol.upper()})...")

        bin_path = find_sing_box_binary()
        if not bin_path:
            return await self._fail_connect(
                node, "sing-box-binary",
                "sing-box binary not found. Please verify bin/sing-box or bin/sing-box.exe.")

        # Parse / assemble config
        try:
            config_dict = json.loads(node.config_json)
            # If not a full config, build full sing-box config
            if "inbounds" not in config_dict or "outbounds" not in config_dict:
                allow_insecure = (await self.db.get_setting("vpn_allow_insecure", "0")) == "1"
                self._append_log(f"[INFO] Assembling full routing profile (allow_insecure={allow_insecure})...")
                config_dict = generate_sing_box_config(
                    config_dict,
                    tun_interface=self.tun_interface,
                    clash_controller=self.clash_controller,
                    mixed_port=getattr(self, "mixed_port", 2081),
                    allow_insecure=allow_insecure,
                )
            # Gate 0 — resolve the server's hostname BEFORE the TUN exists
            # (see the helper). A failed lookup raises PinError: the connect
            # fails here, before anything is spawned (P0-3).
            hostnames: list[str] = []
            for ob in config_dict.get("outbounds", []):
                if not isinstance(ob, dict) or ob.get("type") in ("direct", "block", "dns"):
                    continue
                host = ob.get("server")
                if not isinstance(host, str) or not host:
                    continue
                try:
                    ip_address(host)
                except ValueError:
                    hostnames.append(host)
            pin_timeout = max(0.1, min(5.0, deadline - time.monotonic()))
            if deadline - time.monotonic() <= 0:
                return await self._fail_connect(
                    node, "pinning",
                    f"verification deadline of {self.verify_budget:g}s expired before pinning")
            try:
                config_dict = await asyncio.wait_for(
                    asyncio.to_thread(pin_server_hostnames, config_dict),
                    timeout=pin_timeout)
            except (asyncio.TimeoutError, TimeoutError):
                raise PinError(
                    "could not resolve VPN server hostname "
                    + (", ".join(f"'{h}'" for h in hostnames) or "unknown host")
                    + f" (resolution timed out after {pin_timeout:g}s)")
        except asyncio.CancelledError:
            raise
        except PinError as e:
            return await self._fail_connect(node, "pinning", str(e))
        except Exception as e:
            return await self._fail_connect(
                node, "config", f"Failed to assemble sing-box config: {e}")

        # Validate config with sing-box check (bounded 10 s, inside the
        # shared deadline: a gate that would exceed the remaining budget
        # fails fast with the deadline named).
        self._append_log("[INFO] Validating configuration with sing-box core check...")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return await self._fail_connect(
                node, "config",
                f"verification deadline of {self.verify_budget:g}s expired "
                "before sing-box configuration validation")
        validate_timeout = max(0.1, min(10.0, remaining))
        try:
            valid, val_err = await asyncio.wait_for(
                asyncio.to_thread(validate_sing_box_config, config_dict, bin_path),
                timeout=validate_timeout)
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            return await self._fail_connect(
                node, "config",
                f"sing-box configuration validation timed out after {validate_timeout:g}s "
                f"(verification deadline {self.verify_budget:g}s)")
        if not valid:
            return await self._fail_connect(
                node, "config", f"sing-box configuration validation failed: {val_err}")

        # Pre-resolve the probe target while DNS is still direct (before the
        # TUN exists), so the verdict probe never depends on post-TUN DNS.
        try:
            self._probe_target_ip = await asyncio.wait_for(
                asyncio.to_thread(
                    _resolve_ipv4_host, urlparse(PROBE_TARGET).hostname or ""),
                timeout=max(0.1, min(5.0, deadline - time.monotonic())))
        except (asyncio.TimeoutError, TimeoutError):
            self._probe_target_ip = None
        except asyncio.CancelledError:
            raise

        self._append_log("[INFO] Configuration validated successfully. Spawning core process...")

        # Write config file to temporary directory
        tf = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(config_dict, tf, indent=2)
        tf.close()
        self._config_file = tf.name

        # Ensure execution permission
        if os.name == "posix" and not os.access(bin_path, os.X_OK):
            try:
                os.chmod(bin_path, 0o755)
            except Exception as e:
                log.warning("Could not auto-chmod %s: %s", bin_path, e)

        # Spawn sing-box process
        try:
            work_dir = str(Path(bin_path).parent)
            env = os.environ.copy()
            env["ENABLE_DEPRECATED_OUTBOUND_DNS_RULE_ITEM"] = "true"
            self._proc = await asyncio.create_subprocess_exec(
                bin_path,
                "run",
                "-c",
                self._config_file,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=work_dir,
                env=env,
            )
            self._append_log(f"[INFO] sing-box core started (PID: {self._proc.pid}). Verifying tunnel...")
            self.start_time = time.time()
            self._last_traffic_poll = self.start_time
            self._last_down_total = 0
            self._last_up_total = 0
            self._session_down_total = 0
            self._session_up_total = 0

            # Start background stdout/stderr log consumer
            self._log_reader_task = asyncio.create_task(self._read_process_logs())

            # Start background Clash API monitor (metrics only while
            # CONNECTING — it never promotes to CONNECTED; §2.5).
            self._monitor_task = asyncio.create_task(self._poll_monitor_loop())

            # Verification sequence (§2.3): CONNECTED only after the last
            # gate passes. Zero Clash traffic on an idle line is deliberately
            # NOT a gate.
            ok, check, detail = await self._verify_connection(deadline)
            if not ok:
                return await self._fail_connect(node, check, detail)

            self.state = STATE_CONNECTED
            self._verified = True
            self._reconnect_attempts = 0
            self._append_log(f"[INFO] VPN tunnel verified. Interface: {self.tun_interface}")

            # Persist VPN share settings ONLY after verification passes (§2.4).
            # Its own try: a DB failure here is check "persist", never the
            # spawn/launch failure of the block around it (L-80-3) — the
            # tunnel was verified, the launch did not fail. A mid-sequence
            # partial write is tolerated: the next successful connect
            # overwrites all four settings. Fail closed via _fail_connect
            # (sing-box killed, STATE_ERROR, never CONNECTED).
            try:
                await self._persist_share_settings(node)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                return await self._fail_connect(
                    node, "persist", f"Failed to persist VPN share settings: {e}")

            # Reconcile policy routing
            try:
                await self._reconcile_policy_routing()
            except Exception as ex:
                log.warning("Policy routing reconciliation notice: %s", ex)

            return True, "Connected successfully"

        except asyncio.CancelledError:
            # A user disconnect cancelling this connect (e.g. cancelling
            # the auto-reconnect task mid-connect) must stay a cancel —
            # converting it to a "spawn" failure would set STATE_ERROR
            # over the DISCONNECTED the disconnect just set.
            raise
        except Exception as e:
            return await self._fail_connect(node, "spawn", f"Launch failed: {e}")

    async def disconnect(self, user_initiated: bool = True) -> None:
        """Stop the sing-box process and tear down policy routing."""
        self.state = STATE_DISCONNECTED
        self.active_node = None
        self._verified = False
        self._clash_miss_count = 0
        self._current_down_bps = 0
        self._current_up_bps = 0
        self._active_connections_count = 0
        self._cached_clients = []

        # Skip cancelling when the caller IS the reconnect task (T1):
        # disconnect() is called at the head of connect(), and an
        # auto-reconnect connect() runs inside that very task.
        if (self._reconnect_task and not self._reconnect_task.done()
                and self._reconnect_task is not asyncio.current_task()):
            self._reconnect_task.cancel()
            self._reconnect_task = None

        await self._stop_process()

        if user_initiated:
            # Reset VPN share settings in DB only on user-initiated disconnect
            await self._clear_persisted_share_settings()

        # Flush policy routing in VpnShareManager if attached
        if self.vpn_share_manager:
            try:
                if hasattr(self.vpn_share_manager, "reconcile"):
                    await asyncio.wait_for(asyncio.to_thread(self.vpn_share_manager.reconcile, False), timeout=3.0)
                elif hasattr(self.vpn_share_manager, "flush"):
                    await asyncio.wait_for(asyncio.to_thread(self.vpn_share_manager.flush), timeout=3.0)
            except Exception as ex:
                log.debug("Policy routing flush notice: %s", ex)

        self._append_log("[INFO] VPN disconnected.")

    async def _read_process_logs(self) -> None:
        """Continuously read process stdout/stderr lines."""
        if not self._proc or not self._proc.stdout:
            return
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._append_log(text)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.debug("Log reader exception: %s", e)

    def _schedule_reconnect(self, *, was_verified: bool, boot: bool = False) -> None:
        """Schedule an auto-reconnect with backoff (3 s, doubling, max 60 s)
        and a cap (5 attempts). Admitted from two origins only:
        - a previously-verified tunnel drops (was_verified=True), or
        - a boot-time auto_restore fails (boot=True, follow-up 2026-12-05:
          a gateway booting while the ISP is down has no monitor/drop event
          to re-trigger it, so without this it would stay without VPN until
          the admin presses Connect even though the settings say it should
          be on).
        Never scheduled after a verification failure from a direct/manual
        connect() — that would replay a broken node forever. A failed
        attempt chains the next rung (same ladder, same cap): the docstring
        promise "5 attempts" only holds within one outage if the chain
        continues, and the maintainer's fail-twice-then-succeed test
        requires it. The task re-checks the vpn_auto_connect setting before
        each attempt, and _reconnect_attempts is only reset by a verified
        connect."""
        if not (was_verified or boot):
            return
        if self._reconnect_task and not self._reconnect_task.done():
            return
        if self._reconnect_attempts >= self._reconnect_max_attempts:
            log.info("VPN auto-reconnect cap reached (%d attempts); not retrying",
                     self._reconnect_max_attempts)
            return
        delay = min(3.0 * (2 ** self._reconnect_attempts), 60.0)
        self._reconnect_attempts += 1
        self._append_log(f"[WARN] Auto-reconnecting VPN tunnel in {delay:g} seconds...")

        async def _do() -> None:
            # Set only by the failed-connect branch: chain the next rung.
            # Early returns (setting off / no node / already connected) and
            # cancellation do NOT chain — only a failed attempt does.
            retry = False
            try:
                await asyncio.sleep(delay)
                auto_conn = await self.db.get_setting("vpn_auto_connect", "0")
                node_id_str = await self.db.get_setting("vpn_active_node_id", "")
                if auto_conn != "1" or not node_id_str or not node_id_str.isdigit():
                    return
                if self.state == STATE_CONNECTED:
                    return
                ok, msg = await self.connect(int(node_id_str))
                if not ok:
                    log.warning("VPN auto-reconnect failed: %s", msg)
                    retry = True
            except asyncio.CancelledError:
                pass
            except Exception as ex:
                # An unexpected exception (e.g. a DB error in the settings
                # re-check, or an exception escaping connect()) must not
                # silently kill the chain: chain the next rung like a failed
                # attempt — still bounded by the cap — and say so at warning
                # level, because an exception here is never routine.
                log.warning("VPN auto-reconnect error: %s", ex)
                retry = True
            finally:
                # Clear only our own reference, and only once finished.
                # Clearing before the connect() call would clobber the
                # reference connect()/disconnect() need to cancel a
                # pending reconnect; leaving a done task referenced is
                # harmless (all checks test .done()), but clearing here
                # keeps _schedule_reconnect's guard honest.
                if self._reconnect_task is asyncio.current_task():
                    self._reconnect_task = None
                if retry:
                    # Chain BEFORE returning: the guard above would refuse
                    # a re-schedule while this task is still the referenced
                    # one, so the reference must be cleared first. The cap
                    # check inside _schedule_reconnect bounds the chain.
                    self._schedule_reconnect(was_verified=was_verified, boot=boot)

        self._reconnect_task = asyncio.create_task(_do())

    async def _handle_verified_drop(self, reason: str) -> None:
        """Demote a verified tunnel to ERROR (monitor, §2.5): kill the
        process, set last_error, and schedule a capped auto-reconnect."""
        was_verified = self._verified
        self._verified = False
        self._append_log(f"[FATAL] {reason}")
        # Set last_error AFTER the log call: _append_log's FATAL side-effect
        # used to overwrite it with the prefixed log line (T7c); the
        # _append_log fix strips the prefix, and this explicit assignment
        # makes the stored value exactly the demotion reason either way.
        self.last_error = reason
        await self._stop_process(cancel_monitor=False)
        self.state = STATE_ERROR
        self._schedule_reconnect(was_verified=was_verified)

    async def _poll_monitor_loop(self) -> None:
        """Poll Clash API on 127.0.0.1:9090 to update live metrics and connected clients.

        The monitor NEVER promotes CONNECTING -> CONNECTED — that promotion
        reintroduced P0-2 through the back door; only connect()'s
        verification sequence sets CONNECTED. It demotes CONNECTED -> ERROR
        when the process dies or Clash is unreachable for 3 polls (6 s).
        """
        clash_url = f"http://{self.clash_controller}/connections"
        while self.state in (STATE_CONNECTING, STATE_CONNECTED):
            try:
                if (self.state == STATE_CONNECTED and self._proc
                        and self._proc.returncode is not None):
                    await self._handle_verified_drop(
                        f"sing-box stopped unexpectedly (exit code {self._proc.returncode})")
                    break

                data = await self._fetch_clash(clash_url)
                if data:
                    # L-80-1: a processing exception counts as a Clash miss —
                    # the counter resets only AFTER successful processing.
                    # Before this fix the reset ran before processing and the
                    # outer except only logged, so a 200 with a malformed
                    # payload (e.g. non-numeric downloadTotal) looped forever
                    # with the counter frozen: never demoting, metrics stale,
                    # state stuck CONNECTED.
                    try:
                        await self._process_clash_data(data)
                    except Exception as e:
                        log.debug("Clash payload processing error: %s", e)
                        if self.state == STATE_CONNECTED:
                            self._clash_miss_count += 1
                            if self._clash_miss_count >= CLASH_MISS_LIMIT:
                                await self._handle_verified_drop(
                                    "Clash control plane data unusable for "
                                    "3 consecutive polls (6s)")
                                break
                    else:
                        self._clash_miss_count = 0
                elif self.state == STATE_CONNECTED:
                    # Control plane dark: count consecutive misses; demote at 3.
                    self._clash_miss_count += 1
                    if self._clash_miss_count >= CLASH_MISS_LIMIT:
                        await self._handle_verified_drop(
                            "Clash control plane unreachable for 3 consecutive polls (6s)")
                        break
            except Exception as e:
                log.debug("Clash API poll loop error: %s", e)

            await asyncio.sleep(2.0)

    async def _process_clash_data(self, data: dict[str, Any]) -> None:
        """Parse Clash API connections payload into per-device statistics."""
        now = time.time()
        dt = max(0.1, now - self._last_traffic_poll)
        self._last_traffic_poll = now

        down_total = int(data.get("downloadTotal", 0))
        up_total = int(data.get("uploadTotal", 0))

        if self._last_down_total > 0:
            delta_down = max(0, down_total - self._last_down_total)
            delta_up = max(0, up_total - self._last_up_total)
            self._current_down_bps = int((delta_down * 8) / dt)
            self._current_up_bps = int((delta_up * 8) / dt)

        self._last_down_total = down_total
        self._last_up_total = up_total
        self._session_down_total = down_total
        self._session_up_total = up_total

        connections = data.get("connections", [])
        self._active_connections_count = len(connections)

        # Aggregate by sourceIP
        ip_stats: dict[str, dict[str, int]] = {}
        for conn in connections:
            meta = conn.get("metadata", {})
            src_ip = meta.get("sourceIP", "")
            if not src_ip or src_ip in ("127.0.0.1", "::1"):
                continue
            st = ip_stats.setdefault(src_ip, {"conns": 0, "down": 0, "up": 0})
            st["conns"] += 1
            st["down"] += int(conn.get("download", 0))
            st["up"] += int(conn.get("upload", 0))

        # Map source IPs to DB devices and users
        devices = await self.db.list_devices()
        users = {u.id: u for u in await self.db.list_users()}
        static_leases = {sl["ip"]: sl for sl in await self.db.list_static_leases()}
        routing_rules = {f"{r.target_type}:{r.target_id}": r.route_vpn for r in await self.db.get_vpn_routing_rules()}

        clients_list: list[ConnectedClientInfo] = []
        for src_ip, st in ip_stats.items():
            dev_name = ""
            mac = ""
            user_name = ""
            user_id = None
            dev_id = None

            # Check static leases first
            if src_ip in static_leases:
                sl = static_leases[src_ip]
                mac = sl["mac"]
                dev_name = sl.get("hostname", "")

            # Match device by MAC or IP
            for d in devices:
                if mac and d.mac.lower() == mac.lower():
                    dev_name = dev_name or d.name or d.mac
                    dev_id = d.id
                    user_id = d.user_id
                    break

            if user_id and user_id in users:
                user_name = users[user_id].name

            # Determine routing status
            # Default is routed unless device or user has route_vpn=False in routing_rules or vpn_bypass=True
            is_routed = True
            if dev_id is not None and f"device:{dev_id}" in routing_rules:
                is_routed = routing_rules[f"device:{dev_id}"]
            elif user_id is not None and f"user:{user_id}" in routing_rules:
                is_routed = routing_rules[f"user:{user_id}"]

            clients_list.append(
                ConnectedClientInfo(
                    ip=src_ip,
                    mac=mac,
                    device_name=dev_name or src_ip,
                    user_name=user_name,
                    active_connections=st["conns"],
                    download_bytes=st["down"],
                    upload_bytes=st["up"],
                    routed=is_routed,
                )
            )

        clients_list.sort(key=lambda c: c.download_bytes, reverse=True)
        self._cached_clients = clients_list

    async def _calculate_bypass_ips(self) -> list[str]:
        """Collect current IPs for all devices/users marked for VPN bypass."""
        devices = await self.db.list_devices()
        users = {u.id: u for u in await self.db.list_users()}
        try:
            # a device may hold several reserved IPs: bypass all of them
            static_leases: dict[str, list[str]] = {}
            for sl in await self.db.list_static_leases():
                if sl.get("ip") and sl.get("mac"):
                    static_leases.setdefault(sl["mac"].lower(), []).append(sl["ip"])
        except Exception:
            static_leases = {}

        excluded: set[str] = set()
        for d in devices:
            user = users.get(d.user_id) if d.user_id is not None else None
            if d.vpn_bypass or (user is not None and user.vpn_bypass):
                excluded.update(static_leases.get(d.mac.lower(), []))
                if getattr(d, "ip", None):
                    excluded.add(d.ip)
        return sorted(excluded)

    async def _reconcile_policy_routing(self) -> None:
        """Synchronize policy routing bypass rules with DB routing rules and kernel."""
        # Find all devices / users that have route_vpn=False
        rules = await self.db.get_vpn_routing_rules()
        bypass_device_ids = {r.target_id for r in rules if r.target_type == "device" and not r.route_vpn}
        bypass_user_ids = {r.target_id for r in rules if r.target_type == "user" and not r.route_vpn}

        # Sync bypass flag on devices/users in DB
        devices = await self.db.list_devices()
        for d in devices:
            should_bypass = (d.id in bypass_device_ids) or (d.user_id in bypass_user_ids)
            if d.vpn_bypass != should_bypass:
                await self.db.update_device(d.id, vpn_bypass=should_bypass)

        users = await self.db.list_users()
        for u in users:
            should_bypass = u.id in bypass_user_ids
            if u.vpn_bypass != should_bypass:
                await self.db.update_user(u.id, vpn_bypass=should_bypass)

        # Lazy init VpnShareManager if not attached and on POSIX
        if self.vpn_share_manager is None and os.name == "posix":
            try:
                from quota.vpnshare import VpnShareManager
                self.vpn_share_manager = VpnShareManager(None)
            except Exception as ex:
                log.debug("VpnShareManager lazy init note: %s", ex)

        # Apply kernel policy routing via VpnShareManager
        if self.vpn_share_manager and hasattr(self.vpn_share_manager, "reconcile"):
            is_on = self.state == STATE_CONNECTED
            bypass_ips = await self._calculate_bypass_ips() if is_on else []
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(
                        self.vpn_share_manager.reconcile,
                        is_on,
                        self.tun_interface if is_on else "",
                        bypass_ips,
                    ),
                    timeout=5.0,
                )
            except Exception as ex:
                log.warning("VpnShareManager reconcile error: %s", ex)

    async def get_status(self) -> VpnManagerStatus:
        """Return the current VPN status dataclass."""
        uptime = int(time.time() - self.start_time) if self.state == STATE_CONNECTED else 0
        return VpnManagerStatus(
            state=self.state,
            active_node_id=self.active_node.id if self.active_node else None,
            active_node_name=self.active_node.name if self.active_node else "",
            protocol=self.active_node.protocol if self.active_node else "",
            uptime_seconds=uptime,
            speed_down_bps=self._current_down_bps,
            speed_up_bps=self._current_up_bps,
            total_down_bytes=self._session_down_total,
            total_up_bytes=self._session_up_total,
            active_connections=self._active_connections_count,
            clients_count=len(self._cached_clients),
            clients=self._cached_clients,
            last_error=self.last_error,
            interface=self.tun_interface,
        )

"""WAN-topology detection for the dashboard WAN tab.

In default (LAN) mode the box sits behind the router and the client subnet is
the only thing it owns. In strong (WAN) mode the box dials the PPPoE line
itself and ``ppp0`` carries the public IP — a static-IP device then has no
second router to bypass through. This module only *detects* whether a PPP
interface is up; the actual bring-up is done by the setup script
(``QUOTA_TOPOLOGY=wan``) and the dashboard toggle only persists the preference.

Everything here is best-effort and never raises: no root, no ``ip``, or no
``/sys`` (Windows dev box, tests) degrades to a safe ``"unknown"`` so the rest
of the app keeps working (mirrors the engine's graceful degradation).
"""

from __future__ import annotations

import logging
import re
import ipaddress
import socket
import subprocess
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger("quota.topology")

RunCommand = Callable[[list[str]], tuple[int, str]]


def _default_run_command(argv: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=5)
    except FileNotFoundError:
        return 127, "command not found"
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    return proc.returncode, (proc.stdout or proc.stderr or "")


def detect_ppp(interface: str = "ppp0",
               run_command: RunCommand | None = None,
               sysfs_root: str = "/sys/class/net") -> dict[str, str]:
    """Report whether ``interface`` (a PPP link, default ``ppp0``) is up.

    Returns ``{"state": ..., "local": ..., "peer": ...}`` where ``state`` is
    ``"up"``, ``"down"``, or ``"unknown"`` (ip/sysfs unreadable — no root, no
    ``ip`` binary, or Windows). ``local``/``peer`` are the PPP address pair from
    ``ip -o -4 addr show dev <iface>`` (empty when not readable). The
    ``run_command``/``sysfs_root`` injections keep the test deterministic.

    NOTE: a PPP link is judged by its negotiated point-to-point IPv4 address,
    NOT by ``operstate``. PPP interfaces are carrier-less — the kernel reports
    ``/sys/class/net/ppp0/operstate`` as ``unknown`` (or ``down``) even while
    pppd is connected with a live IP, so a fast path that trusted operstate
    read a dialed-up line as down (the v19.8 box report: pppd "local IP
    197.121.113.253" while the WAN tab read "ppp0 down / Public IP —").
    """
    run = run_command or _default_run_command
    # Only the interface's existence is reliable from sysfs for ppp; its carrier
    # state is not.
    exists = (Path(sysfs_root) / interface).is_dir()

    code, out = run(["ip", "-o", "-4", "addr", "show", interface])
    if code == 0:
        # 7: ppp0    inet 100.64.0.2 peer 100.64.0.1/32 scope global ppp0
        m = re.search(r"\binet (\d+\.\d+\.\d+\.\d+)(?: peer (\d+\.\d+\.\d+\.\d+))?",
                      out)
        if m:
            return {"state": "up", "local": m.group(1), "peer": m.group(2) or ""}
        # Interface present but carries no IPv4 yet — discovery/LCP in progress.
        return {"state": "down", "local": "", "peer": ""}
    if exists:
        # sysfs still lists the interface but `ip` cannot show an address.
        return {"state": "down", "local": "", "peer": ""}
    return {"state": "unknown", "local": "", "peer": ""}


def check_internet(hosts: tuple[str, ...] = ("1.1.1.1", "8.8.8.8"),
                   port: int = 443,
                   timeout: float = 2.0,
                   connect: Callable | None = None) -> bool:
    """Prove the gateway can reach the public internet (the WAN-tab green dot).

    Raw-IP TCP connect — deliberately NOT ICMP (needs root/setuid) and NOT DNS
    (a resolver failure must not false-negative when routing is fine). Returns
    True when ANY host accepts a connection; a closed/filtered port, no route,
    or a timeout all mean "not reachable now". ``connect`` is injectable for
    tests (default :func:`socket.create_connection`), so a run-wiring test can
    fake the network instead of dialing out.
    """
    connect = connect or socket.create_connection
    for host in hosts:
        try:
            with connect((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def _dns_query(server: str, timeout: float) -> bool:
    """One raw UDP DNS A-query to ``server``; True when a reply arrives.

    A direct query — NOT through dnsmasq — so its cache can't fake an answer.
    UDP port 53 is exempted from the gateway block (``udp dport 53 accept``), so
    this reaches the public resolver even while the box's own browsing is cut.
    """
    import struct

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(timeout)
        header = struct.pack(">HHHHHH", 0x7B1C, 0x0100, 1, 0, 0, 0)  # id, RD
        question = b"\x07example\x03com\x00" + struct.pack(">HH", 1, 1)  # A IN
        sock.sendto(header + question, (server, 53))
        sock.recvfrom(512)
        return True
    except OSError:
        return False
    finally:
        sock.close()


def check_internet_dns(servers: tuple[str, ...] = ("8.8.8.8", "1.1.1.1"),
                       timeout: float = 2.0,
                       query: Callable[[str, float], bool] | None = None) -> bool:
    """Prove the line delivers internet via DNS — works while the box is cut.

    The gateway block drops the box's own TCP egress (``0.0.0.0/0`` in the
    ``gw_blocked`` set), so the TCP probe reads "down" even though the PPPoE
    line and every client are fine. DNS is deliberately exempted (that is how
    clients keep resolving), so a raw UDP query that gets a real answer proves
    the line carries internet. Returns True when ANY server answers; a timeout,
    no route, or an unreachable resolver all mean "not reachable now". ``query``
    is injectable for tests (default :func:`_dns_query`).
    """
    query = query or _dns_query
    for server in servers:
        try:
            if query(server, timeout):
                return True
        except Exception:  # noqa: BLE001 — a resolver failure must not crash a tick
            continue
    return False


def router_reachable(router_ip: str, run_command: RunCommand | None = None) -> bool:
    """True when the router answers one ping (LAN mode, internet probe failed).

    Tells "the box cannot even see the router" (cable unplugged, wrong card, a
    virtual machine bridged to the wrong host adapter: ARP never resolves) apart
    from "the router is there but has no internet". A live box showed "No
    internet from your router - check the router's lights" for an hour while the
    router was fine and the VM's network adapter was bridged to the wrong card.
    """
    if not router_ip:
        return False
    run = run_command or _default_run_command
    code, _out = run(["ping", "-c", "1", "-W", "1", router_ip])
    return code == 0


#: Probe targets for :func:`probe_router_internet` (not the ones the normal
#: internet probe uses, so the two can never be confused in a capture).
ROUTER_PROBE_HOSTS = ("9.9.9.9", "1.0.0.1")


def probe_router_internet(router_ip: str, interface: str,
                          hosts: tuple[str, ...] = ROUTER_PROBE_HOSTS,
                          run_command: RunCommand | None = None,
                          connect: Callable | None = None,
                          timeout: float = 2.0) -> bool:
    """True when the ISP router at ``router_ip`` reaches the internet BY ITSELF.

    In WAN mode the router must be a pure bridge. If it answers on its old
    admin address AND carries internet, it is dialing PPPoE with the box's own
    account (a power cut reset it to routed mode, or someone turned its dial
    back on) and the ISP's one-session-per-username rule keeps the box out.
    A bridged router cannot pass this probe: nothing answers at ``router_ip``.

    Only meant to run while ppp0 is DOWN (no default route exists then). It adds
    one throwaway /32 host route per target through the router, connects,
    and always removes the route again. Never raises; any doubt is False.
    """
    try:
        ipaddress.IPv4Address(router_ip)
    except ValueError:
        return False
    if not interface or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", interface):
        return False
    run = run_command or _default_run_command
    connect = connect or socket.create_connection
    for host in hosts:
        code, _out = run(["ip", "route", "replace", f"{host}/32", "via",
                          router_ip, "dev", interface, "metric", "900"])
        if code != 0:
            continue
        try:
            with connect((host, 443), timeout=timeout):
                return True
        except OSError:
            continue
        finally:
            run(["ip", "route", "del", f"{host}/32", "via", router_ip,
                 "dev", interface])
    return False


#: Seconds between stopping and starting the dial. We/ETIS allow one session
#: per username and keep the old one for a few seconds after it is torn down;
#: an instant re-dial lands as a SECOND session, which gets a dead 100.127.x
#: address or no PADO at all.
PPPOE_SETTLE_S = 10.0


def restart_pppoe(interface: str = "ppp0",
                  run_command: RunCommand | None = None,
                  settle_s: float = PPPOE_SETTLE_S,
                  sleep: Callable[[float], None] = time.sleep) -> dict[str, object]:
    """Restart the PPPoE dial to renew the public IP (the WAN-tab Restart).

    In WAN mode the box dials the line itself through the ``quota-wan-ppp``
    systemd unit (pppd in the foreground with ``persist`` — see
    ``scripts/topology.sh``). Restarting that unit tears the session down and
    re-dials; on metered Egyptian lines the ISP hands out a fresh public IP on
    the new session — the same effect as restarting the router. The dial is
    interrupted for a few seconds while ppp0 comes back up.

    Returns ``{"restarted": bool, "state": "active"|"inactive"|"unknown",
    "detail": str}`` — ``state`` is ``systemctl is-active``'s answer right
    after the restart. Never raises: a missing ``systemctl``, no root, or a
    failed restart degrades to ``restarted=False`` with an honest ``detail``
    (mirrors :func:`detect_ppp`'s best-effort contract). ``run_command`` is
    injectable for tests (default: a subprocess).
    """
    run = run_command or _default_run_command
    # stop -> wait for pppd to be really gone -> settle -> start, not `restart`:
    # see PPPOE_SETTLE_S.
    rc, out = run(["systemctl", "stop", "quota-wan-ppp"])
    stop_error = ""
    if rc != 0:
        # A failed stop can mean the unit is already down, mid-teardown, or
        # in a failed state — returning here could leave the box with no
        # dial at all. Clear any failed state and still go through the
        # wait/settle/start below (with its retry); only a failed START is
        # reported as a failed renew.
        stop_error = out.strip() or f"systemctl stop quota-wan-ppp exited {rc}"
        run(["systemctl", "reset-failed", "quota-wan-ppp"])
    # pppd sends its PADT while shutting down; starting before it is gone
    # leaves the ISP holding the old session (a second, dead one).
    for _ in range(PPPD_EXIT_WAIT_S):
        code, _o = run(["pgrep", "-f", "pppd call quota-wan"])
        if code != 0:
            break
        sleep(1.0)
    sleep(settle_s)
    rc, out = run(["systemctl", "start", "quota-wan-ppp"])
    if rc != 0:
        # The dial is stopped and the box has no internet: never leave it so.
        # Clear a failed state and try once more before giving up.
        run(["systemctl", "reset-failed", "quota-wan-ppp"])
        sleep(2.0)
        rc, out = run(["systemctl", "start", "quota-wan-ppp"])
    if rc != 0:
        return {"restarted": False, "state": "unknown", "stage": "service",
                "detail": out.strip() or stop_error or
                f"systemctl start quota-wan-ppp exited {rc}"}
    code, out2 = run(["systemctl", "is-active", "quota-wan-ppp"])
    text = (out2 or "").strip().lower()
    state = text if text in ("active", "inactive") else "unknown"
    detail = (f"quota-wan-ppp restarted — the PPPoE session re-dialed "
              f"on {interface} (a fresh public IP if the ISP rotates "
              f"it per session)")
    if stop_error:
        detail += f" (stopping first reported: {stop_error})"
    return {"restarted": True, "state": state, "detail": detail}


#: Seconds to wait for the old pppd to exit after ``systemctl stop``.
PPPD_EXIT_WAIT_S = 15


_AUTH_FAIL_NEEDLES = ("authentication failed", "peer refused to authenticate",
                      "auth failed", "failed to authenticate",
                      "chap authentication failed", "pap authentication failed")


_NO_SERVER_NEEDLES = ("timeout waiting for pado", "no response to padi",
                      "unable to complete pppoe discovery")


def diagnose_pppoe(link_up: bool, ppp_ip: str, internet: bool,
                   journal: str = "",
                   router_online: bool = False) -> dict[str, str]:
    """Say WHICH stage of the PPPoE connection is failing and what to do.

    Stages, in the order a connection goes through them: ``link`` (no answer
    from the ISP's PPPoE server), ``auth`` (username/password refused),
    ``session`` (the ISP holds an old session; the new one is stalled),
    ``ip`` (no address, or the dead 100.64/10 pool), ``internet`` (address ok
    but nothing reaches the internet), ``ok``. ``code`` is a stable key the
    dashboard translates (``wan.diag.<code>``); ``detail`` is the matching
    pppd log line, if any. Pure function: ``journal`` is the tail of
    ``journalctl -u quota-wan-ppp``. ``router_online`` is True when the ISP
    router (the box's old uplink) was PROVEN to carry internet by itself while
    ppp0 is down: it is dialing the same account, which is exactly why the box
    cannot get the one session the ISP allows (code ``router-dialing``).
    """
    if router_online and not (link_up and ppp_ip and internet):
        return {"stage": "session", "code": "router-dialing", "detail": ""}
    lines = [ln.strip() for ln in (journal or "").splitlines() if ln.strip()]
    low = [ln.lower() for ln in lines]

    def last(*needles: str) -> str:
        for ln, lw in zip(reversed(lines), reversed(low)):
            if any(n in lw for n in needles):
                return ln[-200:]
        return ""

    # A refused username/password ALSO logs "Connection terminated." on every
    # retry, so after two redials the hang-up counter below would call it
    # "flapping" (another dialer on the account) and hide the real cause. When
    # the newest auth event in the log is a refusal (no later "succeeded" or
    # address line), the credentials are the problem: say so.
    if not (link_up and ppp_ip and internet):
        fail_at = ok_at = -1
        for i, lw in enumerate(low):
            if any(n in lw for n in _AUTH_FAIL_NEEDLES):
                fail_at = i
            elif "authentication succeeded" in lw or re.search(r"local\s+ip address", lw):
                ok_at = i
        if fail_at > ok_at:
            return {"stage": "auth", "code": "auth-failed",
                    "detail": lines[fail_at][-200:]}
    # Same for "no PPPoE server answers": hang-ups from EARLIER sessions (an
    # ISP drop an hour ago) must not hide that the newest thing in the log is
    # a discovery that nobody answered. A lab run showed "another device is
    # dialing your account" for a plain line outage.
    if not (link_up and ppp_ip and internet):
        pado_at = hang_at = -1
        for i, lw in enumerate(low):
            if any(n in lw for n in _NO_SERVER_NEEDLES):
                pado_at = i
            elif "modem hangup" in lw or "connection terminated" in lw \
                    or re.search(r"local\s+ip address", lw):
                hang_at = i
        if pado_at > hang_at:
            return {"stage": "link", "code": "no-server",
                    "detail": lines[pado_at][-200:]}
    # The ISP keeps hanging the session up and the dial re-connects over and
    # over (live box: connected, "Modem hangup" 30 s later, new session). That
    # is almost always a second dialer on the same username (the router not in
    # bridge mode, or another box) kicking this one, so waiting never helps.
    # One real drop logs BOTH "Modem hangup" and "Connection terminated", so
    # count each kind separately and take the larger: a single drop is not
    # "flapping". A live box showed ~10 sessions in a row that each lived 30 s
    # and were then hung up by the ISP (PADT), with no auth/IPCP line at all.
    hangups = max(sum(1 for lw in low if "modem hangup" in lw),
                  sum(1 for lw in low if "connection terminated" in lw))
    if hangups >= 2 and not (link_up and ppp_ip and internet):
        why = last("modem hangup", "connection terminated")
        return {"stage": "session", "code": "flapping",
                "detail": f"{hangups}x: {why}" if why else str(hangups)}
    if link_up and ppp_ip and not is_cgnat(ppp_ip):
        if internet:
            return {"stage": "ok", "code": "ok", "detail": ""}
        return {"stage": "internet", "code": "no-internet", "detail": ppp_ip}
    if link_up and is_cgnat(ppp_ip):
        return {"stage": "ip", "code": "cgnat", "detail": ppp_ip}
    d = last(*_AUTH_FAIL_NEEDLES)
    if d:
        return {"stage": "auth", "code": "auth-failed", "detail": d}
    d = last(*_NO_SERVER_NEEDLES)
    if d:
        return {"stage": "link", "code": "no-server", "detail": d}
    d = last("lcp: timeout", "terminating on signal", "connection terminated",
             "modem hangup", "lcp echo failures", "peer not responding",
             "connect script failed")
    if d:
        return {"stage": "session", "code": "stalled", "detail": d}
    d = last("no suitable interface", "cannot find device", "no such device",
             "interface", "operation not permitted")
    if d and ("such device" in d.lower() or "cannot find" in d.lower()
              or "no suitable" in d.lower()):
        return {"stage": "link", "code": "no-nic", "detail": d}
    return {"stage": "link", "code": "no-session", "detail": ""}


def read_pppoe_journal(run_command: RunCommand | None = None,
                       lines: int = 300) -> str:
    """Tail of the PPPoE dial unit's log (empty when unreadable)."""
    run = run_command or _default_run_command
    # -b: this boot only. Lines from before a power cut / reboot describe a
    # session that no longer exists and made the diagnosis name a stale cause.
    code, out = run(["journalctl", "-u", "quota-wan-ppp", "-b", "-n",
                     str(lines), "--no-pager", "-o", "cat"])
    return out if code == 0 else ""


_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def is_cgnat(address: str) -> bool:
    """True for a carrier-grade-NAT address (100.64.0.0/10).

    On We/ETIS lines a working session gets a 10.x or public address; a
    100.127.x one is the restricted pool handed to a second session on the
    same username, which carries no internet.
    """
    try:
        return ipaddress.ip_address(address) in _CGNAT
    except ValueError:
        return False


#: pppd options every WAN peer file must carry (see scripts/topology.sh).
#: ``debug`` makes pppd log every LCP/auth/IPCP packet to the journal (the
#: password is hidden by ``hide-password``), so a dial that dies before it
#: gets an address shows WHY (auth refused, no LCP reply, ...) next time.
PPP_PEER_OPTIONS = ("holdoff 20", "lcp-echo-interval 10", "lcp-echo-failure 6",
                    "debug")


def ensure_ppp_peer_options(path: str = "/etc/ppp/peers/quota-wan",
                            options: tuple[str, ...] = PPP_PEER_OPTIONS) -> bool:
    """Add any missing ``options`` to an existing pppd peer file.

    Boxes set up before these options existed keep their old peer file until
    the next WAN apply; this brings them in line at startup (golden rule 8).
    An option whose keyword is already present (any value) is left alone.
    Returns True when the file was changed. Never raises; a missing or
    unreadable file is a no-op (LAN mode, tests).
    """
    peer = Path(path)
    try:
        text = peer.read_text(encoding="utf-8")
    except OSError:
        return False
    present = {line.split()[0] for line in text.splitlines()
               if line.strip() and not line.lstrip().startswith("#")}
    missing = [opt for opt in options if opt.split()[0] not in present]
    if not missing:
        return False
    try:
        peer.write_text(text.rstrip("\n") + "\n" + "\n".join(missing) + "\n",
                        encoding="utf-8")
    except OSError as exc:
        log.warning("could not update %s: %s", path, exc)
        return False
    log.info("added %s to %s (takes effect on the next dial)",
             ", ".join(missing), path)
    return True

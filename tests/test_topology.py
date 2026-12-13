"""WAN-topology detection for the dashboard WAN tab.

``detect_ppp`` reports whether a PPP link (ppp0) is up and what address pair it
carries — all reads go through an injected ``run_command`` + a ``sysfs_root``
so the tests need no real ``ip`` binary, no root, and no /sys (Windows dev box).
``check_internet`` probes public reachability through an injected ``connect`` so
the tests fake the network instead of dialing out. ``check_internet_dns`` is the
same idea via an injected ``query`` (raw UDP DNS, used while the box's own
internet is cut — UDP 53 is exempted from the gateway block).
"""

from __future__ import annotations

import socket

from quota.topology import (
    check_internet, check_internet_dns, detect_ppp, ensure_ppp_peer_options,
    diagnose_pppoe, is_cgnat, restart_pppoe)


def _mk_fake(responses: dict[str, tuple[int, str]]) -> callable:
    """A run_command that answers known argv -> (code, stdout) pairs."""
    def run(argv):
        return responses.get(tuple(argv), (1, ""))
    return run


def _sysfs_root(tmp_path, operstate: str) -> str:
    """A fake /sys/class/net/ppp0/operstate tree (the dev box has no /sys).

    detect_ppp reads ``<sysfs_root>/ppp0/operstate``, so the returned root is
    the ``net`` directory that contains ``ppp0/``.
    """
    root = tmp_path / "net" / "ppp0"
    root.mkdir(parents=True)
    (root / "operstate").write_text(operstate + "\n", encoding="utf-8")
    return str(tmp_path / "net")


def test_ppp_up_with_address_pair():
    """A dialed PPP link reports up with its local + peer addresses."""
    fake = _mk_fake({
        ("ip", "-o", "-4", "addr", "show", "ppp0"):
            (0, "7: ppp0    inet 100.64.0.2 peer 100.64.0.1/32 scope global ppp0\n"),
    })
    out = detect_ppp("ppp0", run_command=fake, sysfs_root="/sys/class/net")
    assert out["state"] == "up"
    assert out["local"] == "100.64.0.2"
    assert out["peer"] == "100.64.0.1"


def test_ppp_up_without_peer():
    """A link can be up with only a local address (no peer line)."""
    fake = _mk_fake({
        ("ip", "-o", "-4", "addr", "show", "ppp0"):
            (0, "7: ppp0    inet 10.0.0.2/32 scope global ppp0\n"),
    })
    out = detect_ppp("ppp0", run_command=fake, sysfs_root="/sys/class/net")
    assert out["state"] == "up"
    assert out["local"] == "10.0.0.2"
    assert out["peer"] == ""


def test_ppp_down_when_sysfs_says_down(tmp_path):
    """operstate no longer short-circuits (v19.8): a live ppp can report
    non-up operstate, so the answer comes from `ip`. An interface that exists
    but carries no IPv4 is down."""
    calls = []

    def run(argv):
        calls.append(argv)
        return (1, "")  # `ip` cannot show an address on the interface

    out = detect_ppp("ppp0", run_command=run,
                     sysfs_root=_sysfs_root(tmp_path, "down"))
    assert out["state"] == "down"
    assert calls != []  # ip IS consulted — operstate is not trusted for ppp


def test_ppp_unknown_when_unreadable():
    """No /sys entry and no `ip` => degrade to "unknown", never raise."""
    fake = _mk_fake({})  # every argv returns (1, "")
    out = detect_ppp("ppp0", run_command=fake, sysfs_root="/nonexistent/sys")
    assert out["state"] == "unknown"
    assert out["local"] == ""
    assert out["peer"] == ""


def test_ppp_present_but_no_ipv4_is_down():
    """`ip` lists the interface but it carries no IPv4 => down."""
    fake = _mk_fake({
        ("ip", "-o", "-4", "addr", "show", "ppp0"):
            (0, "7: ppp0    inet6 fe80::1/64 scope link\n"),
    })
    out = detect_ppp("ppp0", run_command=fake, sysfs_root="/sys/class/net")
    assert out["state"] == "down"


def test_ppp_up_even_when_sysfs_missing():
    """No sysfs entry but `ip` reports an address => up (not unknown)."""
    fake = _mk_fake({
        ("ip", "-o", "-4", "addr", "show", "ppp0"):
            (0, "7: ppp0    inet 100.64.0.2 peer 100.64.0.1/32 scope global ppp0\n"),
    })
    out = detect_ppp("ppp0", run_command=fake, sysfs_root="/nonexistent/sys")
    assert out["state"] == "up"
    assert out["local"] == "100.64.0.2"


def test_ppp_up_even_when_sysfs_operstate_unknown(tmp_path):
    """REGRESSION (v19.8 box report): ppp interfaces are carrier-less — the
    kernel reports operstate 'unknown' even while pppd is connected with a live
    address pair. A dialed-up line MUST read up, never down."""
    fake = _mk_fake({
        ("ip", "-o", "-4", "addr", "show", "ppp0"):
            (0, "7: ppp0    inet 197.121.113.253 peer 10.10.12.17/32 scope global ppp0\n"),
    })
    out = detect_ppp("ppp0", run_command=fake,
                     sysfs_root=_sysfs_root(tmp_path, "unknown"))
    assert out["state"] == "up"
    assert out["local"] == "197.121.113.253"
    assert out["peer"] == "10.10.12.17"


def test_ppp_up_even_when_sysfs_operstate_down(tmp_path):
    """Same regression for operstate 'down': the negotiated IP is the truth."""
    fake = _mk_fake({
        ("ip", "-o", "-4", "addr", "show", "ppp0"):
            (0, "7: ppp0    inet 197.121.113.253 peer 10.10.12.17/32 scope global ppp0\n"),
    })
    out = detect_ppp("ppp0", run_command=fake,
                     sysfs_root=_sysfs_root(tmp_path, "down"))
    assert out["state"] == "up"
    assert out["local"] == "197.121.113.253"
    assert out["peer"] == "10.10.12.17"


# ---------------------------------------------------------------------------
# check_internet — the WAN-tab green dot (fake `connect`, no real network)
# ---------------------------------------------------------------------------

def _mk_connect(reachable: set[str]):
    """A fake socket.create_connection: succeeds for ``reachable`` hosts only."""
    def connect(addr, timeout):
        if addr[0] in reachable:
            return socket.socket()
        raise OSError("network unreachable")
    return connect


def test_internet_up_when_any_host_connects():
    """True when the FIRST host accepts a TCP connection."""
    assert check_internet(hosts=("1.1.1.1", "8.8.8.8"),
                          connect=_mk_connect({"1.1.1.1"})) is True


def test_internet_down_when_no_host_connects():
    """False when every host is unreachable (no route / line down)."""
    assert check_internet(hosts=("1.1.1.1", "8.8.8.8"),
                          connect=_mk_connect(set())) is False


def test_internet_falls_through_to_second_host():
    """The first host failing does not stop the probe — the next is tried."""
    assert check_internet(hosts=("1.1.1.1", "8.8.8.8"),
                          connect=_mk_connect({"8.8.8.8"})) is True


def test_internet_uses_raw_ips_not_dns():
    """The probe connects by IP — a resolver failure must not false-negative."""
    def connect(addr, timeout):
        # If the probe ever tried to resolve a hostname, it would call a fake
        # "connect" with a name — which we treat as an unreachable host.
        if addr[0] == "1.1.1.1":
            return socket.socket()
        raise OSError("no such host")
    assert check_internet(hosts=("1.1.1.1",), connect=connect) is True


# check_internet_dns — the green dot's fallback while the box itself is cut
# (the gateway block exempts UDP 53, so DNS still proves the line delivers)
# ---------------------------------------------------------------------------

def test_internet_dns_up_when_any_server_answers():
    """True when ANY resolver answers the raw DNS query."""
    assert check_internet_dns(servers=("8.8.8.8", "1.1.1.1"),
                              query=lambda s, t: s == "1.1.1.1") is True


def test_internet_dns_down_when_no_server_answers():
    """False when every resolver is unreachable (line down / no route)."""
    assert check_internet_dns(servers=("8.8.8.8", "1.1.1.1"),
                              query=lambda s, t: False) is False


def test_internet_dns_falls_through_to_second_server():
    """The first resolver failing does not stop the probe — the next is tried."""
    assert check_internet_dns(servers=("8.8.8.8", "1.1.1.1"),
                              query=lambda s, t: s == "8.8.8.8") is True


# restart_pppoe — the WAN-tab "renew public IP" restart (fake systemctl)
# ---------------------------------------------------------------------------

def _no_sleep(_s):
    return None


def test_restart_pppoe_waits_between_stop_and_start():
    """An instant re-dial lands as a second session on the same username and
    gets a dead 100.127.x address (issue #41): stop, wait, then start."""
    events = []

    def run(argv):
        if argv[0] == "pgrep":
            return (1, "")  # old pppd already gone
        events.append(argv[1])
        return (0, "active\n")

    restart_pppoe("ppp0", run_command=run, settle_s=7,
                  sleep=lambda s: events.append(("sleep", s)))
    assert events[:3] == ["stop", ("sleep", 7), "start"]


def test_restart_pppoe_failed_start_is_honest():
    def run(argv):
        return (1, "start failed") if argv[1] == "start" else (0, "")

    out = restart_pppoe("ppp0", run_command=run, sleep=_no_sleep)
    assert out["restarted"] is False
    assert "start failed" in out["detail"]


def test_restart_pppoe_retries_a_failed_start_once():
    """stop worked but start failed: the dial must not stay down."""
    starts = []

    def run(argv):
        if argv[0] == "pgrep":
            return (1, "")
        if argv[1] == "start":
            starts.append(1)
            return (1, "boom") if len(starts) == 1 else (0, "")
        if argv[1] == "is-active":
            return (0, "active\n")
        return (0, "")

    out = restart_pppoe("ppp0", run_command=run, sleep=_no_sleep)
    assert out["restarted"] is True and len(starts) == 2


def test_is_cgnat():
    assert is_cgnat("100.127.66.162")
    assert is_cgnat("100.64.0.1")
    assert not is_cgnat("10.54.159.52")
    assert not is_cgnat("197.121.113.253")
    assert not is_cgnat("not-an-ip")


def test_ensure_ppp_peer_options_adds_only_missing(tmp_path):
    peer = tmp_path / "quota-wan"
    peer.write_text("plugin pppoe.so\nlan0\npersist\nholdoff 5\n# lcp-echo-interval 1\n")
    assert ensure_ppp_peer_options(str(peer)) is True
    text = peer.read_text()
    assert "holdoff 5" in text and "holdoff 20" not in text  # admin's value kept
    assert "\nlcp-echo-interval 10\n" in text
    assert "\nlcp-echo-failure 6\n" in text
    assert ensure_ppp_peer_options(str(peer)) is False  # idempotent


def test_ensure_ppp_peer_options_missing_file_is_noop(tmp_path):
    assert ensure_ppp_peer_options(str(tmp_path / "nope")) is False

def test_restart_pppoe_restarts_and_reports_active():
    """A successful restart reports restarted=True and the service's state."""
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[0] == "systemctl" and argv[1] in ("stop", "start"):
            return (0, "")
        return (0, "active\n")  # is-active

    out = restart_pppoe("ppp0", run_command=run, sleep=_no_sleep)
    assert out["restarted"] is True
    assert out["state"] == "active"
    assert "ppp0" in out["detail"]
    assert [c for c in calls if c[0] == "systemctl"] == [
        ["systemctl", "stop", "quota-wan-ppp"],
        ["systemctl", "start", "quota-wan-ppp"],
        ["systemctl", "is-active", "quota-wan-ppp"]]


def test_restart_pppoe_reports_inactive_state():
    """After a restart the unit can read inactive (pppd exiting) — still a
    restart attempt, honestly reported."""
    def run(argv):
        if argv[0] == "systemctl" and argv[1] in ("stop", "start"):
            return (0, "")
        return (0, "inactive\n")

    out = restart_pppoe("ppp0", run_command=run, sleep=_no_sleep)
    assert out["restarted"] is True
    assert out["state"] == "inactive"


def test_restart_pppoe_failed_stop_still_starts_the_dial():
    """A failed `systemctl stop` (unit already down / failed state) must not
    abort the renew: reset-failed, then start anyway — returning early could
    leave the box with no dial at all (issue #128)."""
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[0] == "pgrep":
            return (1, "")
        if argv[1] == "stop":
            return (1, "Failed to stop quota-wan-ppp.service: Unit not loaded.")
        if argv[1] == "is-active":
            return (0, "active\n")
        return (0, "")

    out = restart_pppoe("ppp0", run_command=run, sleep=_no_sleep)
    assert out["restarted"] is True
    assert out["state"] == "active"
    assert "Unit not loaded" in out["detail"]
    assert ["systemctl", "reset-failed", "quota-wan-ppp"] in calls
    assert ["systemctl", "start", "quota-wan-ppp"] in calls


def test_restart_pppoe_failed_restart_is_honest():
    """A failing restart never claims success — it carries the stderr detail."""
    out = restart_pppoe(
        "ppp0",
        run_command=lambda argv:
            (1, "Failed to stop quota-wan-ppp.service: Unit not found."),
        sleep=_no_sleep)
    assert out["restarted"] is False
    assert out["state"] == "unknown"
    assert "Unit not found" in out["detail"]


def test_restart_pppoe_missing_systemctl_degrades():
    """No systemctl (Windows dev box / no root) => restarted=False, no raise."""
    out = restart_pppoe(
        "ppp0",
        run_command=lambda argv: (127, "command not found"),
        sleep=_no_sleep)
    assert out["restarted"] is False
    assert out["state"] == "unknown"
    assert "command not found" in out["detail"]


def test_restart_pppoe_unknown_is_active_answer_mapped():
    """An is-active answer outside active/inactive maps to "unknown"."""
    def run(argv):
        if argv[0] == "systemctl" and argv[1] in ("stop", "start"):
            return (0, "")
        return (0, "activating\n")  # transitional

    out = restart_pppoe("ppp0", run_command=run, sleep=_no_sleep)
    assert out["restarted"] is True
    assert out["state"] == "unknown"


def test_restart_pppoe_waits_for_old_pppd_to_exit():
    """The new dial must not start while the old pppd is still tearing down."""
    events = []
    alive = {"n": 3}

    def run(argv):
        if argv[0] == "pgrep":
            alive["n"] -= 1
            return (0 if alive["n"] > 0 else 1, "")
        events.append(argv[1])
        return (0, "active\n")

    restart_pppoe("ppp0", run_command=run, sleep=_no_sleep)
    assert alive["n"] <= 0 and events[:2] == ["stop", "start"]


def test_diagnose_pppoe_names_the_failing_stage():
    d = diagnose_pppoe(False, "", False, "Timeout waiting for PADO packets")
    assert (d["stage"], d["code"]) == ("link", "no-server")
    d = diagnose_pppoe(False, "", False, "CHAP authentication failed")
    assert (d["stage"], d["code"]) == ("auth", "auth-failed")
    d = diagnose_pppoe(False, "", False, "Connection terminated.")
    assert d["stage"] == "session"
    assert diagnose_pppoe(True, "100.127.1.2", False)["code"] == "cgnat"
    assert diagnose_pppoe(True, "197.1.2.3", False)["stage"] == "internet"
    assert diagnose_pppoe(True, "197.1.2.3", True)["code"] == "ok"
    assert diagnose_pppoe(False, "", False, "")["code"] == "no-session"


def test_diagnose_pppoe_flags_repeated_isp_hangups():
    """Live box: connected, 'Modem hangup' 30 s later, re-connected with a new
    session — another dialer on the same username is kicking this one."""
    journal = ("PPP session is 42690\nModem hangup\nConnection terminated.\n"
               "Sent PADT\nPPP session is 7065\nModem hangup\n"
               "Connection terminated.\nSent PADT\nPPP session is 7066\n")
    d = diagnose_pppoe(True, "10.1.2.3", False, journal)
    assert (d["stage"], d["code"]) == ("session", "flapping")
    # a healthy line is never called flapping, even with old hangups in the log
    assert diagnose_pppoe(True, "10.1.2.3", True, journal)["code"] == "ok"


# -- the router is dialing the same PPPoE account (power-cut incident) --------

from quota.topology import probe_router_internet, read_pppoe_journal  # noqa: E402


def test_diagnose_names_a_router_that_dials_the_same_account():
    journal = "Modem hangup\nConnection terminated.\nModem hangup\n"
    d = diagnose_pppoe(False, "", False, journal, router_online=True)
    assert (d["stage"], d["code"]) == ("session", "router-dialing")
    # a working line is never blamed on the router
    assert diagnose_pppoe(True, "10.1.2.3", True, journal,
                          router_online=True)["code"] == "ok"
    # without the proof the old diagnosis is unchanged
    assert diagnose_pppoe(False, "", False, journal)["code"] == "flapping"


class _Run:
    def __init__(self, route_ok=True):
        self.calls = []
        self.route_ok = route_ok

    def __call__(self, argv):
        self.calls.append(argv)
        return (0 if self.route_ok else 2), ""


def _connector(reachable):
    class _Conn:
        def __init__(self, addr, timeout):
            if addr[0] not in reachable:
                raise OSError("unreachable")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False
    return _Conn


def test_router_probe_true_when_the_router_carries_internet_and_cleans_up():
    run = _Run()
    assert probe_router_internet("192.168.1.1", "eth0", run_command=run,
                                 connect=_connector({"9.9.9.9"})) is True
    added = [c for c in run.calls if c[:3] == ["ip", "route", "replace"]]
    deleted = [c for c in run.calls if c[:3] == ["ip", "route", "del"]]
    assert added and added[0][3] == "9.9.9.9/32" and "192.168.1.1" in added[0]
    assert len(deleted) == len(added)          # every throwaway route removed


def test_router_probe_false_for_a_bridged_router_and_removes_its_routes():
    run = _Run()
    assert probe_router_internet("192.168.1.1", "eth0", run_command=run,
                                 connect=_connector(set())) is False
    added = [c for c in run.calls if c[:3] == ["ip", "route", "replace"]]
    deleted = [c for c in run.calls if c[:3] == ["ip", "route", "del"]]
    assert len(added) == 2 and len(deleted) == 2


def test_router_probe_never_raises_and_rejects_bad_input():
    assert probe_router_internet("", "eth0") is False
    assert probe_router_internet("not-an-ip", "eth0") is False
    assert probe_router_internet("192.168.1.1", "eth0; rm -rf /") is False
    assert probe_router_internet("192.168.1.1", "eth0", run_command=_Run(False),
                                 connect=_connector({"9.9.9.9"})) is False


def test_pppoe_journal_is_read_for_this_boot_only():
    seen = []
    read_pppoe_journal(run_command=lambda argv: (seen.append(argv), (0, "x"))[1])
    assert "-b" in seen[0]


def test_a_single_isp_drop_is_not_called_flapping():
    one = "PPP session is 1\nModem hangup\nConnection terminated.\nSent PADT\n"
    assert diagnose_pppoe(False, "", False, one)["code"] == "stalled"


def test_ten_short_sessions_with_no_auth_line_are_flapping_with_a_count():
    """Live box after a power cut: 'Connect: ppp0 <--> ens33', 30 s later
    'Modem hangup / Connection terminated / Sent PADT', ten times."""
    block = ("Connect: ppp0 <--> ens33\nModem hangup\n"
             "Connection terminated.\nSent PADT\n")
    d = diagnose_pppoe(False, "", False, block * 10)
    assert (d["stage"], d["code"]) == ("session", "flapping")
    assert d["detail"].startswith("10x")
    # no router proof needed, and the router proof still wins when present
    assert diagnose_pppoe(False, "", False, block * 10,
                          router_online=True)["code"] == "router-dialing"


def test_peer_options_include_debug_so_the_journal_shows_auth_and_ipcp(tmp_path):
    from quota.topology import PPP_PEER_OPTIONS, ensure_ppp_peer_options
    assert "debug" in PPP_PEER_OPTIONS
    peer = tmp_path / "quota-wan"
    peer.write_text("plugin pppoe.so\neth0\nholdoff 20\nlcp-echo-interval 10\n"
                    "lcp-echo-failure 6\n")
    assert ensure_ppp_peer_options(str(peer)) is True
    assert "debug" in peer.read_text().split()
    assert ensure_ppp_peer_options(str(peer)) is False       # idempotent

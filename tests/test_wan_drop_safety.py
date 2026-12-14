"""WAN (PPPoE) mode must not lose the line on an update, a re-apply, or a
failed switch.

These run the real shell code from ``scripts/setup_gateway_kali.sh`` (step 5.6)
and ``scripts/topology.sh`` with every host command stubbed and every ``/etc``
path redirected into a temp dir, so they need no root and touch nothing.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "scripts" / "setup_gateway_kali.sh"
TOPO = ROOT / "scripts" / "topology.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

# Every external command the snippets call, recorded to $CALLS.
STUBS = r'''
qgrep() { grep "$@" >/dev/null; }
log()  { :; }
warn() { echo "WARN $*" >> "$CALLS"; }
qm_pppd_bin() { echo /usr/sbin/pppd; }
pppd() { :; }
systemctl() {
    echo "systemctl $*" >> "$CALLS"
    case "$1" in
        is-active) [ "${DIAL_ACTIVE:-0}" = 1 ]; return ;;
        is-enabled) [ "${DIAL_ENABLED:-0}" = 1 ]; return ;;
    esac
    return 0
}
pgrep() { return 1; }
sleep() { echo "sleep $*" >> "$CALLS"; }
ip() { echo "ip $*" >> "$CALLS"; }
nft() { return 1; }
pkill() { echo "pkill $*" >> "$CALLS"; }
'''


def _setup_block(etc: Path) -> str:
    text = SETUP.read_text(encoding="utf-8")
    start = text.index("    # An UPDATE re-runs this step on a box that is already dialing.")
    end = text.index('    rm -rf "$PPP_STAGE"', start) + len('    rm -rf "$PPP_STAGE"')
    return text[start:end].replace("/etc/", f"{etc}/")


def _run_setup(tmp: Path, *, user: str, password: str, active: bool,
               ppp_if: str = "eth0") -> list[str]:
    etc = tmp / "etc"
    (etc / "ppp" / "peers").mkdir(parents=True, exist_ok=True)
    (etc / "systemd" / "system").mkdir(parents=True, exist_ok=True)
    calls = tmp / "calls"
    calls.write_text("")
    script = "set -euo pipefail\n" + STUBS + _setup_block(etc) + "\n"
    env = {"PATH": "/usr/bin:/bin", "CALLS": str(calls),
           "DIAL_ACTIVE": "1" if active else "0"}
    prefix = (f'PPPOE_USER={_q(user)}\nPPPOE_PASSWORD={_q(password)}\n'
              f'PPP_IF={ppp_if}\n')
    proc = subprocess.run(["bash", "-c", prefix + script], env=env,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return calls.read_text().splitlines()


def _q(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _dial_calls(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("systemctl ") and
            c.split()[1] in ("stop", "start", "restart")]


def test_update_leaves_a_running_unchanged_dial_alone(tmp_path):
    """The live drop: every update restarted the dial. Second run = no-op."""
    _run_setup(tmp_path, user="u@isp", password="pw", active=False)
    calls = _run_setup(tmp_path, user="u@isp", password="pw", active=True)
    assert _dial_calls(calls) == []
    assert "systemctl daemon-reload" in calls


def test_changed_password_redials_with_stop_settle_start(tmp_path):
    _run_setup(tmp_path, user="u@isp", password="old", active=False)
    calls = _run_setup(tmp_path, user="u@isp", password="new", active=True)
    assert _dial_calls(calls) == ["systemctl stop quota-wan-ppp",
                                  "systemctl start quota-wan-ppp"]
    assert "sleep 10" in calls
    assert not any("restart quota-wan-ppp" in c for c in calls)
    assert (tmp_path / "etc/ppp/chap-secrets").read_text() == '"u@isp" * "new" *\n'


def test_unit_only_change_does_not_drop_the_session(tmp_path):
    _run_setup(tmp_path, user="u@isp", password="pw", active=False)
    unit = tmp_path / "etc/systemd/system/quota-wan-ppp.service"
    unit.write_text(unit.read_text().replace("RestartSec=5", "RestartSec=9"))
    calls = _run_setup(tmp_path, user="u@isp", password="pw", active=True)
    assert _dial_calls(calls) == []
    assert "RestartSec=5" in unit.read_text()


def test_missing_password_keeps_the_saved_secret(tmp_path):
    """post_install could not read the password back: never write an empty one."""
    _run_setup(tmp_path, user="u@isp", password="secret", active=False)
    calls = _run_setup(tmp_path, user="u@isp", password="", active=True)
    assert (tmp_path / "etc/ppp/chap-secrets").read_text() == '"u@isp" * "secret" *\n'
    assert (tmp_path / "etc/ppp/pap-secrets").read_text() == '"u@isp" * "secret" *\n'
    assert _dial_calls(calls) == []


def test_missing_login_keeps_the_peer_user(tmp_path):
    _run_setup(tmp_path, user="u@isp", password="secret", active=False)
    calls = _run_setup(tmp_path, user="", password="", active=True)
    peer = (tmp_path / "etc/ppp/peers/quota-wan").read_text()
    assert 'user "u@isp"' in peer
    assert (tmp_path / "etc/ppp/chap-secrets").read_text() == '"u@isp" * "secret" *\n'
    assert _dial_calls(calls) == []


def test_stopped_dial_is_started(tmp_path):
    _run_setup(tmp_path, user="u@isp", password="pw", active=False)
    calls = _run_setup(tmp_path, user="u@isp", password="pw", active=False)
    assert _dial_calls(calls) == ["systemctl start quota-wan-ppp"]


def test_setup_and_topology_write_the_same_unit_options():
    """Both writers of quota-wan-ppp.service must agree, or every update
    rewrites the unit the panel wrote (and vice versa)."""
    def unit_lines(text: str) -> set[str]:
        body = text.split("[Unit]", 1)[1].split("WantedBy=multi-user.target", 1)[0]
        return {ln.strip() for ln in body.splitlines()
                if ln.strip() and not ln.strip().startswith("#")
                and not ln.startswith(("Description=", "ExecStart="))
                and not ln.strip().startswith(("Description=", "ExecStart="))}
    setup = SETUP.read_text(encoding="utf-8").split(
        'cat > "$PPP_STAGE/unit" <<EOF', 1)[1]
    topo = TOPO.read_text(encoding="utf-8").split(
        "cat > /etc/systemd/system/quota-wan-ppp.service <<EOF", 1)[1]
    assert unit_lines(setup) == unit_lines(topo)


# ------------------------------------------------------------- topology.sh

def _restore_fn() -> str:
    text = TOPO.read_text(encoding="utf-8")
    return "_state_restore() {" + text.split("_state_restore() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"


def _run_restore(tmp: Path, *, topo: str, active: int, enabled: int,
                 defroute: str = "", prev_topo: str = "") -> list[str]:
    calls = tmp / "calls"
    calls.write_text("")
    script = (STUBS +
              '_nic_wan() { echo "_nic_wan" >> "$CALLS"; }\n'
              '_nic_lan() { echo "_nic_lan" >> "$CALLS"; }\n' +
              _restore_fn() +
              f"TOPO={topo}\nPREV_TAKEN=1\nPREV_PPP_ACTIVE={active}\n"
              f"PREV_PPP_ENABLED={enabled}\nPREV_DEFROUTE={_q(defroute)}\n"
              f"PREV_TOPO={prev_topo}\n"
              "_state_restore\n")
    proc = subprocess.run(["bash", "-c", script],
                          env={"PATH": "/usr/bin:/bin", "CALLS": str(calls)},
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return calls.read_text().splitlines()


def test_failed_lan_switch_restores_an_enabled_but_idle_dial(tmp_path):
    """Issue #128 item 2: pppd enabled but between retries (ISP down, just
    after a power cut) + a failed switch to LAN left the dial DISABLED while
    the app rolled its settings back to WAN: no internet after the next boot."""
    calls = _run_restore(tmp_path, topo="lan", active=0, enabled=1)
    assert "_nic_wan" in calls
    assert "systemctl enable quota-wan-ppp" in calls
    assert "systemctl start quota-wan-ppp" in calls
    assert "_nic_lan" not in calls


def test_failed_lan_reapply_puts_the_default_route_back(tmp_path):
    calls = _run_restore(tmp_path, topo="lan", active=0, enabled=0,
                         defroute="default via 192.168.1.1 dev eth0")
    assert "ip route replace default via 192.168.1.1 dev eth0" in calls
    assert not any("quota-wan-ppp" in c for c in calls)


def test_failed_wan_switch_still_tears_the_dial_down(tmp_path):
    calls = _run_restore(tmp_path, topo="wan", active=0, enabled=0,
                         defroute="default via 192.168.1.1 dev eth0")
    assert "systemctl disable quota-wan-ppp" in calls
    assert "_nic_lan" in calls
    assert "ip route replace default via 192.168.1.1 dev eth0" in calls


def test_topology_never_instant_restarts_the_dial():
    text = TOPO.read_text(encoding="utf-8")
    assert "systemctl restart quota-wan-ppp" not in text
    body = text.split("_pppoe_wan() {", 1)[1].split("\n}\n", 1)[0]
    assert "systemctl stop quota-wan-ppp" in body
    assert 'pgrep -f "pppd call quota-wan"' in body
    assert "maxseg size set rt mtu" in body and "| qgrep" in body


def test_failed_lan_switch_restores_wan_even_when_dial_was_disabled(tmp_path):
    """After an update the dial can be crash-looping or left disabled; the box
    was still in WAN mode, so a failed switch must bring WAN back."""
    calls = _run_restore(tmp_path, topo="lan", active=0, enabled=0, prev_topo="wan")
    assert "_nic_wan" in calls
    assert "systemctl enable quota-wan-ppp" in calls
    assert "systemctl start quota-wan-ppp" in calls



def _run_dnsmasq_reload(tmp: Path, sockets: str, fragment: str,
                        ipv6: str = "0") -> subprocess.CompletedProcess:
    text = TOPO.read_text(encoding="utf-8")
    fn = "_dnsmasq_reload() {" + text.split("_dnsmasq_reload() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
    fn = fn.replace("/etc/", f"{tmp}/etc/").replace("/var/", f"{tmp}/var/")
    (tmp / "etc/dnsmasq.d").mkdir(parents=True, exist_ok=True)
    (tmp / "etc/dnsmasq.d/quota-gateway.conf").write_text(fragment)
    (tmp / "sockets").write_text(sockets)
    script = (STUBS + 'die() { echo "DIE $*" >&2; exit 1; }\n'
              "dnsmasq() { :; }\nss() { cat \"$SOCKETS\"; }\n" + fn +
              f"LAN_IF=eth0\nIPV6_ENABLE={ipv6}\n_dnsmasq_reload\n")
    return subprocess.run(["bash", "-c", "set -euo pipefail\n" + script],
                          env={"PATH": "/usr/bin:/bin", "CALLS": str(tmp / "calls"),
                               "SOCKETS": str(tmp / "sockets"), "DIAL_ACTIVE": "1"},
                          capture_output=True, text=True, timeout=30)


_DNSMASQ = 'users:(("dnsmasq",pid=9,fd=4))'


def test_dhcp_bound_to_the_card_passes(tmp_path):
    r = _run_dnsmasq_reload(tmp_path, f"UNCONN 0 0 0.0.0.0%eth0:67 0.0.0.0:* {_DNSMASQ}\n",
                            "interface=eth0\n")
    assert r.returncode == 0, r.stderr


def test_dhcp_on_two_interfaces_is_not_a_false_failure(tmp_path):
    """Guest VLAN on: dnsmasq serves two interfaces, so its DHCP socket is
    0.0.0.0:67 with no device. That failed the switch back to LAN."""
    r = _run_dnsmasq_reload(tmp_path, f"UNCONN 0 0 0.0.0.0:67 0.0.0.0:* {_DNSMASQ}\n",
                            "interface=eth0\nbind-interfaces\n")
    assert r.returncode == 0, r.stderr


def test_dhcp_not_serving_the_card_still_fails(tmp_path):
    r = _run_dnsmasq_reload(tmp_path, f"UNCONN 0 0 0.0.0.0%eth1:67 0.0.0.0:* {_DNSMASQ}\n",
                            "interface=eth0\n")
    assert r.returncode != 0 and "not bound to eth0" in r.stderr


# --- `cmd | grep -q` under pipefail (live box: "interface ens33 does not carry
# 192.168.2.1 - WAN mode is dead without it" while the address WAS there) -------

_PIPEFAIL_SCRIPTS = [TOPO, SETUP]


def test_no_early_exit_grep_in_pipefail_scripts():
    """grep -q exits at the first match; under pipefail the writer's SIGPIPE
    then fails the whole check. `ip addr show` writes one line per address, so
    on a 1-vCPU box this lost ~1 in 8 runs. The scripts use qgrep instead."""
    import re
    for path in _PIPEFAIL_SCRIPTS:
        text = path.read_text(encoding="utf-8")
        assert "set -euo pipefail" in text
        assert 'qgrep() { grep "$@" >/dev/null; }' in text, path.name
        bad = [ln for ln in text.splitlines()
               if re.search(r"\|\s*grep -[A-Za-z]*q", ln) and not ln.lstrip().startswith("#")]
        assert bad == [], (path.name, bad)
    assert "| head -n 1)" not in TOPO.read_text(encoding="utf-8")


def test_qgrep_survives_a_writer_that_keeps_writing_after_the_match():
    """Deterministic version of the race: the match comes first, more output
    follows after grep could have exited. grep -q fails, qgrep must not."""
    writer = "{ echo 'inet 192.168.2.1/24'; sleep 0.3; echo 'inet 192.168.1.110/24'; }"
    old = subprocess.run(["bash", "-c", f"set -o pipefail; {writer} | grep -q 'inet 192.168.2.1/'"])
    new = subprocess.run(["bash", "-c", 'set -o pipefail; qgrep() { grep "$@" >/dev/null; }; '
                          f"{writer} | qgrep 'inet 192.168.2.1/'"])
    assert old.returncode != 0      # the bug this guards against
    assert new.returncode == 0


# -- lab findings (Dec 2026, WAN lab on main) ---------------------------------

def _pppoe_test_script() -> str:
    from pathlib import Path
    return (Path(__file__).resolve().parent.parent / "scripts" / "test_pppoe.sh"
            ).read_text(encoding="utf-8")


def test_pppoe_test_never_deletes_the_live_dials_secrets():
    """Pressing "Test" while the box's own dial runs (the 'reused' and
    'still-dialing' early returns) fired the EXIT trap, which removed the REAL
    /etc/ppp/chap-secrets + pap-secrets: the next redial then failed auth."""
    text = _pppoe_test_script()
    cleanup = text[text.index("cleanup() {"):text.index("trap cleanup EXIT")]
    assert 'SECRETS_TOUCHED" = 1' in cleanup
    # the flag is raised only at the point the secrets are about to be replaced
    assert text.index("SECRETS_TOUCHED=1") > text.index("BOX_DIALING=1")
    assert text.index("SECRETS_TOUCHED=1") < text.index('cp -a /etc/ppp/chap-secrets')
    # and every secrets restore/removal sits inside that guard
    guard = cleanup.index('SECRETS_TOUCHED" = 1')
    assert cleanup.index("rm -f /etc/ppp/chap-secrets") > guard
    assert cleanup.index("rm -f /etc/ppp/pap-secrets") > guard


def test_pppoe_test_reports_concurrency_before_generic_auth_failure():
    text = _pppoe_test_script()
    assert text.index("RESULT=concurrent-session") < text.index("RESULT=auth-failed")


def test_wrong_password_is_auth_failed_even_after_several_redials():
    """Every refused login also logs 'Connection terminated.', so after two
    redials the hang-up counter called it 'flapping' and hid the real cause."""
    from quota.topology import diagnose_pppoe
    block = ("PPP session is 7\nCHAP authentication failed\n"
             "Connection terminated.\n")
    d = diagnose_pppoe(False, "", False, block * 4)
    assert (d["stage"], d["code"]) == ("auth", "auth-failed")
    # once a login worked afterwards the old refusal no longer wins
    ok_then_hangups = (block + "CHAP authentication succeeded\n"
                       "local  IP address 10.1.2.3\n"
                       "Modem hangup\nConnection terminated.\n"
                       "Modem hangup\nConnection terminated.\n")
    assert diagnose_pppoe(False, "", False, ok_then_hangups)["code"] == "flapping"


def test_a_line_outage_is_no_server_even_with_old_isp_hangups_in_the_log():
    """Lab: two ISP drops earlier on, then the line dies. The newest event is a
    discovery nobody answers: say so, not 'another device dials your account'."""
    from quota.topology import diagnose_pppoe
    old = ("Modem hangup\nConnection terminated.\n") * 3
    new = ("Send PPPOE Discovery V1T1 PADI\nTimeout waiting for PADO packets\n"
           "Unable to complete PPPoE Discovery\n")
    d = diagnose_pppoe(False, "", False, old + new)
    assert (d["stage"], d["code"]) == ("link", "no-server")
    # but hang-ups AFTER the last unanswered discovery are still flapping
    assert diagnose_pppoe(False, "", False, new + old)["code"] == "flapping"

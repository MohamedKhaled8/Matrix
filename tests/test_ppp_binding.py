from pathlib import Path

from quota.ppp_binding import reconcile_ppp_interface


class FakeSystemd:
    def __init__(self, fail_restart=False):
        self.calls = []
        self.fail_restart = fail_restart

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[:2] == ["systemctl", "start"] and self.fail_restart:
            # both the start and its one retry fail
            return 1, "start failed"
        if argv[0] == "pgrep":
            return 1, ""          # the old pppd is gone
        return 0, "active"


def _files(tmp_path: Path):
    peer = tmp_path / "quota-wan"
    peer.write_text("# peer\nplugin pppoe.so\neno1\npersist\n")
    service = tmp_path / "quota-wan-ppp.service"
    service.write_text("Description=Quota Manager PPPoE WAN (dial eno1 -> ppp0)\n")
    return peer, service


def test_updates_peer_and_unit_for_single_nic_wan(tmp_path):
    peer, service = _files(tmp_path)
    runner = FakeSystemd()
    assert reconcile_ppp_interface(wan_interface="enp10s0f1", run=runner,
                                   peer_path=peer, service_path=service,
                                   settle_s=0, sleep=lambda _s: None)
    assert "\nenp10s0f1\n" in peer.read_text()
    assert "dial enp10s0f1 -> ppp0" in service.read_text()
    assert ["systemctl", "daemon-reload"] in runner.calls
    # never an instant restart: stop, wait for pppd, settle, start
    assert ["systemctl", "restart", "quota-wan-ppp"] not in runner.calls
    stop = runner.calls.index(["systemctl", "stop", "quota-wan-ppp"])
    start = runner.calls.index(["systemctl", "start", "quota-wan-ppp"])
    assert stop < start


def test_preserves_dedicated_wan_interface(tmp_path):
    peer, service = _files(tmp_path)
    assert reconcile_ppp_interface(wan_interface="enp2s0", run=FakeSystemd(),
                                   peer_path=peer, service_path=service,
                                   settle_s=0, sleep=lambda _s: None)
    assert "\nenp2s0\n" in peer.read_text()


def test_restart_failure_restores_peer_and_unit(tmp_path):
    peer, service = _files(tmp_path)
    old_peer, old_service = peer.read_text(), service.read_text()
    runner = FakeSystemd(fail_restart=True)
    assert not reconcile_ppp_interface(wan_interface="enp10s0f1", run=runner,
                                       peer_path=peer, service_path=service,
                                       settle_s=0, sleep=lambda _s: None)
    assert peer.read_text() == old_peer
    assert service.read_text() == old_service


def test_unit_description_is_rebranded_but_the_old_one_still_matches(tmp_path):
    peer, service = _files(tmp_path)
    assert reconcile_ppp_interface(wan_interface="enp10s0f1", run=FakeSystemd(),
                                   peer_path=peer, service_path=service,
                                   settle_s=0, sleep=lambda _s: None)
    assert "Description=Matrix PPPoE WAN (dial enp10s0f1 -> ppp0)" in service.read_text()
    # an already-rebranded unit is updated in place too
    assert reconcile_ppp_interface(wan_interface="enp2s0", run=FakeSystemd(),
                                   peer_path=peer, service_path=service,
                                   settle_s=0, sleep=lambda _s: None)
    assert "dial enp2s0 -> ppp0" in service.read_text()


# -- power-cut hardening of the dial unit -------------------------------------

from quota.ppp_binding import ensure_service_hardening, harden_service_text

_OLD_UNIT = ("[Unit]\nDescription=Quota Manager PPPoE WAN (dial eno1 -> ppp0)\n"
             "After=network-online.target\n\n[Service]\nType=simple\n"
             "Restart=always\nExecStart=/usr/sbin/pppd call quota-wan nodetach\n")


def test_hardening_adds_both_lines_once():
    new = harden_service_text(_OLD_UNIT, "eno1")
    assert "StartLimitIntervalSec=0" in new
    assert "SuccessExitStatus=5" in new      # pppd's exit 5 = clean SIGTERM stop
    assert "ExecStartPre=-/bin/sh -c 'ip link set dev eno1 up'" in new
    assert harden_service_text(new, "eno1") == new          # idempotent
    assert harden_service_text("garbage", "eno1") == "garbage"
    assert "ip link set" not in harden_service_text(_OLD_UNIT, "bad;name")


def test_hardening_rewrites_the_unit_and_reloads_without_restarting(tmp_path):
    service = tmp_path / "quota-wan-ppp.service"
    service.write_text(_OLD_UNIT)
    runner = FakeSystemd()
    assert ensure_service_hardening(wan_interface="eno1", run=runner,
                                    service_path=service) is True
    assert runner.calls == [["systemctl", "daemon-reload"]]   # session untouched
    assert ensure_service_hardening(wan_interface="eno1", run=runner,
                                    service_path=service) is False
    assert ensure_service_hardening(wan_interface="eno1", run=runner,
                                    service_path=tmp_path / "missing") is False

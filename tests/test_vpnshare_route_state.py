"""Dashboard VPN tag state per device (quota.vpnshare.route_state)."""
from quota.vpnshare import STATE_ERROR, STATE_NO_INTERFACE, STATE_OFF, STATE_ON, route_state

SUB = "192.168.2.0/24"


def test_share_off_means_no_tag_whatever_the_flags():
    for bypass in (False, True):
        assert route_state(False, STATE_OFF, bypass, "192.168.2.5", SUB) == ""
        assert route_state(False, STATE_ON, bypass, "10.0.0.5", SUB) == ""


def test_through_exempt_down_outside():
    assert route_state(True, STATE_ON, False, "192.168.2.5", SUB) == "through"
    assert route_state(True, STATE_ON, True, "192.168.2.5", SUB) == "exempt"
    assert route_state(True, STATE_NO_INTERFACE, False, "192.168.2.5", SUB) == "down"
    assert route_state(True, STATE_ERROR, False, "192.168.2.5", SUB) == "down"
    assert route_state(True, STATE_ON, False, "10.77.0.9", SUB) == "outside"


def test_exempt_wins_over_down_and_missing_ip_or_subnet_is_not_outside():
    assert route_state(True, STATE_ERROR, True, "192.168.2.5", SUB) == "exempt"
    assert route_state(True, STATE_ON, False, "", SUB) == "through"
    assert route_state(True, STATE_ON, False, "192.168.2.5", "") == "through"
    assert route_state(True, STATE_ON, False, "bad", SUB) == "through"

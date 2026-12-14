"""quota/platform_info.py: VMware/VirtualBox/Hyper-V/real PC detection drives the
"what to do" advice on the WAN tab (a VMware box bridged to the wrong host card was
told to "check the router's lights" for an hour)."""
from pathlib import Path

from quota.platform_info import card_is_wireless, detect_platform
from quota.topology import router_reachable


def _dmi(tmp_path: Path, vendor: str = "", product: str = "") -> Path:
    d = tmp_path / "dmi"
    d.mkdir()
    (d / "sys_vendor").write_text(vendor + "\n")
    (d / "product_name").write_text(product + "\n")
    return d


def _virt(code: int, out: str):
    return lambda argv: (code, out)


def test_detects_hypervisors_from_systemd_detect_virt(tmp_path):
    dmi = _dmi(tmp_path, "VMware, Inc.", "VMware Virtual Platform")
    assert detect_platform(_virt(0, "vmware\n"), dmi)["family"] == "vmware"
    assert detect_platform(_virt(0, "oracle"), dmi)["family"] == "virtualbox"
    assert detect_platform(_virt(0, "microsoft"), dmi)["family"] == "hyperv"
    assert detect_platform(_virt(0, "kvm"), dmi)["family"] == "vm"
    assert detect_platform(_virt(0, "docker"), dmi)["family"] == "container"
    assert detect_platform(_virt(0, "vmware"), dmi)["product"] == "VMware, Inc. VMware Virtual Platform"


def test_real_pc(tmp_path):
    dmi = _dmi(tmp_path, "LENOVO", "ThinkPad T440")
    p = detect_platform(_virt(1, "none"), dmi)
    assert p["family"] == "pc" and p["virt"] == "none"


def test_dmi_fallback_when_systemd_detect_virt_is_missing_or_old(tmp_path):
    missing = _virt(127, "")
    assert detect_platform(missing, _dmi(tmp_path, "VMware, Inc.", "VMware7,1"))["family"] == "vmware"
    t2 = tmp_path / "b"; t2.mkdir()
    assert detect_platform(_virt(1, "none"), _dmi(t2, "innotek GmbH", "VirtualBox"))["family"] == "virtualbox"
    t3 = tmp_path / "c"; t3.mkdir()
    assert detect_platform(missing, _dmi(t3, "Microsoft Corporation", "Virtual Machine"))["family"] == "hyperv"
    # a Surface laptop is Microsoft hardware, not Hyper-V
    t4 = tmp_path / "d"; t4.mkdir()
    assert detect_platform(missing, _dmi(t4, "Microsoft Corporation", "Surface Laptop 4"))["family"] == "pc"


def test_never_raises_without_dmi(tmp_path):
    assert detect_platform(_virt(127, ""), tmp_path / "nope")["family"] == "pc"


def test_card_is_wireless(tmp_path):
    (tmp_path / "wlan0" / "wireless").mkdir(parents=True)
    (tmp_path / "wlp2s0" / "phy80211").mkdir(parents=True)
    (tmp_path / "ens33").mkdir()
    assert card_is_wireless("wlan0", tmp_path)
    assert card_is_wireless("wlp2s0", tmp_path)
    assert not card_is_wireless("ens33", tmp_path)
    assert not card_is_wireless("", tmp_path)
    assert not card_is_wireless("../etc", tmp_path)


def test_router_reachable():
    calls = []

    def run(argv):
        calls.append(argv)
        return (0 if argv[-1] == "192.168.1.1" else 1), ""
    assert router_reachable("192.168.1.1", run)
    assert not router_reachable("192.168.1.9", run)
    assert not router_reachable("", run)
    assert calls[0][:2] == ["ping", "-c"] and len(calls) == 2

"""What kind of machine Netrex runs on, so the dashboard can give advice that fits.

Most people who install Netrex are not network people. "The router does not
answer" means something completely different on a laptop with a cable (check
the cable) than inside VMware (the virtual network card is bridged to the wrong
host adapter, or to Wi-Fi, which never carries PPPoE). A live box spent an hour
on "No internet from your router - check the router's lights" while the router
was fine and VMware's "Bridged (Automatic)" had picked the wrong host card.

:func:`detect_platform` answers once (it does not change while the app runs):

* ``family``: ``vmware`` | ``virtualbox`` | ``hyperv`` | ``vm`` (another
  hypervisor: KVM/QEMU/Proxmox/Xen/Parallels) | ``pc`` (a real computer) |
  ``container`` (a container: advice as for a real computer's host)
* ``virt``: the raw ``systemd-detect-virt`` answer (``none`` on real hardware)
* ``product``: DMI vendor/product, for the details panel

:func:`card_is_wireless` tells whether the LAN card is a Wi-Fi card (on a real
computer PPPoE needs a cable as well).

Never raises: anything unreadable degrades to ``pc`` / ``False``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable

RunCommand = Callable[[list[str]], tuple[int, str]]

_FAMILY_BY_VIRT = {
    "vmware": "vmware",
    "oracle": "virtualbox",
    "microsoft": "hyperv",
    "none": "pc",
}
_CONTAINERS = {"docker", "podman", "lxc", "lxc-libvirt", "systemd-nspawn",
               "openvz", "wsl", "rkt", "proot", "pouch"}
_FAMILY_BY_VENDOR = (
    ("vmware", "vmware"),
    ("innotek", "virtualbox"),
    ("virtualbox", "virtualbox"),
    ("microsoft corporation", "hyperv"),   # Hyper-V reports "Virtual Machine"
    ("qemu", "vm"),
    ("xen", "vm"),
    ("parallels", "vm"),
)


def _default_run(argv: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)
    return proc.returncode, (proc.stdout or "").strip()


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def detect_platform(run: RunCommand | None = None,
                    dmi_root: Path = Path("/sys/class/dmi/id")) -> dict[str, str]:
    """Return ``{"family", "virt", "product"}`` (see the module docstring)."""
    run = run or _default_run
    vendor = _read(dmi_root / "sys_vendor")
    product = _read(dmi_root / "product_name")
    label = " ".join(p for p in (vendor, product) if p)
    code, out = run(["systemd-detect-virt"])
    virt = (out or "").strip().splitlines()[0].strip().lower() if out else ""
    # systemd-detect-virt exits 1 and prints "none" on real hardware.
    if virt in _CONTAINERS:
        return {"family": "container", "virt": virt, "product": label}
    if virt in _FAMILY_BY_VIRT and virt != "none":
        return {"family": _FAMILY_BY_VIRT[virt], "virt": virt, "product": label}
    if virt and virt != "none" and code == 0:
        return {"family": "vm", "virt": virt, "product": label}
    # "none", or no systemd-detect-virt at all: DMI still names a hypervisor on
    # old systemd versions that did not know it.
    low = label.lower()
    for needle, family in _FAMILY_BY_VENDOR:
        if needle in low and (family != "hyperv" or "virtual machine" in low):
            return {"family": family, "virt": virt or family, "product": label}
    return {"family": "pc", "virt": virt or "none", "product": label}


def card_is_wireless(iface: str, sysfs_net: Path = Path("/sys/class/net")) -> bool:
    """True when ``iface`` is a Wi-Fi card (it has a ``wireless`` / ``phy80211``
    entry in sysfs)."""
    if not iface or "/" in iface:
        return False
    base = sysfs_net / iface
    return (base / "wireless").exists() or (base / "phy80211").exists()

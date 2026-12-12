"""Name of the gateway's systemd unit.

The unit is ``netrex.service``; ``quota-gateway`` is kept as an alias of it so
old package scripts and habits keep working. A box that has not run the setup
script since the rename still has the old unit file only, so fall back to the
old name there.
"""

from __future__ import annotations

import os

SERVICE = "netrex"
LEGACY_SERVICE = "quota-gateway"
UNIT_DIR = "/etc/systemd/system"


def service_name(unit_dir: str = UNIT_DIR) -> str:
    """``netrex`` once the new unit exists, else the legacy ``quota-gateway``."""
    if os.path.exists(os.path.join(unit_dir, SERVICE + ".service")):
        return SERVICE
    return LEGACY_SERVICE

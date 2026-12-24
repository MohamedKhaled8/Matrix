#!/bin/sh
# Matrix - OpenWrt installer (BusyBox ash, POSIX sh only).
#   sh install_openwrt.sh
# OpenWrt 25.12+ replaced opkg with apk; 22.03-24.10 still use opkg. This
# detects which one the router has, installs the dependencies, fetches the code
# into /opt/Netrex (an existing /opt/QuotaManager install keeps its folder), installs the Python deps (no dev/test packages) and
# registers the procd service.
set -eu

APP_DIR=/opt/Netrex
# An install made before the rename keeps working in its old folder.
[ -d /opt/Netrex ] || { [ -d /opt/QuotaManager ] && APP_DIR=/opt/QuotaManager; }
REPO=https://github.com/MohamedKhaled8/Matrix.git
PKGS="python3 python3-pip nftables kmod-nft-core ip-full dnsmasq-full git git-http ca-bundle"

log() { echo "[netrex] $*"; }
die() { echo "[netrex] ERROR: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root"

if command -v apk >/dev/null 2>&1; then
    log "package manager: apk (OpenWrt 25.12+)"
    apk update
    # shellcheck disable=SC2086
    apk add $PKGS
elif command -v opkg >/dev/null 2>&1; then
    log "package manager: opkg"
    opkg update
    # shellcheck disable=SC2086
    opkg install $PKGS
else
    die "neither apk nor opkg found - is this OpenWrt?"
fi

if [ -d "$APP_DIR/.git" ]; then
    log "updating $APP_DIR"
    git -C "$APP_DIR" pull --ff-only
else
    log "cloning into $APP_DIR"
    git clone --depth 1 "$REPO" "$APP_DIR"
fi

# Router flash is small: skip pytest/httpx/pyflakes (dev only).
grep -v -E '^(pytest|httpx|pyflakes)' "$APP_DIR/requirements-linux.txt" > /tmp/qm-req.txt
if python3 -m venv "$APP_DIR/.venv" 2>/dev/null; then
    "$APP_DIR/.venv/bin/python" -m pip install --no-input -r /tmp/qm-req.txt
else
    log "python3 venv unavailable - installing into the system Python"
    python3 -m pip install --no-input -r /tmp/qm-req.txt
fi
rm -f /tmp/qm-req.txt

# The service used to be called quota-manager: stop and remove that script.
if [ -f /etc/init.d/quota-manager ]; then
    /etc/init.d/quota-manager stop 2>/dev/null || true
    /etc/init.d/quota-manager disable 2>/dev/null || true
    rm -f /etc/init.d/quota-manager
fi
cp "$APP_DIR/scripts/netrex.openwrt" /etc/init.d/netrex
chmod +x /etc/init.d/netrex
/etc/init.d/netrex enable
/etc/init.d/netrex restart || /etc/init.d/netrex start
log "done. Dashboard: http://<router-ip>:8080"

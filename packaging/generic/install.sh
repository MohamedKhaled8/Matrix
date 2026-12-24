#!/usr/bin/env bash
# Matrix - generic installer for any systemd-based Linux distro.
# Run as root from the unpacked tarball (from a git checkout: packaging/generic/install.sh):
#     sudo ./install.sh                # install / upgrade (installs distro deps)
#     sudo ./install.sh --no-deps      # skip the package-manager step
#     sudo ./install.sh --uninstall    # remove the app (keeps data + config)
#     sudo ./install.sh --upgrade      # same as a plain install (used by the updater)
set -euo pipefail

APP_DIR=/opt/quota-manager
SERVICE=netrex            # quota-gateway is kept as its alias (old installs only have that name)
OLD_SERVICE=quota-gateway
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# In a git checkout this file is packaging/generic/install.sh, not the root.
[ -f "$HERE/run.py" ] || HERE="$(cd "$HERE/../.." && pwd)"
NO_DEPS=0
UNINSTALL=0
for a in "$@"; do
    case "$a" in
        --no-deps)   NO_DEPS=1 ;;
        --uninstall) UNINSTALL=1 ;;
        --upgrade)   ;;   # what the in-app updater passes; install is already upgrade-safe
        -h|--help)   sed -n 2,6p "${BASH_SOURCE[0]}"; exit 0 ;;
        *) echo "unknown option: $a" >&2; exit 2 ;;
    esac
done

log() { echo "[netrex] $*"; }
die() { echo "[netrex] ERROR: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root (sudo ./install.sh)"
command -v systemctl >/dev/null 2>&1 || die "systemd is required (systemctl not found)"
[ -d /run/systemd/system ] || die "systemd is not the running init system"

if [ "$UNINSTALL" -eq 1 ]; then
    log "stopping + disabling $SERVICE"
    systemctl stop "$SERVICE" "$OLD_SERVICE" 2>/dev/null || true
    systemctl disable "$SERVICE" "$OLD_SERVICE" 2>/dev/null || true
    rm -f "/etc/systemd/system/$SERVICE.service" "/etc/systemd/system/$OLD_SERVICE.service"
    systemctl daemon-reload 2>/dev/null || true
    rm -rf "$APP_DIR"
    log "removed $APP_DIR. Config (/etc/quota-gateway) and data (/var/lib/quota-gateway) were kept."
    exit 0
fi

[ -f "$HERE/run.py" ] && [ -d "$HERE/quota" ] || die "run this from the unpacked netrex tarball"
# shellcheck source=/dev/null
. "$HERE/scripts/distro.sh"

if [ "$NO_DEPS" -eq 0 ]; then
    PM="$(qm_detect_pm)"
    [ "$PM" != "unknown" ] || die "no supported package manager found - install the dependencies yourself and re-run with --no-deps"
    # shellcheck disable=SC2046
    PKGS="$(qm_net_pkgs "$PM") $(qm_python_pkgs "$PM") $(qm_update_pkgs "$PM")"
    log "installing dependencies with $PM: $PKGS"
    # shellcheck disable=SC2086
    qm_install_pkgs "$PM" $PKGS || die "dependency install failed (re-run with --no-deps if you installed them manually)"
fi

# Upgrade: first save the working application (the update guard puts it back if
# the new version does not bring the gateway up), then stop the live service,
# keep the venv (pip is incremental), replace the code.
if [ -d "$APP_DIR/quota" ] && [ -f "$HERE/scripts/update_guard.sh" ]; then
    APP_DIR="$APP_DIR" timeout 180 bash "$HERE/scripts/update_guard.sh" snapshot code >/dev/null 2>&1 || true
fi
systemctl stop "$SERVICE" "$OLD_SERVICE" 2>/dev/null || true
mkdir -p "$APP_DIR"
for item in run.py requirements-linux.txt LICENSE quota-manager.gpg netrex.gpg release-keyring.gpg core quota api web scripts bin; do
    [ -e "$HERE/$item" ] || continue
    rm -rf "${APP_DIR:?}/$item"
    cp -a "$HERE/$item" "$APP_DIR/$item"
done
chmod 755 "$APP_DIR"/scripts/*.sh 2>/dev/null || true
[ -f "$APP_DIR/bin/sing-box" ] && chmod 755 "$APP_DIR/bin/sing-box" || true

exec bash "$APP_DIR/scripts/post_install.sh" tarball

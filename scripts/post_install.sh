#!/bin/bash
# Netrex post-install — shared by EVERY installer (deb postinst, rpm %post,
# Arch .INSTALL, the generic tarball's install.sh). Usage:
#     bash /opt/quota-manager/scripts/post_install.sh <deb|rpm|arch|tarball>
#
# The package payload only carries the application code. Everything stateful is
# created here:
#   1. a Python venv + the pinned dependencies (first install; reuses on upgrade)
#   2. the network stack + config + systemd unit, via scripts/setup_gateway_kali.sh
#      with QUOTA_NO_APT=1 (the installer already installed dnsmasq/nftables/...)
#   3. the gateway service is enabled and started
#
# The setup script preserves an existing /etc/quota-gateway/config.yaml (bundle,
# timezone) across installs — re-running it never clobbers a real bundle.
set -euo pipefail

APP_DIR=/opt/quota-manager
SERVICE=netrex
CONF_DIR=/etc/quota-gateway

log() { echo "[netrex] $*"; }

# Which installer called us (deb | rpm | arch | tarball). The updater reads this
# marker to pick the right release asset for the next update.
if [ -n "${1:-}" ]; then
    echo "$1" > "$APP_DIR/.install-kind" 2>/dev/null || true
fi

# The one emergency command (also usable from the box's own keyboard): netrex-rescue
if [ -f "$APP_DIR/scripts/netrex-rescue.sh" ]; then
    chmod +x "$APP_DIR/scripts/netrex-rescue.sh" 2>/dev/null || true
    # A real copy, not a symlink into $APP_DIR: `netrex-rescue restore` puts back
    # the code of the previous version, and a version without this script took
    # the command with it ("netrex-rescue: command not found" on a live box,
    # right when the box had no internet).
    rm -f /usr/local/sbin/netrex-rescue 2>/dev/null || true
    install -m 755 "$APP_DIR/scripts/netrex-rescue.sh" /usr/local/sbin/netrex-rescue 2>/dev/null || true
fi

# --- update safety net ---------------------------------------------------------
# On an UPGRADE (a configured gateway already exists) save the network + config
# state before anything below changes it, and arm the guard: after the new
# version is started, scripts/update_guard.sh checks service / dashboard / LAN /
# internet and rolls back to the saved version if the gateway did not come back.
# (The application code itself was saved by the package's preinst/%pre, while the
# old tree was still in place.) Every guard call is best-effort and bounded: the
# safety net must never be the reason an update fails.
GUARD="$APP_DIR/scripts/update_guard.sh"
UPGRADING=0
if [ -f "$CONF_DIR/config.yaml" ] && [ -x "$APP_DIR/.venv/bin/python" ] && [ -f "$GUARD" ]; then
    UPGRADING=1
    timeout 180 bash "$GUARD" snapshot state >/dev/null 2>&1 || true
    timeout 60 bash "$GUARD" install-unit >/dev/null 2>&1 || true
fi

# However this script ends (normally, a failing step, the deferred hand-over),
# an upgrade must not leave the gateway stopped: bring the service back, and
# start the safety check (detached, it survives this script and the package
# manager): service + dashboard + LAN (+ internet if it worked before), or roll
# back. A deferred hand-over (DEFERRED=1) skips the check - the real run starts it.
DEFERRED=0
finish_upgrade() {
    [ "$UPGRADING" = 1 ] || return 0
    if [ "$DEFERRED" != 1 ]; then
        systemctl is-active --quiet "$SERVICE" 2>/dev/null \
            || systemctl is-active --quiet quota-gateway 2>/dev/null \
            || systemctl start "$SERVICE" 2>/dev/null \
            || systemctl start quota-gateway 2>/dev/null || true
        timeout 30 bash "$GUARD" kick >/dev/null 2>&1 || true
    fi
}
trap finish_upgrade EXIT

log "installing Python runtime into $APP_DIR/.venv"
if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
    python3 -m venv "$APP_DIR/.venv"
fi
# The dependencies come from PyPI, so this step needs internet.
#
# Some package managers run install scripts with NO network access (seen with
# pacman on CachyOS: pip fails with "Network is unreachable" inside the
# transaction while the very same command works right after it). So when the
# download fails here, hand the rest of the setup to systemd, which runs it a few
# seconds later outside the package manager. Only when that is not possible, or
# the deferred run fails too, tell the admin how to finish by hand.
SETUP_UNIT=quota-manager-setup
can_defer=0
if [ "${QUOTA_DEFERRED:-}" != 1 ] && command -v systemd-run >/dev/null 2>&1 \
        && [ -d /run/systemd/system ]; then
    can_defer=1
fi

# Quick silent probe: if inside a sandboxed package manager with no network,
# defer immediately to systemd instead of letting pip spew connection errors.
net_ok=1
if [ "$can_defer" = 1 ]; then
    if ! python3 -c "import urllib.request; urllib.request.urlopen('https://pypi.org', timeout=2)" >/dev/null 2>&1; then
        net_ok=0
    fi
fi

# Download the dependencies (two tries). Sets pip_ok=1 on success.
pip_ok=0
try_pip() {
    for attempt in 1 2; do
        if "$APP_DIR/.venv/bin/python" -m pip install --disable-pip-version-check --no-input \
            --quiet --retries 1 --upgrade -r "$APP_DIR/requirements-linux.txt"; then
            pip_ok=1
            return 0
        fi
        log "could not download the Python dependencies (attempt $attempt of 2)"
        sleep 3
    done
    return 1
}

# An update must never take the gateway down because PyPI is unreachable: the
# packages already in the venv ran the old version and still start the new one
# (the guard rolls back if they do not).
venv_usable() {
    "$APP_DIR/.venv/bin/python" -c "import fastapi, uvicorn, aiosqlite, yaml" >/dev/null 2>&1
}
keep_installed_deps() {
    if [ "$UPGRADING" = 1 ] && venv_usable; then
        log "WARNING: could not download the Python dependencies - keeping the installed ones"
        pip_ok=1
        return 0
    fi
    return 1
}

if [ "$net_ok" = 1 ]; then
    try_pip || keep_installed_deps || true
fi
if [ "$pip_ok" != 1 ]; then
    if [ "$can_defer" = 1 ]; then
        systemctl stop "$SETUP_UNIT.timer" "$SETUP_UNIT.service" >/dev/null 2>&1 || true
        systemctl reset-failed "$SETUP_UNIT.service" >/dev/null 2>&1 || true
        if systemd-run --quiet --collect --unit="$SETUP_UNIT" --on-active=5 \
                --setenv=QUOTA_DEFERRED=1 \
                /bin/bash "$APP_DIR/scripts/post_install.sh" "${1:-}" >/dev/null 2>&1; then
            DEFERRED=1
            log "package manager is sandboxed (no network) - setup will finish automatically"
            log "in the background in about a minute. Follow progress with: journalctl -fu $SETUP_UNIT"
            exit 0
        fi
    fi
    # The quick probe may have been wrong (slow link, a pip mirror instead of
    # pypi.org): when it skipped pip and deferring was impossible, try pip now
    # before telling the admin the setup failed.
    if [ "$net_ok" != 1 ]; then
        try_pip || keep_installed_deps || true
    fi
fi
if [ "$pip_ok" != 1 ]; then
    echo "" >&2
    echo "[netrex] ERROR: SETUP IS NOT FINISHED." >&2
    echo "[netrex] The Python dependencies could not be downloaded from pypi.org" >&2
    echo "[netrex] (no internet, or pypi.org is unreachable from this machine)." >&2
    echo "[netrex] Netrex will NOT start until this is completed." >&2
    echo "[netrex] Connect this machine to the internet, then run:" >&2
    echo "[netrex]     sudo bash $APP_DIR/scripts/post_install.sh ${1:-}" >&2
    echo "" >&2
    exit 1
fi

if [ -f "$APP_DIR/bin/sing-box" ]; then
    chmod +x "$APP_DIR/bin/sing-box"
fi

# SELinux (Fedora/RHEL): give the freshly laid-down tree its default labels.
if command -v restorecon >/dev/null 2>&1; then
    restorecon -R "$APP_DIR" >/dev/null 2>&1 || true
fi

# Re-run the setup script so this install (re)applies sysctl, the client-subnet
# NAT, dnsmasq, the ifb module, the app config and the systemd unit. It is
# idempotent and refuses to run while the service is live. We stop it first so
# an upgrade can re-run setup cleanly.
# stop it under either name: an install from before the rename only knows quota-gateway
systemctl stop "$SERVICE" 2>/dev/null || true
systemctl stop quota-gateway 2>/dev/null || true

# --- keep WAN mode across upgrades ------------------------------------------
# The setup script regenerates config.yaml for the topology it is given
# (default: whatever config.yaml says) and drops the dashboard's topology
# override from the DB. A box switched to WAN from the dashboard therefore came
# back in LAN mode after every update. Work out the CURRENT topology (DB
# override first, then config.yaml) and, when it is WAN, hand the setup script
# the same PPPoE login/NIC it already holds, so the upgrade re-applies WAN.
DB=/var/lib/quota-gateway/quota.db
CUR_TOPO=""
if [ -f "$DB" ] && command -v python3 >/dev/null 2>&1; then
    CUR_TOPO="$(python3 - "$DB" <<'PYEOF' 2>/dev/null || true
import sqlite3, sys
try:
    db = sqlite3.connect(sys.argv[1])
    g = lambda k: (db.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone() or [""])[0]
    if g("topology_source") == "dashboard" and g("topology") in ("lan", "wan"):
        print(g("topology"))
except Exception:
    pass
PYEOF
)"
fi
if [ -z "$CUR_TOPO" ] && [ -f "$CONF_DIR/config.yaml" ]; then
    CUR_TOPO="$(awk '/^[[:space:]]*topology:/{gsub(/["'"'"']/,"",$2); print $2; exit}' "$CONF_DIR/config.yaml")"
fi
if [ -z "${QUOTA_TOPOLOGY:-}" ] && [ "$CUR_TOPO" = "wan" ]; then
    log "WAN mode detected - keeping it across this update"
    export QUOTA_TOPOLOGY=wan
    PEER=/etc/ppp/peers/quota-wan
    if [ -f "$PEER" ]; then
        _u="$(sed -n 's/^user "\(.*\)"$/\1/p' "$PEER" | head -1)"
        _if="$(awk '/^plugin/{getline; print $1; exit}' "$PEER")"
        if [ -n "$_u" ] && [ -z "${PPPOE_USER:-}" ]; then
            export PPPOE_USER="$_u"
            _p="$(grep -F "\"$_u\" *" /etc/ppp/chap-secrets 2>/dev/null | head -1 | sed -n 's/^"[^"]*" \* "\(.*\)" \*$/\1/p' || true)"
            [ -n "$_p" ] && export PPPOE_PASSWORD="$_p"
        fi
        # The client-facing NIC is shaping.interface — written either as a flow
        # mapping (`shaping: {enabled: true, interface: lan0, ...}`) or as a
        # block. The old `^interface:` match hit `dhcp.interface: ''` first, so
        # _lan was the literal '' and the real NIC was never handed to the
        # setup script (which then auto-detected — and picked ifb0).
        _lan="$(awk '
            /^shaping:/ { s = 1
                if (match($0, /interface: *[A-Za-z0-9_.-]+/)) {
                    v = substr($0, RSTART, RLENGTH); sub(/interface: */, "", v); print v; exit }
                next }
            s && /^[^ ]/ { exit }
            s && match($0, /interface: *[A-Za-z0-9_.-]+/) {
                v = substr($0, RSTART, RLENGTH); sub(/interface: */, "", v); print v; exit }
        ' "$CONF_DIR/config.yaml" 2>/dev/null || true)"
        # Hand the box's own NIC back to the setup script - a bridge/bond/VLAN
        # is a valid choice the admin made. Never a shaping/PPP/tunnel device:
        # a config already broken by the ifb0 bug must fall through to the
        # (fixed) auto-detect instead of being locked onto ifb0.
        case "$_lan" in ifb*|ppp*|tun*|tap*|veth*|docker*|virbr*) _lan="" ;; esac
        if [ -n "$_lan" ] && [ -z "${LAN_IF:-}" ] && [ -e "/sys/class/net/$_lan" ]; then
            export LAN_IF="$_lan"
        fi
        if [ -n "$_if" ] && [ -n "$_lan" ] && [ "$_if" != "$_lan" ] && [ -z "${WAN_IF:-}" ]; then
            export WAN_IF="$_if"
        fi
    fi
fi

# A failing setup step must never leave the package half-configured with the
# service disabled (prerm disables it on upgrade): report it, but carry on and
# still enable + start the gateway below.
if ! APP_DIR="$APP_DIR" QUOTA_NO_APT=1 bash "$APP_DIR/scripts/setup_gateway_kali.sh"; then
    echo "[netrex] WARNING: setup script reported an error - continuing; re-run" \
         "'bash $APP_DIR/scripts/setup_gateway_kali.sh' and check the output" >&2
fi
systemctl daemon-reload 2>/dev/null || true

log "enabling + starting $SERVICE"
# (a box whose setup could not write netrex.service still has the old unit)
systemctl enable "$SERVICE" >/dev/null 2>&1 || systemctl enable quota-gateway >/dev/null 2>&1 || true
if systemctl start "$SERVICE" 2>/dev/null || systemctl start quota-gateway 2>/dev/null; then
    log "netrex started"
else
    echo "[netrex] WARNING: could not start netrex — check 'journalctl -u netrex'" >&2
fi

log "done. Dashboard: http://$(awk '/^[[:space:]]*gateway_ip:/{print $2}' "$CONF_DIR/config.yaml" 2>/dev/null || echo 192.168.2.1):8080"

exit 0

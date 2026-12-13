#!/usr/bin/env bash
# ===========================================================================
#  Netrex rescue - the one command to run on the box when internet is lost
# ---------------------------------------------------------------------------
#    sudo netrex-rescue            show what state the box is in (safe, read-only)
#    sudo netrex-rescue lan        go back to LAN mode: hang up PPPoE, use the router
#    sudo netrex-rescue restore    put back the version saved before the last update
#    sudo netrex-rescue full       restore, then LAN mode (the "make it work again" button)
#
#  Works from the box's own keyboard/SSH, with the dashboard down. Nothing here
#  deletes your data: users, devices and usage stay in /var/lib/quota-gateway.
#
#  The update snapshot lives in /var/lib/quota-gateway/rollback/ (pending/ for an
#  update in progress, last-good/ for the last one that worked). The result of
#  the last update is /var/lib/quota-gateway/update-result.json.
#  By hand, without this script:  sudo apt-get install ./netrex_<old-version>_all.deb
#  (the old .deb is on the GitHub release page) - see README "If internet is lost".
# ===========================================================================
set -u

APP_DIR="${APP_DIR:-/opt/quota-manager}"
CONF="${CONF:-/etc/quota-gateway/config.yaml}"
DB="${QUOTA_DB:-/var/lib/quota-gateway/quota.db}"
GUARD="$APP_DIR/scripts/update_guard.sh"
SERVICE="netrex"
systemctl cat netrex.service >/dev/null 2>&1 || SERVICE="quota-gateway"

say() { echo "[netrex-rescue] $*"; }
[ "$(id -u)" -eq 0 ] || { echo "run as root:  sudo netrex-rescue ${1:-}" >&2; exit 1; }

internet() { ping -c1 -W3 1.1.1.1 >/dev/null 2>&1 || ping -c1 -W3 8.8.8.8 >/dev/null 2>&1; }

do_status() {
    say "service $SERVICE: $(systemctl is-active "$SERVICE" 2>/dev/null)   dnsmasq: $(systemctl is-active dnsmasq 2>/dev/null)   PPPoE dial: $(systemctl is-active quota-wan-ppp 2>/dev/null)"
    say "mode in config.yaml: $(awk '/^[[:space:]]*topology:/{print $2; exit}' "$CONF" 2>/dev/null)"
    internet && say "internet from this box: OK" || say "internet from this box: NOT reachable"
    say "last update result:"; [ -x "$GUARD" ] || [ -f "$GUARD" ] && bash "$GUARD" status 2>/dev/null | sed 's/^/    /'
    for d in pending last-good; do
        [ -d "/var/lib/quota-gateway/rollback/$d" ] && say "snapshot present: /var/lib/quota-gateway/rollback/$d"
    done
    say "next: 'sudo netrex-rescue lan' (use the router) or 'sudo netrex-rescue full' (previous version + LAN)"
}

do_lan() {
    local rc
    say "stopping $SERVICE while the network is switched back"
    systemctl stop "$SERVICE" >/dev/null 2>&1
    ( cd "$APP_DIR" && PYTHONPATH="$APP_DIR" "$APP_DIR/.venv/bin/python" -m quota.rescue lan --config "$CONF" --db "$DB" )
    rc=$?
    systemctl enable --now dnsmasq >/dev/null 2>&1 || true
    systemctl start "$SERVICE" >/dev/null 2>&1 || true
    sleep 5
    if internet; then say "internet is back (LAN mode)."; else say "still no internet: check the router and the cable, then run: sudo netrex-rescue"; [ "$rc" = 0 ] && rc=4; fi
    return $rc
}

do_restore() {
    [ -f "$GUARD" ] || { say "update guard not found at $GUARD"; return 1; }
    say "restoring the version saved before the last update"
    bash "$GUARD" rollback manual-rescue
}

case "${1:-status}" in
    status|"") do_status ;;
    lan) do_lan ;;
    restore) do_restore ;;
    full) do_restore; do_lan ;;
    *) echo "usage: netrex-rescue [status|lan|restore|full]" >&2; exit 2 ;;
esac

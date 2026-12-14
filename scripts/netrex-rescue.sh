#!/usr/bin/env bash
# ===========================================================================
#  Netrex rescue - the one command to run on the box when internet is lost
# ---------------------------------------------------------------------------
#    sudo netrex-rescue            show what state the box is in (safe, read-only)
#    sudo netrex-rescue lan        go back to LAN mode: hang up PPPoE, use the router
#    sudo netrex-rescue restore    put back the version saved before the last update
#    sudo netrex-rescue full       restore, then LAN mode (only when an UPDATE broke the box;
#                                  for a network problem use `lan` - `full` goes back a version)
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

# config.yaml value under the `dhcp:` block (plain awk: works with any app version).
conf_dhcp() {
    awk -v k="$1" '/^[^ #]/{in_d=($1=="dhcp:")} in_d && $1==k":"{gsub(/["\047]/,"",$2); print $2; exit}' "$CONF" 2>/dev/null
}

# LAN without the app's own code: used when the installed code is too old to
# have quota/rescue.py (right after `netrex-rescue restore` went back to a
# version from before this command existed). Hang up PPPoE, put the router
# address + client gateway on the card, default route via the router, and save
# topology=lan so the next start stays on the router.
lan_minimal() {
    local router uplink cidr client iface prof
    router="$(conf_dhcp lan_router_ip)"; router="${router:-192.168.1.1}"
    uplink="$(conf_dhcp uplink_ip)"; uplink="${uplink:-192.168.1.110}"
    cidr="$(conf_dhcp lan_cidr)"; cidr="${cidr:-24}"
    client="$(conf_dhcp gateway_ip)"; client="${client:-192.168.2.1}"
    iface="$(conf_dhcp interface)"
    [ -n "$iface" ] || iface="$(ip -o -4 addr show 2>/dev/null | awk -v ip="$client" 'index($4, ip"/")==1 {print $2; exit}')"
    [ -n "$iface" ] || { say "could not find the LAN card in $CONF"; return 1; }
    say "minimal LAN switch on $iface: $uplink/$cidr via router $router (client gateway $client)"
    systemctl disable --now quota-wan-ppp >/dev/null 2>&1
    pkill -x pppd >/dev/null 2>&1
    ip link set dev "$iface" up >/dev/null 2>&1
    prof="$(nmcli -g GENERAL.CON-UUID device show "$iface" 2>/dev/null)"
    if [ -n "$prof" ] && [ "$prof" != "--" ]; then
        nmcli con mod "$prof" ipv4.method manual ipv4.addresses "$uplink/$cidr,$client/24" \
            ipv4.gateway "$router" ipv4.dns "$router 8.8.8.8" >/dev/null 2>&1
        nmcli con up "$prof" >/dev/null 2>&1
    fi
    ip addr add "$uplink/$cidr" dev "$iface" >/dev/null 2>&1
    ip addr add "$client/24" dev "$iface" >/dev/null 2>&1
    ip route replace default via "$router" dev "$iface" || { say "the router $router is not reachable on $iface"; return 1; }
    sed -i -E 's/^([[:space:]]*topology:[[:space:]]*).*/\1lan/' "$CONF" 2>/dev/null
    python3 - "$DB" <<'PY' 2>/dev/null
import sqlite3, sys
con = sqlite3.connect(sys.argv[1], timeout=10)
for k, v in (("topology_source", "dashboard"), ("topology", "lan")):
    con.execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
con.commit()
PY
    return 0
}

do_lan() {
    local rc
    say "stopping $SERVICE while the network is switched back"
    systemctl stop "$SERVICE" >/dev/null 2>&1
    if [ -f "$APP_DIR/quota/rescue.py" ]; then
        ( cd "$APP_DIR" && PYTHONPATH="$APP_DIR" "$APP_DIR/.venv/bin/python" -m quota.rescue lan --config "$CONF" --db "$DB" )
        rc=$?
    else
        say "the installed version has no LAN rescue of its own - doing it directly"
        lan_minimal
        rc=$?
    fi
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
    # dpkg still lists the newer version after a rollback, so a plain
    # `apt-get install ./netrex_X.deb` says "already the newest version".
    say "to go forward again later: sudo apt-get install --reinstall ./netrex_<version>_all.deb"
}

case "${1:-status}" in
    status|"") do_status ;;
    lan) do_lan ;;
    restore) do_restore ;;
    full) do_restore; do_lan ;;
    *) echo "usage: netrex-rescue [status|lan|restore|full]" >&2; exit 2 ;;
esac

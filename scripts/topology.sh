#!/usr/bin/env bash
# ===========================================================================
#  Netrex — runtime topology applier (called by the dashboard WAN tab)
# ---------------------------------------------------------------------------
#  Applies the WAN ("strong": the box dials PPPoE) or LAN (box behind the
#  router) topology WITHOUT re-running the full setup script. Invoked by the
#  running app (which is root) so a non-technical user switches topologies
#  entirely from the panel. The app (quota/netmgr.py) passes every network
#  value explicitly via the environment — this script never guesses.
#
#  TOPO=wan    NIC -> client subnet (primary) + the old uplink IP KEPT as a
#              secondary alias so clients can still reach the router's admin
#              page (e.g. 192.168.1.1) through the box — automatic, no extra
#              commands on any device (pppd owns the WAN)
#              * writes /etc/ppp/peers/quota-wan + chap/pap-secrets (chmod 600)
#              * enables + starts quota-wan-ppp.service (dials ppp0)
#              * dnsmasq -> no router upstream (the box is the WAN terminator)
#  TOPO=lan    the REVERT — fixes the old bug where the WAN dial was never
#              turned off (a LAN re-run of setup left pppd stealing the default
#              route with persist + replacedefaultroute)
#              * stops + DISABLES quota-wan-ppp.service, kills stray pppd
#              * removes ppp0 addresses/routes
#              * NIC -> uplink IP + client alias + default route via the router
#              * dnsmasq -> router + 8.8.8.8 upstreams
#
#  Never restarts the app or touches config.yaml — the app owns both (it
#  patches config.yaml + the DB setting TOGETHER and restarts itself after).
#  Idempotent: safe to re-run.
# ===========================================================================

set -euo pipefail

# `cmd | grep -q X` is NOT safe under `set -o pipefail`: grep -q exits at the
# first match and `cmd` (ip, nmcli, printf ...) is killed by SIGPIPE when it
# writes its next line, so the pipeline "fails" although the text is there.
# `ip addr show` writes one line per address, and on a 1-vCPU box this lost
# the race ~1 time in 8 ("interface ens33 does not carry 192.168.2.1 - WAN mode
# is dead without it" with the address present). qgrep reads ALL its input, so
# the writer never sees a closed pipe.
qgrep() { grep "$@" >/dev/null; }

log()  { echo -e "\e[1;36m[topology]\e[0m $*"; }
warn() { echo -e "\e[1;33m[topology]\e[0m $*"; }
die()  { echo -e "\e[1;31m[topology] $*\e[0m" >&2; exit 1; }
# Any command that fails without its own message (set -e) must still say WHERE,
# otherwise the panel shows a bare "exit 1" with nothing to act on.
trap 'echo "[topology] step failed: $BASH_COMMAND (line $LINENO)" >&2' ERR

# --- every value comes from the app (quota/netmgr.py) ------------------------
TOPO="${TOPO:-}"
LAN_IF="${LAN_IF:-}"              # NIC carrying the client subnet
LAN_IFINDEX="${LAN_IFINDEX:-}"
LAN_IP="${LAN_IP:-}"              # uplink IP; kept as a router-admin alias in WAN mode
LAN_CIDR="${LAN_CIDR:-24}"        # uplink prefix
SUBNET_MASK="${SUBNET_MASK:-255.255.255.0}"
CLIENT_IP="${CLIENT_IP:-}"        # client-subnet alias (clients' gateway)
CLIENT_NET="${CLIENT_NET:-}"      # client subnet CIDR
CLIENT_CIDR="${CLIENT_CIDR:-24}"
IPV6_ENABLE="${IPV6_ENABLE:-0}"
WAN_GATEWAY="${WAN_GATEWAY:-}"    # upstream router IP
UPSTREAM_DNS="${UPSTREAM_DNS:-8.8.8.8}"
POOL_START="${POOL_START:-}"
POOL_END="${POOL_END:-}"
LEASE_HOURS="${LEASE_HOURS:-24}"
ULA_NET="${ULA_NET:-fd00:da7a:2::}"   # IPv6 client ULA /64 (must match dhcp.ipv6_prefix)
ULA_GW="${ULA_GW:-${ULA_NET}1}"
WAN_IF="${WAN_IF:-}"              # two-NIC layout: the NIC reaching the ONT/modem
PPPOE_USER="${PPPOE_USER:-}"      # PPPoE credentials from the WAN tab (env ONLY,
PPPOE_PASSWORD="${PPPOE_PASSWORD:-}"  # never argv — they must not show in `ps`)
PREV_TOPO="${PREV_TOPO:-}"        # the mode the box is in now (rollback target)

[ "$(id -u)" -eq 0 ] || die "must run as root"
case "$TOPO" in wan|lan) ;; *) die "TOPO='$TOPO' must be 'wan' or 'lan'" ;; esac
[ -n "$LAN_IF" ] || die "LAN_IF not set (the app passes it)"
[ -n "$LAN_IFINDEX" ] || die "LAN_IFINDEX not set (the app passes it)"
[ -n "$CLIENT_IP" ] || die "CLIENT_IP not set"
PPP_IF="${WAN_IF:-$LAN_IF}"
# External DNS mode (issue #125): while the app fragment exists, do not
# advertise the gateway as DNS — the fragment hands out the external resolver.
if [ -f /etc/dnsmasq.d/quota-dns-mode.conf ]; then
    DNS_OPTION_LINE="# DNS = external resolver (quota-dns-mode.conf); gateway not advertised"
else
    DNS_OPTION_LINE="dhcp-option=6,$CLIENT_IP          # DNS = the quota laptop (its dnsmasq forwards)"
fi

_validate_lan() {
    local gateway_cidr="${1:-}"
    local project_root
    project_root="$(cd "$(dirname "$0")/.." && pwd)"
    if [ -n "$gateway_cidr" ]; then
        PYTHONPATH="$project_root${PYTHONPATH:+:$PYTHONPATH}" python3 -m quota.lan_interface validate \
            --interface "$LAN_IF" --ifindex "$LAN_IFINDEX" \
            --gateway-cidr "$gateway_cidr" \
            || die "LAN_IF=$LAN_IF is down, changed, or does not carry the client gateway; re-detect LAN and apply again"
    else
        PYTHONPATH="$project_root${PYTHONPATH:+:$PYTHONPATH}" python3 -m quota.lan_interface validate \
            --interface "$LAN_IF" --ifindex "$LAN_IFINDEX" \
            || die "LAN_IF=$LAN_IF is down or its identity changed; re-detect LAN and apply again"
    fi
}

_validate_lan

# ---------------------------------------------------------------------------
# NIC helpers — NetworkManager when it owns the interface, else ifupdown, and
# always `ip` to make the change live RIGHT NOW (NM may be mid-apply and an
# ifupdown file only takes effect on ifup/reboot).
# ---------------------------------------------------------------------------
_nm_profile() {
    # The UUID of the profile on $LAN_IF (nmcli takes a UUID wherever it takes a
    # name, and a UUID is never ambiguous: two "Wired connection 1" profiles, or
    # a name with ':' in it, made every nmcli call below fail silently).
    # 1) the profile active on the card, 2) a saved profile bound to the card.
    local p
    p="$(nmcli -g GENERAL.CON-UUID device show "$LAN_IF" 2>/dev/null)" || true
    [ "$p" = "--" ] && p=""
    if [ -z "$p" ]; then
        local u
        for u in $(nmcli -g UUID con show 2>/dev/null || true); do
            if [ "$(nmcli -g connection.interface-name con show "$u" 2>/dev/null)" = "$LAN_IF" ]; then
                p="$u"; break
            fi
        done
    fi
    echo "$p"
}

# Set a persistent static address set on the NIC + bring it live.
#   _nic_apply <primary-ip> <gateway> <dns> [extra-ip ...]
_nic_apply() {
    local primary="$1" gw="$2" dns="$3"; shift 3
    local extras=("$@") ip
    if command -v nmcli >/dev/null 2>&1 && nmcli general status >/dev/null 2>&1; then
        local profile
        profile="$(_nm_profile)"
        if [ -n "$profile" ]; then
            # Replace the address list with the primary, then re-add the extras.
            nmcli con mod "$profile" ipv4.method manual \
                ipv4.addresses "$primary" \
                ipv4.gateway "$gw" ipv4.dns "$dns" >/dev/null 2>&1 \
                || warn "nmcli could not set $primary on $LAN_IF"
            for ip in "${extras[@]:-}"; do
                [ -n "$ip" ] || continue
                nmcli con mod "$profile" -ipv4.addresses "$ip" >/dev/null 2>&1 || true
                nmcli con mod "$profile" +ipv4.addresses "$ip" >/dev/null 2>&1 || true
            done
            nmcli con up "$profile" >/dev/null 2>&1 || true
        else
            if ! nmcli con show "quota-gateway" >/dev/null 2>&1; then
                nmcli con add type ethernet con-name "quota-gateway" ifname "$LAN_IF" \
                    ipv4.method manual ipv4.addresses "$primary" >/dev/null 2>&1 || true
            fi
            nmcli con up "quota-gateway" >/dev/null 2>&1 || true
        fi
    else
        # No usable NetworkManager: persist via ifupdown (applies on reboot).
        # Secondary addresses are added on ifup / removed on ifdown.
        {
            printf 'auto %s\niface %s inet static\n' "$LAN_IF" "$LAN_IF"
            printf '    address %s\n    netmask %s\n' "$primary" "$SUBNET_MASK"
            [ -n "$gw" ] && printf '    gateway %s\n' "$gw"
            for ip in "${extras[@]:-}"; do
                [ -n "$ip" ] || continue
                printf '    up ip addr add %s dev %s\n' "$ip" "$LAN_IF"
                printf '    down ip addr del %s dev %s\n' "$ip" "$LAN_IF"
            done
        } > /etc/network/interfaces.d/quota-gateway
        warn "no NetworkManager — wrote /etc/network/interfaces.d/quota-gateway (applies on reboot)"
    fi
}

# Remove an IPv4 address if present (best-effort).
_ip_del() { local cidr="${2:-$LAN_CIDR}"
            ip addr show "$LAN_IF" 2>/dev/null | qgrep "inet $1/" \
            && ip addr del "$1/$cidr" dev "$LAN_IF" >/dev/null 2>&1 || true; }
# Add an IPv4 address if absent (best-effort).
_ip_add() { local cidr="${2:-$LAN_CIDR}"
            ip addr show "$LAN_IF" 2>/dev/null | qgrep "inet $1/" \
            || ip addr add "$1/$cidr" dev "$LAN_IF" >/dev/null 2>&1 || true; }

_nic_wan() {
    log "NIC $LAN_IF -> client subnet $CLIENT_IP/$CLIENT_CIDR + router-admin alias $LAN_IP/$LAN_CIDR"
    _nic_apply "$CLIENT_IP/$CLIENT_CIDR" "" "" "$LAN_IP/$LAN_CIDR"
    ip route del default 2>/dev/null || true   # pppd installs its own via ppp0
    _ip_add "$CLIENT_IP" "$CLIENT_CIDR"
    # Keep the uplink IP as a SECONDARY address: the router is bridged in WAN
    # mode, so clients reach its admin page (${WAN_GATEWAY:-192.168.1.1}) through
    # the box's connected route to the uplink subnet — automatic router access,
    # no extra commands on any device. NOT a bypass: the masquerade only covers
    # $CLIENT_NET, so an uplink-subnet static source is never NATed out ppp0 and
    # cannot reach the internet through the box.
    [ -n "$LAN_IP" ] && _ip_add "$LAN_IP"
    _validate_lan "$CLIENT_IP/$CLIENT_CIDR"
    ip addr show "$LAN_IF" 2>/dev/null | qgrep "inet $CLIENT_IP/" \
        || die "interface $LAN_IF does not carry $CLIENT_IP — WAN mode is dead without it"
}

_nic_lan() {
    log "NIC $LAN_IF -> uplink $LAN_IP/$LAN_CIDR + client alias $CLIENT_IP/$CLIENT_CIDR"
    _nic_apply "$LAN_IP/$LAN_CIDR" "$WAN_GATEWAY" "$UPSTREAM_DNS" "$CLIENT_IP/$CLIENT_CIDR"
    _ip_add "$LAN_IP"
    _ip_add "$CLIENT_IP" "$CLIENT_CIDR"
    [ -n "$WAN_GATEWAY" ] || die "WAN_GATEWAY not set (the app passes it)"
    ip route replace default via "$WAN_GATEWAY" dev "$LAN_IF" \
        || die "could not set the default route via $WAN_GATEWAY on $LAN_IF — is the router reachable and is $LAN_IP on that card?"
    for expect in "$LAN_IP" "$CLIENT_IP"; do
        ip addr show "$LAN_IF" 2>/dev/null | qgrep "inet $expect/" \
            || die "interface $LAN_IF does not carry $expect — LAN mode is dead without it"
    done
    _validate_lan "$CLIENT_IP/$CLIENT_CIDR"
}

# ---------------------------------------------------------------------------
# dnsmasq — WAN forwards straight to UPSTREAM_DNS; LAN also uses the router.
# ---------------------------------------------------------------------------
_dnsmasq_wan() {
    log "dnsmasq -> WAN mode (upstream $UPSTREAM_DNS)"
    cat > /etc/dnsmasq.d/quota-gateway.conf <<EOF
# Netrex gateway — WAN mode (no router on the LAN; the box dials PPPoE)
interface=$LAN_IF
bind-interfaces
# We are the only DHCP server on this L2 (the AP's is disabled). Be
# authoritative so a client that reconnects still holding a stale lease is
# NAKed and re-DISCOVERs onto $CLIENT_NET immediately.
dhcp-authoritative
# DHCP: hand devices IPs on the CLIENT subnet with gateway + DNS = THIS laptop
# dhcp-sequential-ip: allocate STRICTLY in order from POOL_START (the dnsmasq
# default hashes by MAC across the whole pool -> gapped leases like .155/.185)
dhcp-sequential-ip
dhcp-range=$POOL_START,$POOL_END,$SUBNET_MASK,${LEASE_HOURS}h
dhcp-option=3,$CLIENT_IP          # default gateway = the quota laptop
$DNS_OPTION_LINE
# DNS: relay upstream. The box terminates the WAN, so there is no router
# resolver on the LAN — forward straight to $UPSTREAM_DNS.
no-resolv
server=$UPSTREAM_DNS
# Log new leases so Netrex can learn MAC<->IP bindings
log-dhcp
dhcp-leasefile=/var/lib/misc/dnsmasq.leases
EOF
}

_dnsmasq_lan() {
    log "dnsmasq -> LAN mode (upstreams $WAN_GATEWAY + $UPSTREAM_DNS)"
    cat > /etc/dnsmasq.d/quota-gateway.conf <<EOF
# Netrex gateway
interface=$LAN_IF
bind-interfaces
# We are the only DHCP server on this L2 (the router's is disabled). Be
# authoritative so a client that reconnects still holding the router's old
# 192.168.1.x lease is NAKed and re-DISCOVERs onto $CLIENT_NET immediately
# instead of keeping its bypassing gateway until the old lease expires.
dhcp-authoritative
# DHCP: hand devices IPs on the CLIENT subnet with gateway + DNS = THIS laptop
# dhcp-sequential-ip: allocate STRICTLY in order from POOL_START (the dnsmasq
# default hashes by MAC across the whole pool -> gapped leases like .155/.185)
dhcp-sequential-ip
dhcp-range=$POOL_START,$POOL_END,$SUBNET_MASK,${LEASE_HOURS}h
dhcp-option=3,$CLIENT_IP          # default gateway = the quota laptop
$DNS_OPTION_LINE
# DNS: relay upstream (Android uses the gateway as a resolver; answer it).
no-resolv
server=$WAN_GATEWAY
server=$UPSTREAM_DNS
# Log new leases so Netrex can learn MAC<->IP bindings
log-dhcp
dhcp-leasefile=/var/lib/misc/dnsmasq.leases
EOF
}

_dnsmasq_snapshot() {
    local backup_dir=/var/backups/netrex
    mkdir -p "$backup_dir"
    chmod 700 "$backup_dir"
    DNSMASQ_PENDING=1
    DNSMASQ_HAD_CONF=0
    if [ -f /etc/dnsmasq.d/quota-gateway.conf ]; then
        DNSMASQ_BACKUP="$(mktemp "$backup_dir/quota-gateway.conf.XXXXXX")"
        cp -p /etc/dnsmasq.d/quota-gateway.conf "$DNSMASQ_BACKUP"
        DNSMASQ_HAD_CONF=1
    fi
}

_dnsmasq_restore() {
    [ "${DNSMASQ_PENDING:-0}" = 1 ] || return 0
    if [ "${DNSMASQ_HAD_CONF:-0}" = 1 ] && [ -n "${DNSMASQ_BACKUP:-}" ]; then
        cp -p "$DNSMASQ_BACKUP" /etc/dnsmasq.d/quota-gateway.conf \
            || warn "could not restore the previous dnsmasq fragment"
    else
        rm -f /etc/dnsmasq.d/quota-gateway.conf
    fi
    if dnsmasq --test >/dev/null 2>&1; then
        systemctl restart dnsmasq >/dev/null 2>&1 \
            || warn "could not restart dnsmasq with its previous fragment"
    else
        warn "previous dnsmasq configuration also fails validation; service left running"
    fi
    DNSMASQ_PENDING=0
}

# What the box looked like BEFORE this run changed anything, so a failed apply
# can put the line back (the app rolls config.yaml + the DB back on a failure;
# without this the NIC / default route / PPPoE dial would stay half-switched
# and the box would have no internet until a reboot).
PREV_PPP_ACTIVE=0
PREV_PPP_ENABLED=0
PREV_DEFROUTE=""
PREV_TAKEN=0
_state_snapshot() {
    systemctl is-active --quiet quota-wan-ppp 2>/dev/null && PREV_PPP_ACTIVE=1
    systemctl is-enabled --quiet quota-wan-ppp 2>/dev/null && PREV_PPP_ENABLED=1
    # sed reads all input (head -n 1 + pipefail lost the route to SIGPIPE when
    # there were two default routes, e.g. ppp0 + the router, and the restore
    # then had nothing to put back).
    PREV_DEFROUTE="$(ip -4 route show default 2>/dev/null | sed -n 1p)" || true
    PREV_TAKEN=1
}

# Best-effort, never fatal: runs from the EXIT trap after a failed apply.
_state_restore() {
    [ "$PREV_TAKEN" = 1 ] || return 0
    set +e
    if [ "$PREV_PPP_ACTIVE" = 1 ] || [ "$PREV_PPP_ENABLED" = 1 ] \
            || [ "$PREV_TOPO" = "wan" ]; then
        # The box was in WAN mode: dialing, OR enabled but not active right
        # now (pppd between retries during an ISP outage / after a power cut).
        # The app rolls config.yaml + the DB back to WAN, so the dial must be
        # back too - otherwise the box boots WAN with the dial disabled and has
        # no internet until someone fixes it by hand.
        warn "apply failed - restoring the previous WAN (PPPoE) state"
        ( _nic_wan ) >/dev/null 2>&1 || warn "could not restore the WAN NIC addresses"
        if [ "$PREV_PPP_ENABLED" = 1 ] || [ "$PREV_TOPO" = "wan" ]; then
            systemctl enable quota-wan-ppp >/dev/null 2>&1
        fi
        systemctl reset-failed quota-wan-ppp >/dev/null 2>&1
        systemctl start quota-wan-ppp >/dev/null 2>&1 \
            || warn "could not restart quota-wan-ppp"
    elif [ "$TOPO" = "lan" ]; then
        # A LAN re-apply on a LAN box failed part-way: _nic_lan may have
        # replaced the default route. Put the one that worked back.
        if [ -n "$PREV_DEFROUTE" ]; then
            warn "apply failed - restoring the previous default route"
            # shellcheck disable=SC2086
            ip route replace $PREV_DEFROUTE >/dev/null 2>&1 \
                || warn "could not restore the default route"
        fi
    elif [ "$TOPO" = "wan" ]; then
        # The box was on the router (LAN mode). The WAN step deleted the default
        # route and may have started a dial: undo both so internet comes back.
        warn "apply failed - restoring the previous LAN state"
        systemctl stop quota-wan-ppp >/dev/null 2>&1
        systemctl disable quota-wan-ppp >/dev/null 2>&1
        pkill -f "pppd call quota-wan" >/dev/null 2>&1
        ( _nic_lan ) >/dev/null 2>&1 || warn "could not restore the LAN NIC addresses"
        if [ -n "$PREV_DEFROUTE" ]; then
            # shellcheck disable=SC2086
            ip route replace $PREV_DEFROUTE >/dev/null 2>&1 \
                || warn "could not restore the default route"
        fi
    fi
    return 0
}

_dnsmasq_exit_rollback() {
    local status=$?
    if [ "$status" -ne 0 ]; then
        _state_restore
        _dnsmasq_restore
    fi
    return "$status"
}

_dnsmasq_reload() {
    local backup_dir=/var/backups/netrex old
    mkdir -p "$backup_dir"
    chmod 700 "$backup_dir"
    for old in /etc/dnsmasq.d/quota-gateway.conf.bak* \
               /etc/dnsmasq.d/quota-gateway.conf~; do
        [ -f "$old" ] || continue
        mv "$old" "$backup_dir/$(basename "$old").legacy-$(date +%s%N)"
    done
    dnsmasq --test >/dev/null \
        || die "effective dnsmasq config failed validation; previous fragment will be restored"
    systemctl restart dnsmasq || die "dnsmasq restart failed; previous fragment will be restored"
    systemctl is-active --quiet dnsmasq \
        || die "dnsmasq is not active after restart; previous fragment will be restored"
    local sockets
    sockets="$(ss -H -lunp)" \
        || die "could not inspect dnsmasq DHCP sockets; previous fragment will be restored"
    # dnsmasq ties its DHCP socket to the card (0.0.0.0%eth0:67) only when it
    # serves ONE interface. With a second one (the guest VLAN) it listens on
    # 0.0.0.0:67 and filters per interface itself, so that is fine as long as
    # our fragment names $LAN_IF (it was a false "not bound" that failed the
    # switch back to LAN).
    local multi=0
    if printf '%s\n' "$sockets" | qgrep -E "0\.0\.0\.0:67[[:space:]].*dnsmasq" \
            && grep -qx "interface=$LAN_IF" /etc/dnsmasq.d/quota-gateway.conf; then
        multi=1
    fi
    printf '%s\n' "$sockets" | qgrep -E "0\.0\.0\.0%${LAN_IF}:67([[:space:]]|$)" \
        || [ "$multi" = 1 ] \
        || die "dnsmasq DHCPv4 is not bound to $LAN_IF; previous fragment will be restored"
    if [ "$IPV6_ENABLE" = 1 ]; then
        printf '%s\n' "$sockets" | qgrep -F "[::]%${LAN_IF}:547 " \
            || { [ "$multi" = 1 ] && printf '%s\n' "$sockets" | qgrep -E "\[::\]:547[[:space:]].*dnsmasq"; } \
            || die "dnsmasq DHCPv6 is not bound to $LAN_IF; previous fragment will be restored"
    fi
    DNSMASQ_PENDING=0
}

# ---------------------------------------------------------------------------
# PPPoE (WAN) — peer + secrets (chmod 600) + the dial service.
# ---------------------------------------------------------------------------
_pppoe_wan() {
    log "writing PPPoE config for $PPP_IF (service quota-wan-ppp)"
    mkdir -p /etc/ppp/peers
    # `noauth` is REQUIRED: pppd enables `auth` (require the PEER to authenticate)
    # by default whenever a `user` + secrets file are present, and the BRAS
    # refuses to authenticate to the client ("peer refused to authenticate:
    # terminating link"). noauth keeps the client-side PAP/CHAP auth working.
    # holdoff 20: wait before re-dialing. The ISP keeps the old session for a
    # few seconds after a drop and allows ONE session per username (We/ETIS);
    # an instant re-dial lands as a second session and gets a dead 100.127.x
    # address or no PADO at all. lcp-echo-*: notice a dead session in ~60 s.
    if [ -n "$PPPOE_USER" ]; then
        cat > /etc/ppp/peers/quota-wan <<EOF
# Netrex PPPoE peer (WAN mode) — dialed by quota-wan-ppp.service
plugin pppoe.so
$PPP_IF
persist
maxfail 0
holdoff 20
lcp-echo-interval 10
lcp-echo-failure 6
defaultroute
replacedefaultroute
usepeerdns
mtu 1492
mru 1492
noipdefault
hide-password
noauth
debug
user "$PPPOE_USER"
EOF
        cat > /etc/ppp/chap-secrets <<EOF
"$PPPOE_USER" * "$PPPOE_PASSWORD" *
EOF
        cat > /etc/ppp/pap-secrets <<EOF
"$PPPOE_USER" * "$PPPOE_PASSWORD" *
EOF
        chmod 600 /etc/ppp/chap-secrets /etc/ppp/pap-secrets
    else
        cat > /etc/ppp/peers/quota-wan <<EOF
# Netrex PPPoE peer (WAN mode) — dialed by quota-wan-ppp.service
plugin pppoe.so
$PPP_IF
persist
maxfail 0
holdoff 20
lcp-echo-interval 10
lcp-echo-failure 6
defaultroute
replacedefaultroute
usepeerdns
mtu 1492
mru 1492
noipdefault
hide-password
noauth
debug
EOF
        warn "PPPOE_USER not set — dialing with 'noauth', which most ISP lines reject"
    fi
    if ! command -v pppd >/dev/null 2>&1 && [ ! -x /usr/sbin/pppd ]; then
        die "pppd not found — install the 'ppp' package first (WAN mode needs it)"
    fi
    cat > /etc/systemd/system/quota-wan-ppp.service <<EOF
[Unit]
Description=Netrex PPPoE WAN (dial $PPP_IF -> ppp0)
After=network-online.target
Wants=network-online.target
# Never give up: after a power cut the modem/ONT can take minutes to answer.
StartLimitIntervalSec=0

[Service]
Type=simple
Restart=always
RestartSec=5
# pppd exits with 5 when systemctl stop sends it SIGTERM (systemd prints that as
# "status=5/NOTINSTALLED"): a normal stop, not a failure.
SuccessExitStatus=5
# pppd aborts ("Interface is not up") when the card is still down at boot; bring
# it up first so a power-cut boot does not depend on who configures the NIC.
ExecStartPre=-/bin/sh -c 'ip link set dev $PPP_IF up'
# nodetach keeps pppd in the foreground: pppd daemonizes by default after the
# link is up, so Type=simple + Restart=always would kill the daemon 5 s later
# and re-dial forever (an infinite connect/disconnect loop on the line).
ExecStart=/usr/sbin/pppd call quota-wan nodetach
StandardOutput=null
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable quota-wan-ppp >/dev/null 2>&1 \
        || warn "could not enable quota-wan-ppp.service"
    if systemctl is-active --quiet quota-wan-ppp; then
        # Re-applying WAN while a dial runs (new password, re-dial): never an
        # instant `restart`. The ISP allows one session per username and keeps
        # the old one for a few seconds; a re-dial that beats its cleanup gets
        # a dead 100.127.x address or no PADO. stop -> pppd gone -> settle.
        log "   stopping the running dial before re-dialing"
        systemctl stop quota-wan-ppp >/dev/null 2>&1 || true
        for _ in $(seq 1 15); do
            pgrep -f "pppd call quota-wan" >/dev/null 2>&1 || break
            sleep 1
        done
        sleep "${PPPOE_SETTLE_S:-10}"
    fi
    systemctl reset-failed quota-wan-ppp >/dev/null 2>&1 || true
    systemctl start quota-wan-ppp >/dev/null 2>&1 \
        || warn "could not start quota-wan-ppp.service — check 'journalctl -u quota-wan-ppp -f'"
    log "   quota-wan-ppp.service enabled + started"
    # Clamp TCP MSS to Path MTU on ppp0 (MTU 1492) so forwarded TCP traffic is
    # never dropped. Once: every WAN apply used to append another copy.
    if command -v nft >/dev/null 2>&1 && nft list table inet quota_nat >/dev/null 2>&1; then
        nft list chain inet quota_nat postrouting 2>/dev/null | qgrep 'oifname "ppp0".*maxseg size set rt mtu' \
            || nft add rule inet quota_nat postrouting oifname "ppp0" tcp flags syn tcp option maxseg size set rt mtu 2>/dev/null || true
    fi
}

_pppoe_lan() {
    log "stopping + DISABLING the PPPoE dial (the old revert never did this)"
    if [ -e /etc/systemd/system/quota-wan-ppp.service ]; then
        systemctl disable quota-wan-ppp >/dev/null 2>&1 || true
        systemctl stop quota-wan-ppp >/dev/null 2>&1 || true
    fi
    pkill -f "pppd call quota-wan" >/dev/null 2>&1 || true
    # No ppp0 after the revert — drop any leftover address/route it left behind.
    ip addr flush dev ppp0 2>/dev/null || true
    ip link set ppp0 down 2>/dev/null || true
    ip route flush dev ppp0 2>/dev/null || true
    log "   quota-wan-ppp disabled, ppp0 cleaned"
}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
_dnsmasq_snapshot
_state_snapshot
trap _dnsmasq_exit_rollback EXIT
if [ "$TOPO" = "wan" ]; then
    _nic_wan
    _pppoe_wan
    _dnsmasq_wan
else
    _pppoe_lan
    _nic_lan
    _dnsmasq_lan
fi
_dnsmasq_reload

# The app restarts ITSELF after this script returns (quota/netmgr.py) so the
# engine rebuilds with the new topology; we must not.
log "topology '$TOPO' applied — the gateway service will now restart"

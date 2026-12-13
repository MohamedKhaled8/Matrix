#!/bin/bash
# Netrex update guard - makes an update unable to leave a gateway offline.
#
#   update_guard.sh snapshot [all|code|state]  save what a rollback needs and
#                                              arm the safety timer
#   update_guard.sh kick                       start `watch` detached (the
#                                              package scripts call this once
#                                              the new version is started)
#   update_guard.sh watch                      wait for the package manager, run
#                                              the health check, commit or roll back
#   update_guard.sh rollback [reason]          roll back by hand to the snapshot
#   update_guard.sh status                     print the last result + pending state
#   update_guard.sh install-unit               write the boot-time recovery unit
#
# Why a separate script that outlives the update: the package's own scripts stop
# and replace the very service that would have to notice the failure. The watch
# runs from a copy kept OUTSIDE the application folder, under its own systemd
# unit, so replacing /opt/quota-manager (or rolling it back) never kills it.
#
# What is saved (GUARD_ROOT/pending):
#   app.tar.gz     the application code (not .venv / data / logs), taken BEFORE the
#                  package manager replaces it (deb preinst, rpm %pre, arch pre_upgrade,
#                  the in-app updater)
#   etc.tar.gz     config.yaml, systemd units, dnsmasq + sysctl + nftables files,
#                  ppp peer/secrets, NetworkManager profiles (the network state)
#   quota.db       a consistent copy of the database (never restored over a healthy one)
#   net-*.txt      ip addr / route / nft / nmcli dumps for diagnosis
#   meta.env       versions, "had internet before", WAN mode
#
# Health check after the update (all must hold twice in a row):
#   service running · dashboard answering · dnsmasq running · LAN address present ·
#   and, if the gateway had internet before the update, internet again within
#   GUARD_INTERNET_WAIT seconds.
# On failure: stop the service, put the saved code and configuration back, start
# it again, check again, and write GUARD_RESULT with the reason so the dashboard
# can show it. The live PPPoE session / LAN card are only touched on a rollback
# when their files really differ from the snapshot.
#
# Everything is overridable through the environment so the tests can run it
# against a fake root (GUARD_ROOTFS) with stub binaries.
set -u

ROOTFS="${GUARD_ROOTFS:-}"
GUARD_ROOT="${GUARD_ROOT:-$ROOTFS/var/lib/quota-gateway/rollback}"
APP_DIR="${APP_DIR:-$ROOTFS/opt/quota-manager}"
CONF_DIR="${CONF_DIR:-$ROOTFS/etc/quota-gateway}"
DB_FILE="${GUARD_DB:-$ROOTFS/var/lib/quota-gateway/quota.db}"
RESULT="${GUARD_RESULT:-$ROOTFS/var/lib/quota-gateway/update-result.json}"
SERVICES="${GUARD_SERVICES:-netrex quota-gateway}"
SERVICE_WAIT="${GUARD_SERVICE_WAIT:-150}"
INTERNET_WAIT="${GUARD_INTERNET_WAIT:-300}"
STABLE_SECS="${GUARD_STABLE_SECS:-20}"
POLL="${GUARD_POLL:-5}"
PKG_WAIT="${GUARD_PKG_WAIT:-1800}"
DEADMAN_MIN="${GUARD_DEADMAN_MIN:-25}"
PENDING="$GUARD_ROOT/pending"
LASTGOOD="$GUARD_ROOT/last-good"

log() {
    mkdir -p "$GUARD_ROOT" 2>/dev/null || true
    printf '%s [update-guard] %s\n' "$(date '+%F %T')" "$*" >> "$GUARD_ROOT/guard.log" 2>/dev/null || true
    echo "[update-guard] $*" >&2
    logger -t netrex-update-guard -- "$*" 2>/dev/null || true
}

# --- small helpers -----------------------------------------------------------
meta_get() { sed -n "s/^$1=//p" "$PENDING/meta.env" 2>/dev/null | head -1; }
meta_set() {
    mkdir -p "$PENDING"
    if [ -f "$PENDING/meta.env" ]; then
        grep -v "^$1=" "$PENDING/meta.env" > "$PENDING/meta.env.tmp" 2>/dev/null || true
        mv -f "$PENDING/meta.env.tmp" "$PENDING/meta.env"
    fi
    printf '%s=%s\n' "$1" "$2" >> "$PENDING/meta.env"
}
app_version() {
    sed -n 's/^__version__ *= *"\([^"]*\)".*/\1/p' "$APP_DIR/quota/version.py" 2>/dev/null | head -1
}
json_str() { printf '%s' "$1" | tr -d '\000-\037' | sed 's/\\/\\\\/g; s/"/\\"/g'; }
now_iso() { date -Iseconds 2>/dev/null || date '+%FT%T%z'; }
is_active() { systemctl is-active --quiet "$1" 2>/dev/null; }
service_active() {
    local s
    for s in $SERVICES; do is_active "$s" && return 0; done
    return 1
}
cfg_lan_ip() { awk '/^[[:space:]]*gateway_ip:/{gsub(/["'"'"']/,"",$2); print $2; exit}' "$CONF_DIR/config.yaml" 2>/dev/null; }
cfg_web_port() {
    local p
    p="$(awk '/^web:/{w=1; next} w && /^[^ #]/{exit} w && /^[[:space:]]+port:/{print $2; exit}' "$CONF_DIR/config.yaml" 2>/dev/null)"
    echo "${p:-8080}"
}
cfg_lan_if() {
    # shaping.interface (flow mapping or block), the NIC clients are on
    awk '
        /^shaping:/ { s = 1
            if (match($0, /interface: *[A-Za-z0-9_.-]+/)) {
                v = substr($0, RSTART, RLENGTH); sub(/interface: */, "", v); print v; exit }
            next }
        s && /^[^ ]/ { exit }
        s && match($0, /interface: *[A-Za-z0-9_.-]+/) {
            v = substr($0, RSTART, RLENGTH); sub(/interface: */, "", v); print v; exit }
    ' "$CONF_DIR/config.yaml" 2>/dev/null
}
cfg_topology() {
    awk '/^[[:space:]]*topology:/{gsub(/["'"'"']/,"",$2); print $2; exit}' "$CONF_DIR/config.yaml" 2>/dev/null
}

# --- the checks --------------------------------------------------------------
# Does the gateway have working internet right now? Three well-known resolvers
# by ICMP, then a TCP connect to port 443 (some ISPs filter ping).
internet_ok() {
    if [ -n "${GUARD_PROBE_CMD:-}" ]; then
        bash -c "$GUARD_PROBE_CMD" >/dev/null 2>&1
        return $?
    fi
    local ip
    for ip in 1.1.1.1 8.8.8.8 9.9.9.9; do
        if command -v ping >/dev/null 2>&1 && ping -n -c1 -W3 "$ip" >/dev/null 2>&1; then
            return 0
        fi
    done
    for ip in 1.1.1.1 8.8.8.8; do
        timeout 5 bash -c "exec 3<>/dev/tcp/$ip/443" >/dev/null 2>&1 && return 0
    done
    return 1
}
dashboard_ok() {
    if [ -n "${GUARD_DASH_CMD:-}" ]; then
        bash -c "$GUARD_DASH_CMD" >/dev/null 2>&1
        return $?
    fi
    local port ip
    port="$(cfg_web_port)"; ip="$(cfg_lan_ip)"
    for host in "127.0.0.1" "${ip:-}"; do
        [ -n "$host" ] || continue
        timeout 4 bash -c "exec 3<>/dev/tcp/$host/$port" >/dev/null 2>&1 && return 0
    done
    return 1
}
lan_ok() {
    # the LAN card must carry the gateway address (the app needs it to serve clients)
    local ip dev
    ip="$(cfg_lan_ip)"
    [ -n "$ip" ] || return 0
    dev="$(cfg_lan_if)"
    if [ -n "$dev" ]; then
        ip -4 addr show dev "$dev" 2>/dev/null | grep -q "inet $ip/"
    else
        ip -4 addr show 2>/dev/null | grep -q "inet $ip/"
    fi
}

# Run the checks until they hold twice in a row. Echo a reason code on failure.
# $1 = "yes" when internet is required, $2 = seconds allowed for the service.
health_check() {
    local need_internet="$1" svc_wait="$2" t0 reason="" stable=0 deadline
    t0=$(date +%s)
    deadline=$(( t0 + svc_wait ))
    [ "$need_internet" = yes ] && deadline=$(( t0 + INTERNET_WAIT ))
    while :; do
        reason=""
        if ! service_active; then reason="service-not-running"
        elif ! dashboard_ok; then reason="dashboard-not-answering"
        elif ! is_active dnsmasq && [ -z "${GUARD_NO_DNSMASQ:-}" ]; then reason="dnsmasq-down"
        elif ! lan_ok; then reason="lan-down"
        elif [ "$need_internet" = yes ] && ! internet_ok; then reason="no-internet"
        fi
        if [ -z "$reason" ]; then
            stable=$(( stable + 1 ))
            [ "$stable" -ge 2 ] && return 0
            sleep "$STABLE_SECS"
            continue
        fi
        stable=0
        # service problems get the short window, internet gets the long one
        local limit="$deadline"
        case "$reason" in no-internet) ;; *) limit=$(( t0 + svc_wait ));; esac
        if [ "$(date +%s)" -ge "$limit" ]; then
            echo "$reason"
            return 1
        fi
        sleep "$POLL"
    done
}

# --- tracked files -----------------------------------------------------------
# Absolute paths (relative to ROOTFS); globs allowed. Directories are saved whole.
tracked_files() {
    cat <<'EOF'
etc/dnsmasq.conf
etc/dnsmasq.d/quota-*
etc/sysctl.d/99-quota-gateway.conf
etc/sysctl.d/99-zz-quota-ipv6.conf
etc/systemd/system/netrex.service
etc/systemd/system/quota-gateway.service
etc/systemd/system/quota-wan-ppp.service
etc/systemd/system/dnsmasq.service.d/network-online.conf
etc/systemd/system/nftables.service.d/override-quota.conf
etc/systemd/network/10-quota-gateway.network
etc/systemd/network/10-quota-gateway.network.d
etc/network/interfaces.d/quota-gateway*
etc/nftables.conf
etc/ppp/peers/quota-wan
etc/ppp/chap-secrets
etc/ppp/pap-secrets
etc/modules-load.d/quota-gateway.conf
etc/logrotate.d/quota-dnsmasq
EOF
}
tracked_dirs() {
    printf '%s\n' etc/quota-gateway etc/NetworkManager/system-connections
}
# every existing tracked path (relative, one per line)
expand_tracked() {
    local pat f
    ( cd "${ROOTFS:-/}" 2>/dev/null || exit 0
      shopt -s nullglob
      while IFS= read -r pat; do
          for f in $pat; do [ -e "$f" ] && echo "$f"; done
      done < <(tracked_files; tracked_dirs) )
}

# --- snapshot ----------------------------------------------------------------
disk_ok_for() {  # $1 = KB needed
    local avail
    mkdir -p "$GUARD_ROOT" 2>/dev/null
    avail="$(df -Pk "$GUARD_ROOT" 2>/dev/null | awk 'NR==2{print $4}')"
    [ -z "$avail" ] || [ "$avail" -gt "$1" ]
}
snapshot_begin() {
    # one transaction at a time: a younger pending snapshot is reused (the
    # preinst, the updater and the postinst all call this for the same update);
    # an old one belongs to an abandoned attempt and is replaced.
    mkdir -p "$GUARD_ROOT"
    if [ -d "$PENDING" ] && [ -n "$(find "$PENDING" -maxdepth 0 -mmin -120 2>/dev/null)" ]; then
        :
    else
        rm -rf "$PENDING"
        mkdir -p "$PENDING"
        meta_set txn "$(date +%s)"
    fi
    chmod 700 "$GUARD_ROOT" "$PENDING" 2>/dev/null || true
    # keep a copy of THIS script outside the app folder: the first caller of a
    # transaction is normally the OLD (known-good) version.
    if [ ! -f "$PENDING/guard.copied" ] && [ -f "$0" ]; then
        cp -f "$0" "$GUARD_ROOT/guard.sh.new" 2>/dev/null \
            && chmod 755 "$GUARD_ROOT/guard.sh.new" \
            && mv -f "$GUARD_ROOT/guard.sh.new" "$GUARD_ROOT/guard.sh" \
            && touch "$PENDING/guard.copied"
    fi
}
snapshot_code() {
    [ -d "$APP_DIR" ] || return 0
    [ -f "$PENDING/app.tar.gz" ] && return 0
    local kb
    kb="$(du -sk --exclude=.venv --exclude=data --exclude=logs "$APP_DIR" 2>/dev/null | awk '{print $1}')"
    if ! disk_ok_for $(( ${kb:-100000} * 2 + 50000 )); then
        meta_set code skipped-disk
        log "not enough free disk for a code snapshot - continuing without it"
        return 0
    fi
    if tar -czf "$PENDING/app.tar.gz.tmp" -C "$APP_DIR" \
            --exclude=./.venv --exclude=./data --exclude=./logs . 2>/dev/null \
       && tar -tzf "$PENDING/app.tar.gz.tmp" >/dev/null 2>&1; then
        mv -f "$PENDING/app.tar.gz.tmp" "$PENDING/app.tar.gz"
        meta_set code ok
        meta_set from_version "$(app_version)"
    else
        rm -f "$PENDING/app.tar.gz.tmp"
        meta_set code failed
        log "code snapshot failed - continuing without it"
    fi
}
snapshot_state() {
    [ -f "$PENDING/state.done" ] && return 0
    local list
    list="$(expand_tracked)"
    printf '%s\n' "$list" > "$PENDING/tracked.list"
    # the list of FILES present now: a rollback removes tracked files the new
    # version added (e.g. a new unit), but never ones that were already there
    ( cd "${ROOTFS:-/}" 2>/dev/null && printf '%s\n' "$list" | while IFS= read -r f; do
          [ -n "$f" ] && find "$f" -type f 2>/dev/null; done ) > "$PENDING/files.list"
    if [ -n "$list" ]; then
        ( cd "${ROOTFS:-/}" && printf '%s\n' "$list" | tr '\n' '\0' \
          | tar --null -T - -czf "$PENDING/etc.tar.gz" 2>/dev/null ) \
          || log "warning: configuration snapshot reported errors"
    fi
    # consistent database copy (WAL-safe); plain copy when sqlite3 is absent
    if [ -f "$DB_FILE" ]; then
        if command -v sqlite3 >/dev/null 2>&1 \
           && sqlite3 "$DB_FILE" ".backup '$PENDING/quota.db'" >/dev/null 2>&1; then :
        elif command -v python3 >/dev/null 2>&1 \
           && python3 - "$DB_FILE" "$PENDING/quota.db" >/dev/null 2>&1 <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()
PY
        then :
        else
            cp -f "$DB_FILE" "$PENDING/quota.db" 2>/dev/null || true
        fi
    fi
    ip addr show > "$PENDING/net-ip-addr.txt" 2>/dev/null || true
    ip route show > "$PENDING/net-ip-route.txt" 2>/dev/null || true
    nft list ruleset > "$PENDING/net-nft.txt" 2>/dev/null || true
    nmcli -t con show > "$PENDING/net-nmcli.txt" 2>/dev/null || true
    systemctl list-units --no-legend 'netrex*' 'quota-*' dnsmasq.service > "$PENDING/net-units.txt" 2>/dev/null || true
    if internet_ok; then meta_set had_internet yes; else meta_set had_internet no; fi
    local ppp=no
    ip link show ppp0 >/dev/null 2>&1 && ppp=yes
    meta_set ppp_up "$ppp"
    meta_set topology "$(cfg_topology)"
    [ -n "$(meta_get from_version)" ] || meta_set from_version "$(app_version)"
    meta_set state_at "$(now_iso)"
    touch "$PENDING/state.done"
}
arm_deadman() {
    # the safety net: if nothing ever commits or rolls back this update (the
    # package manager died halfway, the postinst never ran), the watch starts
    # by itself after DEADMAN_MIN minutes. Gone after a reboot - the boot
    # unit (install-unit) covers that case.
    touch "$PENDING/armed"
    command -v systemd-run >/dev/null 2>&1 || return 0
    systemctl stop netrex-update-deadman.timer >/dev/null 2>&1 || true
    systemd-run --quiet --unit=netrex-update-deadman --on-active="${DEADMAN_MIN}m" \
        --collect "$GUARD_ROOT/guard.sh" watch >/dev/null 2>&1 || true
}
cmd_snapshot() {
    local what="${1:-all}"
    snapshot_begin
    case "$what" in
        code)  snapshot_code ;;
        state) snapshot_state ;;
        *)     snapshot_code; snapshot_state ;;
    esac
    arm_deadman
    log "snapshot ($what) saved in $PENDING (from $(meta_get from_version), internet before: $(meta_get had_internet))"
    return 0
}

# --- result file -------------------------------------------------------------
# the version the update brought: after a rollback that is the one recorded
# before the code was put back
result_to() {
    local f; f="$(meta_get failed_version)"
    echo "${f:-$(app_version)}"
}
write_result() {  # status reason detail internet_after rollback_ok
    local status="$1" reason="$2" detail="$3" inet_after="${4:-}" rb="${5:-}"
    mkdir -p "$(dirname "$RESULT")"
    cat > "$RESULT.tmp" <<EOF
{"status":"$(json_str "$status")","from":"$(json_str "$(meta_get from_version)")","to":"$(json_str "$(result_to)")","reason":"$(json_str "$reason")","detail":"$(json_str "$detail")","had_internet_before":"$(json_str "$(meta_get had_internet)")","internet_after":"$(json_str "$inet_after")","rollback_ok":"$(json_str "$rb")","at":"$(now_iso)"}
EOF
    mv -f "$RESULT.tmp" "$RESULT"
}

# --- rollback ----------------------------------------------------------------
# put one tracked path back; echo "changed" when its content differed
restore_state() {
    [ -f "$PENDING/etc.tar.gz" ] || return 0
    local stage changed=0 f rel
    stage="$(mktemp -d "$GUARD_ROOT/restore.XXXXXX")" || return 0
    if ! tar -xzf "$PENDING/etc.tar.gz" -C "$stage" 2>/dev/null; then
        rm -rf "$stage"; log "configuration snapshot unreadable - not restoring it"; return 0
    fi
    # remove tracked FILES the new version added (not present in the snapshot)
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        case "$f" in etc/quota-gateway/*|etc/NetworkManager/system-connections/*) continue;; esac
        if ! grep -qxF "$f" "$PENDING/files.list" 2>/dev/null; then
            rm -f "${ROOTFS:-}/$f" && { log "removed file added by the update: /$f"; echo "$f" >> "$GUARD_ROOT/changed.list"; }
        fi
    done < <(expand_tracked | while IFS= read -r p; do
                 ( cd "${ROOTFS:-/}" && find "$p" -type f 2>/dev/null ); done)
    # copy back every saved file whose content differs
    while IFS= read -r rel; do
        [ -n "$rel" ] || continue
        f="${rel#./}"
        if ! cmp -s "$stage/$f" "${ROOTFS:-}/$f" 2>/dev/null; then
            mkdir -p "$(dirname "${ROOTFS:-}/$f")"
            cp -a "$stage/$f" "${ROOTFS:-}/$f" && { log "restored /$f"; echo "$f" >> "$GUARD_ROOT/changed.list"; }
        fi
    done < <(cd "$stage" && find . -type f)
    rm -rf "$stage"
    return 0
}
restore_code() {
    [ -f "$PENDING/app.tar.gz" ] || { log "no code snapshot - keeping the installed code"; return 1; }
    tar -tzf "$PENDING/app.tar.gz" >/dev/null 2>&1 || { log "code snapshot unreadable"; return 1; }
    local tmp="$APP_DIR.rollback.$$"
    rm -rf "$tmp"; mkdir -p "$tmp"
    tar -xzf "$PENDING/app.tar.gz" -C "$tmp" 2>/dev/null || { rm -rf "$tmp"; return 1; }
    find "$APP_DIR" -mindepth 1 -maxdepth 1 ! -name .venv ! -name data ! -name logs \
        ! -name .install-kind -exec rm -rf {} + 2>/dev/null
    ( cd "$tmp" && find . -mindepth 1 -maxdepth 1 -exec mv -f {} "$APP_DIR/" \; )
    rm -rf "$tmp"
    log "application code restored to v$(meta_get from_version)"
    return 0
}
changed() { grep -qE "$1" "$GUARD_ROOT/changed.list" 2>/dev/null; }

do_rollback() {  # $1 = reason code
    local reason="$1" had_inet code_ok=0
    had_inet="$(meta_get had_internet)"
    meta_set failed_version "$(app_version)"
    log "ROLLING BACK (reason: $reason)"
    : > "$GUARD_ROOT/changed.list"
    local s
    for s in $SERVICES; do systemctl stop "$s" >/dev/null 2>&1 || true; done
    restore_code && code_ok=1
    restore_state
    systemctl daemon-reload >/dev/null 2>&1 || true
    # network files: only touch the live network when the files really differed
    if changed 'etc/NetworkManager/system-connections|etc/network/interfaces.d'; then
        nmcli connection reload >/dev/null 2>&1 || true
    fi
    if changed 'etc/ppp/|quota-wan-ppp.service'; then
        systemctl restart quota-wan-ppp >/dev/null 2>&1 || true
    fi
    if changed 'etc/dnsmasq'; then
        systemctl restart dnsmasq >/dev/null 2>&1 || true
    fi
    if changed 'etc/nftables.conf|etc/sysctl.d'; then
        sysctl --system >/dev/null 2>&1 || true
    fi
    # the database is never swapped for a healthy one; only if it is damaged
    if [ -f "$PENDING/quota.db" ] && [ -f "$DB_FILE" ] && command -v python3 >/dev/null 2>&1; then
        if ! python3 - "$DB_FILE" >/dev/null 2>&1 <<'PY'
import sqlite3, sys
r = sqlite3.connect(sys.argv[1]).execute("PRAGMA integrity_check").fetchone()
sys.exit(0 if r and r[0] == "ok" else 1)
PY
        then
            cp -f "$DB_FILE" "$GUARD_ROOT/quota.db.damaged" 2>/dev/null || true
            cp -f "$PENDING/quota.db" "$DB_FILE" && log "database was damaged - restored the snapshot copy"
        fi
    fi
    for s in $SERVICES; do
        systemctl enable "$s" >/dev/null 2>&1 && break
    done
    systemctl start netrex >/dev/null 2>&1 || systemctl start quota-gateway >/dev/null 2>&1 || true
    local need=no; [ "$had_inet" = yes ] && need=yes
    local after
    if after="$(health_check "$need" "$SERVICE_WAIT")"; then
        write_result rolled_back "$reason" "restored v$(meta_get from_version)" yes yes
        log "rollback finished: gateway healthy again"
        return 0
    fi
    # still bad: try the saved database too (the new version may have migrated it)
    if [ -f "$PENDING/quota.db" ] && [ -f "$DB_FILE" ]; then
        cp -f "$DB_FILE" "$GUARD_ROOT/quota.db.after-update" 2>/dev/null || true
        for s in $SERVICES; do systemctl stop "$s" >/dev/null 2>&1 || true; done
        cp -f "$PENDING/quota.db" "$DB_FILE" && log "restored the database snapshot as a last resort"
        systemctl start netrex >/dev/null 2>&1 || systemctl start quota-gateway >/dev/null 2>&1 || true
        if after="$(health_check "$need" "$SERVICE_WAIT")"; then
            write_result rolled_back "$reason" "restored v$(meta_get from_version) and its database" yes yes
            return 0
        fi
    fi
    case "$after" in
        no-internet)
            # the app is fine again but the internet is not: not caused by the update
            write_result rolled_back "$reason" "gateway restored; internet still down after the rollback" no yes
            log "rollback done, internet still down (probably the ISP / router, not the update)"
            return 0 ;;
    esac
    write_result rollback_failed "$reason" "after rollback: $after" no no
    log "ROLLBACK FAILED ($after) - manual attention needed; snapshot kept in $PENDING"
    return 1
}

# --- watch -------------------------------------------------------------------
pkg_manager_busy() {
    pgrep -x 'dpkg|apt-get|apt|dnf|rpm|pacman' >/dev/null 2>&1
}
cmd_watch() {
    mkdir -p "$GUARD_ROOT"
    exec 9>"$GUARD_ROOT/lock"
    if command -v flock >/dev/null 2>&1 && ! flock -n 9; then
        log "another watch is already running"; return 0
    fi
    [ -f "$PENDING/armed" ] || { log "nothing pending"; return 0; }
    # let the package manager finish first (the postinst that started us is
    # still part of the transaction)
    local waited=0
    while pkg_manager_busy && [ "$waited" -lt "$PKG_WAIT" ]; do
        sleep "$POLL"; waited=$(( waited + POLL ))
    done
    # the postinst of the update may restart things: give it a moment
    local need=no
    [ "$(meta_get had_internet)" = yes ] && need=yes
    log "health check after the update (v$(meta_get from_version) -> v$(app_version), internet required: $need)"
    local reason
    if reason="$(health_check "$need" "$SERVICE_WAIT")"; then
        local from; from="$(meta_get from_version)"
        if [ -n "$from" ] && [ "$from" = "$(app_version)" ]; then
            # same version: the package manager stopped before replacing anything
            # (download/unpack error) - nothing to report, nothing to keep
            log "no version change and the gateway is healthy - dropping the pending snapshot"
            rm -rf "$PENDING"
            systemctl stop netrex-update-deadman.timer >/dev/null 2>&1 || true
            return 0
        fi
        write_result ok "" "update verified" yes ""
        rm -f "$PENDING/armed"
        rm -rf "$LASTGOOD"; mv "$PENDING" "$LASTGOOD" 2>/dev/null || rm -rf "$PENDING"
        systemctl stop netrex-update-deadman.timer >/dev/null 2>&1 || true
        log "update verified - v$(app_version) is healthy"
        return 0
    fi
    local rc=0
    do_rollback "$reason" || rc=$?
    rm -f "$PENDING/armed"
    systemctl stop netrex-update-deadman.timer >/dev/null 2>&1 || true
    return $rc
}
cmd_kick() {
    [ -f "$PENDING/armed" ] || return 0
    local g="$GUARD_ROOT/guard.sh"
    [ -x "$g" ] || g="$0"
    if command -v systemd-run >/dev/null 2>&1 && [ -d "$ROOTFS/run/systemd/system" ]; then
        systemctl stop netrex-update-watch.service >/dev/null 2>&1 || true
        systemd-run --quiet --unit=netrex-update-watch --collect "$g" watch >/dev/null 2>&1 && return 0
    fi
    ( setsid nohup "$g" watch >/dev/null 2>&1 & ) 2>/dev/null
    return 0
}
cmd_rollback() {
    [ -d "$PENDING" ] || { [ -d "$LASTGOOD" ] && PENDING="$LASTGOOD"; }
    [ -d "$PENDING" ] || { echo "no snapshot to roll back to" >&2; return 1; }
    do_rollback "${1:-manual}"
}
cmd_status() {
    [ -f "$RESULT" ] && cat "$RESULT" || echo '{"status":"none"}'
    [ -f "$PENDING/armed" ] && echo "pending: yes ($(meta_get from_version) -> $(app_version))" || echo "pending: no"
}
cmd_install_unit() {
    local unit="$ROOTFS/etc/systemd/system/netrex-update-guard.service"
    cat > "$unit" <<EOF
# Netrex: after a power cut / crash in the middle of an update, finish the
# safety check (or roll back) at boot. Does nothing when no update is pending.
[Unit]
Description=Netrex update safety check
ConditionPathExists=$PENDING/armed
After=network-online.target

[Service]
Type=oneshot
ExecStart=$GUARD_ROOT/guard.sh watch
TimeoutStartSec=3600

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl enable netrex-update-guard.service >/dev/null 2>&1 || true
    return 0
}

main() {
    local c="${1:-}"; shift || true
    case "$c" in
        snapshot)     cmd_snapshot "$@" ;;
        kick)         cmd_kick ;;
        watch)        cmd_watch ;;
        rollback)     cmd_rollback "$@" ;;
        status)       cmd_status ;;
        install-unit) cmd_install_unit ;;
        *) echo "usage: $0 snapshot [all|code|state] | kick | watch | rollback [reason] | status | install-unit" >&2; return 2 ;;
    esac
}
main "$@"

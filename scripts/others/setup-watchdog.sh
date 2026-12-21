#!/usr/bin/env bash

set -euo pipefail

info()  { printf '\n\033[1;34m==>\033[0m %s\n' "$1"; }
warn()  { printf '\033[1;33m!! \033[0m %s\n' "$1"; }
error() { printf '\033[1;31mXX \033[0m %s\n' "$1"; exit 1; }

# Everything lives in /opt/aiostreams: one folder for root and every user.
OPT_INSTALL_DIR="/opt/aiostreams"
INSTALL_DIR="$OPT_INSTALL_DIR"

# Installs made before October 2026 live in /root/aiostreams instead, and
# these scripts don't work with that layout. Stop rather than mistake the
# server for one without an install.
_old="$(getent passwd root 2>/dev/null | cut -d: -f6)/aiostreams"
if [[ -f "$_old/docker-compose.yml" && ! -L "$_old" && ! -f "$INSTALL_DIR/docker-compose.yml" ]]; then
    echo "This server's AIOStreams install is in $_old, from before October 2026."
    echo "These scripts only work with $INSTALL_DIR. Move it first:"
    echo "  https://github.com/alpinezx/easy-aiostreams/tree/migrate-to-opt"
    exit 1
fi
unset _old
VPN_ACTIVE_MARKER="$INSTALL_DIR/vpn-state/active"
STATE_DIR="$INSTALL_DIR/watchdog-state"
CONFIG_FILE="$STATE_DIR/config"
FAILCOUNT_FILE="$STATE_DIR/failcount"
ALERTSTATE_FILE="$STATE_DIR/alert-state"
LASTCHECK_FILE="$STATE_DIR/last-check"
EVENTS_FILE="$STATE_DIR/events"     # what happened, newest last: "epoch|kind|text"
TALLY_FILE="$STATE_DIR/tally"       # checks per day: "YYYY-MM-DD passed failed"
ALIVE_FILE="$STATE_DIR/last-alive"  # when the last check ran
SHUTDOWN_FILE="$STATE_DIR/shutdown-at"  # written as the server shuts down cleanly
BOOT_ID_FILE="$STATE_DIR/boot-reported" # the kernel's boot ID once that boot is reported
PLANNED_FILE="$STATE_DIR/planned-restart" # setup-maintenance.sh's scheduled reboot, just before it restarts
OPTIONS_FILE="$STATE_DIR/options"   # extra alerts: "updates=on", "reboots=on", "scripts=on", "backups=on", "security=on", "weekly=on",
                                    # "metadata=on" (AIOMetadata releases), "manager=on" and "mediaflow=on" (theirs),
                                    # "caddy=on" and "cloudflared=on" (their releases), and the
                                    # check-in's "weekly_day=7" (1 Mon .. 7 Sun), "weekly_time=10:15"
                                    # (older copies saved "weekly_hour=10", still read as 10:00)
SCRIPT_COPY="$STATE_DIR/watchdog.sh"
SERVICE_FILE="/etc/systemd/system/aiostreams-watchdog.service"
TIMER_FILE="/etc/systemd/system/aiostreams-watchdog.timer"
BOOT_SERVICE_FILE="/etc/systemd/system/aiostreams-watchdog-boot.service"

FAIL_THRESHOLD=2        # consecutive failed checks before an alert fires
DISK_WARN_PCT=90        # disk alert at this % used, all-clear once below DISK_CLEAR_PCT
DISK_CLEAR_PCT=85
CERT_WARN_DAYS=10       # Caddy renews well before this (30 days left on a 90-day
                        # certificate, about 15 on a 45-day one), so fewer days
                        # left means renewal has been failing
CHECK_INTERVAL="2min"   # how often the timer runs (display string)
                         # (2 fails x 2min = ~4min worst-case detection lag)
CHECK_INTERVAL_MIN="2"  # same interval, as a bare number of minutes —
                         # feeds the systemd OnCalendar=*:0/N pattern.
                         # Keep this in sync with CHECK_INTERVAL above.

# `docker exec` on a missing container fails too, so this also naturally
# catches gluetun being gone entirely (crashed, force-removed).

STOPPED_MARKER="$INSTALL_DIR/aiostreams-stopped-on-purpose"
MEDIAFLOW_STATE_DIR="$INSTALL_DIR/mediaflow-state"
MEDIAFLOW_STOPPED_MARKER="$MEDIAFLOW_STATE_DIR/stopped-on-purpose"
AIOMETADATA_STATE_DIR="$INSTALL_DIR/aiometadata-state"
AIOMETADATA_STOPPED_MARKER="$AIOMETADATA_STATE_DIR/stopped-on-purpose"
AIOMANAGER_STATE_DIR="$INSTALL_DIR/aiomanager-state"
AIOMANAGER_STOPPED_MARKER="$AIOMANAGER_STATE_DIR/stopped-on-purpose"

vpn_mode_on() {
    [[ "$(cat "$VPN_ACTIVE_MARKER" 2>/dev/null)" == "vpn" ]]
}

mediaflow_configured() {
    [[ -f "$MEDIAFLOW_STATE_DIR/config" ]]
}

aiometadata_configured() {
    [[ -f "$AIOMETADATA_STATE_DIR/config" ]]
}

aiomanager_configured() {
    [[ -f "$AIOMANAGER_STATE_DIR/config" ]]
}

# Hosting through a Cloudflare Tunnel (setup-tunnel.sh): visitors come in through
# cloudflared, Cloudflare holds the certificates and nothing listens on port 443
tunnel_on() {
    [[ -s "$INSTALL_DIR/tunnel-state/token.env" ]]
}

check_gluetun_tunnel() {
    docker exec gluetun wget -qO- --timeout=5 http://127.0.0.1:9999 >/dev/null 2>&1
}

# gluetun started under 2 minutes ago by someone (VPN switched on, a restart,
# a new config), not by Docker after a crash: its tunnel takes up to a minute
# to come up. A crash restart counts in RestartCount, so one that keeps
# crashing is still checked.
gluetun_just_started() {
    local info started
    info=$(docker inspect -f '{{.RestartCount}} {{.State.StartedAt}}' gluetun 2>/dev/null) || return 1
    [[ "${info%% *}" == "0" ]] || return 1
    started=$(date -d "${info#* }" +%s 2>/dev/null) || return 1
    (( $(date +%s) - started < 120 ))
}

# Asks from INSIDE gluetun, not from aiostreams itself. That catches two
# things a plain "is the container running" check misses:
#   - aiostreams crashed (in VPN mode it's restart: "no", so nothing
#     brings it back on its own)
#   - gluetun's container restarted and got a fresh network namespace,
#     leaving aiostreams "running" but stranded in the old dead one, so
#     Caddy can't reach it and it has no internet
# Any HTTP answer at all (even a 401/404) means aiostreams is listening in
# gluetun's current namespace. Anything else counts as down, including a
# docker exec that fails in a way not seen before (gluetun gone, wget
# missing): alerts need two failed checks in a row, so a one-off blip
# doesn't page.
check_aiostreams_reachable() {
    local out
    out=$(docker exec gluetun wget -q -O /dev/null -T 5 http://127.0.0.1:3000/ 2>&1) && return 0
    grep -qiE "server returned error|HTTP/[0-9.]+ [0-9]{3}" <<< "$out"
}

aiostreams_running() {
    [[ "$(docker inspect -f '{{.State.Running}}' aiostreams 2>/dev/null)" == "true" ]]
}

# The main site, the first one in the Caddyfile (the add-ons live in caddy.d/).
# A real domain has a dot, which skips the Cloudflare Tunnel's settings block
# ("servers {") when there is one.
site_domain() {
    awk 'NF && $1 !~ /^#/ && $2 == "{" && $1 ~ /\./ {print $1; exit}' "$INSTALL_DIR/Caddyfile" 2>/dev/null || true
}

# Loads the site the way a visitor would, HTTPS and certificate included, but
# through this server's own port 443 (--resolve) rather than DNS, so a DNS
# hiccup elsewhere or a cloud that can't reach its own public IP doesn't
# count as the site being down. Any answer below 500 means it's up (AIOStreams
# answers / with a page or a redirect).
# A connection that fails outright is tried once more after 5 seconds: a
# check landing in the moment Caddy restarts fails mid-handshake, which would
# otherwise be logged as a bad certificate. A timeout has waited long enough.
check_site() {
    local domain
    domain=$(site_domain)
    [[ -n "$domain" ]] || return 0
    if tunnel_on && ! tunnel_ready; then
        fail "Site is down" "The Cloudflare Tunnel isn't connected." "$(fix_logs cloudflared)"
        return 1
    fi
    check_site_at "$domain" AIOStreams aiostreams "$(fix_restart aiostreams)"
}

# fail <title> <what happened> <what to do>: the alert's title and its two lines
fail() {
    FAIL_TITLE=$1 FAIL_REASON=$2 FAIL_FIX=$3
}

# The alert's second line, what to do. With the control panel its Open panel
# button goes to the right page, so a few words do; without it, the command.
# Restarting may not be the whole fix (something made it stop), so it always
# points at the logs too.
# fix_restart <container whose logs say why>
fix_restart() {
    if [[ -n "$(panel_domain)" ]]; then echo "Restart the stack or check the logs."
    else echo "Restart the stack: sudo bash setup-aiostreams.sh, option 4. Logs: sudo docker logs $1"
    fi
}

# fix_logs <container>...: "Check Caddy's and AIOStreams' logs."
fix_logs() {
    local c n names=() cmds=()
    for c in "$@"; do
        case "$c" in
            caddy) n=Caddy ;;
            aiostreams) n=AIOStreams ;;
            aiometadata) n=AIOMetadata ;;
            aiomanager) n=AIOManager ;;
            mediaflow-proxy-light) n=MediaFlow ;;
            *) n=$c ;;
        esac
        [[ "$n" == *s ]] && names+=("$n'") || names+=("$n's")
        cmds+=("sudo docker logs $c")
    done
    if [[ -z "$(panel_domain)" ]]; then
        local IFS=, j
        j="${cmds[*]}"
        echo "Check: ${j//,/, }"
        return 0
    fi
    if (( ${#names[@]} == 1 )); then echo "Check ${names[0]} logs."
    else echo "Check ${names[0]} and ${names[1]} logs."
    fi
}

# fix_start <script> <container>: how to start an add-on that has stopped
fix_start() {
    if [[ -n "$(panel_domain)" ]]; then echo "Start it again or check the logs."
    else echo "Start it: sudo bash $1, option 2. Logs: sudo docker logs $2"
    fi
}

# An add-on's own address (the first site in its caddy.d file), loaded the
# same way as the main site. Its health check has already passed by then, so
# a failure here is Caddy's side: its site block or its certificate.
# Args: caddy.d file, name, container.
check_addon_site() {
    local domain
    domain=$(awk 'NF && $1 !~ /^#/ && $2 == "{" && $1 ~ /\./ {print $1; exit}' "$INSTALL_DIR/caddy.d/$1" 2>/dev/null || true)
    [[ -n "$domain" ]] || return 0
    check_site_at "$domain" "$2" "$3" "$(fix_logs "$3")"
}

# Through a Cloudflare Tunnel cloudflared is the only way in. Asked once per
# check, before any site.
tunnel_ready() {
    docker exec cloudflared cloudflared tunnel --metrics localhost:20241 ready >/dev/null 2>&1 && return 0
    sleep 5
    docker exec cloudflared cloudflared tunnel --metrics localhost:20241 ready >/dev/null 2>&1
}

# check_site_at <domain> <name> <container> <fix when it's down behind Caddy>
# Directly: HTTPS on this server's port 443. Through a Cloudflare Tunnel: plain
# HTTP from Caddy, over Docker's network as cloudflared asks it.
check_site_at() {
    local domain="$1" name="$2" ctr="$3" fix="$4" ip code rc=0 site="Site is down"
    [[ "$ctr" == aiostreams ]] || site="$name is down"
    if tunnel_on; then
        ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' caddy 2>/dev/null | awk '{print $1}')
        if [[ -z "$ip" ]]; then
            fail "Caddy is down" "Caddy has stopped, so $domain is offline." "$(fix_restart caddy)"
            return 1
        fi
        code=$(curl -s -o /dev/null -w '%{http_code}' -m 15 --resolve "$domain:80:$ip" "http://$domain/") || rc=$?
        case "$rc" in
            0) ;;
            28) fail "$site" "$domain didn't answer within 15 seconds." "$(fix_logs caddy "$ctr")"; return 1 ;;
            *) fail "Caddy is down" "Caddy isn't answering for $domain (error $rc)." "$(fix_restart caddy)"; return 1 ;;
        esac
    else
        code=$(curl -s -o /dev/null -w '%{http_code}' -m 15 --resolve "$domain:443:127.0.0.1" "https://$domain/") || rc=$?
        if [[ $rc -ne 0 && $rc -ne 28 ]]; then
            sleep 5
            rc=0
            code=$(curl -s -o /dev/null -w '%{http_code}' -m 15 --resolve "$domain:443:127.0.0.1" "https://$domain/") || rc=$?
        fi
        case "$rc" in
            0) ;;
            7) fail "Caddy is down" "Nothing is answering on port 443, so $domain is offline." "$(fix_restart caddy)"; return 1 ;;
            28) fail "$site" "$domain didn't answer within 15 seconds." "$(fix_logs caddy "$ctr")"; return 1 ;;
            35|51|58|60) fail "Certificate invalid" "$domain's certificate isn't valid." "$(fix_logs caddy)"; return 1 ;;
            *) fail "$site" "$domain couldn't be loaded (error $rc)." "$(fix_logs caddy)"; return 1 ;;
        esac
    fi
    case "$code" in
        502|503|504) fail "$name is down" "$domain is up, but $name isn't answering behind it." "$fix"; return 1 ;;
        5??) fail "$name is down" "$domain returned a server error (HTTP $code)." "$(fix_logs "$ctr")"; return 1 ;;
    esac
    return 0
}

# MediaFlow Proxy Light has no published port, so the health check goes
# through the caddy container (same aios_shared network, and its image has
# wget). Caddy being down is checked first, since that takes out the
# public MediaFlow URL and the main site together.
check_mediaflow() {
    if [[ -f "$MEDIAFLOW_STOPPED_MARKER" ]]; then
        if [[ "$(docker inspect -f '{{.State.Running}}' mediaflow-proxy-light 2>/dev/null)" == "true" ]]; then
            rm -f "$MEDIAFLOW_STOPPED_MARKER"
        else
            return 0
        fi
    fi
    if [[ "$(docker inspect -f '{{.State.Running}}' caddy 2>/dev/null)" != "true" ]]; then
        fail "Caddy is down" "Caddy has stopped, so the main site and MediaFlow are offline." "$(fix_restart caddy)"
        return 1
    fi
    if [[ "$(docker inspect -f '{{.State.Running}}' mediaflow-proxy-light 2>/dev/null)" != "true" ]]; then
        fail "MediaFlow is down" "MediaFlow has stopped." "$(fix_start setup-mediaflow.sh mediaflow-proxy-light)"
        return 1
    fi
    if ! docker exec caddy wget -q -O /dev/null -T 5 http://mediaflow-proxy-light:8888/health >/dev/null 2>&1; then
        fail "MediaFlow is down" "MediaFlow is running but not responding." "$(fix_logs mediaflow-proxy-light)"
        return 1
    fi
    check_addon_site 50-mediaflow.caddy MediaFlow mediaflow-proxy-light
}

# AIOMetadata the same way: no published port, so its own health check
# (/health/live, what its image's HEALTHCHECK uses) goes through caddy, which
# serves its subdomain. Stopped on purpose (its Stop) isn't a failure.
check_aiometadata() {
    if [[ -f "$AIOMETADATA_STOPPED_MARKER" ]]; then
        if [[ "$(docker inspect -f '{{.State.Running}}' aiometadata 2>/dev/null)" == "true" ]]; then
            rm -f "$AIOMETADATA_STOPPED_MARKER"
        else
            return 0
        fi
    fi
    if [[ "$(docker inspect -f '{{.State.Running}}' caddy 2>/dev/null)" != "true" ]]; then
        fail "Caddy is down" "Caddy has stopped, so the main site and AIOMetadata are offline." "$(fix_restart caddy)"
        return 1
    fi
    if [[ "$(docker inspect -f '{{.State.Running}}' aiometadata 2>/dev/null)" != "true" ]]; then
        fail "AIOMetadata is down" "AIOMetadata has stopped." "$(fix_start setup-aiometadata.sh aiometadata)"
        return 1
    fi
    if ! docker exec caddy wget -q -O /dev/null -T 5 http://aiometadata:3232/health/live >/dev/null 2>&1; then
        fail "AIOMetadata is down" "AIOMetadata is running but not responding." "$(fix_logs aiometadata)"
        return 1
    fi
    check_addon_site 55-aiometadata.caddy AIOMetadata aiometadata
}

# AIOManager too: /api/health, what its own health check asks, which also
# fails when its database isn't healthy.
check_aiomanager() {
    if [[ -f "$AIOMANAGER_STOPPED_MARKER" ]]; then
        if [[ "$(docker inspect -f '{{.State.Running}}' aiomanager 2>/dev/null)" == "true" ]]; then
            rm -f "$AIOMANAGER_STOPPED_MARKER"
        else
            return 0
        fi
    fi
    if [[ "$(docker inspect -f '{{.State.Running}}' caddy 2>/dev/null)" != "true" ]]; then
        fail "Caddy is down" "Caddy has stopped, so the main site and AIOManager are offline." "$(fix_restart caddy)"
        return 1
    fi
    if [[ "$(docker inspect -f '{{.State.Running}}' aiomanager 2>/dev/null)" != "true" ]]; then
        fail "AIOManager is down" "AIOManager has stopped." "$(fix_start setup-aiomanager.sh aiomanager)"
        return 1
    fi
    if ! docker exec caddy wget -q -O /dev/null -T 5 http://aiomanager:1610/api/health >/dev/null 2>&1; then
        fail "AIOManager is down" "AIOManager is running but not responding." "$(fix_logs aiomanager)"
        return 1
    fi
    check_addon_site 56-aiomanager.caddy AIOManager aiomanager
}

# Sets FAIL_TITLE, FAIL_REASON and FAIL_FIX on failure, for the alert (fail). The site is checked in
# every mode; the VPN checks only in VPN mode, the add-ons only if they're
# set up.
run_checks() {
    fail "" "" ""
    if vpn_mode_on && ! check_gluetun_tunnel; then
        fail "VPN is down" "The VPN tunnel isn't working." "$(fix_logs gluetun)"
        return 1
    fi

    # "Stop AIOStreams" in setup-aiostreams.sh leaves this marker. Honor it
    # only while aiostreams is actually stopped; once anything starts it
    # again, the marker is stale, so clear it and go back to checking.
    local aio_paused=0
    if [[ -f "$STOPPED_MARKER" ]]; then
        if aiostreams_running; then
            rm -f "$STOPPED_MARKER"
        else
            aio_paused=1
        fi
    fi

    if (( ! aio_paused )); then
        if vpn_mode_on; then
            if ! aiostreams_running; then
                # In VPN mode nothing restarts it by itself
                fail "AIOStreams is down" "AIOStreams has stopped." "$(fix_restart aiostreams)"
                return 1
            fi
            if ! check_aiostreams_reachable; then
                # Usually stranded in a dead network after gluetun restarted
                fail "AIOStreams is down" "AIOStreams can't be reached through the VPN." "$(fix_restart aiostreams)"
                return 1
            fi
        fi
        check_site || return 1
    fi
    if mediaflow_configured; then
        check_mediaflow || return 1
    fi
    if aiometadata_configured; then
        check_aiometadata || return 1
    fi
    if aiomanager_configured; then
        check_aiomanager || return 1
    fi
    return 0
}

# A short record for "did anything happen overnight?" (the control panel's
# Phone alerts page reads it). Kinds: fail, alert, recovered, start, stop,
# test, topic, reboot, disk, cert, update, scripts, backup, security, weekly. Never holds the topic itself. Keeps the last 200.
log_event() {
    mkdir -p "$STATE_DIR"
    (
        state_lock
        printf '%s|%s|%s\n' "$(date +%s)" "$1" "${2//$'\n'/ }" >> "$EVENTS_FILE"
        if (( $(wc -l < "$EVENTS_FILE") > 220 )); then
            local tmp
            tmp=$(mktemp "$EVENTS_FILE.XXXXXX") || exit 0
            tail -n 200 "$EVENTS_FILE" > "$tmp" && cat "$tmp" > "$EVENTS_FILE"
            rm -f "$tmp"
        fi
    ) 9>>"$STATE_DIR/state.lock"
    return 0
}

# Run inside ( ... ) 9>>"$STATE_DIR/state.lock": waits up to 10 s for the
# lock the control panel also takes when it edits the events or options
# file, so a check and a click on the panel never overwrite each other.
state_lock() {
    flock -w 10 9 2>/dev/null || true
}

# One line per day with how many checks passed and failed. Keeps 14 days.
tally_check() {
    local today passed=0 failed=0 d p f
    today=$(date +%F)
    if [[ -f "$TALLY_FILE" ]] && read -r d p f < <(tail -n 1 "$TALLY_FILE") && [[ "$d" == "$today" ]]; then
        passed=$p failed=$f
        sed -i '$d' "$TALLY_FILE"
    fi
    if [[ "$1" == ok ]]; then passed=$((passed + 1)); else failed=$((failed + 1)); fi
    echo "$today $passed $failed" >> "$TALLY_FILE"
    if (( $(wc -l < "$TALLY_FILE") > 14 )); then
        tail -n 14 "$TALLY_FILE" > "$TALLY_FILE.tmp" && mv "$TALLY_FILE.tmp" "$TALLY_FILE"
    fi
    return 0
}

# Disk space and the certificate are warnings, not outages: one alert when
# one goes wrong and one when it's fine again, kept in <name>-state.
# Args: name, now (bad|ok), then for each way: title, message, event text.
flag_change() {
    local f="$STATE_DIR/$1-state" was title msg event prio tags page=alerts
    was=$(cat "$f" 2>/dev/null || echo ok)
    [[ "$was" == "$2" ]] && return 0
    echo "$2" > "$f"
    if [[ "$2" == bad ]]; then title=$3 msg=$4 event=$5 prio=4 tags=warning
    else title=$6 msg=$7 event=$8 prio=2 tags=white_check_mark
    fi
    local what=alert sent="Alert sent."
    [[ "$2" == ok ]] && what=all-clear sent="All-clear sent."
    # Disk space: Maintenance, where Free up space is
    [[ "$1" == disk ]] && page=maint
    if send_ntfy "$msg" "$title" "$prio" "$tags" "$page"; then
        log_event "$1" "$event $sent"
    else
        log_event "$1" "$event The $what couldn't be sent (ntfy.sh unreachable)."
    fi
    return 0
}

check_disk() {
    local pct avail free was now
    read -r pct avail < <(df -P -B1 "$INSTALL_DIR" 2>/dev/null | awk 'NR == 2 {sub("%", "", $5); print $5, $4}') || return 0
    [[ "$pct" =~ ^[0-9]+$ && "$avail" =~ ^[0-9]+$ ]] || return 0
    free=$(numfmt --to=iec --suffix=B "$avail" 2>/dev/null || echo "$avail bytes")
    was=$(cat "$STATE_DIR/disk-state" 2>/dev/null || echo ok)
    if (( pct >= DISK_WARN_PCT )); then now=bad
    elif (( pct < DISK_CLEAR_PCT )); then now=ok
    else now=$was
    fi
    flag_change disk "$now" \
        "Disk nearly full" \
        "The server's disk is ${pct}% full (${free} free)."$'\n'"See what's using it: sudo docker system df" \
        "Disk ${pct}% full, ${free} free." \
        "Disk space is fine again" \
        "${pct}% used, ${free} free." \
        "Disk back to ${pct}% used, ${free} free."
}

# Every 6 hours is plenty: Caddy renews weeks ahead. Asks this server's own
# port 443, like the site check. A certificate that's already broken is the
# site check's job.
# Every site Caddy serves, main domain first: the Caddyfile's, then each
# add-on's caddy.d site (MediaFlow, AIOMetadata, the control panel and any
# other). Each has a certificate of its own. Site lines are a hostname then
# "{"; inner blocks ("handle @x {") have no dot in their first word.
site_domains() {
    awk 'NF && $1 !~ /^#/ && $2 == "{" && $1 ~ /\./ && $1 ~ /^[A-Za-z0-9.-]+$/ {print tolower($1)}' \
        "$INSTALL_DIR/Caddyfile" "$INSTALL_DIR"/caddy.d/*.caddy 2>/dev/null | awk '!seen[$0]++' || true
}

# Every 6 hours, each site's certificate on this server's port 443. Each site
# alerts once each way on its own (cert-hosts/<site> holds its state), so a
# second one going bad still alerts while the first is. cert-state stays
# "bad" while any is, for status and the control panel. A site that can't be
# asked keeps the state it had.
check_cert() {
    local stamp="$STATE_DIR/cert-checked" dir="$STATE_DIR/cert-hosts" domain end days state was f any=0 sites=()
    # Through a Cloudflare Tunnel, Cloudflare holds and renews the certificates
    if tunnel_on; then
        rm -rf "$dir"
        echo ok > "$STATE_DIR/cert-state"
        return 0
    fi
    if [[ -f "$stamp" ]] && (( $(date +%s) - $(stat -c %Y "$stamp") < 21600 )); then return 0; fi
    touch "$stamp"
    mkdir -p "$dir"
    while IFS= read -r domain; do
        [[ -n "$domain" ]] || continue
        sites+=("$domain")
        # An older watchdog kept one state for the main domain: carry it over, so no repeat alert
        if [[ ! -f "$dir/$domain" && ${#sites[@]} -eq 1 && -f "$STATE_DIR/cert-state" ]]; then
            cp "$STATE_DIR/cert-state" "$dir/$domain"
        fi
        was=$(cat "$dir/$domain" 2>/dev/null || echo ok)
        end=$(echo | timeout 10 openssl s_client -connect 127.0.0.1:443 -servername "$domain" 2>/dev/null \
            | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2) || true
        if [[ -z "$end" ]]; then
            [[ "$was" == bad ]] && any=1
            continue
        fi
        days=$(( ( $(date -d "$end" +%s) - $(date +%s) ) / 86400 ))
        state=$( (( days < CERT_WARN_DAYS )) && echo bad || echo ok)
        [[ "$state" == bad ]] && any=1
        [[ "$state" == "$was" ]] && continue
        echo "$state" > "$dir/$domain"
        if [[ "$state" == bad ]]; then
            if send_ntfy "$domain expires in $days days and hasn't renewed."$'\n'"$(fix_logs caddy)" \
                "Certificate not renewing" 4 warning; then
                log_event cert "The certificate for $domain runs out in $days days and hasn't been renewed. Alert sent."
            else
                log_event cert "The certificate for $domain runs out in $days days and hasn't been renewed. The alert couldn't be sent (ntfy.sh unreachable)."
            fi
        else
            if send_ntfy "$domain renewed, $days days left." "Certificate renewed" 2 white_check_mark; then
                log_event cert "Certificate for $domain renewed, $days days left. All-clear sent."
            else
                log_event cert "Certificate for $domain renewed, $days days left. The all-clear couldn't be sent (ntfy.sh unreachable)."
            fi
        fi
    done < <(site_domains)
    # Forget sites no longer served (an add-on uninstalled or moved)
    for f in "$dir"/*; do
        [[ -e "$f" ]] || continue
        [[ " ${sites[*]} " == *" ${f##*/} "* ]] || rm -f "$f"
    done
    if (( any )); then echo bad; else echo ok; fi > "$STATE_DIR/cert-state"
    return 0
}

# The control panel's address, if it's installed, for the alert's
# "Open panel" button (to the page each alert names, Phone alerts by default).
panel_domain() {
    awk 'NF && $1 !~ /^#/ && $2 == "{" {print $1; exit}' "$INSTALL_DIR/caddy.d/60-ui.caddy" 2>/dev/null || true
}

# send_ntfy <message> [title] [priority 1-5] [tags] [panel page, default alerts]
# The tags are ntfy's emoji names, shown before the title. Priority 5 makes
# the phone sound even on silent-ish settings, 2 arrives quietly.
# Saves one setting in the options file (the panel writes the same lines)
set_option() {
    local k=$1 v=$2
    [[ "$v" =~ ^[0-9]+$ ]] && v=$((10#$v))     # "07" -> 7: bash would read 07 as octal, and 08 not at all
    if [[ "$k" == weekly_hour ]]; then k=weekly_time; v=$(printf '%02d:00' "$v"); fi
    if [[ "$k" == weekly_time ]]; then v=$(printf '%02d:%02d' "$((10#${v%%:*}))" "$((10#${v##*:}))"); fi
    mkdir -p "$STATE_DIR"
    # a new time replaces an older copy's weekly_hour; anything else leaves it be
    local drop="^$k="
    [[ "$k" == weekly_time ]] && drop="^(weekly_time|weekly_hour)="
    (
        state_lock
        tmp=$(mktemp "$OPTIONS_FILE.XXXXXX") || exit 1
        { grep -v -E "$drop" "$OPTIONS_FILE" 2>/dev/null || true; echo "$k=$v"; } > "$tmp" \
            && cat "$tmp" > "$OPTIONS_FILE"
        s=$?; rm -f "$tmp"; exit "$s"
    ) 9>>"$STATE_DIR/state.lock" || { echo "Couldn't save $k." >&2; return 1; }
    echo "$k is now $v."
}

option_on() {
    grep -qx "$1=on" "$OPTIONS_FILE" 2>/dev/null
}

# Restart alerts are off for new setups (do_configure saves reboots=off). A
# watchdog set up before the switch existed has no line at all, and keeps
# the alerts it already sent.
reboots_on() {
    ! grep -qx "reboots=off" "$OPTIONS_FILE" 2>/dev/null
}

# The AIOStreams channel this server follows, from its image tag: stable
# (latest), nightly, or nothing for a pinned version
aio_channel() {
    case "$(grep -oP '^\s*image:\s*viren070/aiostreams:\K\S+' "$INSTALL_DIR/docker-compose.yml" 2>/dev/null | head -n 1)" in
        latest) echo stable ;;
        nightly) echo nightly ;;
    esac
}

# Optional, off until switched on (the control panel's Phone alerts page, or
# set-option). Follows the server's channel: one alert per stable release, or
# per nightly build on nightly (those come out daily or more, which nightly
# users opt into). Asks GitHub every 6 hours, so at most 4 a day.
check_updates() {
    option_on updates || return 0
    local stamp="$STATE_DIR/update-checked" latest running node channel what
    if [[ -f "$stamp" ]] && (( $(date +%s) - $(stat -c %Y "$stamp") < 21600 )); then return 0; fi
    touch "$stamp"
    channel=$(aio_channel)
    [[ -n "$channel" ]] || return 0
    # The image is distroless: node is at /nodejs/bin/node (plain node on older images)
    if [[ "$channel" == stable ]]; then
        latest=$(curl -fsS -m 15 https://api.github.com/repos/viren070/aiostreams/releases/latest 2>/dev/null \
            | grep -oP '"tag_name":\s*"\Kv[0-9]+\.[0-9]+\.[0-9]+(?=")' | head -n 1) || true
        [[ -n "$latest" ]] || return 0
        for node in /nodejs/bin/node node; do
            running=$(docker exec aiostreams "$node" -p "require('/app/package.json').version" 2>/dev/null) && break
        done
        [[ "$running" =~ ^[0-9]+\.[0-9]+\.[0-9]+ ]] || return 0
        running="v$running"
        [[ "$running" == "$latest" ]] && return 0
        [[ "$(printf '%s\n%s\n' "$running" "$latest" | sort -V | tail -n 1)" == "$latest" ]] || return 0
        what="AIOStreams $latest is out"
    else
        # Nightly tags are timestamps (2026.10.18.1200-nightly), so text order is time order
        latest=$(curl -fsS -m 15 "https://api.github.com/repos/viren070/aiostreams/releases?per_page=30" 2>/dev/null \
            | grep -oP '"tag_name":\s*"\K[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]{4}-nightly(?=")' | sort | tail -n 1) || true
        [[ -n "$latest" ]] || return 0
        for node in /nodejs/bin/node node; do
            running=$(docker exec aiostreams "$node" -p "require('/app/resources/metadata.json').tag" 2>/dev/null) && break
        done
        [[ "$running" =~ ^[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]{4}-nightly$ ]] || return 0
        [[ "$latest" > "$running" ]] || return 0
        what="AIOStreams nightly $latest is out"
    fi
    [[ "$(cat "$STATE_DIR/update-notified" 2>/dev/null)" == "$latest" ]] && return 0
    echo "$latest" > "$STATE_DIR/update-notified"
    if send_ntfy "$what; this server runs $running.$(update_how setup-aiostreams.sh 5)" \
        "AIOStreams update" 3 package overview; then
        log_event update "$what (this server runs $running). Alert sent."
    else
        log_event update "$what (this server runs $running). The alert couldn't be sent (ntfy.sh unreachable)."
    fi
    return 0
}

# Optional, off until switched on, and only once AIOMetadata is installed. Its
# releases come up to twice a day, so this sends at most one alert a day,
# naming the newest. Asks GitHub every 6 hours, like AIOStreams' release alert.
check_metadata_updates() {
    option_on metadata || return 0
    aiometadata_configured || return 0
    local stamp="$STATE_DIR/metadata-checked" latest running
    if [[ -f "$stamp" ]] && (( $(date +%s) - $(stat -c %Y "$stamp") < 21600 )); then return 0; fi
    touch "$stamp"
    [[ "$(cat "$STATE_DIR/metadata-notified-day" 2>/dev/null)" == "$(date +%F)" ]] && return 0
    latest=$(curl -fsS -m 15 https://api.github.com/repos/cedya77/aiometadata/releases/latest 2>/dev/null \
        | grep -oP '"tag_name":\s*"\Kv[0-9]+\.[0-9]+\.[0-9]+(?=")' | head -n 1) || true
    [[ -n "$latest" ]] || return 0
    # The running image's tag; the pinned release in its settings if it's stopped
    running=$(docker inspect -f '{{.Config.Image}}' aiometadata 2>/dev/null | grep -oP ':\K[0-9]+\.[0-9]+\.[0-9]+$') || true
    [[ -n "$running" ]] || running=$(grep -oP "^AIOM_VERSION=['\"]?\K[0-9]+\.[0-9]+\.[0-9]+" "$AIOMETADATA_STATE_DIR/config" 2>/dev/null) || true
    [[ -n "$running" ]] || return 0
    running="v$running"
    [[ "$running" == "$latest" ]] && return 0
    [[ "$(printf '%s\n%s\n' "$running" "$latest" | sort -V | tail -n 1)" == "$latest" ]] || return 0
    [[ "$(cat "$STATE_DIR/metadata-notified" 2>/dev/null)" == "$latest" ]] && return 0
    echo "$latest" > "$STATE_DIR/metadata-notified"
    date +%F > "$STATE_DIR/metadata-notified-day"
    if send_ntfy "AIOMetadata $latest is out; this server runs $running.$(update_how setup-aiometadata.sh 7)" \
        "AIOMetadata update" 3 package overview; then
        log_event update "AIOMetadata $latest is out (this server runs $running). Alert sent."
    else
        log_event update "AIOMetadata $latest is out (this server runs $running). The alert couldn't be sent (ntfy.sh unreachable)."
    fi
    return 0
}

# The same for AIOManager, once it's installed. Its releases are months apart,
# so one alert per release is plenty. Asks GitHub every 6 hours too.
check_manager_updates() {
    option_on manager || return 0
    aiomanager_configured || return 0
    local stamp="$STATE_DIR/manager-checked" latest running
    if [[ -f "$stamp" ]] && (( $(date +%s) - $(stat -c %Y "$stamp") < 21600 )); then return 0; fi
    touch "$stamp"
    # Build releases (v1.8.5+build.2) have no image of their own, so the tag must be plain
    latest=$(curl -fsS -m 15 https://api.github.com/repos/sonicx161/aiomanager/releases/latest 2>/dev/null \
        | grep -oP '"tag_name":\s*"\Kv[0-9]+\.[0-9]+\.[0-9]+(?=")' | head -n 1) || true
    [[ -n "$latest" ]] || return 0
    # The running image's tag; the pinned release in its settings if it's stopped
    running=$(docker inspect -f '{{.Config.Image}}' aiomanager 2>/dev/null | grep -oP ':\K[0-9]+\.[0-9]+\.[0-9]+$') || true
    [[ -n "$running" ]] || running=$(grep -oP "^AIOMAN_VERSION=['\"]?\K[0-9]+\.[0-9]+\.[0-9]+" "$AIOMANAGER_STATE_DIR/config" 2>/dev/null) || true
    [[ -n "$running" ]] || return 0
    running="v$running"
    [[ "$running" == "$latest" ]] && return 0
    [[ "$(printf '%s\n%s\n' "$running" "$latest" | sort -V | tail -n 1)" == "$latest" ]] || return 0
    [[ "$(cat "$STATE_DIR/manager-notified" 2>/dev/null)" == "$latest" ]] && return 0
    echo "$latest" > "$STATE_DIR/manager-notified"
    if send_ntfy "AIOManager $latest is out; this server runs $running.$(update_how setup-aiomanager.sh 7)" \
        "AIOManager update" 3 package overview; then
        log_event update "AIOManager $latest is out (this server runs $running). Alert sent."
    else
        log_event update "AIOManager $latest is out (this server runs $running). The alert couldn't be sent (ntfy.sh unreachable)."
    fi
    return 0
}

# And MediaFlow Proxy Light, once it's set up and pinned to a release (an
# older setup runs "latest" until its next Start). One alert per release.
check_mediaflow_updates() {
    option_on mediaflow || return 0
    mediaflow_configured || return 0
    local stamp="$STATE_DIR/mediaflow-checked" latest running
    if [[ -f "$stamp" ]] && (( $(date +%s) - $(stat -c %Y "$stamp") < 21600 )); then return 0; fi
    touch "$stamp"
    # Its releases are tagged without a v (1.1.2)
    latest=$(curl -fsS -m 15 https://api.github.com/repos/mhdzumair/MediaFlow-Proxy-Light/releases/latest 2>/dev/null \
        | grep -oP '"tag_name":\s*"v?\K[0-9]+\.[0-9]+\.[0-9]+(?=")' | head -n 1) || true
    [[ -n "$latest" ]] || return 0
    running=$(docker inspect -f '{{.Config.Image}}' mediaflow-proxy-light 2>/dev/null | grep -oP ':\K[0-9]+\.[0-9]+\.[0-9]+$') || true
    [[ -n "$running" ]] || running=$(grep -oP "^MF_VERSION=['\"]?\K[0-9]+\.[0-9]+\.[0-9]+" "$MEDIAFLOW_STATE_DIR/config" 2>/dev/null) || true
    [[ -n "$running" ]] || return 0
    [[ "$running" == "$latest" ]] && return 0
    [[ "$(printf '%s\n%s\n' "$running" "$latest" | sort -V | tail -n 1)" == "$latest" ]] || return 0
    [[ "$(cat "$STATE_DIR/mediaflow-notified" 2>/dev/null)" == "$latest" ]] && return 0
    echo "$latest" > "$STATE_DIR/mediaflow-notified"
    if send_ntfy "MediaFlow $latest is out; this server runs $running.$(update_how setup-mediaflow.sh 10)" \
        "MediaFlow update" 3 package overview; then
        log_event update "MediaFlow Proxy $latest is out (this server runs $running). Alert sent."
    else
        log_event update "MediaFlow Proxy $latest is out (this server runs $running). The alert couldn't be sent (ntfy.sh unreachable)."
    fi
    return 0
}

# settled_release <owner/repo> <tag pattern>: the newest release whose tag fits the
# pattern and that came out at least a day ago. The same rule as the control panel's
# Maintenance page, so an alert and its Update button agree: a day gives the image
# time to be ready. Nothing if GitHub can't be reached.
settled_release() {
    local repo=$1 re=$2 now
    now=$(date +%s)
    curl -fsS -m 15 "https://api.github.com/repos/$repo/releases?per_page=30" 2>/dev/null \
        | grep -oP '"(tag_name|published_at)":\s*("[^"]*"|null)' \
        | sed -E 's/^"([a-z_]+)":[[:space:]]*"?([^"]*)"?$/\1 \2/' \
        | {
            local k v tag="" at
            while read -r k v; do
                if [[ "$k" == tag_name ]]; then tag=$v; continue; fi
                if [[ -n "$tag" && "$tag" =~ $re ]]; then
                    at=$(date -d "$v" +%s 2>/dev/null) || at=""
                    [[ -n "$at" ]] && (( now - at >= 86400 )) && echo "$tag"
                fi
                tag=""
            done
        } | sort -V | tail -n 1 || true
}

# update_how <script> <option>: nothing with the control panel (Open panel goes
# to the Update button), or a second line with the command without it
update_how() {
    [[ -n "$(panel_domain)" ]] || printf '\nUpdate: sudo bash %s, option %s.' "$1" "$2"
}

# alert_proxy_release <option> <name> <latest> <running> <ssh command>:
# one alert per release, for Caddy and cloudflared
alert_proxy_release() {
    local opt=$1 name=$2 latest=$3 running=$4 how=""
    [[ -n "$latest" && -n "$running" && "$running" != "$latest" ]] || return 0
    [[ "$(printf '%s\n%s\n' "$running" "$latest" | sort -V | tail -n 1)" == "$latest" ]] || return 0
    [[ "$(cat "$STATE_DIR/$opt-notified" 2>/dev/null)" == "$latest" ]] && return 0
    echo "$latest" > "$STATE_DIR/$opt-notified"
    [[ -n "$(panel_domain)" ]] || how=$'\n'"Update: $5."
    # Monthly automatic updates will get to it on their own
    grep -qx 'mode=monthly' "$INSTALL_DIR/auto-updates" 2>/dev/null \
        && how=$'\n'"Automatic updates will install it on the first Wednesday of the month."
    if send_ntfy "$name $latest is out; this server runs $running.$how" \
        "$name update" 3 package maint; then
        log_event update "$name $latest is out (this server runs $running). Alert sent."
    else
        log_event update "$name $latest is out (this server runs $running). The alert couldn't be sent (ntfy.sh unreachable)."
    fi
    return 0
}

# Optional, off until switched on: a new Caddy release (the v2 line caddy:2 follows).
# Asks GitHub every 6 hours, like the other release alerts.
check_caddy_updates() {
    option_on caddy || return 0
    local stamp="$STATE_DIR/caddy-checked" latest running
    if [[ -f "$stamp" ]] && (( $(date +%s) - $(stat -c %Y "$stamp") < 21600 )); then return 0; fi
    touch "$stamp"
    # The running Caddy's release from its image; with Caddy stopped, the caddy:2 image it would start
    running=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' caddy 2>/dev/null \
        | grep -oP '^CADDY_VERSION=\Kv[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1) || true
    [[ -n "$running" ]] || running=$(docker image inspect -f '{{range .Config.Env}}{{println .}}{{end}}' caddy:2 2>/dev/null \
        | grep -oP '^CADDY_VERSION=\Kv[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1) || true
    [[ -n "$running" ]] || return 0
    latest=$(settled_release caddyserver/caddy '^v2\.[0-9]+\.[0-9]+$')
    alert_proxy_release caddy Caddy "$latest" "$running" "sudo bash setup-aiostreams.sh update-caddy"
}

# The same for cloudflared, on a Cloudflare Tunnel setup. Its releases are named
# year.month.patch (2026.11.2).
check_cloudflared_updates() {
    option_on cloudflared || return 0
    tunnel_on || return 0
    local stamp="$STATE_DIR/cloudflared-checked" latest running
    if [[ -f "$stamp" ]] && (( $(date +%s) - $(stat -c %Y "$stamp") < 21600 )); then return 0; fi
    touch "$stamp"
    running=$(docker exec cloudflared cloudflared --version 2>/dev/null | awk 'NR == 1 {print $3}') || true
    [[ "$running" =~ ^[0-9]{4}\.[0-9]{1,2}\.[0-9]+$ ]] || return 0
    latest=$(settled_release cloudflare/cloudflared '^[0-9]{4}\.[0-9]{1,2}\.[0-9]+$')
    alert_proxy_release cloudflared cloudflared "$latest" "$running" "sudo bash setup-tunnel.sh update"
}

# The branch the control panel follows for its updates (main, or dev while
# testing), so the comparison matches its Scripts tab; main without a panel
script_branch() {
    local b
    b=$(grep -oP 'UI_UPDATE_BRANCH=\K[A-Za-z0-9._/-]+' "$INSTALL_DIR/ui-state/docker-compose.yml" 2>/dev/null | head -n 1)
    echo "${b:-main}"
}

# Git's blob hash of a file, as GitHub lists it: sha1 of "blob <size>\0" + the bytes
blob_sha() {
    { printf 'blob %d\0' "$(stat -c %s "$1")"; cat "$1"; } | sha1sum | cut -c1-40
}

# Optional, off until switched on. Every 6 hours, compares the setup-*.sh
# scripts here with GitHub's copies (as the panel's Scripts tab does). One
# alert per new set of differences, and at most one a day: scripts can
# change several times a week. "Differs", not "out of date": a hash can't
# tell older from newer.
check_scripts() {
    option_on scripts || return 0
    local stamp="$STATE_DIR/scripts-checked" sent="$STATE_DIR/scripts-sent" noted="$STATE_DIR/scripts-notified"
    local branch listing name sha f key="" names=() n msg how
    if [[ -f "$stamp" ]] && (( $(date +%s) - $(stat -c %Y "$stamp") < 21600 )); then return 0; fi
    touch "$stamp"
    branch=$(script_branch)
    listing=$(for dir in core others; do
            curl -fsS -m 15 "https://api.github.com/repos/alpinezx/easy-aiostreams/contents/scripts/$dir?ref=$branch" 2>/dev/null \
                | grep -oP '"(name|sha)":\s*"\K[^"]+' || exit 1
        done) || return 0
    # The listing comes as name, sha, name, sha...
    declare -A remote=()
    while read -r name && read -r sha; do remote[$name]=$sha; done <<< "$listing"
    for f in "$INSTALL_DIR"/setup-*.sh; do
        [[ -f "$f" ]] || continue
        name=${f##*/}
        [[ -n "${remote[$name]:-}" ]] || continue
        if [[ "$(blob_sha "$f")" != "${remote[$name]}" ]]; then
            names+=("$name")
            key+="$name:${remote[$name]} "
        fi
    done
    if (( ${#names[@]} == 0 )); then rm -f "$noted"; return 0; fi
    [[ "$(cat "$noted" 2>/dev/null)" == "$key" ]] && return 0
    if [[ -f "$sent" ]] && (( $(date +%s) - $(stat -c %Y "$sent") < 86400 )); then return 0; fi
    echo "$key" > "$noted"
    touch "$sent"
    n=${#names[@]}
    if (( n == 1 )); then msg="${names[0]} differs from GitHub"
    else msg="$n scripts differ from GitHub: $(IFS=,; j="${names[*]}"; echo "${j//,/, }")"
    fi
    [[ "$branch" == main ]] || msg+=" ($branch branch)"
    msg+="."
    how=""
    [[ -n "$(panel_domain)" ]] || how=$'\n'"Download $( (( n == 1 )) && echo it || echo them) again with the command in $( (( n == 1 )) && echo its || echo their) guide."
    if send_ntfy "$msg$how" "Script updates" 2 page_facing_up scripts; then
        log_event scripts "$msg Alert sent."
    else
        log_event scripts "$msg The alert couldn't be sent (ntfy.sh unreachable)."
    fi
    return 0
}

# Scheduled backups (setup-backup.sh's timer) leave how they went in
# backup-last-run: "epoch|ok|text", or skipped, failed, or running while one
# is being made. A failed or skipped one always alerts, since that's what
# makes a schedule safe to forget; a good one only with "backups=on". One
# still "running" after an hour stopped without saying why.
check_backup() {
    local f="$INSTALL_DIR/backup-last-run" seen="$STATE_DIR/backup-seen" at status text last now title body
    [[ -f "$f" ]] || return 0
    IFS='|' read -r at status text < "$f" || return 0
    [[ "$at" =~ ^[0-9]+$ ]] || return 0
    now=$(date +%s)
    last=$(cat "$seen" 2>/dev/null || echo "")
    # The first look only reports a run from the last few minutes, not old news
    [[ "$last" =~ ^[0-9]+$ ]] || last=$(( now - 600 ))
    (( at > last )) || return 0
    if [[ "$status" == running ]]; then
        (( now - at > 3600 )) || return 0
        status=failed
    fi
    echo "$at" > "$seen"
    # The text is one line in the file; the alert puts the rest after the first sentence on a line of its own
    body=${text/. /.$'\n'}
    case "$status" in
        ok)
            if ! option_on backups; then
                log_event backup "Scheduled backup made: $text"
            elif send_ntfy "$body" "Backup made" 2 floppy_disk backups; then
                log_event backup "Scheduled backup made: $text Alert sent."
            else
                log_event backup "Scheduled backup made: $text The alert couldn't be sent (ntfy.sh unreachable)."
            fi
            return 0
            ;;
        skipped) title="Scheduled backup skipped" ;;
        *) title="Scheduled backup failed" ;;
    esac
    if send_ntfy "$body" "B${title#Scheduled b}" 4 warning backups; then
        log_event backup "$title: $text Alert sent."
    else
        log_event backup "$title: $text The alert couldn't be sent (ntfy.sh unreachable)."
    fi
    return 0
}

# Ubuntu's waiting updates, one "package/source version arch [upgradable ...]"
# line each, from the package lists apt last downloaded (Ubuntu refreshes
# them daily). Only the ones installing would install now: Ubuntu phases some
# updates in (a growing share of servers over a few days), and apt holds those
# back until this server's turn, so they'd still be waiting after an install
# (a simulated upgrade, as Install updates runs it, says which). Read-only;
# nothing here installs anything.
upgradable() {
    command -v apt >/dev/null 2>&1 || return 1
    local sim list p line
    local -A ready=()
    list=$(apt list --upgradable 2>/dev/null | grep -F '[upgradable' || true)
    [[ -n "$list" ]] || return 0
    sim=$(apt-get -s -o Debug::NoLocking=1 upgrade --with-new-pkgs 2>/dev/null || true)
    # If the simulation can't run, show them all rather than none
    [[ -n "$sim" ]] || { echo "$list"; return 0; }
    while read -r p; do [[ -n "$p" ]] && ready[$p]=1; done < <(awk '/^Inst /{print $2}' <<< "$sim")
    while IFS= read -r line; do
        [[ -n "${ready[${line%%/*}]:-}" ]] && echo "$line"
    done <<< "$list"
    return 0
}

# Whether this server installs updates by itself: unattended-upgrades in
# place and switched on, as Ubuntu has by default. A plain Debian doesn't.
auto_updates_on() {
    dpkg -s unattended-upgrades >/dev/null 2>&1 && \
        [[ "$(apt-config dump 2>/dev/null | grep -oP '^APT::Periodic::Unattended-Upgrade "\K[^"]+')" == 1 ]]
}

# Optional, off until switched on. With automatic updates (Ubuntu's default),
# security updates install themselves every day, so they shouldn't wait. One
# that has waited SEC_WAIT_DAYS means that has stopped, a package is held
# back, or something needs a hand. Without them, it's the reminder to install. Looked at every 6 hours; each update's first sight
# is kept in security-seen ("package version epoch"). One alert, then a
# reminder each week while any still wait; once none wait, the next time
# starts afresh.
SEC_WAIT_DAYS=3
check_security() {
    option_on security || return 0
    local stamp="$STATE_DIR/security-checked" seen="$STATE_DIR/security-seen" sent="$STATE_DIR/security-alerted"
    local now list pkg ver first oldest="" count=0 names=() days last how
    if [[ -f "$stamp" ]] && (( $(date +%s) - $(stat -c %Y "$stamp") < 21600 )); then return 0; fi
    touch "$stamp"
    list=$(upgradable) || return 0
    now=$(date +%s)
    : > "$seen.tmp"
    while read -r pkg ver; do
        [[ -n "$pkg" ]] || continue
        first=$(awk -v p="$pkg" -v v="$ver" '$1 == p && $2 == v {print $3; exit}' "$seen" 2>/dev/null)
        [[ "$first" =~ ^[0-9]+$ ]] || first=$now
        echo "$pkg $ver $first" >> "$seen.tmp"
        if [[ -z "$oldest" ]] || (( first < oldest )); then oldest=$first; fi
        count=$((count + 1))
        (( ${#names[@]} < 3 )) && names+=("$pkg")
    done < <(grep -- '-security' <<< "$list" | awk '{split($1, a, "/"); print a[1], $2}')
    mv "$seen.tmp" "$seen"
    if (( count == 0 )); then
        rm -f "$sent"
        return 0
    fi
    days=$(( (now - oldest) / 86400 ))
    (( days >= SEC_WAIT_DAYS )) || return 0
    last=$(cat "$sent" 2>/dev/null || echo 0)
    [[ "$last" =~ ^[0-9]+$ ]] || last=0
    (( now - last >= 7 * 86400 )) || return 0
    echo "$now" > "$sent"
    how="Install them: sudo bash $INSTALL_DIR/setup-aiostreams.sh system-updates"
    [[ -n "$(panel_domain)" ]] && how="Check the Maintenance page."
    local what pkgs
    what="$count security update$( (( count == 1 )) || echo s) $( (( count == 1 )) && echo has || echo have) waited $days days"
    # The package names only in the Activity log; the alert stays short
    pkgs=" ($(IFS=,; j="${names[*]}"; echo "${j//,/, }")$( (( count > 3 )) && echo ", ..."))."
    if send_ntfy "$what."$'\n'"$how" \
        "Security updates waiting" 4 lock maint; then
        log_event security "$what$pkgs Alert sent."
    else
        log_event security "$what$pkgs The alert couldn't be sent (ntfy.sh unreachable)."
    fi
    return 0
}

# "12 updates waiting (2 security)" for the weekly check-in, or nothing without apt
updates_line() {
    local list n s
    list=$(upgradable) || return 0
    n=$(grep -c . <<< "$list" || true)
    if (( n == 0 )); then echo "no updates waiting"; return 0; fi
    s=$(grep -c -- '-security' <<< "$list" || true)
    echo "$n update$( (( n == 1 )) || echo s) waiting$( (( s )) && echo " ($s security)")"
}

# How old the newest backup on this server is ("today", "3 days old"), or nothing
newest_backup_age() {
    local newest days
    newest=$( { find "$(getent passwd root | cut -d: -f6)" -maxdepth 1 -type f -name 'aiostreams-backup-*.tar.gz' -printf '%T@\n'
                find /home -mindepth 2 -maxdepth 2 -type f -name 'aiostreams-backup-*.tar.gz' -printf '%T@\n'; } 2>/dev/null \
              | sort -rn | head -n 1 | cut -d. -f1)
    [[ "$newest" =~ ^[0-9]+$ ]] || return 0
    days=$(( ( $(date +%s) - newest ) / 86400 ))
    if (( days == 0 )); then echo "today"
    elif (( days == 1 )); then echo "1 day old"
    else echo "$days days old"
    fi
}

weekly_day() {
    grep -oP '^weekly_day=\K[1-7]$' "$OPTIONS_FILE" 2>/dev/null || echo 7
}

# HH:MM, from weekly_time, or an older weekly_hour, or 10:00
weekly_time() {
    local t h
    t=$(grep -oP '^weekly_time=\K([01][0-9]|2[0-3]):[0-5][0-9]$' "$OPTIONS_FILE" 2>/dev/null) && { echo "$t"; return; }
    h=$(grep -oP '^weekly_hour=\K([01]?[0-9]|2[0-3])$' "$OPTIONS_FILE" 2>/dev/null) && { printf '%02d:00\n' "$((10#$h))"; return; }
    echo "10:00"
}

# Optional weekly check-in (Sundays from 10:00 unless set otherwise, by the
# server's clock): the week's checks, alerts and disk space. Each check looks
# whether it's due, so any day and hour works. If it ever stops arriving, the
# watchdog itself needs a look.
check_weekly() {
    option_on weekly || return 0
    local now last since passed=0 failed=0 alerts=0 reboots=0 d p f at kind pct msg wday wtime age upd
    now=$(date +%s)
    wday=$(weekly_day)
    wtime=$(weekly_time)
    # due from that minute on (the first check at or after it, so within 2 minutes)
    (( 10#$(date +%H) * 60 + 10#$(date +%M) >= 10#${wtime%%:*} * 60 + 10#${wtime##*:} )) || return 0
    [[ "$(date +%u)" == "$wday" ]] || return 0
    last=$(cat "$STATE_DIR/weekly-sent" 2>/dev/null || echo 0)
    [[ "$last" =~ ^[0-9]+$ ]] || last=0
    (( now - last > 6 * 86400 )) || return 0
    echo "$now" > "$STATE_DIR/weekly-sent"
    since=$(date -d '6 days ago' +%F)
    while read -r d p f; do
        [[ "$d" > "$since" || "$d" == "$since" ]] || continue
        passed=$((passed + p)); failed=$((failed + f))
    done < <(cat "$TALLY_FILE" 2>/dev/null)
    while IFS='|' read -r at kind _; do
        { [[ "$at" =~ ^[0-9]+$ ]] && (( now - at < 7 * 86400 )); } || continue
        [[ "$kind" == alert ]] && alerts=$((alerts + 1))
        [[ "$kind" == reboot ]] && reboots=$((reboots + 1))
    done < <(cat "$EVENTS_FILE" 2>/dev/null)
    pct=$(df -P "$INSTALL_DIR" 2>/dev/null | awk 'NR == 2 {print $5}')
    msg="Last 7 days: $((passed + failed)) check$( (( passed + failed == 1 )) || echo s)"
    (( failed )) && msg+=", $failed failed" || msg+=", all passed"
    # if, not && ||, and no failing $( ): with one alert || used to add "no alerts" too
    if (( alerts == 1 )); then msg+=", 1 alert sent"
    elif (( alerts )); then msg+=", $alerts alerts sent"
    else msg+=", no alerts"
    fi
    # The same for restarts: with one, the failing $( ) stopped the whole check-in under set -e
    if (( reboots == 1 )); then msg+=", 1 restart"
    elif (( reboots )); then msg+=", $reboots restarts"
    fi
    msg+="."
    # Second line: "Disk 42%, backup today, 12 updates waiting (2 security)."
    local parts=() line
    [[ -n "$pct" ]] && parts+=("disk $pct")
    age=$(newest_backup_age)
    [[ -n "$age" ]] && parts+=("backup $age")
    upd=$(updates_line)
    [[ -n "$upd" ]] && parts+=("$upd")
    if (( ${#parts[@]} )); then
        line=$(IFS=,; j="${parts[*]}"; echo "${j//,/, }")
        msg+=$'\n'"${line^}."
    fi
    if send_ntfy "$msg" "Weekly check-in" 2 calendar; then
        log_event weekly "$msg Sent."
    else
        log_event weekly "$msg Couldn't be sent (ntfy.sh unreachable)."
    fi
    return 0
}

send_ntfy() {
    local msg="$1" title="${2:-AIOStreams}" prio="${3:-3}" tags="${4:-}" page="${5:-alerts}" topic panel
    topic=$(grep -oP 'NTFY_TOPIC=\K.*' "$CONFIG_FILE" 2>/dev/null || true)
    [[ -n "$topic" ]] || { warn "No ntfy topic configured, run Reconfigure first."; return 1; }
    local args=(-fsS -m 15 -H "Title: $title" -H "Priority: $prio")
    [[ -n "$tags" ]] && args+=(-H "Tags: $tags")
    panel=$(panel_domain)
    # A button under the alert rather than a tap action, so tapping the alert just opens it in ntfy
    [[ -n "$panel" ]] && args+=(-H "Actions: view, Open panel, https://$panel/#$page")
    # The address goes in through curl's config on stdin: the topic is a password,
    # and a command line shows in the process list
    printf 'url = "https://ntfy.sh/%s"
' "$topic" | curl -K - "${args[@]}" -d "$msg" >/dev/null 2>&1         || { warn "Couldn't reach ntfy.sh."; return 1; }
}

do_run_check() {
    mkdir -p "$STATE_DIR"
    # Just after a boot the containers are still starting: a check now would
    # only log a failure that isn't one. The next check, 2 minutes on, counts.
    (( $(cut -d. -f1 /proc/uptime) >= 120 )) || return 0
    date +%s > "$ALIVE_FILE"
    # Same just after gluetun starts: its tunnel is still connecting
    if vpn_mode_on && gluetun_just_started; then return 0; fi

    local fails alert_state
    fails=$(cat "$FAILCOUNT_FILE" 2>/dev/null || echo 0)
    alert_state=$(cat "$ALERTSTATE_FILE" 2>/dev/null || echo "up")

    if run_checks; then
        echo "$(date '+%d %b %Y, %H:%M:%S %Z') OK" > "$LASTCHECK_FILE"
        tally_check ok
        echo 0 > "$FAILCOUNT_FILE"
        if [[ "$alert_state" == "down" ]]; then
            if send_ntfy "All checks are passing again." "All clear" 3 white_check_mark overview; then
                log_event recovered "All checks passing again. All-clear sent."
            else
                log_event recovered "All checks passing again. The all-clear couldn't be sent (ntfy.sh unreachable)."
            fi
            echo "up" > "$ALERTSTATE_FILE"
        elif [[ "$fails" -gt 0 ]]; then
            log_event recovered "Passing again before an alert was due, so none was sent."
        fi
    else
        echo "$(date '+%d %b %Y, %H:%M:%S %Z') FAIL: ${FAIL_REASON}" > "$LASTCHECK_FILE"
        tally_check fail
        fails=$((fails + 1))
        echo "$fails" > "$FAILCOUNT_FILE"
        [[ "$fails" -eq 1 && "$alert_state" == "up" ]] && log_event fail "$FAIL_REASON"
        if [[ "$fails" -ge "$FAIL_THRESHOLD" && "$alert_state" == "up" ]]; then
            if send_ntfy "$FAIL_REASON"$'\n'"$FAIL_FIX" "$FAIL_TITLE" 5 rotating_light overview; then
                log_event alert "Still failing on the next check. Alert sent."
            else
                log_event alert "Still failing on the next check. The alert couldn't be sent (ntfy.sh unreachable)."
            fi
            echo "down" > "$ALERTSTATE_FILE"
        fi
    fi

    check_disk || true
    check_cert || true
    check_updates || true
    check_metadata_updates || true
    check_manager_updates || true
    check_mediaflow_updates || true
    check_caddy_updates || true
    check_cloudflared_updates || true
    check_scripts || true
    check_backup || true
    check_security || true
    check_weekly || true
}

# "7 seconds", "about 4 min", "about 2 hrs"
rough_duration() {
    local s=$1
    if (( s < 90 )); then echo "$s second$( (( s == 1 )) || echo s)"
    elif (( s < 5400 )); then echo "about $(( (s + 30) / 60 )) min"
    elif (( s < 172800 )); then echo "about $(( (s + 1800) / 3600 )) hrs"
    else echo "about $(( (s + 43200) / 86400 )) days"
    fi
}

# aiostreams-watchdog-boot.service stays "active" from boot to shutdown, so
# systemd runs --shutdown as the server goes down cleanly. Its timestamp
# tells the next boot exactly how long the server was off.
do_shutdown() {
    mkdir -p "$STATE_DIR"
    date +%s > "$SHUTDOWN_FILE"
}

# Runs at every boot while the watchdog is on. A clean shutdown left its
# time behind; without one (a crash, a power cut, a forced reset by the
# host) the last check, from at most a couple of minutes before, says when
# it was last seen. Only alerts once per boot, and only in its first 15
# minutes, so starting the unit by hand (Start, a restore) sends nothing.
do_boot() {
    mkdir -p "$STATE_DIR"
    local now up boot_at last shut when down="" sent=0 boot_id planned why="" prio=3
    now=$(date +%s)
    up=$(cut -d. -f1 /proc/uptime)
    boot_at=$(( now - up ))
    shut=$(cat "$SHUTDOWN_FILE" 2>/dev/null || echo 0)
    planned=$(cat "$PLANNED_FILE" 2>/dev/null || echo 0)
    rm -f "$SHUTDOWN_FILE" "$PLANNED_FILE"
    boot_id=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)
    [[ "$(cat "$BOOT_ID_FILE" 2>/dev/null)" == "$boot_id" ]] && return 0
    echo "$boot_id" > "$BOOT_ID_FILE"
    (( up < 900 )) || return 0
    last=$(cat "$ALIVE_FILE" 2>/dev/null || echo 0)
    [[ "$last" =~ ^[0-9]+$ ]] || last=0
    (( last < boot_at )) || last=0   # a check from this boot says nothing about the last one
    [[ "$shut" =~ ^[0-9]+$ ]] || shut=0
    when=$(date -d "@$boot_at" '+%H:%M')
    # The scheduled reboot, planned in the 15 minutes before: said so, and a quiet alert
    [[ "$planned" =~ ^[0-9]+$ ]] || planned=0
    if (( planned > 0 && planned <= boot_at && boot_at - planned < 900 )); then why=" for its scheduled reboot"; prio=2; fi
    # The alert: what happened, then how long it was down or when it was last seen
    local body="The server restarted at $when$why."
    if (( shut > 0 && shut <= boot_at && shut >= last )); then
        down=" after a clean shutdown. It was down for $(rough_duration $(( boot_at - shut )))"
        body+=$'\n'"It was down for $(rough_duration $(( boot_at - shut )))."
    elif (( last > 0 && last < boot_at )); then
        down=" without a clean shutdown (a crash or power cut?). It was last seen at $(date -d "@$last" '+%H:%M')"
        body="The server restarted at $when$why without a clean shutdown."$'\n'"It was last seen at $(date -d "@$last" '+%H:%M')."
    fi
    if ! reboots_on; then
        log_event reboot "Server restarted at $when$down."   # kept short: it shows as a whole entry in Activity
        return 0
    fi
    # A few tries: the network can take a moment after boot
    for _ in 1 2 3 4 5 6; do
        if send_ntfy "$body" "Server restarted" "$prio" arrows_counterclockwise activity; then sent=1; break; fi
        sleep 10
    done
    if (( sent )); then
        log_event reboot "Server restarted at $when$why$down. Alert sent."
    else
        log_event reboot "Server restarted at $when$why$down. The alert couldn't be sent (ntfy.sh unreachable)."
    fi
    return 0
}

# A topic that's hard to guess but easy to read back, like the control panel's:
# aios-xxxx-xxxx-xxxx from 31 letters and digits with no look-alikes. od reads
# exactly 12 bytes, so nothing closes a pipe early (with pipefail on, a
# "tr | head" pipe would kill the script here).
suggest_topic() {
    local abc=abcdefghjkmnpqrstuvwxyz23456789 out="" n=0 b
    for b in $(od -An -N12 -tu1 /dev/urandom); do
        out+=${abc:$(( b % 31 )):1}
        n=$((n + 1))
        if (( n % 4 == 0 && n < 12 )); then out+="-"; fi
    done
    echo "aios-$out"
}

# Sets TOPIC, asking again until it's one ntfy accepts. Returns 1 if the
# input ends (Ctrl+D) so nothing is saved.
ask_topic() {
    local suggestion
    suggestion=$(suggest_topic)
    while true; do
        read -rp "Topic name [Enter to use '$suggestion']: " TOPIC || { echo; return 1; }
        TOPIC="${TOPIC:-$suggestion}"
        TOPIC="${TOPIC//[[:space:]]/}"
        if ! valid_topic "$TOPIC"; then
            warn "Letters, numbers, - and _ only (no #, spaces or other symbols), up to 64 characters."
        elif (( ${#TOPIC} < 12 )); then
            warn "At least 12 characters, so nobody can guess it."
        else
            return 0
        fi
    done
}

# The topic with most of it hidden: it works like a password
mask_topic() {
    local t=$1
    if (( ${#t} >= 10 )); then echo "${t:0:5}••••••${t: -2}"; else echo "••••••••"; fi
}

do_configure() {
    mkdir -p "$STATE_DIR"
    chmod 700 "$STATE_DIR"

    info "ntfy.sh alert topic"
    echo "This is just a name, think of it as a private URL. Pick something long"
    echo "and hard to guess (anyone who knows it can see your alerts)."
    ask_topic || return 0

    # A first setup starts with restart alerts off, like the other extra alerts
    [[ -f "$CONFIG_FILE" ]] || grep -q '^reboots=' "$OPTIONS_FILE" 2>/dev/null || set_option reboots off >/dev/null
    echo "NTFY_TOPIC=$TOPIC" > "$CONFIG_FILE"
    chmod 600 "$CONFIG_FILE"
    echo 0 > "$FAILCOUNT_FILE"
    echo "up" > "$ALERTSTATE_FILE"
    log_event topic "Alert topic set."

    info "Sending a test alert"
    echo -e "Subscribe first so you actually see it: open the ntfy app (or visit"
    echo -e "\033[1;36mhttps://ntfy.sh/$TOPIC\033[0m in a browser) and subscribe to topic '$TOPIC'."
    read -rp "Press Enter once you're subscribed and ready... "
    if send_ntfy "Test alerts are working." "Test alert" 3 bell; then
        echo "Sent. Confirm it arrived before continuing."
    else
        warn "Couldn't send it. Check network/DNS, then try option 4 (Send test alert) later."
    fi
}

install_systemd_units() {
    cp "$0" "$SCRIPT_COPY"
    chmod 700 "$SCRIPT_COPY"

    # systemd does NOT set $HOME for root-owned units unless User= is
    # specified. Without this, the script's first line (which builds every
    # path off $HOME) throws "unbound variable" and dies instantly every
    # time the timer fires, with nothing written anywhere to show it even
    # tried. Baking in the real value here (from this interactive, sudo'd
    # run) sidesteps relying on systemd's default environment.
    cat > "$SERVICE_FILE" << EOF
[Unit]
Description=AIOStreams watchdog check (run by aiostreams-watchdog.timer)
# At boot the timer's catch-up check would otherwise run alongside the
# restart report and overwrite "last seen" before the report reads it
After=aiostreams-watchdog-boot.service

[Service]
Type=oneshot
Environment=HOME=$HOME
ExecStart=/bin/bash $SCRIPT_COPY --run-check
EOF

    # Wall-clock scheduling (OnCalendar) rather than monotonic
    # (OnBootSec/OnUnitActiveSec): monotonic timers rely on the boot-time
    # monotonic clock, which cloud VMs can invalidate via suspend,
    # snapshot/restore, or live migration, and when that happens systemd
    # silently stops scheduling the next run, and only a reboot fixes it.
    # OnCalendar reads the wall clock instead and is immune to that.
    # Also timezone-safe; worst case is one skipped/doubled tick at a
    # clock jump (DST etc.), which self-corrects next cycle.
    #
    # CHECK_INTERVAL_MIN drives the */N pattern below; only whole-minute
    # intervals are supported by this generator.
    cat > "$TIMER_FILE" << EOF
[Unit]
Description=Run the AIOStreams watchdog check every $CHECK_INTERVAL

[Timer]
OnCalendar=*:0/$CHECK_INTERVAL_MIN
Persistent=true

[Install]
WantedBy=timers.target
EOF

    cat > "$BOOT_SERVICE_FILE" << EOF
[Unit]
Description=AIOStreams watchdog: alert when the server has restarted
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=HOME=$HOME
ExecStart=/bin/bash $SCRIPT_COPY --boot
ExecStop=/bin/bash $SCRIPT_COPY --shutdown

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
}

# On Start: a restart or scheduled backup from while the watchdog was off is
# old news (the control panel's Activity lists those itself), so only what
# comes after is reported. Without this, a Start within 15 minutes of a boot
# reported that boot, timed from when Stop ran instead of the real shutdown.
mark_current_seen() {
    local at=""
    mkdir -p "$STATE_DIR"
    cat /proc/sys/kernel/random/boot_id > "$BOOT_ID_FILE" 2>/dev/null || true
    # Quiet when there's none yet (2>/dev/null first, or the shell reports the missing file)
    IFS='|' read -r at _ 2>/dev/null < "$INSTALL_DIR/backup-last-run" || true
    if [[ "$at" =~ ^[0-9]+$ ]]; then echo "$at" > "$STATE_DIR/backup-seen"; fi
    return 0
}

do_start() {
    [[ -f "$CONFIG_FILE" ]] || do_configure
    install_systemd_units
    mark_current_seen
    systemctl enable --now aiostreams-watchdog.timer
    systemctl start --no-block aiostreams-watchdog.service 2>/dev/null || true   # the first check now, not in up to 2 minutes
    systemctl enable aiostreams-watchdog-boot.service >/dev/null 2>&1 || true
    systemctl start aiostreams-watchdog-boot.service >/dev/null 2>&1 || true   # records this boot's shutdown; sends nothing now
    log_event start "Watchdog started."
    info "Watchdog started, checking every $CHECK_INTERVAL (alerts after $FAIL_THRESHOLD consecutive failures)."
}

do_stop() {
    systemctl disable --now aiostreams-watchdog.timer 2>/dev/null || true
    systemctl disable --now aiostreams-watchdog-boot.service 2>/dev/null || true
    mkdir -p "$STATE_DIR"
    echo "$(date '+%d %b %Y, %H:%M:%S %Z') STOPPED (watchdog disabled, no checks running)" > "$LASTCHECK_FILE"
    log_event stop "Watchdog stopped."
    echo "Watchdog stopped. Config and alert state are kept. Start picks up where it left off."
}

server_timezone() {
    local tz
    tz=$(readlink -f /etc/localtime 2>/dev/null) || true
    tz=${tz##*/zoneinfo/}
    echo "${tz:-$(date +%Z)}"
}

DAY_NAMES=(Monday Tuesday Wednesday Thursday Friday Saturday Sunday)

extras_line() {
    local u w r sc b se
    option_on updates && u="on" || u="off"
    option_on backups && b="on" || b="off"
    option_on security && se="on" || se="off"
    reboots_on && r="on" || r="off"
    option_on scripts && sc="on" || sc="off"
    if option_on weekly; then
        w="on, ${DAY_NAMES[$(( $(weekly_day) - 1 ))]}s from $(weekly_time) ($(server_timezone))"
    else
        w="off"
    fi
    local line="new releases $u; restarts $r; script updates $sc; backups made $b; security updates waiting $se; weekly check-in $w"
    aiometadata_configured && line+="; AIOMetadata releases $(option_on metadata && echo on || echo off)"
    aiomanager_configured && line+="; AIOManager releases $(option_on manager && echo on || echo off)"
    mediaflow_configured && line+="; MediaFlow releases $(option_on mediaflow && echo on || echo off)"
    line+="; Caddy releases $(option_on caddy && echo on || echo off)"
    tunnel_on && line+="; cloudflared releases $(option_on cloudflared && echo on || echo off)"
    echo "$line"
}

# One square per day for the last 14: green all passed, amber some failed, grey no checks
days_strip() {
    local n d line p f out=""
    for n in 13 12 11 10 9 8 7 6 5 4 3 2 1 0; do
        d=$(date -d "$n days ago" +%F)
        line=$(grep -m1 "^$d " "$TALLY_FILE" 2>/dev/null) || line=""
        read -r _ p f <<< "$line"
        if [[ -z "$line" || $(( ${p:-0} + ${f:-0} )) -eq 0 ]]; then out+=$'\033[2m■\033[0m'
        elif (( f > 0 )); then out+=$'\033[33m■\033[0m'
        else out+=$'\033[32m■\033[0m'
        fi
    done
    echo -e "$out"
}

today_line() {
    local line p f n
    line=$(grep -m1 "^$(date +%F) " "$TALLY_FILE" 2>/dev/null) || { echo "no checks yet"; return; }
    read -r _ p f <<< "$line"
    n=$((p + f))
    if (( f )); then echo "$n check$( (( n == 1 )) || echo s), $f failed"
    else echo "$n check$( (( n == 1 )) || echo s), all passed"
    fi
}

do_status() {
    echo ""
    if [[ ! -f "$CONFIG_FILE" ]]; then
        echo "Not set up yet. Choose 2) Start."
        return
    fi
    local running=0 last watches warns=()
    systemctl is-active --quiet aiostreams-watchdog.timer 2>/dev/null && running=1
    if (( running )); then
        echo "Watchdog:      running, checks every $CHECK_INTERVAL_MIN min (alert after $FAIL_THRESHOLD failed in a row)"
    else
        echo "Watchdog:      STOPPED, no checks running"
    fi
    local n_sites
    n_sites=$(site_domains | grep -c . || true)
    watches="https://$(site_domain), disk space, HTTPS certificate$( (( n_sites > 1 )) && echo "s ($n_sites sites)")"
    vpn_mode_on && watches+=", VPN tunnel, AIOStreams through the VPN"
    mediaflow_configured && watches+=", MediaFlow Proxy"
    aiometadata_configured && watches+=", AIOMetadata"
    aiomanager_configured && watches+=", AIOManager"
    echo "Watches:       $watches"
    if [[ -f "$LASTCHECK_FILE" ]]; then
        last=$(cat "$LASTCHECK_FILE")
        echo "Last check:    $last"
    fi
    [[ "$(cat "$ALERTSTATE_FILE" 2>/dev/null)" == down ]] && echo "Alert state:   DOWN, alert sent, waiting for it to recover"
    [[ "$(cat "$STATE_DIR/disk-state" 2>/dev/null)" == bad ]] && warns+=("disk nearly full")
    [[ "$(cat "$STATE_DIR/cert-state" 2>/dev/null)" == bad ]] && warns+=("certificate not renewing")
    (( ${#warns[@]} )) && echo "Warnings:      ${warns[*]}"
    echo "Today:         $(today_line)"
    echo "Last 14 days:  $(days_strip)"
    echo "Alert topic:   $(mask_topic "$(grep -oP 'NTFY_TOPIC=\K.*' "$CONFIG_FILE" 2>/dev/null)")"
    echo "Extra alerts:  $(extras_line)"
    return 0
}

# Change topic, then offer to start the watchdog if it isn't running
do_change_topic() {
    do_configure
    [[ -f "$CONFIG_FILE" ]] || return 0
    if ! systemctl is-active --quiet aiostreams-watchdog.timer 2>/dev/null; then
        local c
        read -rp "The watchdog isn't running. Start it now? [Y/n]: " c || return 0
        [[ "$c" =~ ^[Nn] ]] || do_start
    fi
    return 0
}

# Extra alerts: the optional ones, as on the panel's Phone alerts page
do_extras() {
    local c d t note
    [[ -f "$CONFIG_FILE" ]] || { warn "Set the watchdog up first (2) Start)."; return 0; }
    while true; do
        echo ""
        echo "=== Extra alerts ==="
        case "$(aio_channel)" in
            nightly) note="one per nightly build; they come out daily or more, so this can be chatty" ;;
            stable) note="one alert per stable release" ;;
            *) note="this server runs a pinned version, so there's nothing to alert about" ;;
        esac
        echo "1) New AIOStreams release: $(option_on updates && echo on || echo off)  ($note)"
        echo "2) Server restarted: $(reboots_on && echo on || echo off)  (with how long it was down)"
        echo "3) Script updates: $(option_on scripts && echo on || echo off)  (scripts can change several times a week, so this can be chatty; at most one alert a day)"
        echo "4) Scheduled backup made: $(option_on backups && echo on || echo off)  (a failed or skipped one always alerts)"
        echo "5) Security updates waiting: $(option_on security && echo on || echo off)  (after $SEC_WAIT_DAYS days; automatic updates usually install them first)"
        echo "6) Weekly check-in: $(option_on weekly && echo "on, ${DAY_NAMES[$(( $(weekly_day) - 1 ))]}s from $(weekly_time)" || echo off)"
        echo "7) Set the check-in's day and time (server time: $(server_timezone))"
        # Only once AIOMetadata is installed; a new number, so the others never move
        aiometadata_configured && echo "8) New AIOMetadata release: $(option_on metadata && echo on || echo off)  (at most one alert a day; releases can come twice a day)"
        aiomanager_configured && echo "9) New AIOManager release: $(option_on manager && echo on || echo off)  (one alert per release)"
        mediaflow_configured && echo "10) New MediaFlow Proxy release: $(option_on mediaflow && echo on || echo off)  (one alert per release)"
        echo "11) New Caddy release: $(option_on caddy && echo on || echo off)  (one alert per release, a day after it's out)"
        tunnel_on && echo "12) New cloudflared release: $(option_on cloudflared && echo on || echo off)  (one alert per release, a day after it's out)"
        echo "0) Back"
        local top=11
        tunnel_on && top=12
        read -rp "Choose [0-$top]: " c || return 0
        case "$c" in
            1) if option_on updates; then set_option updates off; else set_option updates on; fi ;;
            2) if reboots_on; then set_option reboots off; else set_option reboots on; fi ;;
            3) if option_on scripts; then set_option scripts off; else set_option scripts on; fi ;;
            4) if option_on backups; then set_option backups off; else set_option backups on; fi ;;
            5) if option_on security; then set_option security off; else set_option security on; fi ;;
            6) if option_on weekly; then set_option weekly off; else set_option weekly on; fi ;;
            8)
                if aiometadata_configured; then
                    if option_on metadata; then set_option metadata off; else set_option metadata on; fi
                else
                    echo "Not a valid option."
                fi
                ;;
            9)
                if aiomanager_configured; then
                    if option_on manager; then set_option manager off; else set_option manager on; fi
                else
                    echo "Not a valid option."
                fi
                ;;
            10)
                if mediaflow_configured; then
                    if option_on mediaflow; then set_option mediaflow off; else set_option mediaflow on; fi
                else
                    echo "Not a valid option."
                fi
                ;;
            11) if option_on caddy; then set_option caddy off; else set_option caddy on; fi ;;
            12)
                if tunnel_on; then
                    if option_on cloudflared; then set_option cloudflared off; else set_option cloudflared on; fi
                else
                    echo "Not a valid option."
                fi
                ;;
            7)
                echo "Days: 1 Monday, 2 Tuesday, 3 Wednesday, 4 Thursday, 5 Friday, 6 Saturday, 7 Sunday"
                read -rp "Day [Enter for $(weekly_day)]: " d || return 0
                d=${d:-$(weekly_day)}
                [[ "$d" =~ ^[1-7]$ ]] || { warn "Pick 1 to 7."; continue; }
                read -rp "Time, 24-hour HH:MM [Enter for $(weekly_time)]: " t || return 0
                t=${t:-$(weekly_time)}
                [[ "$t" =~ ^([01]?[0-9]|2[0-3]):[0-5][0-9]$ ]] || { warn "Use HH:MM, for example 10:15."; continue; }
                set_option weekly_day "$d" >/dev/null
                set_option weekly_time "$t" >/dev/null
                echo "The check-in goes out on ${DAY_NAMES[$((d - 1))]}s from $(weekly_time), server time ($(server_timezone))."
                [[ "$(date +%Z)" == UTC ]] && echo "This server is on UTC. For your own time: sudo timedatectl set-timezone Area/City (for example Europe/London)."
                ;;
            0|"") return 0 ;;
            *) warn "Not a valid option." ;;
        esac
    done
}

# Recent events and the daily stats, with Clear history and Reset stats
do_events() {
    local c at kind text n=0
    [[ -f "$CONFIG_FILE" ]] || { warn "Set the watchdog up first (2) Start)."; return 0; }
    echo ""
    echo "Today:         $(today_line)"
    echo "Last 14 days:  $(days_strip)   (green all passed, amber some failed, grey none)"
    echo ""
    if [[ -s "$EVENTS_FILE" ]]; then
        echo "Recent events, newest first:"
        while IFS='|' read -r at kind text; do
            [[ "$at" =~ ^[0-9]+$ ]] || continue
            printf '  %s  %-9s %s\n' "$(date -d "@$at" '+%d %b %H:%M')" "$kind" "$text"
            n=$((n + 1)); (( n >= 20 )) && break
        done < <(tac "$EVENTS_FILE")
    else
        echo "No events yet. Failed checks, alerts and recoveries show here."
    fi
    echo ""
    echo "1) Clear history   2) Reset stats   0) Back"
    read -rp "Choose [0-2]: " c || return 0
    case "$c" in
        1) : > "$EVENTS_FILE"; echo "Event history cleared." ;;
        2) : > "$TALLY_FILE"; echo "Stats reset. The 14 days start again from the next check." ;;
    esac
    return 0
}

do_check_now() {
    echo ""
    echo "Running every check once (nothing is saved or sent)..."
    if run_checks; then echo "All checks passed."
    else echo "FAILED: $FAIL_REASON $FAIL_FIX"
    fi
    return 0
}

do_test_alert() {
    [[ -f "$CONFIG_FILE" ]] || error "Not configured yet, run Start first."
    if send_ntfy "Test alerts are working." "Test alert" 3 bell; then
        log_event test "Test alert sent."
        echo "Sent. Check your device."
    else
        log_event test "Test alert couldn't be sent (ntfy.sh unreachable)."
        return 1
    fi
}

# ntfy topics: letters, digits, - and _, up to 64 characters.
valid_topic() {
    [[ "$1" =~ ^[A-Za-z0-9_-]{1,64}$ ]]
}

# Question-free topic change for the control panel. The topic comes in on
# stdin, so it never shows in a process list or the panel's Activity, and
# isn't printed. A test alert goes to the new topic straight away.
do_set_topic() {
    [[ -f "$CONFIG_FILE" ]] || error "Not configured yet. Set the watchdog up over SSH first."
    local topic
    IFS= read -r topic || true
    topic="${topic//[[:space:]]/}"
    valid_topic "$topic" || error "That topic isn't valid: use letters, numbers, - and _ only, up to 64 characters."
    (( ${#topic} >= 12 )) || error "That topic is too short to be private. Use at least 12 characters."
    echo "NTFY_TOPIC=$topic" > "$CONFIG_FILE"
    chmod 600 "$CONFIG_FILE"
    log_event topic "Alert topic changed."
    echo "Topic saved. Sending a test alert to it..."
    do_test_alert
}

do_uninstall() {
    warn "This removes the watchdog entirely: timer, service, and saved state (including your ntfy topic)."
    read -rp "Continue? [y/N]: " CONFIRM
    case "$CONFIRM" in
        y|Y|yes|Yes) ;;
        *) echo "Cancelled."; return ;;
    esac
    uninstall_now
}

# The removal itself, shared by the menu and the question-free "uninstall"
# the control panel runs.
uninstall_now() {
    systemctl disable --now aiostreams-watchdog.timer 2>/dev/null || true
    systemctl disable --now aiostreams-watchdog-boot.service 2>/dev/null || true
    rm -f "$SERVICE_FILE" "$TIMER_FILE" "$BOOT_SERVICE_FILE"
    systemctl daemon-reload
    rm -rf "$STATE_DIR"
    echo "Done. Running this script again starts fresh from first-time setup."
}

if [[ "${1:-}" == "--run-check" ]]; then
    do_run_check
    exit 0
fi

if [[ "${1:-}" == "--boot" ]]; then
    do_boot
    exit 0
fi

if [[ "${1:-}" == "--shutdown" ]]; then
    do_shutdown
    exit 0
fi

# Runs the checks once and prints the result, without touching the saved
# state or sending anything. Exit 1 if a check fails.
if [[ "${1:-}" == "check" ]]; then
    if run_checks; then echo "OK"; exit 0; fi
    echo "FAIL: $FAIL_REASON $FAIL_FIX"
    exit 1
fi

[[ $EUID -eq 0 ]] || error "Run as root: sudo bash setup-watchdog.sh"
command -v docker    >/dev/null || error "Docker not found. Run this on the same server as setup-aiostreams.sh."
command -v curl      >/dev/null || error "curl not found. Install it first (apt install curl)."
command -v systemctl >/dev/null || error "systemd not found. This script relies on systemd timers."


# Errors out rather than risking a hang on an interactive prompt if the
# config is somehow missing here.
if [[ "${1:-}" == "set-topic" ]]; then
    do_set_topic
    exit $?
fi

# set-option <updates|reboots|scripts|backups|security|weekly|metadata|manager|mediaflow|caddy|cloudflared> <on|off>, or set-option weekly_day <1-7> /
# weekly_time <HH:MM>: the optional alerts, without questions
if [[ "${1:-}" == "set-option" ]]; then
    [[ ( "${2:-}" =~ ^(updates|reboots|scripts|backups|security|weekly|metadata|manager|mediaflow|caddy|cloudflared)$ && "${3:-}" =~ ^(on|off)$ ) || ( "${2:-}" == weekly_day && "${3:-}" =~ ^[1-7]$ )
       || ( "${2:-}" == weekly_hour && "${3:-}" =~ ^([01]?[0-9]|2[0-3])$ )
       || ( "${2:-}" == weekly_time && "${3:-}" =~ ^([01]?[0-9]|2[0-3]):[0-5][0-9]$ ) ]] \
        || error "Usage: set-option updates|reboots|scripts|backups|security|weekly|metadata|manager|mediaflow|caddy|cloudflared on|off, set-option weekly_day 1-7 (Mon-Sun), set-option weekly_time HH:MM"
    [[ -f "$CONFIG_FILE" ]] || error "Not configured yet. Set the watchdog up first."
    set_option "$2" "$3"
    exit 0
fi

# Uninstall without the question (the control panel asks first)
if [[ "${1:-}" == "uninstall" ]]; then
    [[ -d "$STATE_DIR" ]] || error "The watchdog isn't set up on this server."
    uninstall_now
    exit 0
fi

# After the script itself is replaced (the control panel's Update): bring the
# timer's copy and the systemd units up to date. Starts nothing that's off.
if [[ "${1:-}" == "refresh" ]]; then
    [[ -f "$CONFIG_FILE" ]] || exit 0
    install_systemd_units
    if systemctl is-enabled --quiet aiostreams-watchdog-boot.service 2>/dev/null; then
        systemctl start aiostreams-watchdog-boot.service >/dev/null 2>&1 || true   # sends nothing now
    fi
    echo "The watchdog's running copy is up to date."
    exit 0
fi

if [[ "${1:-}" == "stop" ]]; then
    do_stop
    exit 0
fi

if [[ "${1:-}" == "test" ]]; then
    do_test_alert
    exit $?
fi

if [[ "${1:-}" == "install-timer" ]]; then
    [[ -f "$CONFIG_FILE" ]] || error "No watchdog config found at $CONFIG_FILE, nothing to reinstall."
    install_systemd_units
    mark_current_seen
    systemctl enable --now aiostreams-watchdog.timer
    systemctl start --no-block aiostreams-watchdog.service 2>/dev/null || true   # the first check now, not in up to 2 minutes
    systemctl enable aiostreams-watchdog-boot.service >/dev/null 2>&1 || true
    systemctl start aiostreams-watchdog-boot.service >/dev/null 2>&1 || true   # records this boot's shutdown; sends nothing now
    log_event start "Watchdog started."
    exit 0
fi

# When the input runs out (Ctrl+D, or a control panel that typed its answers
# and closed), leave quietly rather than with an error.
while true; do
    echo ""
    echo "=== AIOStreams Watchdog ==="
    echo "1) Status"
    echo "2) Start"
    echo "3) Stop"
    echo "4) Send test alert"
    echo "5) Change topic"
    echo "6) Extra alerts"
    echo "7) Recent events and stats"
    echo "8) Check now"
    echo "9) Uninstall"
    echo "10) Exit"
    read -rp "Choose an option [1-10]: " CHOICE || exit 0

    case "$CHOICE" in
        1) do_status ;;
        2) do_start ;;
        3) do_stop ;;
        4) do_test_alert || true ;;
        5) do_change_topic ;;
        6) do_extras ;;
        7) do_events ;;
        8) do_check_now ;;
        9) do_uninstall ;;
        # Exit was 0 until December 2026: still works, for habit and older panels
        10|0) exit 0 ;;
        *) warn "Not a valid option." ;;
    esac
done

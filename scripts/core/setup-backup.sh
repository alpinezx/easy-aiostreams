#!/usr/bin/env bash
#
# Backup and restore for Easy AIOStreams.
#
#   sudo bash /opt/aiostreams/setup-backup.sh                  menu
#   sudo bash /opt/aiostreams/setup-backup.sh backup           make a backup
#   sudo bash /opt/aiostreams/setup-backup.sh restore [file]   restore one
#   ... restore --check <file>         would it restore here without questions?
#   ... restore --same-server <file>   roll this install back, no questions
#   ... restore --same-server --without-vpn <file>   the same, answering the one question
#       a check can leave: start AIOStreams without the VPN it had switched off
#                                      (only after the check passes)
#   sudo bash /opt/aiostreams/setup-backup.sh schedule         scheduled backups:
#   ... schedule off | daily HH:MM | weekly <1-7> HH:MM        (1 Monday .. 7 Sunday)
#   sudo bash /opt/aiostreams/setup-backup.sh list             every backup here
#   ... keep <file> | unkeep <file>    never remove it (the panel's Lock), or stop
#
# setup-aiostreams.sh's own "backup" and "restore" commands and menu
# options hand over to this script, so either way works.

set -euo pipefail

# Resolved here, before anything can cd elsewhere.
SELF_SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)/$(basename "${BASH_SOURCE[0]}")"
SELF_DIR="$(dirname "$SELF_SCRIPT_PATH")"

info()  { printf '\n\033[1;34m==>\033[0m %s\n' "$1"; }
warn()  { printf '\033[1;33m!! \033[0m %s\n' "$1"; }
alert() { printf '\033[1;31m!! %s !!\033[0m\n' "$1"; }
error() {
    printf '\033[1;31mXX \033[0m %s\n' "$1"
    # a scheduled run leaves the reason for the watchdog's alert and the panel
    if [[ "${SCHEDULED_RUN:-false}" == true ]]; then last_run failed "$1"; fi
    exit 1
}
SCHEDULED_RUN=false   # true while the timer's run makes its backup

require_cmd() {
    command -v "$1" >/dev/null 2>&1
}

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
COMPOSE_FILE="$INSTALL_DIR/docker-compose.yml"
CADDYFILE="$INSTALL_DIR/Caddyfile"

# Where a missing setup-aiostreams.sh is fetched from. AIOS_BRANCH=dev to test.
RAW_BASE="https://raw.githubusercontent.com/alpinezx/easy-aiostreams/refs/heads/${AIOS_BRANCH:-main}/scripts/core"
MIGRATE_SCRIPT_URL="https://raw.githubusercontent.com/alpinezx/easy-aiostreams/refs/heads/migrate-to-opt/setup-aiostreams.sh"

# Root's home: where backup tarballs are written. Looked up rather than
# taken from $HOME, so a caller with HOME set elsewhere can't scatter
# tarballs into odd places.
ROOT_HOME="$(getent passwd root 2>/dev/null | cut -d: -f6)"
ROOT_HOME="${ROOT_HOME:-/root}"
BACKUP_HOME="$ROOT_HOME"

if [[ $EUID -ne 0 ]]; then
    error "Please run this script as root (or with sudo)."
fi

# Under sudo, $HOME is root's home, not the invoking user's, so a backup
# tarball scp'd into the user's own home wouldn't be found. Defaults to
# root's home, not $HOME, so a caller with HOME set elsewhere doesn't get a
# stray "user copy" of each backup there.
REAL_HOME="$ROOT_HOME"
if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
    sudo_home=$(getent passwd "$SUDO_USER" 2>/dev/null | cut -d: -f6)
    [[ -n "$sudo_home" && -d "$sudo_home" ]] && REAL_HOME="$sudo_home"
fi

for REQUIRED_CMD in curl tar; do
    require_cmd "$REQUIRED_CMD" || error "Required command '$REQUIRED_CMD' not found. Install it first (e.g. 'apt-get install -y $REQUIRED_CMD') and re-run this script."
done

# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------

do_backup() {
    [[ -f "$COMPOSE_FILE" ]] || error "No installation found at $INSTALL_DIR, nothing to back up."

    info "Backing up $INSTALL_DIR"
    echo "Included: compose files (SECRET_KEY + logins), Caddyfile + drop-ins,"
    echo "AIOStreams user configs (./data), vpn-state (WireGuard private key,"
    echo "if the VPN layer was ever set up), the Cloudflare Tunnel's token (if"
    echo "it's used), the add-ons' settings (including"
    echo "AIOMetadata's configurations and AIOManager's logins), and any original"
    echo "WireGuard .conf file(s) found in /root or your home directory (staged as a"
    echo "convenience copy, not required for the VPN layer itself to keep working)."
    echo "NOT included: Caddy's HTTPS certificates (they live in named Docker volumes"
    echo "and are re-issued automatically on any new server, dead weight in a backup)."
    echo ""

    if [[ -d "$INSTALL_DIR/watchdog-state" ]]; then
        if systemctl is-active --quiet aiostreams-watchdog.timer 2>/dev/null; then
            touch "$INSTALL_DIR/watchdog-state/was-active-at-backup"
        else
            rm -f "$INSTALL_DIR/watchdog-state/was-active-at-backup"
        fi
    fi

    # The retired webhook relay's markers, left by older backups: without them,
    # an older restore script leaves the relay off instead of starting it
    rm -f "$INSTALL_DIR"/webhook-relay-state/{was-active,boot-notify}-at-backup

    # Same idea again for MediaFlow Proxy Light: a separate compose stack on
    # aios_shared, not part of the main docker-compose.yml, so it needs its
    # own was-active marker to know whether to bring it back on restore.
    if [[ -d "$INSTALL_DIR/mediaflow-state" ]]; then
        if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx mediaflow-proxy-light; then
            touch "$INSTALL_DIR/mediaflow-state/was-active-at-backup"
        else
            rm -f "$INSTALL_DIR/mediaflow-state/was-active-at-backup"
        fi
    fi

    # And AIOMetadata, another compose stack of its own.
    if [[ -d "$INSTALL_DIR/aiometadata-state" ]]; then
        if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx aiometadata; then
            touch "$INSTALL_DIR/aiometadata-state/was-active-at-backup"
        else
            rm -f "$INSTALL_DIR/aiometadata-state/was-active-at-backup"
        fi
    fi

    # And AIOManager, a single container with a compose file of its own.
    if [[ -d "$INSTALL_DIR/aiomanager-state" ]]; then
        if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx aiomanager; then
            touch "$INSTALL_DIR/aiomanager-state/was-active-at-backup"
        else
            rm -f "$INSTALL_DIR/aiomanager-state/was-active-at-backup"
        fi
    fi

    # And for the control panel, so a restore brings it back only if it was
    # running.
    if [[ -f "$INSTALL_DIR/ui-state/config" ]]; then
        if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx aios-ui; then
            touch "$INSTALL_DIR/ui-state/was-active-at-backup"
        else
            rm -f "$INSTALL_DIR/ui-state/was-active-at-backup"
        fi
    fi
    # Tells a restore which of the markers above this backup can have.
    # Format 2 added the panel's, format 3 the webhook's reboot notification,
    # format 4 the backup schedule (backup-schedule, absent when it's off),
    # format 5 AIOMetadata's, format 6 AIOManager's, format 7 the scheduled
    # restart (restart-schedule, absent when it's off), format 8 automatic
    # updates for Caddy and the tunnel (auto-updates, absent when they're off).
    # The AIOStreams build is only there for the control panel to show on the
    # backup; a restore doesn't act on it, so it doesn't change the format.
    # Read now, before AIOStreams is paused below. Its image is distroless,
    # with node at /nodejs/bin/node; plain node covers older images.
    local build="" node
    for node in /nodejs/bin/node node; do
        build=$(docker exec aiostreams "$node" -p \
            "const m=require('/app/resources/metadata.json');m.version+' '+m.tag" 2>/dev/null) && break
        build=""
    done
    {
        printf '# Written by setup-backup.sh with each backup.\nformat=8\n'
        if [[ "$build" =~ ^([0-9]+\.[0-9]+\.[0-9]+)\ (v[0-9]+\.[0-9]+\.[0-9]+|[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]{4}-nightly)$ ]]; then
            printf 'aiostreams_version=%s\naiostreams_tag=%s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}"
        fi
    } > "$INSTALL_DIR/backup-info"

    if [[ -d "$INSTALL_DIR/vpn-state" ]]; then
        local conf_stage_dir="$INSTALL_DIR/vpn-state/original-confs"
        rm -rf "$conf_stage_dir"
        local conf_scan_dirs=("/root")
        [[ "$REAL_HOME" != "/root" ]] && conf_scan_dirs+=("$REAL_HOME")
        local conf_candidates=() conf_staged_count=0 conf_staged_names=() f
        while IFS= read -r -d '' f; do
            conf_candidates+=("$f")
        done < <(find "${conf_scan_dirs[@]}" -maxdepth 1 -type f -name '*.conf' -print0 2>/dev/null)
        for f in "${conf_candidates[@]}"; do
            if grep -qi '^\[Interface\]' "$f" 2>/dev/null && \
               grep -qi '^\[Peer\]' "$f" 2>/dev/null && \
               grep -qi '^PrivateKey' "$f" 2>/dev/null && \
               grep -qi '^Endpoint' "$f" 2>/dev/null; then
                local dest_subdir="user"
                [[ "$(dirname "$f")" == "/root" ]] && dest_subdir="root"
                mkdir -p "$conf_stage_dir/$dest_subdir"
                if cp -- "$f" "$conf_stage_dir/$dest_subdir/$(basename "$f")" 2>/dev/null; then
                    chmod 600 "$conf_stage_dir/$dest_subdir/$(basename "$f")"
                    conf_staged_count=$((conf_staged_count + 1))
                    conf_staged_names+=("$f")
                fi
            fi
        done
        if (( conf_staged_count > 0 )); then
            echo "Also staging $conf_staged_count original WireGuard .conf file(s) for restore convenience:"
            for f in "${conf_staged_names[@]}"; do
                echo "  - $f"
            done
            echo ""
        fi
    fi

    local ts out size ip tar_status user_copy="" prefix="aiostreams-backup"
    # Scheduled ones carry it in their name: only those are ever removed to make room
    $SCHEDULED_RUN && prefix="aiostreams-backup-scheduled"
    ts=$(date +%Y%m%d-%H%M%S)
    out="$BACKUP_HOME/${prefix}-${ts}.tar.gz"
    BACKUP_WRITTEN=""
    # umask is process-wide, so scope it to a subshell so it doesn't leak
    # into files written later this session.
    # caddy-logs is MediaFlow's access log for fail2ban: regenerated on its
    # own, can grow to around 1GB, and holds full stream URLs (which can
    # include the MediaFlow API password). Nothing a restore needs.
    # AIOStreams writes to its database every few seconds. Freeze it while
    # the archive is written so the database is copied in one piece, not
    # caught mid-write. A pause keeps it running (no restart, no VPN
    # re-check), and the trap unfreezes it however this script ends.
    # AIOMetadata's and AIOManager's databases get the same treatment. A
    # paused AIOManager has its database, -wal and -shm files and
    # server_secret.key all at rest, so they're copied as one.
    local paused=() names c started base n=()
    base="$(basename "$INSTALL_DIR")"
    # When the containers came back, for the control panel: a paused container
    # shows as unhealthy until its next health check (AIOMetadata's and
    # AIOManager's run every 30s) and AIOMetadata logs the pause as its event
    # loop stalling, so the panel needs to tell a backup's pause from real
    # trouble. One time per line; only the last two days are kept (the panel
    # looks back one). This server's own record: never in a backup, kept on
    # restore, cleared by nothing in the panel.
    note_resumed() {
        local f="$INSTALL_DIR/backup-resumes" now
        now=$(date +%s)
        { if [[ -f "$f" ]]; then awk -v c=$((now - 172800)) '$1 ~ /^[0-9]+$/ && $1 >= c' "$f"; fi
          echo "$now"; } > "$f.tmp" 2>/dev/null \
            && chmod 640 "$f.tmp" && mv -f -- "$f.tmp" "$f" || rm -f -- "$f.tmp"
    }
    for c in aiostreams aiometadata aiomanager; do
        if [[ "$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null)" == "running" ]] \
            && docker pause "$c" >/dev/null 2>&1; then
            paused+=("$c")
        fi
    done
    if (( ${#paused[@]} )); then
        # shellcheck disable=SC2064  # expand now: the list is local
        trap "docker unpause ${paused[*]} >/dev/null 2>&1 || true; note_resumed" EXIT
        for c in "${paused[@]}"; do
            case "$c" in
                aiostreams) n+=("AIOStreams") ;;
                aiometadata) n+=("AIOMetadata") ;;
                aiomanager) n+=("AIOManager") ;;
            esac
        done
        names="${n[0]}"
        (( ${#n[@]} == 2 )) && names="${n[0]} and ${n[1]}"
        (( ${#n[@]} == 3 )) && names="${n[0]}, ${n[1]} and ${n[2]}"
        echo "Pausing $names while the backup is written, so the databases are copied cleanly..."
    fi
    started=$SECONDS
    # Sorted, so backup-info sits near the start and the panel can read it
    # without unpacking the whole archive. AIOMetadata's lookup files (about
    # 50 MB) are left out: it downloads them again when it starts. So are its
    # poster cache (poster-cache/, filled only if the built-in image cache is
    # switched on) and its metadata cold store (metacache.sqlite and its
    # journal files, only if that is switched on): both rebuild themselves and
    # can grow to gigabytes. So are AIOManager's debug traces, written only
    # when tracing is switched on.
    if ( umask 077; tar --warning=no-file-changed --sort=name --exclude="$base/caddy-logs" \
            --exclude="$base/public-ip" --exclude="$base/backup-last-run" --exclude="$base/backup-resumes" \
            --exclude="$base/aiometadata-state/data/*.cache" --exclude="$base/aiometadata-state/data/imdb-ratings.bin" \
            --exclude="$base/aiometadata-state/data/poster-cache" --exclude="$base/aiometadata-state/data/metacache.sqlite*" \
            --exclude="$base/aiomanager-state/data/trace.log*" \
            -czf "$out" -C "$(dirname "$INSTALL_DIR")" "$base" ); then
        tar_status=0
    else
        tar_status=$?
    fi
    if (( ${#paused[@]} )); then
        docker unpause "${paused[@]}" >/dev/null 2>&1 || warn "Couldn't unpause everything. Run: docker unpause ${paused[*]}"
        trap - EXIT
        note_resumed
        echo "$names resumed (paused for $((SECONDS - started))s)."
    fi
    # GNU tar: 0 = clean, 1 = file changed while being read (archive still
    # usable), 2+ = genuinely failed.
    if (( tar_status > 1 )); then
        rm -f "$out"
        error "Backup failed. The archive was removed and no backup was written."
    fi
    if (( tar_status == 1 )); then
        warn "Some files changed while the archive was being read. The backup is complete and"
        warn "restorable, but data written during the sweep may not be captured consistently."
    fi
    chmod 600 "$out"
    size=$(du -h "$out" | cut -f1)

    echo -e "Backup written: \033[1;36m$out\033[0m (${size})"
    BACKUP_WRITTEN="$out"
    # A scheduled one runs unattended: one copy, in root's home, and none of the advice below
    $SCHEDULED_RUN && return 0

    # The address to scp from. At home (a tunnel, or a public-ip file) it's the
    # network card's own: the public address is the router's, which doesn't
    # forward SSH. On a VPS it's the public one, as the card may only have a
    # private address behind NAT (Oracle, AWS).
    ip=$(hostname -I 2>/dev/null | awk '{print $1}')
    if [[ ! -f "$INSTALL_DIR/tunnel-state/token.env" && ! -f "$PUBLIC_IP_FILE" ]]; then
        find_public_ip
        [[ -n "$PUBLIC_IP" ]] && ip=$PUBLIC_IP
    fi

    # Under sudo, $REAL_HOME differs from root's home, also drop a copy
    # there so the invoking user can access it directly.
    if [[ "$REAL_HOME" != "$BACKUP_HOME" ]]; then
        user_copy="$REAL_HOME/aiostreams-backup-${ts}.tar.gz"
        if cp -- "$out" "$user_copy" 2>/dev/null; then
            chmod 600 "$user_copy"
            if [[ -n "${SUDO_UID:-}" && -n "${SUDO_GID:-}" ]]; then
                chown "$SUDO_UID:$SUDO_GID" "$user_copy" 2>/dev/null || true
            fi
            echo -e "Also copied to: \033[1;36m$user_copy\033[0m (owned by $SUDO_USER, so you can scp it directly)"
        else
            warn "Could not also copy the backup to $REAL_HOME. The copy in $BACKUP_HOME above is still good."
            user_copy=""
        fi
    fi
    echo ""
    echo "Copy it OFF this server now, from your local machine:"
    if [[ -n "$user_copy" ]]; then
        echo -e "  \033[1;36mscp ${SUDO_USER}@${ip:-<server-ip>}:${user_copy} .\033[0m"
    else
        echo -e "  \033[1;36mscp root@${ip:-<server-ip>}:${out} .\033[0m"
    fi
    echo ""
    echo "To move to a new server: copy the tarball over, download setup-aiostreams.sh"
    echo "there as in the Quick start, then run:"
    echo -e "  \033[1;36msudo bash setup-aiostreams.sh restore aiostreams-backup-${ts}.tar.gz\033[0m"
    echo ""
    warn "This file contains your SECRET_KEY, all logins, and (if present) your"
    warn "WireGuard PRIVATE KEY. Treat it like a password: store it somewhere"
    warn "encrypted, never share it, and delete old copies you no longer need."
    if [[ -n "$user_copy" ]]; then
        warn "That applies to BOTH copies above, delete the one in $BACKUP_HOME too once you're done."
    fi
    if [[ -t 0 ]]; then
        read -rp "Continue now that you've read this... " _
    fi
    return 0
}

# ---------------------------------------------------------------------------
# Scheduled backups
# ---------------------------------------------------------------------------
# Off until switched on (here, or the control panel's Backup & Restore page).
# The setting lives in the install folder, so a backup carries it and a
# restore puts the timer back; the timer itself is a systemd unit outside it.
# Each run leaves its result in backup-last-run ("epoch|ok|text", or failed,
# skipped, or running while it works), which the watchdog turns into an
# alert and the panel shows.
SCHEDULE_FILE="$INSTALL_DIR/backup-schedule"
LAST_RUN_FILE="$INSTALL_DIR/backup-last-run"
BACKUP_UNIT="aiostreams-backup"
BACKUP_SERVICE_FILE="/etc/systemd/system/$BACKUP_UNIT.service"
BACKUP_TIMER_FILE="/etc/systemd/system/$BACKUP_UNIT.timer"
SCHEDULED_KEEP=7        # scheduled backups kept; older ones go, unless locked
SCHEDULED_DISK_PCT=90   # skip when the disk is this full (the watchdog's disk warning starts here too)
DAY_NAMES=(Monday Tuesday Wednesday Thursday Friday Saturday Sunday)
SYSTEMD_DAYS=(Mon Tue Wed Thu Fri Sat Sun)

schedule_get() {
    grep -m1 -oP "^$1=\K.*" "$SCHEDULE_FILE" 2>/dev/null || true
}

# "daily at 04:00", "weekly, Sundays at 04:00", or "off"
schedule_text() {
    local every day time
    every=$(schedule_get every)
    day=$(schedule_get day)
    time=$(schedule_get time)
    case "$every" in
        daily) echo "daily at $time" ;;
        weekly) echo "weekly, ${DAY_NAMES[$(( ${day:-7} - 1 ))]}s at $time" ;;
        *) echo "off" ;;
    esac
}

server_tz() {
    local tz
    tz=$(timedatectl show -p Timezone --value 2>/dev/null) || tz=""
    [[ -n "$tz" ]] || tz=$(readlink -f /etc/localtime 2>/dev/null | sed 's|.*/zoneinfo/||')
    echo "${tz:-UTC}"
}

last_run() {
    printf '%s|%s|%s\n' "$(date +%s)" "$1" "${2//$'\n'/ }" > "$LAST_RUN_FILE"
}

# Brings the systemd timer in line with backup-schedule: written and started
# when it says daily or weekly, stopped and removed when it's off or missing.
# "fresh" (a time just set): counts from now. Persistent=true runs one missed
# while the server was off, and systemd judges "missed" from when the timer
# last fired, so a new time whose slot came after that would run at once.
schedule_apply() {
    local every day time cal
    every=$(schedule_get every)
    day=$(schedule_get day)
    time=$(schedule_get time)
    if [[ "$every" =~ ^(daily|weekly)$ && "$time" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] \
        && [[ "$every" == daily || "$day" =~ ^[1-7]$ ]]; then
        if [[ "${1:-}" == fresh ]]; then
            # Stopped first, so the reload below can't fire it on the old memory;
            # starting it again reads the last-fired time from this stamp
            systemctl stop "$BACKUP_UNIT.timer" >/dev/null 2>&1 || true
            mkdir -p /var/lib/systemd/timers
            touch "/var/lib/systemd/timers/stamp-$BACKUP_UNIT.timer"
        fi
        cal="*-*-* $time:00"
        if [[ "$every" == weekly ]]; then cal="${SYSTEMD_DAYS[$((day - 1))]} $cal"; fi
        cat > "$BACKUP_SERVICE_FILE" <<EOF
[Unit]
Description=Easy AIOStreams scheduled backup
After=docker.service network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash $INSTALL_DIR/setup-backup.sh scheduled
Nice=10
TimeoutStartSec=3600
EOF
        cat > "$BACKUP_TIMER_FILE" <<EOF
[Unit]
Description=Easy AIOStreams scheduled backup ($(schedule_text))

[Timer]
OnCalendar=$cal
# One missed while the server was off runs soon after it's back
Persistent=true

[Install]
WantedBy=timers.target
EOF
        systemctl daemon-reload
        systemctl enable "$BACKUP_UNIT.timer" >/dev/null 2>&1 || return 1
        systemctl restart "$BACKUP_UNIT.timer" >/dev/null 2>&1 || return 1   # takes a changed time
    elif [[ -f "$BACKUP_TIMER_FILE" || -f "$BACKUP_SERVICE_FILE" ]]; then
        systemctl disable --now "$BACKUP_UNIT.timer" >/dev/null 2>&1 || true
        rm -f "$BACKUP_TIMER_FILE" "$BACKUP_SERVICE_FILE"
        systemctl daemon-reload
    fi
    return 0
}

# schedule off | daily HH:MM | weekly <1-7> HH:MM, without questions
schedule_set() {
    local every="$1" day="" time=""
    case "$every" in
        off) ;;
        daily) time="${2:-}" ;;
        weekly) day="${2:-}"; time="${3:-}" ;;
        *) error "Usage: schedule off | daily HH:MM | weekly <1-7> HH:MM (1 Monday .. 7 Sunday)" ;;
    esac
    if [[ "$every" != off ]]; then
        [[ "$time" =~ ^([01]?[0-9]|2[0-3]):[0-5][0-9]$ ]] || error "Use a 24-hour time, HH:MM (for example 04:00)."
        time=$(printf '%02d:%02d' "$((10#${time%%:*}))" "$((10#${time##*:}))")
        [[ "$every" == daily || "$day" =~ ^[1-7]$ ]] || error "Pick a day from 1 (Monday) to 7 (Sunday)."
    fi
    [[ -f "$COMPOSE_FILE" ]] || error "No installation found at $INSTALL_DIR."
    if [[ "$every" == off ]]; then
        rm -f "$SCHEDULE_FILE"
    else
        {
            echo "# Scheduled backups: set with setup-backup.sh schedule, or the control panel"
            echo "every=$every"
            if [[ -n "$day" ]]; then echo "day=$day"; fi
            echo "time=$time"
        } > "$SCHEDULE_FILE.tmp"
        mv "$SCHEDULE_FILE.tmp" "$SCHEDULE_FILE"
    fi
    schedule_apply fresh || error "Couldn't start the timer. See: systemctl status $BACKUP_UNIT.timer"
    if [[ "$every" == off ]]; then
        echo "Scheduled backups: off. Backups already made stay where they are."
    else
        echo "Scheduled backups: $(schedule_text), server time ($(server_tz)). The newest $SCHEDULED_KEEP are kept."
    fi
}

# What the last scheduled run did, in a line
last_run_text() {
    local at status text
    [[ -f "$LAST_RUN_FILE" ]] || return 0
    IFS='|' read -r at status text < "$LAST_RUN_FILE" || return 0
    [[ "$at" =~ ^[0-9]+$ ]] || return 0
    case "$status" in
        ok) echo "Last run: $(date -d "@$at" '+%a %d %b, %H:%M'). $text" ;;
        skipped) echo "Last run: $(date -d "@$at" '+%a %d %b, %H:%M'), skipped. $text" ;;
        running) echo "Running now, since $(date -d "@$at" '+%H:%M')." ;;
        *) echo "Last run: $(date -d "@$at" '+%a %d %b, %H:%M'), failed. $text" ;;
    esac
}

schedule_status() {
    echo "Scheduled backups: $(schedule_text)$( [[ -f "$SCHEDULE_FILE" ]] && echo ", server time ($(server_tz)), the newest $SCHEDULED_KEEP kept")"
    last_run_text
    if [[ -f "$SCHEDULE_FILE" ]] && ! systemctl is-active --quiet "$BACKUP_UNIT.timer" 2>/dev/null; then
        warn "The timer isn't running. Set the schedule again to start it."
    fi
    return 0
}

schedule_menu() {
    local c d t
    echo ""
    schedule_status
    echo ""
    echo "  1) Daily"
    echo "  2) Weekly"
    echo "  3) Off"
    echo "  0) Back"
    read -rp "Choose [0-3]: " c || return 0
    t=$(schedule_get time)
    t=${t:-04:00}
    case "$c" in
        1)
            read -rp "Time, 24-hour HH:MM, server time ($(server_tz)) [Enter for $t]: " d || return 0
            schedule_set daily "${d:-$t}"
            ;;
        2)
            echo "Days: 1 Monday, 2 Tuesday, 3 Wednesday, 4 Thursday, 5 Friday, 6 Saturday, 7 Sunday"
            read -rp "Day [Enter for 7]: " d || return 0
            local day=${d:-7}
            read -rp "Time, 24-hour HH:MM, server time ($(server_tz)) [Enter for $t]: " d || return 0
            schedule_set weekly "$day" "${d:-$t}"
            ;;
        3) schedule_set off ;;
        *) return 0 ;;
    esac
}

# Keeps the newest $SCHEDULED_KEEP scheduled backups. Only names with
# "-scheduled-" are looked at, so the ones you make and the ones made before
# an update never are. Locked ones (the control panel's Lock) are skipped
# and don't count towards the number kept.
PRUNED=0
prune_scheduled() {
    local meta="$INSTALL_DIR/ui-state/backup-meta.json" locked="" f name kept=0 d
    PRUNED=0
    if [[ -s "$meta" ]]; then
        if ! command -v python3 >/dev/null 2>&1; then
            warn "python3 isn't here to read which backups are locked, so none were removed."
            return 0
        fi
        if ! locked=$(python3 -c 'import json, sys
d = json.load(open(sys.argv[1]))
print("\n".join(k for k, v in d.items() if isinstance(v, dict) and v.get("locked")))' "$meta" 2>/dev/null); then
            warn "Couldn't read which backups are locked, so none were removed."
            return 0
        fi
    fi
    while IFS= read -r f; do
        name=$(basename "$f")
        if grep -qxF -- "$name" <<< "$locked"; then continue; fi
        kept=$((kept + 1))
        if (( kept <= SCHEDULED_KEEP )); then continue; fi
        rm -f -- "$f"
        for d in /home/*/; do
            if [[ -f "$d$name" ]]; then rm -f -- "$d$name"; fi
        done
        PRUNED=$((PRUNED + 1))
    done < <(find "$BACKUP_HOME" -maxdepth 1 -type f -name 'aiostreams-backup-scheduled-*.tar.gz' -printf '%f\n' 2>/dev/null \
        | sort -r | sed "s|^|$BACKUP_HOME/|")
    return 0
}

# What the timer runs. Every way it ends leaves a line in backup-last-run.
do_scheduled() {
    [[ -f "$SCHEDULE_FILE" ]] || { echo "Scheduled backups are off. Nothing to do."; return 0; }
    [[ -f "$COMPOSE_FILE" ]] || { echo "No installation found at $INSTALL_DIR."; return 0; }
    # One the server was off for runs just after boot: give the containers time to start first
    local up
    up=$(cut -d. -f1 /proc/uptime)
    if (( up < 300 )); then sleep $((300 - up)); fi
    if pgrep -f 'setup-(backup|aiostreams)\.sh restore' >/dev/null 2>&1; then
        last_run skipped "A restore was running, so no backup was made."
        echo "A restore is running. Skipped."
        return 0
    fi
    local pct avail newest need size
    read -r pct avail < <(df -P -B1 "$BACKUP_HOME" 2>/dev/null | awk 'NR == 2 {sub("%", "", $5); print $5, $4}') || true
    newest=$(find "$BACKUP_HOME" -maxdepth 1 -type f -name 'aiostreams-backup-*.tar.gz' -printf '%T@ %s\n' 2>/dev/null | sort -rn | head -n 1 | cut -d' ' -f2)
    need=$(( 2 * ${newest:-50000000} ))
    if [[ "$pct" =~ ^[0-9]+$ && "$avail" =~ ^[0-9]+$ ]] && (( pct >= SCHEDULED_DISK_PCT || avail < need )); then
        last_run skipped "The disk is ${pct}% full, so no backup was made. Free up space or delete old backups."
        echo "Disk ${pct}% full. Skipped."
        return 0
    fi
    # "running" while it works. If it stops without saying why, the watchdog
    # reports it as failed after an hour with this text; error() writes its own.
    last_run running "The backup stopped partway. Check: sudo journalctl -u $BACKUP_UNIT"
    SCHEDULED_RUN=true
    do_backup
    if [[ -z "$BACKUP_WRITTEN" ]] || ! tar -tzf "$BACKUP_WRITTEN" >/dev/null 2>&1; then
        [[ -n "$BACKUP_WRITTEN" ]] && rm -f -- "$BACKUP_WRITTEN"
        error "The new backup couldn't be read, so it was removed. Older backups were kept."
    fi
    size=$(du -h "$BACKUP_WRITTEN" | cut -f1)
    prune_scheduled
    local msg
    msg="$(basename "$BACKUP_WRITTEN"), ${size}B."
    if (( PRUNED == 1 )); then msg+=" Removed 1 old backup."; fi
    if (( PRUNED > 1 )); then msg+=" Removed $PRUNED old backups."; fi
    last_run ok "$msg"
    echo "$msg"
    return 0
}

# ---------------------------------------------------------------------------
# Keeping a backup for good (the control panel's Lock), over SSH
# ---------------------------------------------------------------------------
# Locks live in ui-state/backup-meta.json, the same list the panel keeps (with
# its notes), so locking here shows as Locked there and the other way round.
# Scheduled backups never remove a locked one.
BACKUP_META="$INSTALL_DIR/ui-state/backup-meta.json"

# Every backup on this server, newest first, one per line: "epoch|size|name|dir"
list_backup_files() {
    { find "$ROOT_HOME" "$INSTALL_DIR" -maxdepth 1 -type f -name 'aiostreams-backup-*.tar.gz' -printf '%T@|%s|%f|%h\n'
      find /home -mindepth 2 -maxdepth 2 -type f -name 'aiostreams-backup-*.tar.gz' -printf '%T@|%s|%f|%h\n'; } 2>/dev/null \
        | sort -t'|' -k3,3 -u | sort -t'|' -k1,1 -rn | sed 's/^\([0-9]*\)\.[0-9]*|/\1|/'
}

# Names locked in the panel's list, one per line
locked_backups() {
    [[ -s "$BACKUP_META" ]] || return 0
    python3 -c 'import json, sys
d = json.load(open(sys.argv[1]))
print("\n".join(k for k, v in d.items() if isinstance(v, dict) and v.get("locked")))' "$BACKUP_META" 2>/dev/null || true
}

# keep <name> on|off
set_backup_kept() {
    local name="$1" on="$2"
    name=$(basename -- "$name")
    [[ "$name" =~ ^aiostreams-backup-[0-9A-Za-z._-]+\.tar\.gz$ ]] || error "Give a backup's file name, like aiostreams-backup-20261019-205851.tar.gz."
    list_backup_files | cut -d'|' -f3 | grep -qxF -- "$name" || error "There's no backup called $name on this server."
    command -v python3 >/dev/null 2>&1 || error "python3 is needed to update the list of kept backups."
    if [[ ! -d "$INSTALL_DIR/ui-state" ]]; then mkdir -p "$INSTALL_DIR/ui-state"; chmod 700 "$INSTALL_DIR/ui-state"; fi
    python3 - "$BACKUP_META" "$name" "$on" <<'PY' || error "Couldn't read $BACKUP_META, so nothing was changed."
import json, os, sys
path, name, on = sys.argv[1:4]
data = {}
if os.path.exists(path) and os.path.getsize(path):
    data = json.load(open(path))          # unreadable: stop, rather than lose the panel's notes
    if not isinstance(data, dict):
        sys.exit(1)
cur = data.get(name) if isinstance(data.get(name), dict) else {}
if on == "on":
    cur["locked"] = True
else:
    cur.pop("locked", None)
if cur:
    data[name] = cur
else:
    data.pop(name, None)
with open(path + ".tmp", "w") as fh:
    json.dump(data, fh)
os.replace(path + ".tmp", path)
PY
    if [[ "$on" == on ]]; then
        echo "Kept: $name won't be removed by scheduled backups, and the control panel shows it as Locked."
    else
        echo "No longer kept: $name. If it's a scheduled one, it's removed once 7 newer scheduled ones exist."
    fi
}

# Every backup, newest first, numbered, with Scheduled and Kept marks
show_backups() {
    local rows=() line at size name dir locked i now age
    while IFS= read -r line; do rows+=("$line"); done < <(list_backup_files)
    if (( ${#rows[@]} == 0 )); then echo "No backups on this server yet."; return 1; fi
    locked=$(locked_backups)
    now=$(date +%s)
    for i in "${!rows[@]}"; do
        IFS='|' read -r at size name dir <<< "${rows[$i]}"
        age=$(( (now - at) / 86400 ))
        printf '  %2d) %s  %s, %s%s%s\n' "$((i + 1))" "$name" "$(numfmt --to=iec --suffix=B "$size" 2>/dev/null || echo "$size")" \
            "$( (( age == 0 )) && echo today || echo "$age day$( (( age == 1 )) || echo s) ago")" \
            "$([[ "$name" == *-scheduled-* ]] && echo ", scheduled")" \
            "$(grep -qxF -- "$name" <<< "$locked" && echo ", KEPT")"
    done
    return 0
}

keep_menu() {
    local rows=() line n name
    echo ""
    show_backups || return 0
    while IFS= read -r line; do rows+=("$line"); done < <(list_backup_files)
    echo ""
    echo "Kept backups are never removed by scheduled backups (the control panel calls them Locked)."
    read -rp "Number to keep, or to stop keeping, or Enter to go back: " n || return 0
    [[ -n "$n" ]] || return 0
    if ! [[ "$n" =~ ^[0-9]+$ ]] || (( n < 1 || n > ${#rows[@]} )); then warn "Not one of the numbers above."; return 0; fi
    name=$(cut -d'|' -f3 <<< "${rows[$((n - 1))]}")
    if grep -qxF -- "$name" <<< "$(locked_backups)"; then set_backup_kept "$name" off; else set_backup_kept "$name" on; fi
}

# ---------------------------------------------------------------------------
# Restore helpers
# ---------------------------------------------------------------------------

# Set when the person moves the main domain during a restore, so the
# summary doesn't promise that installed addons keep working.
RESTORE_OLD_DOMAIN=""

# The main site's domain: the Caddyfile's first site, after the Cloudflare
# Tunnel's settings block when there is one (setup-tunnel.sh). Reads the
# file given, or the Caddyfile text on stdin with "-".
caddy_domain() {
    local f="${1:-$CADDYFILE}"
    [[ "$f" == - ]] && f=/dev/stdin
    grep -m1 -oP '^[A-Za-z0-9.-]+\.[A-Za-z0-9-]+(?=\s*\{)' "$f" 2>/dev/null || true
}

tunnel_active() { [[ -s "$INSTALL_DIR/tunnel-state/token.env" ]]; }

# Points the main site at a new domain: the Caddyfile's first site (after a
# tunnel's block), the VPN layer's saved copies, the compose file's BASE_URL
# (or the VPN toggle would bring the old name back) and CREDENTIALS.txt.
set_main_domain() {
    local old="$1" new="$2" f old_re
    [[ -n "$RESTORE_OLD_DOMAIN" ]] || RESTORE_OLD_DOMAIN="$old"
    for f in "$CADDYFILE" "$INSTALL_DIR/vpn-state/Caddyfile.direct" "$INSTALL_DIR/vpn-state/Caddyfile.vpn"; do
        [[ -f "$f" ]] && sed -i "0,/^[A-Za-z0-9.-]\+\.[A-Za-z0-9-]\+[[:space:]]*{/s//${new} {/" "$f"
    done
    for f in "${COMPOSE_FILE:-}" "$INSTALL_DIR/vpn-state/docker-compose.direct.yml" "$INSTALL_DIR/vpn-state/docker-compose.vpn.yml"; do
        [[ -f "$f" ]] && sed -i "s|BASE_URL=https://[^\"[:space:]]*|BASE_URL=https://${new}|" "$f"
    done
    old_re=$(printf '%s' "$old" | sed 's/[.]/\\./g')
    [[ -f "$INSTALL_DIR/CREDENTIALS.txt" ]] && sed -i "s|https://${old_re}\b|https://${new}|g" "$INSTALL_DIR/CREDENTIALS.txt"
    return 0
}

# Through a Cloudflare Tunnel the domains point at Cloudflare, so there's no DNS
# to check. The one thing to say: the old server must not run the same tunnel.
tunnel_restore_note() {
    [[ -n "${TUNNEL_JUST_ON:-}" ]] && return 0   # set up by this restore: nothing else runs it
    echo ""
    echo "This backup uses a Cloudflare Tunnel, so its domains point at Cloudflare and"
    echo "need no change. If the server it came from still runs, stop it (or its tunnel):"
    echo "two servers running the same tunnel both take visitors, half each."
}

# A restore runs this against its unpacked copy (in_staged), before the swap,
# so Abort changes nothing. Through a tunnel there's nothing to check: the
# restore says what matters (tunnel_restore_note) once the backup is in place.
check_restored_domain_dns() {
    [[ -f "$CADDYFILE" ]] || return 0   # nothing to check against
    tunnel_active && return 0
    local domain
    domain=$(caddy_domain)
    [[ -n "$domain" ]] || return 0

    local retry_interval="${DNS_RETRY_INTERVAL:-15}"
    local retry_max="${DNS_RETRY_MAX:-600}"

    while true; do
        echo ""
        echo "Checking DNS for the restored domain ($domain)..."

        local resolved_ip
        if require_cmd getent; then
            resolved_ip=$(getent ahostsv4 "$domain" 2>/dev/null | awk '{ print $1 }' | head -n1 || true)
        else
            resolved_ip=$(ping -c1 "$domain" 2>/dev/null | awk -F'[()]' '/PING/{print $2}' || true)
        fi

        local public_ip svc
        public_ip=$(public_ip_override)
        if [[ -z "$public_ip" ]]; then
            for svc in "https://ifconfig.me" "https://icanhazip.com" "https://ipinfo.io/ip"; do
                public_ip=$(curl -fs4 --max-time 4 "$svc" 2>/dev/null | tr -d ' \n') && [[ -n "$public_ip" ]] && break
            done
        fi

        if [[ -n "$resolved_ip" && -n "$public_ip" && "$resolved_ip" == "$public_ip" ]]; then
            echo "Resolved $domain -> $resolved_ip, matches this server. Good to go."
            return 0
        fi

        if [[ -z "$resolved_ip" ]]; then
            warn "$domain does not resolve yet."
        elif [[ -z "$public_ip" ]]; then
            warn "Resolved $domain -> $resolved_ip, but couldn't determine this server's own public IP to compare it against."
        else
            echo ""
            alert "DOMAIN / SERVER MISMATCH"
            alert "$domain currently resolves to $resolved_ip, but THIS server's public IP is $public_ip."
            alert "That usually means DNS is still pointing at the OLD server (or hasn't propagated yet)."
        fi
        warn "Starting the stack now will likely fail to get an HTTPS certificate."
        # The check just before a same-server restore found DNS pointing
        # here, so this is a blip: go on, as the check said it would.
        if $UNATTENDED; then
            warn "Continuing anyway: it pointed here moments ago, and this server keeps its certificate."
            return 0
        fi

        echo ""
        echo "What would you like to do?"
        echo "  1) Re-check DNS now (do this after updating your A record)"
        echo "  2) Wait and auto-retry every ${retry_interval}s (up to $((retry_max/60)) min) while DNS propagates"
        echo "  3) Enter a different domain (fixes a typo, or use a new domain for this restore)"
        echo "  4) Continue anyway (not recommended, cert will likely fail)"
        echo "  5) Abort restore"
        read -rp "Choice [1-5]: " CHOICE

        case "$CHOICE" in
            1)
                continue
                ;;
            2)
                echo "Waiting for DNS to propagate (checking every ${retry_interval}s)... Ctrl+C to stop waiting."
                local waited=0 recheck
                while (( waited < retry_max )); do
                    sleep "$retry_interval"
                    waited=$((waited + retry_interval))
                    if require_cmd getent; then
                        recheck=$(getent ahostsv4 "$domain" 2>/dev/null | awk '{ print $1 }' | head -n1 || true)
                    else
                        recheck=$(ping -c1 "$domain" 2>/dev/null | awk -F'[()]' '/PING/{print $2}' || true)
                    fi
                    echo "  [${waited}s] $domain -> ${recheck:-<not resolving>}"
                    if [[ -n "$recheck" && -n "$public_ip" && "$recheck" == "$public_ip" ]]; then
                        echo "DNS now matches this server."
                        return 0
                    fi
                done
                warn "Still not matching after $((retry_max/60)) minutes. Back to the menu."
                continue
                ;;
            3)
                local new_domain
                read -rp "Enter the correct domain for this instance: " new_domain
                new_domain=$(echo "$new_domain" | xargs)
                if [[ -z "$new_domain" ]]; then
                    warn "Domain cannot be empty."
                    continue
                fi
                if [[ "$new_domain" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
                    warn "Please enter a domain name, not an IP address. Caddy needs a domain to issue an HTTPS certificate."
                    continue
                fi
                # Hostname-safe chars only. This gets spliced into sed
                # expressions below, so '/', '|', '{', '}', '#' would break
                # the sed call or inject a stray Caddyfile directive.
                if [[ ! "$new_domain" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]]; then
                    warn "Domain can only contain letters, numbers, dots, and hyphens (e.g. streams.example.com)."
                    continue
                fi
                set_main_domain "$domain" "$new_domain"
                domain="$new_domain"
                echo "Caddyfile and compose file's BASE_URL updated to use $domain. Re-checking..."
                continue
                ;;
            4)
                warn "Continuing anyway, Caddy will likely fail to get a cert until this is fixed."
                return 0
                ;;
            5)
                error "Restore aborted. Nothing was changed on this server. Fix DNS (or the domain) and run the restore again when ready."
                ;;
            *)
                warn "Not a valid choice."
                continue
                ;;
        esac
    done
}

# Puts a saved copy of a script into an install folder (the restore's staged
# one) when it's missing there or different. The copy being run wins over
# the backup's, so a restore always finishes with the newest scripts you have.
install_script_copy() {
    local src="$1" dest="$3/$2"
    [[ -n "$src" && -f "$src" ]] || return 0
    if [[ ! -f "$dest" ]] || ! cmp -s "$src" "$dest"; then
        cp -- "$src" "$dest" && chmod 755 "$dest"
    fi
    return 0
}

# Finds the setup-script for an add-on: the install folder first, then next
# to this script.
find_script() {
    local name="$1" candidate
    for candidate in "$INSTALL_DIR/$name" "$SELF_DIR/$name"; do
        if [[ -f "$candidate" ]]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 0
}

# ---------------------------------------------------------------------------
# Add-ons, as far as a restore is concerned
# ---------------------------------------------------------------------------

# The add-ons with a subdomain of their own:
# id|name|state folder|Caddy site file|container
ADDONS=(
    "mediaflow|MediaFlow Proxy|mediaflow-state|50-mediaflow.caddy|mediaflow-proxy-light"
    "aiometadata|AIOMetadata|aiometadata-state|55-aiometadata.caddy|aiometadata"
    "aiomanager|AIOManager|aiomanager-state|56-aiomanager.caddy|aiomanager"
    "panel|Control panel|ui-state|60-ui.caddy|aios-ui"
)
# Filled in by check_addon_domains for each installed add-on, by id.
declare -A ADDON_NAME=() ADDON_DOMAIN=() ADDON_START=() ADDON_DNS=() ADDON_NEW=() ADDON_OFF_BY_CHOICE=()
PUBLIC_IP=""

addon_domain() {
    grep -m1 -oP "^DOMAIN='?\K[^'\s]+" "$INSTALL_DIR/$1/config" 2>/dev/null || true
}

resolve_ip() {
    getent ahostsv4 "$1" 2>/dev/null | awk '{ print $1; exit }' || true
}

# Optional: one IPv4 address in $INSTALL_DIR/public-ip, used instead of the
# lookup, for a server whose domains point at an address the lookup can't
# see. It describes this server, not the install, so backups leave it out
# and a restore here keeps it.
PUBLIC_IP_FILE="$INSTALL_DIR/public-ip"

public_ip_override() {
    local ip
    [[ -f "$PUBLIC_IP_FILE" ]] || return 0
    ip=$(tr -d ' \t\r\n' < "$PUBLIC_IP_FILE" || true)
    [[ "$ip" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] && printf '%s\n' "$ip"
    return 0
}

# Sets PUBLIC_IP to this server's own public IPv4 address, once.
find_public_ip() {
    [[ -n "$PUBLIC_IP" ]] && return 0
    PUBLIC_IP=$(public_ip_override)
    [[ -n "$PUBLIC_IP" ]] && return 0
    local svc
    for svc in "https://ifconfig.me" "https://icanhazip.com" "https://ipinfo.io/ip"; do
        PUBLIC_IP=$(curl -fs4 --max-time 4 "$svc" 2>/dev/null | tr -d ' \n') && [[ -n "$PUBLIC_IP" ]] && break
    done
    return 0
}

valid_domain() {
    [[ "$1" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$ ]]
}

# True when the control panel started this script (its Restore button), rather
# than someone over SSH. The panel then stays up, so the restore isn't cut off
# and its page can follow it to the end.
run_by_panel() {
    # The panel sets AIOS_FROM_PANEL; panels before 1.59.0 set AIOS_UI_TERMINAL instead
    [[ "${AIOS_FROM_PANEL:-}" == "1" || "${AIOS_UI_TERMINAL:-}" == "1" ]] && return 0
    # The panel starts scripts through nsenter, which joins the host's namespaces but not
    # its cgroup namespace, so this spots one even if the variable above didn't arrive.
    [[ "$(readlink /proc/self/ns/cgroup)" != "$(readlink /proc/1/ns/cgroup)" ]] && return 0
    # And a process still in the panel container's own cgroup
    local id
    id=$(docker inspect -f '{{.Id}}' aios-ui 2>/dev/null) || return 1
    [[ -n "$id" ]] && grep -q "$id" /proc/self/cgroup 2>/dev/null
}

# Whether an add-on was running when the backup was made. Backups before
# format 2 didn't record the panel's state, and the panel is normally
# running, so it counts as running when it's installed.
addon_was_running() {
    local id="$1" dir="$2" format
    [[ -f "$INSTALL_DIR/$dir/was-active-at-backup" ]] && return 0
    if [[ "$id" == panel ]]; then
        format=$(grep -m1 -oP '^format=\K[0-9]+' "$INSTALL_DIR/backup-info" 2>/dev/null || echo 1)
        (( format < 2 )) && return 0
    fi
    return 1
}

# The add-ons of the install about to be set aside, for the warning.
current_addons() {
    local found=()
    [[ -f "$INSTALL_DIR/mediaflow-state/docker-compose.yml" ]] && found+=("MediaFlow Proxy")
    [[ -f "$INSTALL_DIR/webhook-relay-state/docker-compose.yml" ]] && found+=("webhook relay")
    [[ -f "$INSTALL_DIR/aiometadata-state/docker-compose.yml" ]] && found+=("AIOMetadata")
    [[ -f "$INSTALL_DIR/aiomanager-state/docker-compose.yml" ]] && found+=("AIOManager")
    [[ -f /etc/systemd/system/aiostreams-watchdog.timer ]] && found+=("watchdog")
    [[ -f /etc/systemd/system/aiostreams-vpn-boot.service ]] && found+=("VPN boot hook")
    [[ -f /etc/fail2ban/jail.d/aios-mediaflow.conf ]] && found+=("MediaFlow fail2ban jail")
    [[ -f "$INSTALL_DIR/tunnel-state/docker-compose.yml" ]] && found+=("Cloudflare Tunnel")
    docker ps -a --format '{{.Names}}' 2>/dev/null | grep -qx aios-ui && found+=("control panel")
    (( ${#found[@]} )) && printf '%s, ' "${found[@]}" | sed 's/, $//'
    return 0
}

# Stops and removes the add-ons of the install about to be set aside, so
# nothing keeps running against a folder that has moved. The backup's own
# add-ons come back further down. The panel is left running when it started
# this restore.
retire_current_addons() {
    local main="$1"
    if docker ps -a --format '{{.Names}}' 2>/dev/null | grep -qx aios-ui; then
        if run_by_panel; then
            echo "Leaving the control panel running, since it started this restore."
        else
            docker rm -f aios-ui >/dev/null 2>&1 && echo "Stopped the current control panel."
        fi
    fi
    bash "$main" _remove-addons < /dev/null || \
        warn "Couldn't remove all of the current install's add-ons. Check 'docker ps' afterwards."
}

# Points an add-on at a new subdomain: its saved settings and its Caddy site.
set_addon_domain() {
    local dir="$1" site="$2" old="$3" new="$4" q="" old_re
    grep -q "^DOMAIN='" "$INSTALL_DIR/$dir/config" && q="'"
    sed -i "s/^DOMAIN=.*/DOMAIN=${q}${new}${q}/" "$INSTALL_DIR/$dir/config"
    old_re=$(printf '%s' "$old" | sed 's/[.]/\\./g')
    [[ -f "$INSTALL_DIR/caddy.d/$site" ]] && sed -i "0,/^${old_re} {/s//${new} {/" "$INSTALL_DIR/caddy.d/$site"
    return 0
}

# Asks for a new subdomain for an add-on until it gets a usable one, or an
# empty answer (keep the old one). Prints the chosen domain. With "tunnel" as
# the fifth argument, a name that doesn't exist is caught instead: its route
# makes its DNS record, so it's a typo or a route not added yet.
ask_new_domain() {
    local name="$1" here="$2" taken="$3" current="$4" tunnel="${5:-}" new ip yn
    while true; do
        read -rp "New subdomain for $name (Enter to keep the current one): " new >&2 || return 0
        new=$(echo "$new" | xargs)
        [[ -z "$new" || "${new,,}" == "${current,,}" ]] && return 0
        if ! valid_domain "$new"; then
            warn "That doesn't look like a domain. Letters, numbers, dots and hyphens only (e.g. proxy.example.com)." >&2
            continue
        fi
        if [[ " $taken " == *" ${new,,} "* ]]; then
            warn "$new is already used by AIOStreams or another add-on. Each needs its own subdomain." >&2
            continue
        fi
        ip=$(resolve_ip "$new")
        if [[ -n "$tunnel" ]]; then
            if [[ -z "$ip" ]]; then
                warn "$new doesn't exist. Check the spelling, and that it has a route on the tunnel in Cloudflare." >&2
                echo "  1) Type it again" >&2
                echo "  2) Use it anyway (a route added moments ago can take a while to show)" >&2
                read -rp "Choice [1-2] (Enter = 1): " yn >&2 || yn=1
                [[ "$yn" == 2 ]] || continue
            fi
        elif [[ -n "$here" && "$ip" != "$here" ]]; then
            if [[ -n "$ip" ]]; then
                warn "$new points at $ip, not this server ($here)." >&2
            else
                warn "$new doesn't resolve to anything yet." >&2
            fi
            read -rp "Use it anyway (its certificate follows once DNS points here)? [y/N]: " yn >&2 || yn=""
            [[ "$yn" =~ ^[Yy]$ ]] || continue
        fi
        printf '%s\n' "$new"
        return 0
    done
}

# Every add-on installed in the backup, running or not, gets its subdomain
# checked: one switched off for now still needs DNS pointing here the day
# it's switched back on. For each one that doesn't point here, you can move
# it to another subdomain, keep it and fix DNS yourself, or (if it was
# running) leave it switched off for now. Nothing here blocks the restore.
check_addon_domains() {
    local a id name dir site ctr domain ip here choice new taken main_domain
    find_public_ip
    here="$PUBLIC_IP"
    main_domain=$(caddy_domain)
    taken="${main_domain,,}"
    for a in "${ADDONS[@]}"; do
        IFS='|' read -r id name dir site ctr <<< "$a"
        [[ -f "$INSTALL_DIR/$dir/config" ]] || continue
        domain=$(addon_domain "$dir")
        ADDON_NAME[$id]="$name"
        ADDON_DOMAIN[$id]="$domain"
        ADDON_START[$id]=false
        addon_was_running "$id" "$dir" && ADDON_START[$id]=true
        [[ -n "$domain" ]] && taken+=" ${domain,,}"
    done
    (( ${#ADDON_NAME[@]} )) || return 0
    # Through a Cloudflare Tunnel the add-ons' names point at Cloudflare too: nothing to ask.
    # (Only after the loop above, which says which add-ons start again.)
    tunnel_active && return 0

    echo ""
    echo "Checking the add-ons' subdomains..."
    for a in "${ADDONS[@]}"; do
        IFS='|' read -r id name dir site ctr <<< "$a"
        [[ -n "${ADDON_NAME[$id]:-}" ]] || continue
        domain="${ADDON_DOMAIN[$id]}"
        if [[ -z "$domain" ]]; then
            ADDON_DNS[$id]=unknown
            continue
        fi
        ip=$(resolve_ip "$domain")
        if [[ -z "$here" ]]; then
            ADDON_DNS[$id]=unknown
            echo "  $name: $domain (couldn't find this server's own IP to compare)"
            continue
        fi
        if [[ "$ip" == "$here" ]]; then
            ADDON_DNS[$id]=ok
            echo "  $name: $domain points here. Good."
            continue
        fi
        ADDON_DNS[$id]=waiting
        echo ""
        if [[ -n "$ip" ]]; then
            warn "$name: $domain points at $ip, but this server is $here."
        else
            warn "$name: $domain doesn't resolve to anything yet."
        fi
        if ${ADDON_START[$id]}; then
            echo "  1) Move it to a different subdomain (one whose A record points here)"
            echo "  2) Keep $domain and point its DNS here yourself (it starts now)"
            echo "  3) Keep $domain but leave it switched off for now"
        else
            echo "  It was switched off when the backup was made, so it stays off either way."
            echo "  1) Move it to a different subdomain (one whose A record points here)"
            echo "  2) Keep $domain and point its DNS here before you switch it on"
        fi
        while true; do
            if $UNATTENDED; then
                choice=2
                echo "  Keeping $domain (same-server restore)."
            else
                read -rp "Choice (Enter = 2): " choice || choice=2
            fi
            case "${choice:-2}" in
                1)
                    new=$(ask_new_domain "$name" "$here" "$taken" "$domain")
                    if [[ -n "$new" && "${new,,}" != "${domain,,}" ]]; then
                        set_addon_domain "$dir" "$site" "$domain" "$new"
                        taken+=" ${new,,}"
                        ADDON_NEW[$id]="$new"
                        ADDON_DOMAIN[$id]="$new"
                        [[ "$(resolve_ip "$new")" == "$here" ]] && ADDON_DNS[$id]=ok
                        echo "  $name now uses $new."
                    fi
                    break ;;
                2) break ;;
                3)
                    if ${ADDON_START[$id]}; then
                        ADDON_START[$id]=false
                        ADDON_OFF_BY_CHOICE[$id]=true
                        break
                    fi
                    warn "Not a valid choice." ;;
                *) warn "Not a valid choice." ;;
            esac
        done
    done
    return 0
}

# Asked when a restore can't tell whether it's for a VPS or a home computer
# (a fresh server, restored with the plain command). Returns 0 for home.
ask_where() {
    local c
    echo ""
    echo "Where is this server?"
    echo "  1) A VPS: a rented server with its own public IP"
    echo "  2) A computer at home, reached through a free Cloudflare Tunnel"
    echo "     (do the Hosting from home guide's steps first)"
    while true; do
        read -rp "Select an option [1-2]: " c || return 1
        case "$c" in
            1) return 1 ;;
            2) return 0 ;;
            *) warn "Not a valid option." ;;
        esac
    done
}

# A VPS's backup restored at home: through the tunnel each site needs a route in
# Cloudflare, so its domain must be on the Cloudflare account, and a VPS's often
# isn't. Offers new names for AIOStreams and each add-on (the panel among them),
# before the tunnel lists the routes to add.
offer_home_names() {
    local a id name dir site ctr main new choice taken d
    main=$(caddy_domain)
    [[ -n "$main" ]] || return 0
    echo ""
    info "Site names"
    echo "Through the tunnel, each site needs a route in Cloudflare, so its domain must"
    echo "be on your Cloudflare account. This backup's sites:"
    echo "  AIOStreams: $main"
    taken="${main,,}"
    for a in "${ADDONS[@]}"; do
        IFS='|' read -r id name dir site ctr <<< "$a"
        d=$(addon_domain "$dir")
        [[ -n "$d" ]] || continue
        echo "  $name: $d"
        taken+=" ${d,,}"
    done
    echo ""
    echo "  1) Keep these names (their domain is on Cloudflare, or will be)"
    echo "  2) Use new names, on a domain that's on Cloudflare"
    while true; do
        read -rp "Choice [1-2] (Enter = 1): " choice || choice=1
        case "${choice:-1}" in
            1) return 0 ;;
            2) break ;;
            *) warn "Not a valid choice." ;;
        esac
    done
    echo "Type each new name in full, as its route (Enter keeps the current one)."
    new=$(ask_new_domain "AIOStreams" "" "$taken" "$main" tunnel)
    if [[ -n "$new" ]]; then
        set_main_domain "$main" "$new"
        taken+=" ${new,,}"
        echo "  AIOStreams now uses $new."
    fi
    for a in "${ADDONS[@]}"; do
        IFS='|' read -r id name dir site ctr <<< "$a"
        d=$(addon_domain "$dir")
        [[ -n "$d" ]] || continue
        new=$(ask_new_domain "$name" "" "$taken" "$d" tunnel)
        [[ -n "$new" ]] || continue
        set_addon_domain "$dir" "$site" "$d" "$new"
        ADDON_NEW[$id]="$new"
        taken+=" ${new,,}"
        echo "  $name now uses $new."
    done
    return 0
}

# A path from before October 2026 (/root/aiostreams, or a home's) in the
# backup's settings, or nothing when it has none.
backup_old_ref() {
    tar -xzOf "$1" --exclude='aiostreams/data' --wildcards --no-anchored \
            '*.yml' '*.yaml' '*.caddy' '*.env' 'config' 2>/dev/null \
        | grep -m1 -oE '/(root|home/[^/[:space:]"]+)/aiostreams([/:"[:space:]]|$)' || true
}

# The room in MB a restore needs: everything in the archive unpacked (the
# sizes its listing gives), plus a little to spare. Nothing when it can't be
# read. The current install is renamed aside, which takes no room.
restore_need_mb() {
    local total
    total=$(tar -tvzf "$1" 2>/dev/null | awk '{ s += $3 } END { printf "%.0f", s }') || return 0
    [[ "$total" =~ ^[0-9]+$ ]] && echo $(( total / 1048576 + 50 ))
    return 0
}

# Free MB on the disk that holds the install folder, or nothing.
restore_free_mb() {
    df -Pm "$(dirname "$INSTALL_DIR")" 2>/dev/null | awk 'NR==2 {print $4}' || true
}

# The folders earlier restores set aside, with their sizes: what to delete
# when a restore has no room.
list_set_asides() {
    find "$(dirname "$INSTALL_DIR")" -mindepth 1 -maxdepth 1 -type d \
        -name 'aiostreams.pre-restore-*' -exec du -sh {} + 2>/dev/null || true
}

# A restore unpacks into aiostreams.restoring-<stamp> next to the install
# and only then swaps it in. One left behind by a restore that was killed
# half-way holds nothing anyone needs: remove it. Only real folders with
# exactly that name.
remove_stale_staging() {
    local d
    for d in "$(dirname "$INSTALL_DIR")"/aiostreams.restoring-*; do
        [[ -d "$d" && ! -L "$d" ]] || continue
        [[ "$(basename "$d")" =~ ^aiostreams\.restoring-[0-9]{8}-[0-9]{6}$ ]] || continue
        rm -rf -- "$d" && echo "Removed $d, left behind by a restore that didn't finish."
    done
    return 0
}

# Runs a command against the restore's unpacked copy instead of the install:
# the functions it calls read these paths, and bash's locals reach them. What
# they fill in (the ADDON_* lists, PUBLIC_IP, RESTORE_OLD_DOMAIN) is global, so
# it's still there afterwards. Usage: in_staged <folder> <command> [args...]
in_staged() {
    local INSTALL_DIR="$1"; shift
    local CADDYFILE="$INSTALL_DIR/Caddyfile" COMPOSE_FILE="$INSTALL_DIR/docker-compose.yml"         PUBLIC_IP_FILE="$INSTALL_DIR/public-ip"
    "$@"
}

# ---------------------------------------------------------------------------
# Same-server check
# ---------------------------------------------------------------------------

# Everything a restore of this backup would stop and ask about, worked out
# without unpacking it or changing anything. A restore started from the
# control panel can't answer questions, so it only runs when this finds none:
# a rollback of this server, to a backup with the same domains, which point
# here. Anything else is a restore for SSH. Returns 0 when it's fine, 3 when not.
restore_check() {
    local tarball="${1:-}" listing problems=0 questions=0
    check_no() { problems=$((problems + 1)); echo "  no: $1"; }
    check_ok() { echo "  ok: $1"; }
    # A question the control panel can ask itself; --without-vpn answers it
    check_ask() { questions=$((questions + 1)); echo "  ask: $1"; }
    from_backup() { tar -xzOf "$tarball" --occurrence=1 "aiostreams/$1" 2>/dev/null || true; }

    echo "Checking $tarball for a same-server restore. Nothing is changed."
    if [[ -z "$tarball" || ! -f "$tarball" ]]; then
        check_no "File not found: ${tarball:-(none given)}."
        return 3
    fi
    if ! listing=$(tar -tzf "$tarball" 2>/dev/null); then
        check_no "It couldn't be read as a .tar.gz archive. It may be damaged or incomplete."
        return 3
    fi
    if ! grep -qx 'aiostreams/docker-compose.yml' <<< "$listing"; then
        check_no "It isn't a backup made by these scripts (no aiostreams/docker-compose.yml inside)."
        return 3
    fi
    local tag info_text
    info_text=$(from_backup backup-info)
    tag=$(grep -m1 -oP '^aiostreams_tag=\K\S+' <<< "$info_text" || true)
    [[ -n "$tag" ]] && check_ok "It holds AIOStreams $tag."

    if [[ -n "$(backup_old_ref "$tarball")" ]]; then
        check_no "It's from before October 2026, so it has to go through the migrate-to-opt restore over SSH."
    fi
    if [[ ! -f "$COMPOSE_FILE" ]]; then
        check_no "There's no current install in $INSTALL_DIR to roll back."
    fi
    if ! require_cmd docker || ! docker compose version >/dev/null 2>&1; then
        check_no "Docker or its Compose plugin isn't available."
    fi

    local domain current ip caddyfile tunnel=false
    # Through a Cloudflare Tunnel every name points at Cloudflare, not here
    grep -qx 'aiostreams/tunnel-state/token.env' <<< "$listing" && tunnel=true
    caddyfile=$(from_backup Caddyfile)
    domain=$(caddy_domain - <<< "$caddyfile")
    current=$(caddy_domain)
    find_public_ip
    if [[ -z "$domain" ]]; then
        check_no "Its Caddyfile names no domain."
    elif [[ -n "$current" && "${domain,,}" != "${current,,}" ]]; then
        check_no "Its domain is $domain, but this install uses $current."
    elif $tunnel; then
        check_ok "$domain is reached through its Cloudflare Tunnel."
    elif [[ -z "$PUBLIC_IP" ]]; then
        check_no "This server's own public IP couldn't be found, so DNS can't be checked."
    else
        ip=$(resolve_ip "$domain")
        if [[ "$ip" == "$PUBLIC_IP" ]]; then
            check_ok "$domain points at this server."
        else
            check_no "$domain points at ${ip:-nothing}, not this server ($PUBLIC_IP)."
        fi
    fi

    local a id name dir site ctr bdomain cdomain
    for a in "${ADDONS[@]}"; do
        IFS='|' read -r id name dir site ctr <<< "$a"
        grep -qx "aiostreams/$dir/config" <<< "$listing" || continue
        bdomain=$(from_backup "$dir/config")
        bdomain=$(grep -m1 -oP "^DOMAIN='?\K[^'\s]+" <<< "$bdomain" || true)
        [[ -n "$bdomain" ]] || continue
        cdomain=$(addon_domain "$dir")
        if [[ -n "$cdomain" && "${bdomain,,}" != "${cdomain,,}" ]]; then
            check_no "$name: it uses $bdomain, but this install uses $cdomain."
        elif $tunnel; then
            check_ok "$name: $bdomain is reached through the Cloudflare Tunnel."
        elif [[ -n "$PUBLIC_IP" && "$(resolve_ip "$bdomain")" != "$PUBLIC_IP" ]]; then
            check_no "$name: $bdomain doesn't point at this server."
        else
            check_ok "$name: $bdomain points at this server."
        fi
    done

    # The restore asks before starting AIOStreams without its VPN. Read into a
    # variable first: grep -q quitting early would SIGPIPE tar under pipefail.
    local bcompose
    bcompose=$(from_backup docker-compose.yml)
    if grep -qx 'aiostreams/vpn-state/active' <<< "$listing" \
        && ! grep -q 'container_name: gluetun' <<< "$bcompose"; then
        check_ask "Its VPN was switched off, so AIOStreams starts without it: its traffic, debrid included, goes out through this server's own IP."
    fi

    # Room for the unpacked backup next to the current install, which is
    # moved aside rather than deleted.
    local need_mb free_mb
    need_mb=$(restore_need_mb "$tarball")
    free_mb=$(restore_free_mb)
    if [[ -n "$need_mb" && -n "$free_mb" ]] && (( free_mb < need_mb )); then
        check_no "Only ${free_mb} MB is free in $(dirname "$INSTALL_DIR"), and the restore needs about ${need_mb} MB."
    fi

    if (( problems )); then
        echo "Result: not a same-server restore. Restore it over SSH instead:"
        echo "  sudo bash $INSTALL_DIR/setup-aiostreams.sh restore $tarball"
        return 3
    fi
    # Its own code, so a panel from before questions refuses rather than restores without the answer
    if (( questions )); then
        echo "Result: OK, with the question above: restore --same-server --without-vpn answers it."
        return 4
    fi
    echo "Result: OK, it can be restored here without questions."
    return 0
}

# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------

# Set by "restore --same-server": no questions, every answer is the one the
# check above already established (move the current install aside, keep the
# domains). stdin is closed too, so a question nobody expected can't wait.
UNATTENDED=false

do_restore() {
    local tarball="${1:-}"

    info "Restore from backup"
    if [[ -z "$tarball" ]]; then
        local candidates=() f sel
        shopt -s nullglob
        for f in "$BACKUP_HOME"/*aiostreams*.tar.gz "$REAL_HOME"/*aiostreams*.tar.gz "$PWD"/*aiostreams*.tar.gz; do
            [[ -f "$f" ]] && candidates+=("$f")
        done
        shopt -u nullglob
        if [[ ${#candidates[@]} -gt 0 ]]; then
            # newest first; awk de-dupes since these dirs often overlap
            # shellcheck disable=SC2012  # sorting backup files by time; their names are ours
            mapfile -t candidates < <(ls -1t -- "${candidates[@]}" 2>/dev/null | awk '!seen[$0]++')
        fi

        if [[ ${#candidates[@]} -gt 0 ]]; then
            echo "Found ${#candidates[@]} backup(s) (newest first):"
            local i=1
            for f in "${candidates[@]}"; do
                printf '  %d) %s, %s, %s\n' "$i" "$f" \
                    "$(du -h -- "$f" | cut -f1)" \
                    "$(date -r "$f" '+%Y-%m-%d %H:%M')"
                i=$((i+1))
            done
            echo "  m) Enter a path manually"
            if [[ ${#candidates[@]} -eq 1 ]]; then
                read -rp "Select a backup [1, m] (Enter = 1): " sel
                [[ -z "$sel" ]] && sel=1
            else
                read -rp "Select a backup [1-${#candidates[@]}, m]: " sel
            fi
            if [[ "$sel" =~ ^[0-9]+$ ]] && (( sel >= 1 && sel <= ${#candidates[@]} )); then
                tarball="${candidates[$((sel-1))]}"
            else
                read -rp "Path to backup tarball: " tarball
            fi
        else
            if [[ "$REAL_HOME" != "$BACKUP_HOME" ]]; then
                echo "No aiostreams backup tarballs found in $BACKUP_HOME, $REAL_HOME, or the current directory."
            else
                echo "No aiostreams backup tarballs found in $BACKUP_HOME or the current directory."
            fi
            read -rp "Path to backup tarball (aiostreams-backup-*.tar.gz): " tarball
        fi
    fi
    [[ -f "$tarball" ]] || error "File not found: $tarball"
    # Absolute now, before anything below can move directories around: the
    # INSTALL_DIR-move check just below compares path prefixes. -P resolves
    # links too, so a tarball reached through ~/aiostreams still counts as
    # inside the install folder.
    tarball="$(cd "$(dirname "$tarball")" && pwd -P)/$(basename "$tarball")"
    # Captured to a variable instead of piped into grep -q: with pipefail,
    # grep exiting early on match can SIGPIPE tar and clobber tar's exit
    # status. This also distinguishes "corrupted archive" from "not ours".
    local tar_listing
    tar_listing=$(tar -tzf "$tarball" 2>&1) || \
        error "Couldn't read $tarball as a .tar.gz archive. It may be corrupted or incomplete. Try re-copying it and retry."
    grep -q 'aiostreams/docker-compose.yml' <<< "$tar_listing" || \
        error "That archive doesn't look like a backup made by this script (no aiostreams/docker-compose.yml inside)."

    # A backup from before October 2026 names /root/aiostreams inside its
    # add-on and panel settings, which only work there. The migrate-to-opt
    # version restores those into /opt; send it there before changing anything.
    local old_ref
    old_ref=$(backup_old_ref "$tarball")
    if [[ -n "$old_ref" ]]; then
        echo ""
        warn "This backup is from before October 2026, when installs lived in /root/aiostreams."
        echo "Restore it once with the migrate-to-opt version, which brings it into"
        echo "$INSTALL_DIR, then put the current scripts back:"
        echo ""
        echo "  curl -fsSL $MIGRATE_SCRIPT_URL -o ~/setup-aiostreams-migrate.sh"
        echo "  sudo bash ~/setup-aiostreams-migrate.sh restore $tarball"
        echo "  rm ~/setup-aiostreams-migrate.sh"
        echo "  cd $INSTALL_DIR"
        echo "  base=https://raw.githubusercontent.com/alpinezx/easy-aiostreams/refs/heads/main/scripts"
        echo "  for s in setup-*.sh; do"
        echo "    sudo curl -fsSL \$base/core/\$s -o \$s || sudo curl -fsSL \$base/others/\$s -o \$s"
        echo "  done"
        echo ""
        echo "(Every script, not just this one: the add-on scripts in that backup are from"
        echo "before the move, and would put the old folder back the next time they run.)"
        echo ""
        echo "Nothing was changed on this server."
        return 1
    fi

    # Keep the scripts being run before the install folder moves: they may
    # live in it, and they're put back into the restored one further down.
    local keep
    keep=$(mktemp -d)
    # shellcheck disable=SC2064  # expand now: $keep is local
    trap "rm -rf '$keep'" EXIT
    cp -- "$SELF_SCRIPT_PATH" "$keep/setup-backup.sh"
    local main_src="${AIOS_MAIN_SCRIPT:-}"
    [[ -n "$main_src" && -f "$main_src" ]] || main_src=$(find_script setup-aiostreams.sh)
    if [[ -n "$main_src" ]]; then
        cp -- "$main_src" "$keep/setup-aiostreams.sh"
    else
        # None around: the backup carries one, which does if it's current.
        tar -xzOf "$tarball" aiostreams/setup-aiostreams.sh > "$keep/setup-aiostreams.sh" 2>/dev/null || true
    fi
    # This restore needs a setup-aiostreams.sh that can retire the current
    # add-ons and start the restored stack. One from before this script
    # existed can't, so fetch the current one, before anything changes.
    if ! grep -q '_remove-addons)' "$keep/setup-aiostreams.sh" 2>/dev/null; then
        info "Downloading the current setup-aiostreams.sh"
        if curl -fsSL "$RAW_BASE/setup-aiostreams.sh" -o "$keep/main-dl.sh" \
            && grep -q '_remove-addons)' "$keep/main-dl.sh"; then
            mv -f -- "$keep/main-dl.sh" "$keep/setup-aiostreams.sh"
        else
            error "Couldn't download setup-aiostreams.sh. Put the current one next to this script and run the restore again. Nothing was changed."
        fi
    fi

    # A fresh server where only the installer was downloaded (as the Quick
    # start does) has no install to move aside: its scripts are dropped at
    # the swap below, the restore brings its own.
    local other has_install=false scripts_only=false
    if [[ -d "$INSTALL_DIR" ]]; then
        if other=$(find "$INSTALL_DIR" -mindepth 1 -maxdepth 1 ! -name 'setup-*.sh' -print -quit) \
            && [[ -z "$other" ]]; then
            scripts_only=true
        else
            has_install=true
        fi
    fi

    # Room for the unpacked backup, checked before anything changes. The
    # current install is renamed aside, which takes no room.
    remove_stale_staging
    local need_mb free_mb
    need_mb=$(restore_need_mb "$tarball")
    free_mb=$(restore_free_mb)
    if [[ -n "$need_mb" && -n "$free_mb" ]] && (( free_mb < need_mb )); then
        warn "Only ${free_mb} MB is free in $(dirname "$INSTALL_DIR"), and unpacking this backup needs about ${need_mb} MB."
        local asides
        asides=$(list_set_asides)
        if [[ -n "$asides" ]]; then
            echo "Folders earlier restores set aside, which you can delete once you're happy"
            echo "with those restores (the panel's Backup & Restore page lists them too):"
            local line
            while IFS= read -r line; do echo "  $line"; done <<< "$asides"
        fi
        error "Free some space and run the restore again. Nothing was changed on this server."
    fi

    local addons_now=""
    if $has_install; then
        addons_now=$(current_addons)
        warn "An installation already exists at $INSTALL_DIR."
        warn "Restoring will REPLACE it, including its SECRET_KEY. If the existing"
        warn "install has user configs the backup doesn't, those would be orphaned."
        if [[ -n "$addons_now" ]]; then
            warn "Its add-ons are stopped and removed first ($addons_now)."
            warn "The backup's own add-ons are brought back afterwards."
        fi
        if $UNATTENDED; then
            C=y
            echo "Same-server restore: the current install moves aside once the backup is unpacked and checked."
        else
            read -rp "Move the current install aside (once the backup is unpacked and checked) and continue? [y/N]: " C
        fi
        if [[ ! "$C" =~ ^[Yy]$ ]]; then
            echo "Restore cancelled."
            return 0
        fi
    fi

    # Unpacked into a staging folder next to the install first, so a backup
    # that can't be unpacked whole (a full disk, a read error) or holds no
    # SECRET_KEY never touches the running install. Same disk, so swapping it
    # in below is a rename, not a copy. Only the aiostreams/ folder: a tarball
    # with anything else in it can't drop files elsewhere (e.g. ~/.ssh).
    # Every backup stores the folder as aiostreams/.
    info "Extracting backup"
    local stage staged
    stage="$(dirname "$INSTALL_DIR")/aiostreams.restoring-$(date +%Y%m%d-%H%M%S)"
    staged="$stage/aiostreams"
    mkdir -p "$(dirname "$INSTALL_DIR")"
    mkdir -m 700 -- "$stage"
    # shellcheck disable=SC2064  # expand now: both are local
    trap "rm -rf '$keep' '$stage'" EXIT
    if ! tar xzf "$tarball" -C "$stage" aiostreams; then
        rm -rf -- "$stage"
        error "Couldn't unpack $tarball (see above: the disk may be full, or the file damaged). Nothing was changed on this server."
    fi
    if [[ ! -f "$staged/docker-compose.yml" ]] || ! grep -q 'SECRET_KEY=' "$staged/docker-compose.yml"; then
        rm -rf -- "$stage"
        error "The backup's compose file has no SECRET_KEY. The archive may be damaged. Nothing was changed on this server."
    fi
    chmod 700 "$staged"   # setup-aiostreams.sh sets the final access below
    chmod 600 "$staged/docker-compose.yml"

    # What this server keeps of its own goes into the staged copy before the
    # swap, read from the install as it is now.
    if $has_install; then
        # This server's own setting, never in a backup (see PUBLIC_IP_FILE).
        [[ -f "$INSTALL_DIR/public-ip" ]] && cp -p -- "$INSTALL_DIR/public-ip" "$staged/public-ip"
        # The same for the times this server's backups resumed its containers (note_resumed)
        [[ -f "$INSTALL_DIR/backup-resumes" ]] && cp -p -- "$INSTALL_DIR/backup-resumes" "$staged/backup-resumes"
        # And how this server's last scheduled backup went (the panel and the watchdog show it)
        [[ -f "$LAST_RUN_FILE" ]] && cp -p -- "$LAST_RUN_FILE" "$staged/backup-last-run"
        # The backups' locks and notes describe the backup files on this server,
        # so the current list wins over the backup's older copy. Otherwise a lock
        # added after this backup was made (on this very backup, say) is lost.
        if [[ -f "$BACKUP_META" ]]; then
            if [[ ! -d "$staged/ui-state" ]]; then mkdir -p "$staged/ui-state"; chmod 700 "$staged/ui-state"; fi
            cp -p -- "$BACKUP_META" "$staged/ui-state/backup-meta.json"
        fi
        # The control panel's files are code, not settings. When this server has a
        # newer panel than the backup, keep its files, or the next rebuild would
        # quietly go back to the backup's older version (and not offer an update,
        # since the running one already matches GitHub). Its settings and login, in
        # ui-state, still come from the backup.
        if [[ -f "$INSTALL_DIR/control-panel/VERSION" && -f "$staged/control-panel/VERSION" ]]; then
            local panel_here panel_backup
            panel_here=$(tr -d '[:space:]' < "$INSTALL_DIR/control-panel/VERSION")
            panel_backup=$(tr -d '[:space:]' < "$staged/control-panel/VERSION")
            if [[ "$panel_here" != "$panel_backup" && "$(printf '%s\n%s\n' "$panel_here" "$panel_backup" | sort -V | tail -n 1)" == "$panel_here" ]]; then
                rm -rf -- "$staged/control-panel"
                cp -a -- "$INSTALL_DIR/control-panel" "$staged/control-panel"
                echo "Kept this server's control panel $panel_here (the backup has $panel_backup). Its settings come from the backup."
            fi
        fi
    fi

    # The scripts being run win over the backup's copies.
    install_script_copy "$keep/setup-backup.sh" setup-backup.sh "$staged"
    install_script_copy "$keep/setup-aiostreams.sh" setup-aiostreams.sh "$staged"

    # The webhook relay was retired in October 2026, so a backup holding one
    # comes back without it (the current install's went with its add-ons).
    local relay_dropped=false
    if [[ -e "$staged/webhook-relay-state" || -e "$staged/caddy.d/50-webhook-relay.caddy" ]]; then
        rm -rf "$staged/webhook-relay-state"
        rm -f "$staged"/caddy.d/50-webhook-relay.caddy{,.rejected} "$staged/setup-webhook.sh"
        relay_dropped=true
    fi

    # Every question that can stop the restore is asked here, against the
    # staged copy, so Abort (or Ctrl+C) changes nothing: the EXIT trap removes
    # the staging folder. Answers that change a domain land in the staged copy.

    # Restoring onto a computer at home: a backup from a VPS has no tunnel yet,
    # so it gets one. Home when the installer's first question said so
    # (AIOS_HOME), when this server already runs a tunnel (kept, token and
    # all), or when asked on a fresh server. A same-server restore puts back
    # exactly what the backup holds.
    local home=false checks_done=false
    if ! in_staged "$staged" tunnel_active && ! $UNATTENDED && [[ "${AIOS_HOME:-}" != 0 ]]; then
        if [[ "${AIOS_HOME:-}" == 1 ]]; then
            home=true
        elif $has_install && [[ -s "$INSTALL_DIR/tunnel-state/token.env" ]]; then
            home=true
            mkdir -p "$staged/tunnel-state"
            chmod 700 "$staged/tunnel-state"
            cp -p -- "$INSTALL_DIR/tunnel-state/token.env" "$staged/tunnel-state/token.env"
            echo ""
            echo "This server uses a Cloudflare Tunnel, so the restore keeps it, token and all."
        elif ! $has_install && ask_where; then
            home=true
        fi
    fi
    if $home; then
        in_staged "$staged" offer_home_names
        # The tunnel's own questions (its token), asked now too. setup-tunnel.sh
        # asks them; one from before it could ask them here asks them once the
        # backup is in place instead, as restores did before.
        if ! in_staged "$staged" tunnel_active; then
            local tscript="" cand
            for cand in "$staged/setup-tunnel.sh" "$INSTALL_DIR/setup-tunnel.sh" "$SELF_DIR/setup-tunnel.sh"; do
                grep -q '_ask-token)' "$cand" 2>/dev/null && { tscript="$cand"; break; }
            done
            if [[ -z "$tscript" ]] && curl -fsSL "$RAW_BASE/setup-tunnel.sh" -o "$keep/tunnel-dl.sh" 2>/dev/null                 && grep -q '_ask-token)' "$keep/tunnel-dl.sh"; then
                tscript="$keep/tunnel-dl.sh"
            fi
            if [[ -n "$tscript" ]]; then
                # The restored install keeps the copy that can do this
                grep -q '_ask-token)' "$staged/setup-tunnel.sh" 2>/dev/null                     || install_script_copy "$tscript" setup-tunnel.sh "$staged"
                local ask_rc=0
                bash "$tscript" _ask-token "$staged" || ask_rc=$?
                # 3: you'd rather not, as the site works directly: no tunnel, like "tunnel on"
                (( ask_rc == 3 )) && home=false
                (( ask_rc == 0 || ask_rc == 3 )) || warn "The tunnel's token wasn't saved. It's asked for again once the backup is in place."
            fi
        fi
    fi

    # The DNS checks, unless the tunnel is still to be asked for: they'd ask
    # about DNS the tunnel makes needless, so they wait for it, as before.
    if ! $home || in_staged "$staged" tunnel_active; then
        in_staged "$staged" check_restored_domain_dns
        in_staged "$staged" check_addon_domains
        checks_done=true
    fi

    # A backup whose VPN was switched off starts AIOStreams without it. Asked
    # here rather than at the start, which would come after the swap.
    # AIOS_ALLOW_DIRECT (--without-vpn, or yes here) tells the start it's answered.
    if [[ -f "$staged/vpn-state/active" ]] && ! grep -q 'container_name: gluetun' "$staged/docker-compose.yml"         && [[ "${AIOS_ALLOW_DIRECT:-}" != 1 ]]; then
        echo ""
        alert "This backup's VPN was switched off (direct mode)"
        alert "AIOStreams' traffic, debrid API calls included, would go out through this"
        alert "server's own IP, not through the VPN."
        echo ""
        if $UNATTENDED; then
            error "Not restored: its VPN is switched off. Restore it over SSH, which asks whether to go on in direct mode. Nothing was changed on this server."
        fi
        local vpn_c
        read -rp "Restore it anyway and start AIOStreams in direct mode? [y/N]: " vpn_c || vpn_c=""
        if [[ ! "$vpn_c" =~ ^[Yy]$ ]]; then
            rm -rf -- "$stage"
            echo "Restore cancelled. Nothing was changed on this server."
            return 0
        fi
        export AIOS_ALLOW_DIRECT=1
    fi

    if require_cmd docker; then
        info "Docker is already installed, skipping install."
    else
        info "Installing Docker..."
        curl -fsSL https://get.docker.com | sh
        systemctl enable docker >/dev/null 2>&1 || true
        systemctl start docker >/dev/null 2>&1 || true
    fi
    if ! docker compose version >/dev/null 2>&1; then
        error "Docker Compose plugin not found even after install. Check 'docker compose version' manually."
    fi

    # The swap: the current install's add-ons stop, it moves aside, and the
    # staged copy takes its place. cd /: a shell sitting in the folder loses it.
    local aside=""
    if $has_install; then
        [[ -n "$addons_now" ]] && retire_current_addons "$keep/setup-aiostreams.sh"
        aside="$(dirname "$INSTALL_DIR")/aiostreams.pre-restore-$(date +%Y%m%d-%H%M%S)"
        mv "$INSTALL_DIR" "$aside"
        echo "Current install moved aside to $aside (delete it once you're happy with the restore)."
        if [[ "$tarball" == "$INSTALL_DIR"/* ]]; then
            echo "(The backup tarball was inside $INSTALL_DIR, so it moved to $aside too:"
            echo " $aside/${tarball#"$INSTALL_DIR"/})"
        fi
    elif $scripts_only; then
        cd / && rm -rf -- "$INSTALL_DIR"
    fi
    if [[ -e "$INSTALL_DIR" ]] || ! mv -- "$staged" "$INSTALL_DIR"; then
        if [[ -n "$aside" && ! -e "$INSTALL_DIR" ]]; then
            mv -- "$aside" "$INSTALL_DIR"
            error "Couldn't move the restored install into $INSTALL_DIR, so the current one was put back. Its add-ons were stopped for the restore: start them again from the control panel or their scripts."
        fi
        error "Couldn't move the restored install into $INSTALL_DIR. Nothing was started."
    fi
    rmdir -- "$stage" 2>/dev/null || true

    # AIOMetadata's caches (poster cache, cold store, lookup files) aren't in a
    # backup (see do_backup) and are only this server's to rebuild, so they move
    # from the install set aside into the restored one: a restore, say from
    # nightly back to stable, keeps them warm and doesn't leave gigabytes in the
    # pre-restore folder. Same disk, so each is a rename. The add-ons are still
    # stopped here. Only when the restored install has AIOMetadata's data folder.
    if [[ -n "$aside" && -d "$aside/aiometadata-state/data" && -d "$INSTALL_DIR/aiometadata-state/data" ]]; then
        local cache_item cache_name cache_moved=0
        for cache_item in "$aside/aiometadata-state/data"/poster-cache "$aside/aiometadata-state/data"/metacache.sqlite* \
                "$aside/aiometadata-state/data"/*.cache "$aside/aiometadata-state/data"/imdb-ratings.bin; do
            [[ -e "$cache_item" ]] || continue
            cache_name=$(basename "$cache_item")
            [[ -e "$INSTALL_DIR/aiometadata-state/data/$cache_name" ]] && continue
            if mv -- "$cache_item" "$INSTALL_DIR/aiometadata-state/data/$cache_name" 2>/dev/null; then
                cache_moved=$((cache_moved + 1))
            else
                warn "Couldn't move AIOMetadata's $cache_name into the restored install; it stays in $aside and AIOMetadata rebuilds it."
            fi
        done
        [[ $cache_moved -eq 0 ]] || echo "Kept AIOMetadata's caches: moved from the old install into the restored one."
    fi

    local conf_stage_dir="$INSTALL_DIR/vpn-state/original-confs"
    local conf_restored_count=0 f
    if [[ -d "$conf_stage_dir" ]]; then
        if [[ -d "$conf_stage_dir/root" ]]; then
            for f in "$conf_stage_dir/root"/*.conf; do
                [[ -f "$f" ]] || continue
                if cp -- "$f" "/root/$(basename "$f")" 2>/dev/null; then
                    chmod 600 "/root/$(basename "$f")"
                    conf_restored_count=$((conf_restored_count + 1))
                fi
            done
        fi
        if [[ -d "$conf_stage_dir/user" ]]; then
            for f in "$conf_stage_dir/user"/*.conf; do
                [[ -f "$f" ]] || continue
                local dest
                dest="$REAL_HOME/$(basename "$f")"
                if cp -- "$f" "$dest" 2>/dev/null; then
                    chmod 600 "$dest"
                    if [[ -n "${SUDO_UID:-}" && -n "${SUDO_GID:-}" ]]; then
                        chown "$SUDO_UID:$SUDO_GID" "$dest" 2>/dev/null || true
                    fi
                    conf_restored_count=$((conf_restored_count + 1))
                fi
            done
        fi
        if (( conf_restored_count > 0 )); then
            echo "Restored $conf_restored_count original WireGuard .conf file(s) to /root and/or $REAL_HOME."
        fi
    fi

    # Home (asked above): the tunnel starts before anything else, its token
    # already saved, so it asks nothing (unless its script was too old to ask
    # before the swap).
    if $home; then
        local tunnel_rc=0
        bash "$INSTALL_DIR/setup-aiostreams.sh" tunnel on || tunnel_rc=$?
        # exported: the restore's start (setup-aiostreams.sh) then doesn't run it again
        (( tunnel_rc == 0 )) && export TUNNEL_JUST_ON=1
        if (( tunnel_rc != 0 && tunnel_rc != 3 )); then
            warn "The Cloudflare Tunnel didn't start. After the restore: sudo bash $INSTALL_DIR/setup-aiostreams.sh tunnel"
        fi
    fi

    if ! $checks_done; then
        check_restored_domain_dns
        check_addon_domains
    fi
    tunnel_active && tunnel_restore_note

    # MediaFlow's fail2ban jail lives outside the backup. Whether it was on
    # shows in its Caddy site (the access log is only there for the jail);
    # look before Start rewrites that file.
    local mediaflow_jail_lost=false
    if grep -q 'mediaflow-access.log' "$INSTALL_DIR/caddy.d/50-mediaflow.caddy" 2>/dev/null \
        && [[ ! -f /etc/fail2ban/jail.d/aios-mediaflow.conf ]]; then
        mediaflow_jail_lost=true
    fi

    # Folder access, ~/aiostreams shortcuts, VPN boot hook, image pull, the
    # start itself (through the tunnel with the VPN) and the HTTPS check all
    # live in setup-aiostreams.sh, so they work the same as everywhere else.
    local start_status=0
    bash "$INSTALL_DIR/setup-aiostreams.sh" _restore-start || start_status=$?
    if (( start_status == 2 )); then
        echo "Restore cancelled, nothing started. The backup is in place in $INSTALL_DIR."
        return 0
    fi

    # Add-ons come back only if they were running when the backup was made
    # (and you didn't choose to leave them off above). Each line of the
    # summary is collected as it goes.
    local summary=() script
    if [[ -f "$INSTALL_DIR/watchdog-state/was-active-at-backup" ]]; then
        script=$(find_script setup-watchdog.sh)
        [[ -n "$script" ]] && { bash "$script" install-timer < /dev/null || true; }
        if systemctl is-active --quiet aiostreams-watchdog.timer 2>/dev/null && $UNATTENDED; then
            summary+=("Watchdog: running again, alerts resume by themselves.")
        elif systemctl is-active --quiet aiostreams-watchdog.timer 2>/dev/null; then
            summary+=("Watchdog: running again, alerts resume by themselves. If this backup came from another server that still runs, stop that one's watchdog, or both send alerts.")
        else
            summary+=("Watchdog: was running, but couldn't be started. Run 'sudo bash $INSTALL_DIR/setup-watchdog.sh' and choose Start.")
        fi
    elif [[ -f "$INSTALL_DIR/watchdog-state/config" ]]; then
        summary+=("Watchdog: switched off when the backup was made, left off.")
    fi

    # Scheduled backups: the timer follows the restored backup-schedule. A
    # backup from before format 4 can't say, so a server that had them gets
    # a reminder rather than a guess.
    local had_timer=false sched_format
    [[ -f "$BACKUP_TIMER_FILE" ]] && had_timer=true
    sched_format=$(grep -m1 -oP '^format=\K[0-9]+' "$INSTALL_DIR/backup-info" 2>/dev/null || echo 1)
    schedule_apply || true
    if [[ -f "$SCHEDULE_FILE" ]]; then
        if systemctl is-active --quiet "$BACKUP_UNIT.timer" 2>/dev/null; then
            summary+=("Scheduled backups: $(schedule_text), as when the backup was made.")
        else
            summary+=("Scheduled backups were on, but the timer couldn't be started. Set them again: sudo bash $INSTALL_DIR/setup-backup.sh schedule")
        fi
    elif $had_timer; then
        if (( sched_format < 4 )); then
            summary+=("Scheduled backups: this backup is from before they existed, so they're off now. Turn them on again on the panel's Backup & Restore page, or: sudo bash $INSTALL_DIR/setup-backup.sh schedule daily 04:00")
        else
            summary+=("Scheduled backups: off when the backup was made, left off.")
        fi
    fi

    # Scheduled server reboot, the same way, through setup-maintenance.sh (format 7 on;
    # setup-aiostreams.sh fetches it when it's missing). Without either the timer
    # is removed rather than left stopped, where it would start at the next boot.
    local had_restart=false main="$INSTALL_DIR/setup-aiostreams.sh" maint="$INSTALL_DIR/setup-maintenance.sh"
    [[ -f /etc/systemd/system/aiostreams-restart.timer ]] && had_restart=true
    if grep -q 'restart_apply()' "$maint" 2>/dev/null; then
        bash "$maint" restart-schedule apply < /dev/null >/dev/null 2>&1 || true
    elif [[ -f "$INSTALL_DIR/restart-schedule" ]] && grep -q 'restart-schedule' "$main" 2>/dev/null; then
        bash "$main" restart-schedule apply < /dev/null >/dev/null 2>&1 || true
    elif $had_restart; then
        systemctl disable --now aiostreams-restart.timer >/dev/null 2>&1 || true
        rm -f /etc/systemd/system/aiostreams-restart.timer /etc/systemd/system/aiostreams-restart.service
        systemctl daemon-reload
    fi
    if [[ -f "$INSTALL_DIR/restart-schedule" ]]; then
        if systemctl is-active --quiet aiostreams-restart.timer 2>/dev/null; then
            summary+=("Scheduled server reboot: on, as when the backup was made (the panel's Maintenance page changes it).")
        else
            summary+=("Scheduled server reboot was on, but the timer couldn't be started. Set it again on the panel's Maintenance page, or: sudo bash $maint restart-schedule")
        fi
    elif $had_restart; then
        if (( sched_format < 7 )); then
            summary+=("Scheduled server reboot: this backup is from before it existed, so it's off now. Turn it on again on the panel's Maintenance page.")
        else
            summary+=("Scheduled server reboot: off when the backup was made, left off.")
        fi
    fi

    # Automatic updates for Caddy and the tunnel, the same way (format 8 on)
    local had_auto=false
    [[ -f /etc/systemd/system/aiostreams-auto-update.timer ]] && had_auto=true
    if grep -q 'auto_apply()' "$maint" 2>/dev/null; then
        bash "$maint" auto-updates apply < /dev/null >/dev/null 2>&1 || true
    elif $had_auto; then
        systemctl disable --now aiostreams-auto-update.timer >/dev/null 2>&1 || true
        rm -f /etc/systemd/system/aiostreams-auto-update.timer /etc/systemd/system/aiostreams-auto-update.service
        systemctl daemon-reload
    fi
    if [[ -f "$INSTALL_DIR/auto-updates" ]]; then
        if systemctl is-active --quiet aiostreams-auto-update.timer 2>/dev/null; then
            summary+=("Automatic updates for Caddy and the tunnel: monthly, as when the backup was made.")
        else
            summary+=("Automatic updates for Caddy and the tunnel were on, but the timer couldn't be started. Set them again on the panel's Maintenance page, or: sudo bash $maint auto-updates monthly")
        fi
    elif $had_auto; then
        if (( sched_format < 8 )); then
            summary+=("Automatic updates for Caddy and the tunnel: this backup is from before they existed, so they're off now. Turn them on again on the panel's Maintenance page.")
        else
            summary+=("Automatic updates for Caddy and the tunnel: off when the backup was made, left off.")
        fi
    fi
    # apt's refresh before its daily install: not a choice, so no marker; any server gets it
    if grep -q '^    apt-catch-up)' "$maint" 2>/dev/null; then
        bash "$maint" apt-catch-up < /dev/null >/dev/null 2>&1 || true
    fi

    local id dir site ctr name a ok
    for a in "${ADDONS[@]}"; do
        IFS='|' read -r id name dir site ctr <<< "$a"
        [[ -n "${ADDON_NAME[$id]:-}" ]] || continue
        local domain="${ADDON_DOMAIN[$id]}" where="" line own
        [[ -n "$domain" ]] && where=" ($domain)"
        case "$id" in
            mediaflow) own="$INSTALL_DIR/setup-mediaflow.sh" ;;
            aiometadata) own="$INSTALL_DIR/setup-aiometadata.sh" ;;
            aiomanager) own="$INSTALL_DIR/setup-aiomanager.sh" ;;
            panel) own="$INSTALL_DIR/control-panel/setup-ui.sh" ;;
        esac
        # Format 5 started recording whether AIOMetadata ran, format 6
        # AIOManager, so an older backup holding one can't say: a reminder
        # rather than a guess.
        local since=0
        case "$id" in aiometadata) since=5 ;; aiomanager) since=6 ;; esac
        if (( since )) && ! ${ADDON_START[$id]} && [[ -z "${ADDON_OFF_BY_CHOICE[$id]:-}" ]] \
            && (( $(grep -m1 -oP '^format=\K[0-9]+' "$INSTALL_DIR/backup-info" 2>/dev/null || echo 1) < since )); then
            summary+=("$name$where: this backup is too old to say whether it was running, so it's left off. To start it: sudo bash $own start-$id")
            continue
        fi
        if ! ${ADDON_START[$id]}; then
            if [[ -n "${ADDON_OFF_BY_CHOICE[$id]:-}" ]]; then
                line="$name$where: left off, as you chose. Point its DNS here, then run 'sudo bash $own' and choose Start."
            else
                line="$name$where: switched off when the backup was made, left off."
            fi
            [[ "${ADDON_DNS[$id]:-}" == waiting ]] && [[ -z "${ADDON_OFF_BY_CHOICE[$id]:-}" ]] && \
                line+=" Its DNS doesn't point here yet: fix that before switching it on."
            summary+=("$line")
            continue
        fi
        ok=false
        case "$id" in
            mediaflow)
                script=$(find_script setup-mediaflow.sh)
                [[ -n "$script" ]] && { bash "$script" start-mediaflow < /dev/null || true; } ;;
            aiometadata)
                # Start rewrites its settings from the restored config, so a
                # moved subdomain reaches its HOST_NAME too.
                script=$(find_script setup-aiometadata.sh)
                [[ -n "$script" ]] && { bash "$script" start-aiometadata < /dev/null || true; } ;;
            aiomanager)
                # Start rewrites its CORS setting from the restored config, and
                # closes any sign-ups the backup had open.
                script=$(find_script setup-aiomanager.sh)
                [[ -n "$script" ]] && { bash "$script" start-aiomanager < /dev/null || true; } ;;
            panel)
                if run_by_panel; then
                    summary+=("$name$where: it restarts itself once the restore finishes, to pick up the restored install.")
                    continue
                fi
                script="$INSTALL_DIR/control-panel/setup-ui.sh"
                if [[ -f "$script" ]]; then
                    info "Building and starting the control panel"
                    bash "$script" rebuild < /dev/null || true
                else
                    summary+=("$name$where: its files aren't in the backup. Download it again (see docs/basic/control-panel.md); your login and unlock link are kept.")
                    continue
                fi ;;
        esac
        docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$ctr" && ok=true
        if $ok && [[ "${ADDON_DNS[$id]:-}" == waiting ]]; then
            line="$name$where: running, waiting for DNS. Point $domain at ${PUBLIC_IP:-this server} and its certificate follows by itself."
        elif $ok; then
            line="$name$where: running again."
        else
            line="$name$where: was running, but couldn't be started. Run 'sudo bash $own' and choose Start."
        fi
        summary+=("$line")
    done

    # What changed with a new subdomain needs updating elsewhere too.
    if [[ -n "${ADDON_NEW[mediaflow]:-}" ]]; then
        summary+=("MediaFlow moved to ${ADDON_NEW[mediaflow]}: in the AIOStreams dashboard, set its Public URL to https://${ADDON_NEW[mediaflow]}")
    fi
    if [[ -n "${ADDON_NEW[aiometadata]:-}" ]]; then
        summary+=("AIOMetadata moved to ${ADDON_NEW[aiometadata]}: apps keep using the old address, so open https://${ADDON_NEW[aiometadata]}/configure, load each configuration and install it again.")
    fi
    if [[ -n "${ADDON_NEW[aiomanager]:-}" ]]; then
        summary+=("AIOManager moved to ${ADDON_NEW[aiomanager]}: sign in there with your UUID and password. If your accounts don't appear, use Pull from Cloud (Settings).")
    fi
    if [[ -n "${ADDON_NAME[panel]:-}" && -f "$INSTALL_DIR/ui-state/gate-token" ]]; then
        summary+=("Control panel unlock link (open it once in each browser): https://${ADDON_DOMAIN[panel]}/unlock/$(cat "$INSTALL_DIR/ui-state/gate-token")")
    fi
    $relay_dropped && \
        summary+=("Webhook relay: retired, so it wasn't restored. Uptime trackers that sent to it can send to ntfy directly.")
    $mediaflow_jail_lost && \
        summary+=("MediaFlow's fail2ban protection was on, but lives outside the backup: add it again with setup-mediaflow.sh option 7.")
    if (( conf_restored_count > 0 )); then
        summary+=("WireGuard .conf: $conf_restored_count original file(s) restored to /root and/or $REAL_HOME (convenience copies).")
    fi

    rm -f "$INSTALL_DIR"/{watchdog-state,mediaflow-state,aiometadata-state,aiomanager-state,ui-state}/was-active-at-backup

    if (( start_status == 4 )); then
        # Still a finished restore: AIOStreams runs, but nothing reaches it
        warn "Restore finished, but Caddy isn't answering, so your sites are down (see above). Check the Caddyfile and: sudo docker logs caddy"
    elif (( start_status )); then
        # Still a finished restore (exit 0): the files are in place, and the panel restarts onto them
        warn "Restore finished, but AIOStreams didn't start (see above). Once that's fixed, use Start AIOStreams."
    else
        info "Restore complete!"
    fi
    echo ""
    local main_now
    main_now=$(caddy_domain)
    if [[ -n "$RESTORE_OLD_DOMAIN" && "$RESTORE_OLD_DOMAIN" != "$main_now" ]]; then
        echo "The SECRET_KEY and data came over intact, so every user config is here."
        echo "But the domain changed from $RESTORE_OLD_DOMAIN to $main_now, and addons"
        echo "installed from the old address won't follow it. Log in at"
        echo "https://$main_now, open each config and install it in your Stremio"
        echo "client again from there, then remove the old one."
    else
        echo "The SECRET_KEY and data came over intact, so every existing user config"
        echo "and installed Stremio manifest URL keeps working."
    fi
    if grep -q 'container_name: gluetun' "$COMPOSE_FILE" 2>/dev/null; then
        if [[ -f /etc/systemd/system/aiostreams-vpn-boot.service ]]; then
            summary=("VPN: on, and its boot-safety hook is installed, so AIOStreams comes back after a reboot." "${summary[@]}")
        else
            summary=("VPN: on, but its boot-safety hook couldn't be installed. Run 'sudo bash $INSTALL_DIR/setup-vpn-gluetun.sh' and choose 'Turn VPN ON' once, or AIOStreams won't come back after a reboot." "${summary[@]}")
        fi
    fi
    if (( ${#summary[@]} )); then
        echo ""
        for line in "${summary[@]}"; do
            echo "  - $line"
        done
    fi
    echo ""
    if [[ -n "$RESTORE_OLD_DOMAIN" && "$RESTORE_OLD_DOMAIN" != "$main_now" ]]; then
        echo "If this is a new server, keep the old one running until you've logged in at"
        echo "https://$main_now, installed the addon from there on one device and played a"
        echo "stream. It's your rollback."
    else
        echo "If this is a new server, keep the old one running until you've logged into"
        echo "AIOStreams here and played one stream from a device that already had the"
        echo "addon installed. It's your rollback."
    fi
    return 0
}

case "${1:-}" in
    backup)
        do_backup
        exit 0
        ;;
    schedule)
        if [[ -z "${2:-}" ]]; then schedule_status; else schedule_set "$2" "${3:-}" "${4:-}"; fi
        exit 0
        ;;
    scheduled)
        do_scheduled
        exit 0
        ;;
    list)
        show_backups || true
        exit 0
        ;;
    keep|unkeep)
        [[ -n "${2:-}" ]] || error "Usage: $1 <backup file name>. 'list' shows them."
        set_backup_kept "$2" "$([[ "$1" == keep ]] && echo on || echo off)"
        exit 0
        ;;
    restore)
        case "${2:-}" in
            --check)
                # 0 restores without questions, 4 with the one --without-vpn answers, 3 not here
                rc=0; restore_check "${3:-}" || rc=$?
                exit "$rc"
                ;;
            --same-server)
                file="${3:-}" check=0
                if [[ "$file" == --without-vpn ]]; then
                    file="${4:-}"
                    # setup-aiostreams.sh's start reads it in place of asking
                    export AIOS_ALLOW_DIRECT=1
                fi
                restore_check "$file" || check=$?
                if (( check == 4 )) && [[ "${AIOS_ALLOW_DIRECT:-}" == 1 ]]; then
                    echo "Answered: start without the VPN (--without-vpn)."
                elif (( check != 0 )); then
                    echo "Nothing was changed."
                    exit 3
                fi
                UNATTENDED=true
                do_restore "$file" < /dev/null
                exit 0
                ;;
            *)
                do_restore "${2:-}"
                exit 0
                ;;
        esac
        ;;
    "")
        ;;
    *)
        error "Unknown command '$1'. Use: backup, restore [file], schedule, list, keep <file> or unkeep <file>."
        ;;
esac

info "Backup & restore"
echo "  1) Back up now"
echo "  2) Restore from a backup (replaces the current install)"
echo "  3) Scheduled backups (now: $(schedule_text))"
echo "  4) List backups, and keep one for good"
echo "  5) Exit"
read -rp "Select an option [1-5]: " MENU_CHOICE
case "$MENU_CHOICE" in
    1) do_backup ;;
    2) do_restore "" ;;
    3) schedule_menu ;;
    4) keep_menu ;;
    *) echo "Exiting." ;;
esac

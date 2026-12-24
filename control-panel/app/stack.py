"""Talks to the real server: Docker for container state and logs, the install
folder for config/state files, and the existing setup-*.sh scripts (run on the
HOST through nsenter) for every action."""
from __future__ import annotations

import json
import os
import pty
import re
import shlex
import signal
import socket
import ssl
import subprocess
import termios
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

import docker

from . import config
from .actions import ADDON_STATE, ROUTABLE, SCRIPTS, Action
from .noise import VPN_HEAL_MAX, VPN_HEAL_WITHIN, drop_self_healed, grey, never_on_card  # noqa: F401  (rule vpn-drop-healed)
from .traffic import dev_counters, host_net
from .wgconf import check_wireguard_conf

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# The Docker network only the panel and Caddy are on; setup-ui.sh creates it
PANEL_NET = "aios_panel"

DOCKER_SOCK = "unix:///var/run/docker.sock"
# The Docker API version the panel is written for. Docker answers in that version's
# format, so a newer Docker can't change what the panel reads. One that no longer takes
# it (Ubuntu's docker.io 29 takes 1.44 and up) gets the oldest it does take, the closest
# to this; one older than it gets its newest.
DOCKER_API = "1.41"


def _api_key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def pick_api_version(info: dict) -> str:
    """The API version to talk to this Docker in, from its /version answer."""
    try:
        low = str(info.get("MinAPIVersion") or DOCKER_API)
        high = str(info.get("ApiVersion") or DOCKER_API)
        return min(max(DOCKER_API, low, key=_api_key), high, key=_api_key)
    except (AttributeError, ValueError):
        return DOCKER_API
BACKUP_NAME = re.compile(r"aiostreams-backup-[0-9A-Za-z._-]+\.tar\.gz")
_BUILD_VERSION = re.compile(r"\d+\.\d+\.\d+")
_BUILD_TAG = re.compile(r"v\d+\.\d+\.\d+|\d{4}\.\d\d\.\d\d\.\d{4}-nightly")


def backup_path(b: dict) -> str:
    """Where to restore a backup from: root's copy, not a login user's."""
    d = next((d for d in b["dirs"] if not d.startswith(HOMES_DIR + "/")), b["dirs"][0])
    return f"{d}/{b['name']}"


VPN_CONF_KINDS = ("pasted", "previous", "prev-paste", "upload", "file")


def parse_vpn_configs(out: str, code: int) -> list[dict]:
    """setup-vpn-gluetun.sh list-configs: 'kind|path|endpoint|in-use' per line."""
    rows = []
    if code != 0:
        return rows
    for line in out.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 4 or parts[0] not in VPN_CONF_KINDS or not parts[1].startswith("/") or parts[3] not in ("0", "1"):
            continue
        ep = parts[2] if re.fullmatch(r"[A-Za-z0-9.-]+", parts[2]) else None
        rows.append({"kind": parts[0], "path": parts[1], "endpoint": ep, "in_use": parts[3] == "1"})
    return rows


def parse_vpn_addresses(out: str, code: int) -> dict:
    """setup-vpn-gluetun.sh addresses prints '<ip> <ms or -> [in-use] [recommended]'
    per line, fastest first; on failure, an 'XX  reason' line."""
    lines = [re.sub(r"\x1b\[[0-9;]*m", "", l).strip() for l in out.splitlines()]
    if code != 0:
        why = next((l[2:].strip() for l in reversed(lines) if l.startswith("XX")), "") or "Couldn't look the addresses up."
        return {"addresses": [], "error": why}
    rows = []
    for l in lines:
        parts = l.split()
        if len(parts) < 2 or not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", parts[0]):
            continue
        try:
            ms = None if parts[1] == "-" else float(parts[1])
        except ValueError:
            continue
        rows.append({"ip": parts[0], "ms": ms, "in_use": "in-use" in parts[2:], "recommended": "recommended" in parts[2:]})
    return {"addresses": rows, "error": None if rows else "The lookup found no addresses."}


def parse_restore_check(out: str, code: int) -> dict:
    """setup-backup.sh restore --check prints '  ok: ...' and '  no: ...' lines
    and a 'Result:' line. One from before the check existed prints none."""
    lines = [re.sub(r"\x1b\[[0-9;]*m", "", l) for l in out.splitlines()]
    if not any(l.startswith("Result:") for l in lines):
        return {"ok": False, "notes": [], "reasons": [
            "This server's setup-backup.sh is from before restores could start here. "
            "Update it with the AIOStreams command on the Scripts tab, then try again."]}
    reasons = [l.strip()[4:] for l in lines if l.strip().startswith("no: ")]
    notes = [l.strip()[4:] for l in lines if l.strip().startswith("ok: ")]
    # A question the panel asks itself (code 4): starting without a VPN that was switched off
    questions = [l.strip()[5:] for l in lines if l.strip().startswith("ask: ")]
    ok = not reasons and (code == 0 or (code == 4 and bool(questions)))
    return {"ok": ok, "reasons": reasons, "notes": notes, "questions": questions if ok else []}


def parse_backup_info(text: str) -> dict | None:
    kv = dict(l.split("=", 1) for l in text.splitlines() if "=" in l and not l.startswith("#"))
    v, t = kv.get("aiostreams_version", "").strip(), kv.get("aiostreams_tag", "").strip()
    if _BUILD_VERSION.fullmatch(v) and _BUILD_TAG.fullmatch(t):
        return {"version": v, "tag": t}
    return None
SET_ASIDE_NAME = re.compile(r"aiostreams\.pre-restore-(\d{8}-\d{6})")
HOMES_DIR = "/home"      # where other users keep their convenience copy (tests point this elsewhere)
HOST_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
def _proc_stat_cpu() -> str:
    """The "cpu" line of /proc/stat: time all the cores have spent on each kind of work."""
    with open("/proc/stat") as f:
        return f.readline()


# Prints y when a restart would finish installing updates: Ubuntu's flag file, or (Debian has
# none) a kernel installed since the last boot, by its file's change time. setup-aiostreams.sh's
# reboot_needed checks the same.
REBOOT_CHECK = ('if [ -e /var/run/reboot-required ]; then echo y; exit; fi; '
                'b=$(awk \'/^btime /{print $2}\' /proc/stat); '
                'for f in /boot/vmlinuz-*; do '
                'if [ -e "$f" ] && [ "$(stat -c %Z "$f")" -gt "${b:-0}" ]; then echo y; exit; fi; done')

# name, container, display name, what it does, path (relative to install dir) that proves it's set up
SERVICES = [
    # First: through a Cloudflare Tunnel, visitors come in through it (setup-tunnel.sh)
    ("tunnel", "cloudflared", "Cloudflare", "The way in, from Cloudflare", "tunnel-state/token.env"),
    ("caddy", "caddy", "Caddy", "HTTPS front door", None),
    ("gluetun", "gluetun", "VPN", "gluetun, WireGuard", "VPN"),
    ("aiostreams", "aiostreams", "AIOStreams", "Addon aggregator", None),
    ("mediaflow", "mediaflow-proxy-light", "MediaFlow", "Faster video proxy", "mediaflow-state/docker-compose.yml"),
    ("webhook", "aios-webhook-relay", "Webhook relay", "Webhooks to phone alerts", "webhook-relay-state/docker-compose.yml"),
    ("aiometadata", "aiometadata", "AIOMetadata", "Catalogs and metadata", "aiometadata-state/docker-compose.yml"),
    ("aiomanager", "aiomanager", "AIOManager", "Manages Stremio accounts", "aiomanager-state/docker-compose.yml"),
]
ADDONS = {"mediaflow", "webhook", "aiometadata", "aiomanager"}
# This panel's own container: first in Services, for its CPU, memory and logs. Not part of the
# stack, so the request flow and Restart stack leave it out; it restarts through /api/panel/restart.
PANEL = ("panel", "aios-ui", "Control panel", "This panel", None)
# Services the panel may restart on their own. Caddy has the stack-wide Restart,
# and bouncing the VPN tunnel can strand the containers routed through it. The
# Cloudflare Tunnel only reconnects, a few seconds without visitors.
RESTARTABLE = {"tunnel", "aiostreams", "mediaflow", "aiometadata", "aiomanager"}
# AIOManager's logins, counted inside its container (its image has Node, not a shell).
# Rows without a password are its own bookkeeping. Read-only.
_LOGIN_COUNT_JS = ("const D=require('better-sqlite3');"
                   "const db=new D('/app/data/aio.db',{readonly:true,fileMustExist:true});"
                   "console.log(db.prepare(\"SELECT COUNT(*) AS n FROM kv_store WHERE password IS NOT NULL AND password <> ''\").get().n);"
                   "db.close()")


# The AIOStreams menu hands backup and restore, and Maintenance, to these, so the
# Scripts tab's AIOStreams row compares and updates them with it
WITH_MAIN = ("setup-backup.sh", "setup-maintenance.sh", "setup-tunnel.sh")

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")


def weekly_time(kv: dict) -> str:
    """The weekly check-in's HH:MM: weekly_time, or an older script's weekly_hour, or 10:00."""
    t = kv.get("weekly_time", "")
    if TIME_RE.match(t):
        hh, mm = t.split(":")
        return f"{int(hh):02d}:{int(mm):02d}"
    h = kv.get("weekly_hour", "")
    return f"{int(h):02d}:00" if h.isdigit() and int(h) < 24 else "10:00"


# One event's bin: drop the whole line $2 from the events file $1, rewritten in place (owner and mode stay).
# No file is nothing to do. grep -v exits 1 when no line is left, which is fine; 2, or a failed rewrite, exits
# non-zero so the panel says it couldn't, instead of the event coming back on the next look.
# The watchdog script writes the same file, so both hold watchdog-state/state.lock (flock) while they
# change it, and each uses its own temp name. Without flock it goes ahead unlocked, as before.
_STATE_LOCK_SH = 'exec 9>>"${1%/*}/state.lock"; flock -w 10 9 2>/dev/null; '
REMOVE_EVENT_SH = ('[ -e "$1" ] || exit 0; ' + _STATE_LOCK_SH + 't=$(mktemp "$1.XXXXXX") || exit 2; '
                   'grep -vxF -- "$2" "$1" > "$t"; s=$?; '
                   'if [ "$s" -le 1 ]; then cat "$t" > "$1" && s=0 || s=2; fi; rm -f "$t"; exit "$s"')

# One setting in the options file $1: drop the lines matching the regex $2, add the line $3. Read and
# written under the same lock as the script's set-option, so neither loses the other's change.
SET_OPTION_SH = (_STATE_LOCK_SH + 't=$(mktemp "$1.XXXXXX") || exit 2; '
                 '{ grep -vE -- "$2" "$1" 2>/dev/null; printf "%s\\n" "$3"; } > "$t" && cat "$t" > "$1"; s=$?; '
                 'rm -f "$t"; exit "$s"')


def mask_topic(topic: str) -> str | None:
    """Enough of the topic to tell which one it is, never enough to subscribe to it."""
    if not topic:
        return None
    return topic[:5] + "\u2022" * 6 + topic[-2:] if len(topic) >= 10 else "\u2022" * 8


def cron_words(line: str) -> str:
    """'30 5 * * 0 ...' as 'Sundays at 05:30', 'daily at 06:30' or 'on day 1 of each month at 06:30'."""
    f = line.split()
    if len(f) < 5 or not (f[0].isdigit() and f[1].isdigit()):
        return "on its own schedule"
    at = f"{int(f[1]):02d}:{int(f[0]):02d}"
    days = ["Sundays", "Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays"]
    if f[2] != "*":
        return f"on day {f[2]} of each month at {at}"
    if f[4] != "*":
        return f"{days[int(f[4])]} at {at}" if f[4].isdigit() and int(f[4]) < 8 else f"weekly at {at}"
    return f"daily at {at}"


def _read(path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


MENU_NOISE = re.compile(
    r"^\s*\d{1,2}\) "                                   # "  3) Start AIOStreams" menu rows
    r"|^What would you like to do\?"
    r"|^Existing AIOStreams installation detected"
    r"|^=== AIOStreams (Watchdog|Webhook Relay) ===$"
    r"|^=== MediaFlow Proxy Light control ===$"
    r"|^Update AIOStreams:$"
    r"|^Exiting\.$")


# Prompts the scripts print without a newline (we answer them ourselves).
PROMPT = re.compile(
    r"^(?:(?:Select an option|Choose an option|Choice) \[[^\]]*\](?: \(current[^)]*\))?: "
    r"|[^\n:]*\? \[[yY]/[nN]\]: "
    r"|Continue now that you've read this\.\.\. )+")


# dpkg's "(Reading database ... 45%" counter: about 20 lines per package, which pushed the useful
# start of an install out of the lines Activity and Show last keep. The closing "... files and
# directories currently installed.)" line and every error or warning still get through.
DPKG_PROGRESS = re.compile(r"\(Reading database \.\.\.\s*(\d{1,3}%)?\s*")


def clean_line(line: str) -> str | None:
    line = ANSI.sub("", line.rstrip("\r\n"))
    line = PROMPT.sub("", line)
    if MENU_NOISE.match(line) or DPKG_PROGRESS.fullmatch(line.strip()):
        return None
    # Absorbed padding answer from actions.py, not a real problem.
    if line.strip() in ("!!  Not a valid option.", "!! Not a valid option.", "Not a valid option."):
        return None
    return line


# MediaFlow logs its password in the query string of some requests, and Caddy's access log can hold
# the panel's unlock link (/unlock/ and the 64-hex gate token): neither is shown in the Logs viewer.
_LOG_SECRET = re.compile(r"(api_password=)[^&\s\"']+|(/unlock/)[0-9A-Fa-f]{64}(?![0-9A-Fa-f])")


def hide_secrets(line: str) -> str:
    return _LOG_SECRET.sub(lambda m: (m.group(1) or m.group(2)) + "[hidden]", line)


# The Overview's Recent log alerts: lines that might be a warning or an error, plus Caddy's
# stop lines (an AIOStreams cut just before a restart is noise). Deliberately broad: the browser
# sorts them with the Logs page's own rules, so this only spares sending every line.
WARN_HINT = re.compile(r'error|fatal|panic|exception|failed|warn|critical|"level":\s*[4-6]\d'
                       r'|shutting down apps|shutdown complete|exiting; byeee', re.I)
WARN_DAY = 86400          # how far back the card looks
# The containers setup-backup.sh pauses while it writes a backup, and how long after it resumes them an
# unhealthy one still counts as resuming: their health checks run every 30s, and a check can take a while.
BACKUP_PAUSES = {"aiostreams", "aiometadata", "aiomanager"}
RESUMING_FOR = 90

# When the panel itself last restarted a service (its key) or ran an action ("*"): a container
# still starting within RESUMING_FOR of that was started on purpose (grey "Starting"); one
# starting with nothing from the panel, say after a crash, stays amber.
_PLANNED: dict[str, float] = {}


def note_planned(key: str = "*") -> None:
    _PLANNED[key] = time.time()


def planned_recently(key: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return any(0 <= now - _PLANNED.get(k, -1e9) <= RESUMING_FOR for k in (key, "*"))


def container_state(st: dict, cname: str, just_resumed: bool, planned: bool = False) -> tuple[str, str]:
    """A container's state for the Overview from Docker's State, plus a grey mark when it is only
    coming back from something planned: "resuming" (running, a backup resumed it moments ago and
    its next health check is still to come; counts as running) or "planned" (still starting after
    the panel started or restarted it). Anything else as Docker says, mark ""."""
    health = (st.get("Health") or {}).get("Status")
    running = bool(st.get("Running"))
    if st.get("Restarting"):
        return "restarting", ""
    if running and health in ("unhealthy", "starting") and just_resumed and cname in BACKUP_PAUSES:
        return "running", "resuming"
    if running and health == "unhealthy":
        return "unhealthy", ""
    if running and health == "starting":
        return "starting", "planned" if planned else ""
    return ("running" if running else "stopped"), ""
WARN_TAIL = 3000          # at most this many of a log's last lines are read
WARN_KEEP = 300           # and at most this many hints sent per service


def warn_hints(raw: bytes, vpn: bool = False, windows: list[tuple[float, float]] = (), cname: str = "") -> list[str]:
    """A log's lines (with Docker's timestamps) that may be warnings, newest last, secrets hidden.
    The harmless ones go before the cut to WARN_KEEP: AIOMetadata logs hundreds a day.
    vpn: gluetun's log, less its drops that fixed themselves (drop_self_healed, given windows)."""
    out = []
    lines = raw.decode("utf-8", "replace").splitlines()
    for line in drop_self_healed(lines, windows) if vpn else lines:
        if WARN_HINT.search(line) and not grey(line) and not never_on_card(cname, line):
            out.append(hide_secrets(line.rstrip("\r")))
    return out[-WARN_KEEP:]


# A line that belongs to the entry above it: indented, or only closing a bracket (logs.js MORE is a copy)
LOG_MORE = re.compile(r"^(\s+(?!(TRACE|DEBUG|INFO|WARN|ERROR|FATAL)\b)\S|[\]})]+[,;]?$)")


def problem_entries(raw: bytes) -> list[str]:
    """A log's entries that may be warnings, whole (a stack trace's lines come along), for the Logs
    page: what the card reads, however many lines have been logged since. Secrets hidden."""
    entries: list[list[str]] = []
    for line in raw.decode("utf-8", "replace").splitlines():
        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).partition(" ")[2]
        if not text.strip():
            continue
        if entries and LOG_MORE.match(text):
            entries[-1].append(line)
        else:
            entries.append([line])
    kept = [e for e in entries if any(WARN_HINT.search(ln) for ln in e) and not grey(e[0])][-WARN_KEEP:]
    return [hide_secrets(ln.rstrip("\r")) for e in kept for ln in e]



# apt list --upgradable's lines, "name/suite new-version arch [upgradable from: old-version]", for
# the Maintenance page's List updates: those Install updates would install now first, then the
# ones still phasing in. Capped, so a server months behind doesn't send thousands.
_UPGRADABLE = re.compile(r"^([^/\s]+)/(\S+)\s+(\S+)\s+\S+\s+\[upgradable from:\s*([^\]]+)\]")


_HIST_PKG = re.compile(r"([^\s,:()]+)(?::[\w-]+)? \(([^,()]+), ([^()]+)\)")


def last_installed(history: str, cap: int = 300) -> dict | None:
    """apt's history.log: the packages upgraded in the last run, for the Maintenance card when nothing
    is waiting. unattended-upgrade logs one entry per few packages, so entries within 30 minutes of
    the last one count as the same run. Times stay as the log writes them (the server's own clock)."""
    from datetime import datetime
    runs = []
    for block in history.split("\n\n"):
        f = dict(re.findall(r"^([\w-]+): (.*)$", block, re.M))
        if "Upgrade" not in f or "Start-Date" not in f:
            continue
        try:
            start = datetime.strptime(" ".join(f["Start-Date"].split()), "%Y-%m-%d %H:%M:%S")
            end = datetime.strptime(" ".join(f.get("End-Date", f["Start-Date"]).split()), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        runs.append((start, end, "unattended-upgrade" in f.get("Commandline", ""), _HIST_PKG.findall(f["Upgrade"])))
    if not runs:
        return None
    last_start = runs[-1][0]
    group = [r for r in runs if (last_start - r[1]).total_seconds() <= 1800 and r[0] <= last_start]
    seen, pkgs = set(), []
    for _, _, _, found in group:
        for name, old, new in found:
            if name not in seen:
                seen.add(name)
                pkgs.append({"name": name, "from": old.strip(), "to": new.strip(), "security": False, "phased": False})
    pkgs.sort(key=lambda p: p["name"])
    return {"when": runs[-1][1].strftime("%Y-%m-%d %H:%M:%S"), "auto": all(r[2] for r in group),
            "count": len(pkgs), "packages": pkgs[:cap]}


def upgradable_packages(lines: list[str], now: set[str], cap: int = 300) -> list[dict]:
    out = []
    for l in lines:
        m = _UPGRADABLE.match(l.strip())
        if m:
            name, suite, new, old = m.groups()
            out.append({"name": name, "from": old.strip(), "to": new, "security": "-security" in suite,
                        "phased": name not in now})
    out.sort(key=lambda p: (p["phased"], not p["security"], p["name"]))
    return out[:cap]

class LogStream:
    """Iterates decoded log lines; close() ends it from another thread."""

    def __init__(self, raw):
        self._raw = raw

    def __iter__(self) -> Iterator[str]:
        buf = b""
        for chunk in self._raw:
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                yield hide_secrets(line.decode("utf-8", "replace").rstrip("\r"))
        if buf:
            yield hide_secrets(buf.decode("utf-8", "replace"))

    def close(self):
        try:
            self._raw.close()
        except Exception:
            pass


def _vpn_place(j: dict) -> dict:
    """An exit IP's details, whichever lookup service answered: each names its fields its own way."""
    asn = " ".join(str(x) for x in (j.get("asn"), j.get("asn_org")) if x) if j.get("asn_org") else None
    return {"exit_ip": str(j["ip"]), "city": j.get("city"), "region": j.get("region") or j.get("region_name"),
            "country": j.get("country_iso") or j.get("country_code") or j.get("country"),
            "org": j.get("org") or j.get("organization") or asn}


class Backend:
    def __init__(self):
        self._client = None
        self._stats: dict[str, dict] = {}
        self._netprev: dict[str, tuple[float, int, int]] = {}   # each container's last byte counts, for its speed
        self._cpuprev: dict[str, tuple[int, int]] = {}   # each container's last CPU and system counters, for its CPU %
        self._last_view = 0.0          # when /api/status was last asked for
        self._wake = threading.Event()  # set by seen(): wakes _stats_loop at once when somebody's back
        self._cert_cache: dict = {}
        threading.Thread(target=self._stats_loop, daemon=True).start()
        threading.Thread(target=self._caddy_net_loop, daemon=True).start()

    @property
    def client(self):
        # Created on first use, not at startup, so the panel still opens (and
        # says "can't reach Docker") if Docker is down when the container starts.
        # Docker's own /version (not tied to an API version) says which versions
        # it takes; a failure leaves no client, so the next use asks again.
        if self._client is None:
            probe = docker.DockerClient(base_url=DOCKER_SOCK, timeout=15, version=DOCKER_API)
            try:
                info = probe.api.version(api_version=False)
            finally:
                probe.close()
            self._client = docker.DockerClient(base_url=DOCKER_SOCK, timeout=15, version=pick_api_version(info))
        return self._client

    # ---- the panel's own network -----------------------------------------
    # The panel sits alone on PANEL_NET with Caddy, so the other containers can't
    # reach it round Caddy's cookie gate. Caddy's compose file doesn't name that
    # network (it's written by several scripts, old and new), so whenever Caddy
    # is recreated it comes back without it; this puts it back.
    def keep_caddy_connected(self) -> bool:
        """Connects Caddy to the panel's network if it isn't on it. False when there's
        nothing to do it with: no such network (setup-ui.sh from before it) or no Caddy."""
        try:
            net = self.client.networks.get(PANEL_NET)
            caddy = self.client.containers.get("caddy")
        except Exception:
            return False
        if PANEL_NET in ((caddy.attrs.get("NetworkSettings") or {}).get("Networks") or {}):
            return True
        try:
            net.connect(caddy)
        except Exception:
            return False
        return True

    def _caddy_net_loop(self):
        # Right away at the panel's start, at once when Caddy starts (Docker's events), and
        # every minute in case an event was missed. Each events call ends after 10 seconds,
        # inside the client's 15 second read timeout.
        last, mark = 0.0, int(time.time())
        while True:
            try:
                if time.time() - last >= 60:
                    self.keep_caddy_connected()
                    last = time.time()
                until = mark + 10
                for _ in self.client.events(decode=True, since=mark, until=until,
                                            filters={"type": "container", "event": "start", "container": "caddy"}):
                    self.keep_caddy_connected()
                mark = until
            except Exception:
                time.sleep(10)
                mark = int(time.time())

    # ---- paths ---------------------------------------------------------
    @property
    def home(self) -> str:
        return str(config.ROOT_HOME)

    def p(self, rel: str):
        return config.INSTALL_DIR / rel

    # ---- container stats (background, so /api/status stays fast) --------
    def _stats_loop(self):
        # Sampling every container costs Docker real CPU, so only do it while
        # somebody has the panel in front of them (status polls from a tab that isn't
        # in the background keep _last_view fresh).
        # One-shot readings: Docker answers at once instead of taking a second reading a
        # second later, which halves its work. CPU % comes from this reading and the last.
        # Asked all at once, fresh figures about every 3s, however many containers there are.
        pool = ThreadPoolExecutor(max_workers=8)
        quick = False
        while True:
            if time.time() - self._last_view > 45:
                self._stats = {}
                self._cpuprev = {}
                try:
                    self._keep_look(self._cpu_read())     # so the next visitor's CPU figure needn't wait
                except Exception:
                    pass
                self._wake.wait(2)
                self._wake.clear()
                continue
            running = []
            try:
                running = [c for c in self._containers() if c.status == "running"]
                list(pool.map(self._sample, running))
            except Exception:
                pass
            # A container's first reading has no CPU % yet: take the second a second later, not
            # three, so the figures are back about a second after the page is. Once only, so a
            # container that never gives one can't keep the loop at every second.
            quick = not quick and any("cpu" not in self._stats.get(c.name, {}) for c in running)
            time.sleep(1 if quick else 3)

    CONTAINERS_FRESH = 2.5     # seconds one look at the containers is reused
    MISSING_AGAIN = 10         # seconds before a container that wasn't there is asked about again

    _ctr_lock = threading.Lock()   # the status check and _stats_loop look from two threads

    def recheck_containers(self) -> None:
        """Look at the containers afresh next time, missing ones too (a panel action may have
        created one): see _containers. Waits for a look in progress, so one begun before the
        action created its container can't be stored over this."""
        with self._ctr_lock:
            self._ctr_look = None
            self._ctr_missing = (0.0, set())

    def _containers(self) -> list:
        """The panel's own containers that exist, stopped ones too, with all their details
        (docker-py Container objects). Each is looked up by name: Docker's container list costs
        it about 40 times a lookup's CPU (measured on a real VPS), and the status check runs
        every few seconds while the panel is open. Others' containers are never shown.
        The status check and _stats_loop share one look (CONTAINERS_FRESH), and a name that
        wasn't found is asked about again only every MISSING_AGAIN seconds: each miss still
        costs the panel itself as much as a find."""
        with self._ctr_lock:
            return self._containers_look()

    def _containers_look(self) -> list:
        now = time.time()
        got = getattr(self, "_ctr_look", None)
        if got and 0 <= now - got[0] < self.CONTAINERS_FRESH:
            return got[1]
        missing = getattr(self, "_ctr_missing", (0.0, set()))
        recheck = not 0 <= now - missing[0] < self.MISSING_AGAIN
        out, gone = [], set()
        for _, cname, *_ in [PANEL, *SERVICES]:
            if cname in missing[1] and not recheck:
                gone.add(cname)
                continue
            try:
                out.append(self.client.containers.get(cname))
            except docker.errors.NotFound:      # not installed
                gone.add(cname)
        self._ctr_missing = (now if recheck else missing[0], gone)
        self._ctr_look = (now, out)
        return out

    def _sample(self, c):
        """One container's CPU, memory and network speed, into _stats. CPU % needs the
        previous reading, so a container's first one has memory but no CPU yet."""
        try:
            s = c.stats(stream=False, one_shot=True)
            cs = s["cpu_stats"]
            total, system = cs["cpu_usage"]["total_usage"], cs.get("system_cpu_usage", 0)
            ncpu = cs.get("online_cpus") or 1
            prev = self._cpuprev.get(c.name)
            self._cpuprev[c.name] = (total, system)
            ms = s.get("memory_stats", {})
            # Without file cache, which the server takes back when it needs it. Shared memory
            # can't be dropped that way and isn't counted in these two, so it stays in.
            st = ms.get("stats", {})
            used = ms.get("usage", 0) - st.get("active_file", 0) - st.get("inactive_file", 0)
            row = {"mem": max(used, 0)}
            # A restarted container's counter starts again from 0: no figure until the next reading
            if prev and system > prev[1] and total >= prev[0]:
                row["cpu"] = round((total - prev[0]) / (system - prev[1]) * ncpu * 100.0, 1)
            # Network speed, down and up, from its byte counts since the last look. A
            # container on the VPN's network (AIOStreams) has none of its own: gluetun's covers it.
            nets = s.get("networks") or {}
            if nets:
                now = time.time()
                rx = sum(n.get("rx_bytes", 0) for n in nets.values())
                tx = sum(n.get("tx_bytes", 0) for n in nets.values())
                prev = self._netprev.get(c.name)
                self._netprev[c.name] = (now, rx, tx)
                if prev and 0 < now - prev[0] < 120 and rx >= prev[1] and tx >= prev[2]:
                    row["rx"], row["tx"] = (rx - prev[1]) / (now - prev[0]), (tx - prev[2]) / (now - prev[0])
            self._stats[c.name] = row
        except Exception:
            pass

    # ---- status --------------------------------------------------------
    def _cert(self, host: str) -> dict | None:
        now = time.time()
        hit = self._cert_cache.get(host)
        if hit and hit[0] > now:
            return hit[1]
        try:
            ctx = ssl.create_default_context()
            with socket.create_connection((host, 443), timeout=4) as raw:
                with ctx.wrap_socket(raw, server_hostname=host) as tls:
                    pc = tls.getpeercert()
            na = ssl.cert_time_to_seconds(pc["notAfter"])
            nb = ssl.cert_time_to_seconds(pc["notBefore"]) if pc.get("notBefore") else None
            # days_total, the certificate's whole life, says when renewal is overdue:
            # Caddy renews with about a third left, whatever the length
            val = {"host": host, "days_left": int((na - now) // 86400), "ok": True,
                   "days_total": round((na - nb) / 86400) if nb else None}
            ttl = 1800
        except Exception as e:
            val = {"host": host, "ok": False, "error": type(e).__name__}
            # Tried again after a minute: a newly added site usually fails only until
            # Caddy has its certificate, a minute or so after the add-on starts
            ttl = 60
        self._cert_cache[host] = (now + ttl, val)
        return val

    # Which add-on owns a caddy.d snippet, by its file name
    _SITE_LABELS = (("mediaflow", "MediaFlow"), ("aiometadata", "AIOMetadata"), ("aiomanager", "AIOManager"),
                    ("webhook", "Webhook relay"), ("ui", "Control panel"))

    def _caddy_sites(self, main_domain: str | None) -> list[tuple[str, str]]:
        """(label, host) for every site Caddy serves: the main domain from the Caddyfile and
        one per add-on snippet in caddy.d. Read from the files, so a new add-on shows up
        without the panel needing to know about it."""
        sites: list[tuple[str, str]] = []
        seen: set[str] = set()

        def add(label: str, host: str):
            host = host.lower()
            if host not in seen and not host.startswith("localhost"):
                seen.add(host)
                sites.append((label, host))
        if main_domain:
            add("AIOStreams", main_domain)
        files = [("Site", self.p("Caddyfile"))]
        try:
            files += [(f.name, f) for f in sorted(self.p("caddy.d").glob("*.caddy"))]
        except OSError:
            pass
        for name, f in files:
            label = next((lbl for key, lbl in self._SITE_LABELS if key in name), "Site")
            for m in re.finditer(r"^([A-Za-z0-9.-]+\.[A-Za-z0-9-]+)(?=\s*\{)", _read(f), re.M):
                add(label if name != "Site" else "AIOStreams", m.group(1))
        return sites

    def _certs(self, main_domain: str | None) -> list[dict]:
        sites = self._caddy_sites(main_domain)
        if not sites:
            return []
        # Parallel, so several unreachable hosts cost one timeout, not one each
        out: list[dict | None] = [None] * len(sites)

        def work(i: int):
            label, host = sites[i]
            c = self._cert(host)
            out[i] = {**c, "label": label} if c else None
        threads = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(len(sites))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(8)
        return [c for c in out if c]

    def _systemd_enabled(self, unit: str) -> bool:
        try:
            r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--",
                                "systemctl", "is-enabled", "--quiet", unit], timeout=5)
            return r.returncode == 0
        except Exception:
            return False

    def _systemd_active(self, unit: str) -> bool:
        try:
            r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--",
                                "systemctl", "is-active", "--quiet", unit], timeout=5)
            return r.returncode == 0
        except Exception:
            return False

    # The login user: the owner of a home with a ~/aiostreams shortcut to the
    # install folder. Asked of the host, cached for a minute.
    _user_copy_cache: tuple[float, dict | None] = (0.0, None)

    def user_copy(self) -> dict | None:
        now = time.time()
        if now - self._user_copy_cache[0] < 15:
            return self._user_copy_cache[1]
        found = None
        try:
            r = subprocess.run(
                ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "sh", "-c",
                 'for h in "$1"/*/; do [ -d "${h}aiostreams" ] || continue; u=$(stat -c %U "$h" 2>/dev/null); '
                 '[ -n "$u" ] && [ "$u" != root ] && id "$u" >/dev/null 2>&1 || continue; '
                 'echo "U $u ${h}aiostreams"; '
                 # sudo: "nopass" (no password asked), "password", or "none"
                 'if runuser -u "$u" -- sudo -n true >/dev/null 2>&1; then echo "S nopass"; '
                 'elif sudo -l -U "$u" 2>/dev/null | grep -q "may run"; then echo "S password"; else echo "S none"; fi; '
                 'break; done',
                 "sh", HOMES_DIR],
                capture_output=True, text=True, timeout=10)
            info: dict = {}
            for line in r.stdout.splitlines():
                kind, _, rest = line.partition(" ")
                if kind == "U":
                    user, _, d = rest.partition(" ")
                    info["user"], info["dir"] = user, d.replace("//", "/")
                elif kind == "S":
                    info["sudo"] = rest.strip()
            if (re.fullmatch(r"[a-z_][a-z0-9_.-]{0,31}", info.get("user", ""))
                    and re.fullmatch(r"/[A-Za-z0-9_./-]+/aiostreams", info.get("dir", ""))):
                info.setdefault("sudo", "none")
                found = info
        except Exception:
            pass
        self._user_copy_cache = (now, found)
        return found

    # The AIOStreams build actually running, read from inside the container (the
    # image carries no version label). resources/metadata.json has the release
    # tag (v2.35.9, or 2026.10.10.1200-nightly); package.json covers images
    # without it. Asked once per container: an update recreates it, with a new id.
    _version_cache: tuple[str, tuple[str | None, str | None]] = ("", (None, None))
    _BUILD_JS = ("let o={};try{const m=require('/app/resources/metadata.json');o={v:m.version,t:m.tag}}catch(e){}"
                 "if(!o.v){try{o.v=require('/app/package.json').version}catch(e){}}JSON.stringify(o)")

    def _aio_build(self, c) -> tuple[str | None, str | None]:
        if c is None or not (c.attrs.get("State") or {}).get("Running"):
            return None, None
        cid = getattr(c, "id", "") or ""
        if cid and self._version_cache[0] == cid:
            return self._version_cache[1]
        ver = tag = None
        # The image is distroless: node lives at /nodejs/bin/node and isn't on
        # PATH. Plain "node" covers older images built on node:*-slim.
        for node in ("/nodejs/bin/node", "node"):
            try:
                r = c.exec_run([node, "-p", self._BUILD_JS])
                got = json.loads((r.output or b"").decode(errors="replace").strip()) if r.exit_code == 0 else None
            except Exception:
                continue
            if not isinstance(got, dict):
                continue
            v, t = str(got.get("v") or ""), str(got.get("t") or "")
            if re.fullmatch(r"\d+\.\d+\.\d+[0-9A-Za-z.+-]*", v):
                ver = v
                tag = t if re.fullmatch(r"v\d+\.\d+\.\d+|\d{4}\.\d\d\.\d\d\.\d{4}-nightly", t) else None
                break
        if cid:
            self._version_cache = (cid, (ver, tag))
        return ver, tag

    # The VPN page. Reads only the endpoint lines and the remembered name from
    # vpn-state, never the keys. With the tunnel on, asks from inside gluetun
    # where traffic leaves (so the answer is the VPN's exit, not this server),
    # at most once a minute unless asked to check now.
    _VPN_FRESH = 60
    _vpn_cache: dict | None = None
    # Asked one at a time through the tunnel, stopping at the first good answer. A VPN's exit
    # address is shared, so a free service's limit can run out on it (429): the next one covers
    # that, and the last two give the IP alone if none can say where it is.
    _VPN_LOOKUPS = ("http://ipinfo.io/json", "https://ifconfig.co/json", "https://get.geojs.io/v1/ip/geo.json",
                    "http://ifconfig.me/ip", "http://icanhazip.com")

    def host_counters(self) -> tuple[int, int] | None:
        """The server's own bytes down and up since boot, on the network card its internet
        traffic leaves by (named differently on each server: eth0, ens3, enp0s6...). Read from
        the host's /proc (the panel shares its process table), the same on any Linux."""
        return host_net(Path("/proc/1/net"))

    def vpn_counters(self) -> tuple[int, int] | None:
        """The tunnel's bytes down and up since gluetun started, for the traffic graph;
        None unless the VPN is on and gluetun answers."""
        if "container_name: gluetun" not in _read(self.p("docker-compose.yml")):
            return None
        r = self.client.containers.get("gluetun").exec_run(["cat", "/proc/net/dev"])
        if r.exit_code != 0:
            return None
        return dev_counters((r.output or b"").decode(errors="replace"), ["tun0", "wg0"])

    def _routed(self) -> set[str]:
        """Add-ons sent through the VPN, from setup-vpn-gluetun.sh's list."""
        return set(_read(self.p("vpn-state/routed")).split())

    def vpn_info(self, fresh: bool = False) -> dict:
        compose = _read(self.p("docker-compose.yml"))
        mode = "on" if "container_name: gluetun" in compose else ("off" if self.p("vpn-state/active").exists() else "none")
        saved = _read(self.p("vpn-state/docker-compose.vpn.yml"))
        ip = re.search(r"WIREGUARD_ENDPOINT_IP=(\S+)", saved)
        port = re.search(r"WIREGUARD_ENDPOINT_PORT=(\d+)", saved)
        host = _read(self.p("vpn-state/endpoint-host")).strip()
        out = {"mode": mode, "endpoint_host": host if re.fullmatch(r"[A-Za-z0-9.-]+", host) else None,
               "endpoint_ip": ip.group(1) if ip else None, "endpoint_port": port.group(1) if port else None,
               "connected": None, "exit_ip": None, "city": None, "region": None, "country": None, "org": None,
               "checked_at": None, "error": None, "previous": self._vpn_previous(),
               "has_config": "WIREGUARD_PRIVATE_KEY=" in saved}
        # The VPN page's switches: add-ons set up here, on or off
        names = {key: title for key, _, title, _, _ in SERVICES}
        routed = self._routed()
        out["routes"] = [{"key": k, "name": names[k], "on": k in routed} for k in ROUTABLE if self.addon_set_up(k)]
        out["version"] = self._gluetun_version()
        if mode != "on":
            return out
        now = time.time()
        cached = self._vpn_cache
        if cached and not fresh and now - cached["checked_at"] < self._VPN_FRESH:
            out.update(cached)
            return out
        got: dict = {"connected": False, "checked_at": now}
        try:
            c = self.client.containers.get("gluetun")
            if not (c.attrs.get("State") or {}).get("Running"):
                got["error"] = "The VPN container isn't running."
            else:
                for url in self._VPN_LOOKUPS:
                    r = c.exec_run(["wget", "-qO-", "-T", "6", url])
                    text = (r.output or b"").decode(errors="replace").strip() if r.exit_code == 0 else ""
                    if not text:
                        continue
                    if text.startswith("{"):
                        try:
                            j = json.loads(text)
                        except ValueError:
                            continue
                        if not isinstance(j, dict) or not j.get("ip"):
                            continue
                        got.update(_vpn_place(j))
                        got["connected"] = True
                        if not got.get("city") and not got.get("country"):
                            continue               # it knows the IP but not the place: try the next
                        break
                    elif re.fullmatch(r"[0-9a-fA-F.:]+", text):
                        got["exit_ip"] = text
                    else:
                        continue
                    got["connected"] = True
                    break
                if got["connected"]:
                    got["dns"] = self._vpn_dns(c)
                    got["tunnel_since"] = self._tunnel_since(c)
                if not got["connected"]:
                    got["error"] = "Couldn't reach the internet through the tunnel."
        except Exception:
            got["error"] = "Docker couldn't reach the VPN container."
        self._vpn_cache = got
        out.update(got)
        return out

    # When the tunnel last came up: gluetun can restart it without restarting its container
    # (its health check does), and writes this line each time. The container's own start
    # when none is found in what it has written since it started.
    _TUNNEL_UP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\S*\s.*(?:Wireguard setup is complete|Initialization Sequence Completed)", re.M)

    def _tunnel_since(self, c) -> float | None:
        started = (c.attrs.get("State") or {}).get("StartedAt") or ""
        since = None
        try:
            since = datetime.fromisoformat(started[:19]).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass
        try:
            text = c.logs(timestamps=True, since=int(since) if since else None, tail=5000).decode(errors="replace")
            hits = self._TUNNEL_UP.findall(text)
            if hits:
                return datetime.fromisoformat(hits[-1]).replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            pass
        return since

    # gluetun's release ("3.41.3"), from the running container's image, or with the VPN
    # off from the image Turn VPN on would use. None when neither says.
    def _gluetun_version(self) -> str | None:
        labels = None
        try:
            labels = self.client.containers.get("gluetun").attrs.get("Config", {}).get("Labels")
        except Exception:
            try:
                labels = self.client.images.get("qmcgaw/gluetun:v3").attrs.get("Config", {}).get("Labels")
            except Exception:
                pass
        v = str((labels or {}).get("org.opencontainers.image.version") or "")
        m = re.fullmatch(r"v?(\d+\.\d+\.\d+)", v)
        return m.group(1) if m else None

    # Which DNS servers gluetun is talking to, and whether over DNS-over-TLS (port
    # 853), as the VPN script's "DNS: encrypted" check: a lookup is made first so
    # there's a connection to see. Read from /proc/net/tcp rather than with ss,
    # which the gluetun image doesn't have.
    _DNS_NAMES = {"1.1.1.1": "Cloudflare", "1.0.0.1": "Cloudflare", "9.9.9.9": "Quad9", "149.112.112.112": "Quad9"}

    def _vpn_dns(self, c) -> dict:
        try:
            r = c.exec_run(["sh", "-c", "(nslookup example.com >/dev/null 2>&1 || getent hosts example.com >/dev/null 2>&1) & "
                                        "sleep 1; cat /proc/net/tcp /proc/net/tcp6 2>/dev/null"])
            text = (r.output or b"").decode(errors="replace")
        except Exception:
            return {"state": "unknown", "via": []}
        dot, plain = [], False
        for line in text.splitlines()[1:]:
            f = line.split()
            if len(f) < 4 or ":" not in f[2] or f[3] == "0A":      # 0A: listening, not a connection
                continue
            addr, port = f[2].split(":")
            if len(addr) == 32 and addr.startswith("0000000000000000FFFF0000"):
                addr = addr[-8:]                                  # an IPv4 address in tcp6
            if len(addr) != 8:
                continue
            ip = ".".join(str(int(addr[i:i + 2], 16)) for i in (6, 4, 2, 0))
            p = int(port, 16)
            if p == 853:
                dot.append(self._DNS_NAMES.get(ip, ip))
            elif p == 53 and not ip.startswith("127."):
                plain = True
        via = sorted(set(dot))
        return {"state": "encrypted" if via else "plain" if plain else "unknown", "via": via}

    def seen(self) -> None:
        """Somebody has the panel in front of them: keep the containers' figures coming."""
        self._last_view = time.time()
        self._wake.set()

    def status(self) -> dict:
        compose = _read(self.p("docker-compose.yml"))
        installed = bool(compose)
        vpn_mode = "container_name: gluetun" in compose
        # "on": tunnel in use. "off": set up once, now switched off. "none": never installed.
        vpn = "on" if vpn_mode else ("off" if self.p("vpn-state/active").exists() else "none")
        m = re.search(r"image:\s*viren070/aiostreams:(\S+)", compose)
        tag = m.group(1) if m else None
        m = re.search(r"BASE_URL=https?://([^\s\"']+)", compose)
        domain = m.group(1).strip("/") if m else None

        try:
            by_name = {c.name: c for c in self._containers()}
            docker_ok = True
        except Exception:
            by_name, docker_ok = {}, False

        stopped_marker = {
            "aiostreams": self.p("aiostreams-stopped-on-purpose").exists(),
            "mediaflow": self.p("mediaflow-state/stopped-on-purpose").exists(),
            "aiometadata": self.p("aiometadata-state/stopped-on-purpose").exists(),
            "aiomanager": self.p("aiomanager-state/stopped-on-purpose").exists(),
        }

        routed = self._routed()
        # A backup pauses AIOStreams and the add-ons for a few seconds; Docker then calls them unhealthy
        # until their next health check (every 30s for AIOMetadata and AIOManager). Shortly after a
        # backup resumed them they count as running, marked resuming (grey on the Overview, not red).
        # Still unhealthy after that is real trouble and shows as usual.
        now = time.time()
        just_resumed = any(0 <= now - t <= RESUMING_FOR for t in self.backup_resume_times())
        services = []
        for key, cname, title, role, needs in [PANEL] + SERVICES:
            if needs == "VPN" and not vpn_mode:
                continue
            if needs and needs != "VPN" and not self.p(needs).exists():
                continue
            c = by_name.get(cname)
            if key == "panel" and c is None:
                continue
            svc = {"key": key, "container": cname, "name": title, "role": role,
                   "addon": key in ADDONS, "present": c is not None, "panel": key == "panel",
                   "via_vpn": vpn_mode and key in routed}
            if c is not None:
                st = c.attrs.get("State", {})
                health = (st.get("Health") or {}).get("Status")
                running = bool(st.get("Running"))
                state, mark = container_state(st, cname, just_resumed, planned_recently(key, now))
                if mark:
                    svc[mark] = True
                started = st.get("StartedAt") if running else None
                svc.update(
                    state=state, health=health, started_at=started,
                    exit_code=st.get("ExitCode"), restarts=c.attrs.get("RestartCount", 0),
                    image=(c.attrs.get("Config", {}).get("Image") or ""),
                    on_purpose=bool(stopped_marker.get(key)) and not running,
                    **{k: v for k, v in self._stats.get(cname, {}).items()} if running else {},
                )
            else:
                svc.update(state="missing", on_purpose=bool(stopped_marker.get(key)))
            services.append(svc)

        overall, headline = self._summarize(installed, docker_ok, services)

        # watchdog
        wd_dir = self.p("watchdog-state")
        watchdog = {"configured": (wd_dir / "config").exists()}
        if watchdog["configured"]:
            watchdog.update(
                running=self._systemd_active("aiostreams-watchdog.timer"),
                last_check=_read(wd_dir / "last-check").strip() or None,
                alert_state=_read(wd_dir / "alert-state").strip() or None,
            )

        host = self._host()
        version, build_tag = self._aio_build(by_name.get("aiostreams"))
        return {
            "installed": installed, "docker_ok": docker_ok,
            "domain": domain, "channel": tag, "version": version, "build_tag": build_tag,
            "vpn": vpn, "install_dir": str(config.INSTALL_DIR),
            # Hosting through a Cloudflare Tunnel: Cloudflare holds the certificates
            "tunnel": self.p("tunnel-state/token.env").exists(),
            "scripts": [{"id": i, "label": l, "file": f, "present": self.p(f).exists(),
                         "in_use": i not in ADDON_STATE or self.addon_set_up(i)} for i, l, f in SCRIPTS],
            "user_copy": self.user_copy(),
            "overall": overall, "headline": headline,
            "services": services, "watchdog": watchdog, "host": host,
            "cert": self._cert(domain) if domain and not domain.startswith("localhost") else None,
            "certs": self._certs(domain),
            "backup": self.backup_summary() if installed else None,
            "reboot": self.reboot_summary() if installed else None,
            "aiometadata": self._aiometadata(by_name.get("aiometadata")),
            "aiomanager": self._aiomanager(by_name.get("aiomanager")),
            "mediaflow": self._mediaflow(by_name.get("mediaflow-proxy-light")),
            "actions": self.available_actions(),
        }

    def _mediaflow(self, container) -> dict | None:
        """MediaFlow's domain and the release it runs, once it's set up. version is None
        while it still runs "latest" (set up before pinning; its next Start pins it).
        The API password in the same file is never read here."""
        c = self._addon_conf("mediaflow")
        domain, version = c.get("DOMAIN"), c.get("MF_VERSION") or None
        if container is not None:
            m = re.search(r":(\d+\.\d+\.\d+)$", container.attrs.get("Config", {}).get("Image") or "")
            version = m.group(1) if m else None
        if not domain:
            return None
        if version and not re.fullmatch(r"\d+\.\d+\.\d+", version):
            version = None
        return {"domain": domain, "version": version}

    def _aiomanager(self, container) -> dict | None:
        """AIOManager's domain, release, sign-ups and logins, once it's installed. Its
        settings file holds no secrets (server_secret.key is in its data folder, never read)."""
        c = self._addon_conf("aiomanager")
        domain, version = c.get("DOMAIN"), c.get("AIOMAN_VERSION")
        running = False
        if container is not None:
            m = re.search(r":(\d+\.\d+\.\d+)$", container.attrs.get("Config", {}).get("Image") or "")
            if m:
                version = m.group(1)
            running = bool(container.attrs.get("State", {}).get("Running"))
        if not domain or not version or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            return None
        until = c.get("SIGNUPS_UNTIL") or ""
        return {"domain": domain, "version": version,
                "signups": "open" if c.get("SIGNUPS") == "open" else "closed",
                "signups_until": int(until) if until.isdigit() else None,
                "logins": self._login_count(container) if running else None}

    def _login_count(self, container) -> int | None:
        """How many logins AIOManager holds, asked of its own container once a minute at most."""
        now = time.time()
        at, n = getattr(self, "_logins_cache", (0.0, None))
        if now - at < 60:
            return n
        n = None
        try:
            r = container.exec_run(["/nodejs/bin/node", "-e", _LOGIN_COUNT_JS], workdir="/app/server")
            out = (r.output or b"").decode(errors="replace").strip()
            if r.exit_code == 0 and out.isdigit():
                n = int(out)
        except Exception:
            pass
        self._logins_cache = (now, n)
        return n

    def _aiometadata(self, container) -> dict | None:
        """AIOMetadata's domain and the release it runs, once it's installed. Only those two
        are read from its saved settings: the same file holds its passwords."""
        conf = _read(self.p("aiometadata-state/config"))
        if not conf:
            return None

        def get(key):
            m = re.search(rf"^{key}=['\"]?([^'\"\s]+)", conf, re.M)
            return m.group(1) if m else None
        domain, version = get("DOMAIN"), get("AIOM_VERSION")
        # The running image's tag is the truth when the container is there; the pinned one otherwise
        if container is not None:
            m = re.search(r":(\d+\.\d+\.\d+)$", container.attrs.get("Config", {}).get("Image") or "")
            if m:
                version = m.group(1)
        if not domain or not version or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            return None
        return {"domain": domain, "version": version}

    # The Add-ons page. Each add-on's saved settings, as its script writes them (KEY='value').
    _ADDON_CONF = {"aiometadata": "aiometadata-state/config", "aiomanager": "aiomanager-state/config",
                   "mediaflow": "mediaflow-state/config",
                   "webhook": "webhook-relay-state/config"}
    # The secrets the page can show, each read only when asked for, one at a time
    _ADDON_SECRETS = {
        ("aiometadata", "addon_password"): lambda c: c.get("ADDON_PASSWORD"),
        ("aiometadata", "admin_key"): lambda c: c.get("ADMIN_KEY"),
        ("mediaflow", "api_password"): lambda c: c.get("MEDIAFLOW_API_PASSWORD"),
    }

    def _addon_conf(self, addon: str) -> dict:
        out = {}
        for m in re.finditer(r"^([A-Z][A-Z0-9_]*)=(.*)$", _read(self.p(self._ADDON_CONF[addon])), re.M):
            v = m.group(2).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            out[m.group(1)] = v
        return out

    def addons_info(self) -> list[dict]:
        """What each installed add-on's script shows (its Status and Show options), with
        the secrets left out: the page asks for one with addon_secret when the eye or
        Copy is pressed. VPN and Phone alerts have their own pages' data."""
        out = []
        c = self._addon_conf("aiometadata")
        if c.get("DOMAIN"):
            out.append({"id": "aiometadata", "domain": c["DOMAIN"], "version": c.get("AIOM_VERSION") or None})
        c = self._addon_conf("aiomanager")
        if c.get("DOMAIN"):
            # Sign-ups and logins come from the status, which the page already has
            out.append({"id": "aiomanager", "domain": c["DOMAIN"], "version": c.get("AIOMAN_VERSION") or None})
        c = self._addon_conf("mediaflow")
        if c.get("DOMAIN"):
            # An outbound proxy's address without its login, as the script's Status prints it
            m = re.match(r"^([a-z0-9]+://)(?:[^@/]*@)?([^/?#]+)", c.get("MEDIAFLOW_PROXY_URL") or "", re.I)
            # url: what AIOStreams' URL field takes, MediaFlow's address between the containers
            out.append({"id": "mediaflow", "domain": c["DOMAIN"], "url": "http://mediaflow-proxy-light:8888",
                        "proxy": m.group(1) + m.group(2) if m else None})
        # The retired webhook relay: only its address, for a card whose one job is Uninstall
        c = self._addon_conf("webhook")
        if c.get("DOMAIN"):
            out.append({"id": "webhook", "domain": c["DOMAIN"], "retired": True})
        return out

    def addon_secret(self, addon: str, name: str) -> str | None:
        get = self._ADDON_SECRETS.get((addon, name))
        return get(self._addon_conf(addon)) or None if get else None

    @staticmethod
    def _summarize(installed, docker_ok, services):
        if not docker_ok:
            return "down", "Can't reach Docker"
        if not installed:
            return "down", "No AIOStreams install found"
        bad, soft = [], []
        for s in services:
            if s["state"] in ("running",):
                continue
            if s.get("on_purpose"):
                soft.append(s)
            elif s["state"] == "starting":
                soft.append(s)
            else:
                bad.append(s)
        required_bad = [s for s in bad if not s["addon"]]
        if required_bad:
            # "Caddy, AIOStreams and VPN": commas, one "and" before the last
            n = [s["name"] for s in required_bad]
            names = n[0] if len(n) == 1 else f"{', '.join(n[:-1])} and {n[-1]}"
            # short, no "is"/"are", so it fits a phone: "Caddy and AIOStreams down"
            return "down", f"{names} down"
        if bad:
            return "degraded", f"{bad[0]['name']} down"
        stopped = [s for s in soft if s.get("on_purpose")]
        if stopped:
            return "paused", f"{stopped[0]['name']} stopped"
        if soft:
            # amber unless every one of them is only starting because the panel started it (grey)
            return ("starting" if all(s.get("planned") for s in soft) else "degraded"), f"{soft[0]['name']} starting"
        if any(s.get("resuming") for s in services):
            # grey lamp, no names: a backup usually resumes several, and the Services rows name them
            return "starting", "Services resuming"
        return "ok", "All running"

    def _cpu_pct(self) -> float | None:
        """How busy all the CPUs were since the last look, worked out as AIOStreams' own
        dashboard does, so the two agree. While nobody has the panel open, _stats_loop
        keeps a recent look, so the first status reading doesn't wait; without one (or
        one too close to tell anything) it measures a quarter of a second instead.
        A look under a second old (the background one, or another tab's reading) would make
        the figure cover only the instant this request is being answered, when the panel is
        busy with it: a tab coming back read 90% while the server was at 15%. The look
        before it is used then."""
        now = self._cpu_read()
        prev, back = getattr(self, "_cpu_prev", None), getattr(self, "_cpu_back", None)
        if prev and now[0] - prev[0] < 1 and back and now[0] - back[0] <= 60:
            prev = back
        gap = now[0] - prev[0] if prev else None
        # Still under a second with no older look to use (the panel has only just started):
        # keep the last figure rather than one over that instant
        if gap is not None and gap < 1 and getattr(self, "_cpu_last", None) is not None:
            return self._cpu_last
        if gap is None or gap > 60:
            time.sleep(0.25)
            prev, now = now, self._cpu_read()
        elif gap < 1:                   # the very first figure: wait out the rest of a second
            time.sleep(1 - gap)
            now = self._cpu_read()
        total, idle = now[1] - prev[1], now[2] - prev[2]
        if total <= 0:                  # two looks within one tick: keep the last figure
            return getattr(self, "_cpu_last", None)
        self._keep_look(now)
        self._cpu_last = round(100 * (total - idle) / total, 1)
        return self._cpu_last

    def _keep_look(self, look) -> None:
        """Keep a CPU look and the one before it, at least a second apart (see _cpu_pct)."""
        prev = getattr(self, "_cpu_prev", None)
        if prev is None or look[0] - prev[0] >= 1:
            self._cpu_back, self._cpu_prev = prev, look

    @staticmethod
    def _cpu_read() -> tuple[float, int, int]:
        f = [int(x) for x in _proc_stat_cpu().split()[1:9]]
        return time.monotonic(), sum(f), f[3] + f[4]      # all time, then idle + iowait

    def _host(self) -> dict:
        out: dict = {"cpus": os.cpu_count()}
        try:
            out["cpu_pct"] = self._cpu_pct()
        except Exception:
            pass
        try:
            out["load"] = [float(x) for x in open("/proc/loadavg").read().split()[:3]]
            mi = {l.split(":")[0]: int(l.split()[1]) * 1024 for l in open("/proc/meminfo")}
            out["mem_total"], out["mem_used"] = mi["MemTotal"], mi["MemTotal"] - mi["MemAvailable"]
            out["uptime"] = int(float(open("/proc/uptime").read().split()[0]))
            sv = os.statvfs(config.INSTALL_DIR)
            out["disk_total"], out["disk_used"] = sv.f_blocks * sv.f_frsize, (sv.f_blocks - sv.f_bfree) * sv.f_frsize
        except Exception:
            pass
        return out

    # ---- detached actions (the Maintenance page) ---------------------------
    # Run as a systemd unit on the host, writing to ui-state/maint.log, with the
    # exit code in maint.log.code once it ends. The panel follows the log; if
    # Docker restarts this container meanwhile, the unit carries on and the
    # Maintenance page shows how it ended from the same files.
    MAINT_UNIT = "aios-maintenance"

    def _maint_running(self) -> bool:
        return self._systemd_active(self.MAINT_UNIT + ".service")

    def _run_detached(self, action: Action, emit: Callable[[str], None]) -> int:
        if self._maint_running():
            emit("XX Another maintenance job is still running. Wait for it to finish.")
            return 1
        log_host = str(config.INSTALL_DIR / "ui-state" / "maint.log")
        log_here = config.STATE_DIR / "maint.log"
        code_here = config.STATE_DIR / "maint.log.code"
        for f in (log_here, code_here):
            try:
                f.unlink()
            except FileNotFoundError:
                pass
        (config.STATE_DIR / "maint.what").write_text(action.label + "\n")
        who = ('u=""; for h in /home/*/; do [ -d "${h}aiostreams" ] && u=$(stat -c %U "$h" 2>/dev/null) && break; done; '
               'if [ -n "$u" ] && [ "$u" != root ] && id "$u" >/dev/null 2>&1; then '
               'export SUDO_USER="$u" SUDO_UID="$(id -u "$u")" SUDO_GID="$(id -g "$u")"; fi; ')
        inner = who + 'cd {d} && bash {s} {a} > {l} 2>&1 < /dev/null; echo $? > {l}.code'.format(
            d=shlex.quote(str(config.INSTALL_DIR)), s=shlex.quote(action.script),
            a=" ".join(shlex.quote(x) for x in action.args), l=shlex.quote(log_host))
        cmd = ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "systemd-run",
               f"--unit={self.MAINT_UNIT}", "--collect", "--quiet", f"--property=RuntimeMaxSec={action.timeout}",
               f"--setenv=HOME={self.home}", f"--setenv=PATH={HOST_PATH}", "--setenv=TERM=dumb",
               "--setenv=LANG=C.UTF-8", "/bin/bash", "-c", inner]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            emit(f"XX Couldn't start it ({(r.stderr or r.stdout).strip() or 'systemd-run failed'}).")
            return 1
        emit("==> Running on the server itself, so it carries on even if this page reconnects.")
        pos, start, rest = 0, time.time(), ""
        while True:
            # Look for the exit code before reading: once it is there the log is complete, so a
            # last line without a line break is shown too. Until then a read can stop mid-line,
            # and that piece waits for the rest of it rather than showing as two broken lines.
            ended = code_here.exists()
            try:
                with open(log_here, encoding="utf-8", errors="replace") as fh:   # \r (dpkg's counter) reads as \n
                    fh.seek(pos)
                    chunk = fh.read()
                    pos = fh.tell()
                parts = (rest + chunk).splitlines(keepends=True)
                rest = parts.pop() if parts and not ended and not parts[-1].endswith("\n") else ""
                for raw in parts:
                    line = clean_line(raw)
                    if line is not None:
                        emit(line)
            except FileNotFoundError:
                pass
            if ended:
                try:
                    return int(code_here.read_text().strip() or 1)
                except ValueError:
                    return 1
            if time.time() - start > action.timeout + 60 or (time.time() - start > 20 and not self._maint_running()):
                emit("XX It stopped without saying how it ended.")
                return 1
            time.sleep(1)

    _maint_cache: tuple[float, dict | None] = (0.0, None)

    def _on_host(self, *args: str, timeout: int = 20) -> str:
        r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", *args],
                           capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else ""

    def maintenance_info(self, force: bool = False) -> dict:
        """The Maintenance page. The looking-up is slow-ish (apt, Docker's disk
        usage), so it's kept for 5 minutes unless asked again; Restart needed isn't."""
        now = time.time()
        at, hit = self._maint_cache
        if hit and not force and now - at < 300:
            # Restart needed is one quick look, so it's always fresh (an update over SSH, say)
            updates = hit["updates"]
            if updates.get("available"):
                updates = {**updates, "reboot": self.reboot_needed()}
            return {**hit, "updates": updates, "last": self._maint_last(), "proxies": self.proxies_info(),
                    "can_check": self.can_check_updates()}
        info = {"space": self._maint_space(), "updates": self._maint_updates_cached(force), "logs": self._maint_logs(),
                "checked_at": now}
        self._maint_cache = (now, info)
        # Its own 3-hour cache (releases.py); Check now on the card asks again
        return {**info, "last": self._maint_last(), "proxies": self.proxies_info(), "can_check": self.can_check_updates()}

    def update_notice(self) -> dict:
        """The Overview's update pill: system updates and proxy releases only. Leaves out
        Docker's disk-usage count (about half a second of CPU on a small server), which
        only the Maintenance page shows; asked at every login, that was the login's spike."""
        return {"updates": self._maint_updates_cached(), "proxies": self.proxies_info()}

    def _maint_space(self) -> dict:
        images = count = build = journal = 0
        try:
            df = self.client.df()
            # What free-space removes: untagged images and AIOStreams images no
            # container uses, counted by the space only they hold (layers shared
            # with an image that stays aren't freed)
            for im in df.get("Images") or []:
                tags = [t for t in (im.get("RepoTags") or []) if t != "<none>:<none>"]
                if im.get("Containers", 0) == 0 and (not tags or all(t.startswith("viren070/aiostreams:") for t in tags)):
                    shared = int(im.get("SharedSize") or 0)
                    images += max(0, int(im.get("Size") or 0) - max(shared, 0))
                    count += 1
            # Shared records belong to an image that stays, so Docker keeps them
            build = sum(int(c.get("Size") or 0) for c in (df.get("BuildCache") or [])
                        if not c.get("InUse") and not c.get("Shared"))
        except Exception:
            pass
        try:
            m = re.search(r"take up ([\d.]+)([KMGT]?)", self._on_host("journalctl", "--disk-usage"))
            if m:
                total = float(m.group(1)) * 1024 ** "BKMGT".index(m.group(2) or "B")
                journal = max(0, int(total - 100 * 1024 ** 2))
        except Exception:
            pass
        return {"images": images, "image_count": count, "build": build, "journal": journal}

    def _host_os(self) -> str:
        """The server's own system, short: "Ubuntu 26.04", "Debian 13" (not the panel container's)."""
        try:
            rel = dict(re.findall(r'^(\w+)="?([^"\n]*)"?$', self._on_host("cat", "/etc/os-release"), re.M))
        except Exception:
            return ""
        return " ".join(x for x in (rel.get("NAME", "").replace(" GNU/Linux", ""), rel.get("VERSION_ID", "")) if x)

    def _last_installed(self) -> dict | None:
        try:
            got = last_installed(self._on_host("sh", "-c", "cat /var/log/apt/history.log 2>/dev/null"))
            if got:
                # The log's time is the server's local time: let the server turn it into a moment
                at = self._on_host("date", "-d", got.pop("when"), "+%s").strip()
                got["at"] = int(at) if at.isdigit() else None
            return got
        except Exception:
            return None

    # apt's answer only changes when its lists are refreshed or a package goes in or out, and
    # working it out costs about a second of a whole CPU core (apt's trial upgrade): it was
    # most of the bump on opening the panel. So it's kept until one of these files changes
    # (or a Maintenance job ends, which asks afresh, or 12 hours, in case a change slipped past them).
    _APT_MARKS = "/var/lib/dpkg/status /var/lib/apt/lists /var/lib/apt/periodic/update-success-stamp"
    _upd_cache: tuple[str, float, dict | None] = ("", 0.0, None)

    def _maint_updates_cached(self, force: bool = False) -> dict:
        # update-success-stamp can be missing (no apt daily jobs): stat then fails for it, and _on_host
        # drops the whole answer on a failure, so the lines it did print must still count
        mark = self._on_host("sh", "-c", f"stat -c %n:%Y {self._APT_MARKS} 2>/dev/null || true").strip()
        was, at, hit = self._upd_cache
        if hit is not None and not force and mark and mark == was and time.time() - at < 12 * 3600:
            # Restart needed is one quick look, and can change without apt (a reboot)
            return {**hit, "reboot": self.reboot_needed()} if hit.get("available") else hit
        updates = self._maint_updates()
        self._upd_cache = (mark, time.time(), updates)
        return updates

    def can_check_updates(self) -> bool:
        return "check-updates)" in _read(self.p("setup-maintenance.sh"))

    def check_updates(self) -> dict:
        """System updates' Check now: setup-maintenance.sh check-updates (apt update), only when
        pressed. Then apt's answer is worked out once, as when its lists change by themselves."""
        if not self.can_check_updates():
            raise ValueError("This server's setup-maintenance.sh is from before Check now. Update it on the Scripts tab.")
        if self._maint_running():
            raise ValueError("A maintenance job is running. Check again when it finishes.")
        cmd = ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "env", "-i",
               f"HOME={self.home}", f"PATH={HOST_PATH}", "TERM=dumb", "LANG=C.UTF-8",
               "bash", str(config.INSTALL_DIR / "setup-maintenance.sh"), "check-updates"]
        try:
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=150)
        except subprocess.TimeoutExpired:
            raise ValueError("apt took too long to answer. Try again in a few minutes.")
        if r.returncode != 0:
            why = [ANSI.sub("", l).replace("XX", "", 1).strip() for l in (r.stdout + r.stderr).splitlines() if "XX" in l]
            raise ValueError(why[-1] if why else "Couldn't refresh the package lists.")
        updates = self._maint_updates_cached(force=True)
        at, hit = self._maint_cache
        if hit:
            self._maint_cache = (at, {**hit, "updates": updates})
        return updates

    def _maint_updates(self) -> dict:
        os_name = self._host_os()
        try:
            out = self._on_host("apt", "list", "--upgradable", timeout=40)
        except Exception:
            return {"available": False, "os": os_name}
        if not out and not self._on_host("sh", "-c", "command -v apt"):
            return {"available": False, "os": os_name}
        lines = [l for l in out.splitlines() if "/" in l and "[upgradable" in l]
        # Only what Install updates would install now: Ubuntu phases some updates in (a growing
        # share of servers over a few days) and apt holds those back until this server's turn.
        # A simulated upgrade, as Install updates runs it, says which; they're counted apart.
        phased = 0
        everything = lines
        if lines:
            sim = self._on_host("apt-get", "-s", "-o", "Debug::NoLocking=1", "upgrade", "--with-new-pkgs", timeout=60)
            if sim:
                ready = {l.split()[1] for l in sim.splitlines() if l.startswith("Inst ") and len(l.split()) > 1}
                now = [l for l in lines if l.split("/", 1)[0] in ready]
                phased, lines = len(lines) - len(now), now
        now_names = {l.split("/", 1)[0] for l in lines}
        return {"available": True, "os": os_name, "count": len(lines), "security": sum("-security" in l for l in lines), "phased": phased,
                "packages": upgradable_packages(everything, now_names),
                "installed": self._last_installed(),
                "reboot": self.reboot_needed(),
                "checked_at": self._apt_checked()}

    def _apt_checked(self) -> int | None:
        """When apt last refreshed its package lists: the newer of apt's success stamp and the lists folder.
        Ubuntu's apt update writes the stamp every time; Debian's writes it only in apt's own daily refresh, so
        after Check now (setup-maintenance.sh touches the lists folder) the folder is the newer one."""
        # One of them can be missing (no stamp without apt's daily jobs): stat then fails, and _on_host
        # drops the whole answer on a failure, so the line it did print must still count
        out = self._on_host("sh", "-c", "stat -c %Y /var/lib/apt/periodic/update-success-stamp /var/lib/apt/lists "
                                        "2>/dev/null || true")
        times = [int(t) for t in out.split() if t.isdigit()]
        return max(times) if times else None

    def _maint_logs(self) -> dict:
        conf = self._on_host("sh", "-c", "cat /etc/docker/daemon.json 2>/dev/null")
        limited = '"max-size"' in conf
        size, pending = 0, False
        try:
            paths = []
            for c in self.client.containers.list():
                if c.attrs.get("LogPath"):
                    paths.append(c.attrs["LogPath"])
                opts = ((c.attrs.get("HostConfig") or {}).get("LogConfig") or {}).get("Config") or {}
                if limited and "max-size" not in opts:
                    pending = True
            if paths:
                size = sum(int(x) for x in self._on_host("stat", "-c", "%s", *paths).split() if x.isdigit())
        except Exception:
            pass
        return {"limited": limited, "pending": pending, "size": size}

    def _maint_last(self) -> dict | None:
        log = config.STATE_DIR / "maint.log"
        if not log.exists():
            return None
        code = config.STATE_DIR / "maint.log.code"
        try:
            what = (config.STATE_DIR / "maint.what").read_text().strip()
        except Exception:
            what = "Maintenance"
        ended = code.exists()
        try:
            rc = int(code.read_text().strip()) if ended else None
        except ValueError:
            rc = 1
        lines = (clean_line(x) for x in log.read_text(encoding="utf-8", errors="replace").splitlines())
        return {"what": what, "running": not ended and self._maint_running(), "code": rc,
                "at": int((code if ended else log).stat().st_mtime), "tail": [l for l in lines if l is not None][-60:]}

    def available_actions(self) -> list[dict]:
        from .actions import catalog
        res = []
        for a in catalog():
            ok = all(self.p(n).exists() for n in a.needs) and (not a.script_has or a.script_has in _read(self.p(a.script)))
            row = {"id": a.id, "label": a.label, "confirm": a.confirm, "available": ok}
            if a.backup_has:
                row["backup"] = ok and a.backup_has in _read(self.p(a.script))
            res.append(row)
        return res

    # ---- backups ---------------------------------------------------------
    # Asked of the host itself (through nsenter), not read from this container:
    # the container only has the install folder mounted, but the script saves
    # tarballs in root's home, plus a copy in the login user's home when it
    # was run through sudo. Also looked for inside the install folder, where
    # people sometimes drop one by hand.
    def _host_find(self, start: list[str], depth: int) -> list[str]:
        try:
            r = subprocess.run(
                ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "find", *start,
                 "-maxdepth", str(depth), "-type", "f", "-name", "aiostreams-backup-*.tar.gz",
                 "-printf", "%f\t%s\t%T@\t%h\n"],
                capture_output=True, text=True, timeout=10)
            return r.stdout.splitlines()
        except Exception:
            return []

    def backups(self) -> list[dict]:
        starts = list(dict.fromkeys([str(config.ROOT_HOME), str(config.INSTALL_DIR)]))
        rows = self._host_find(starts, 1)
        rows += self._host_find([HOMES_DIR], 2)
        found: dict[str, dict] = {}
        for row in rows:
            try:
                name, size, mtime, d = row.split("\t")
                b = found.setdefault(name, {"name": name, "size": int(size), "mtime": int(float(mtime)), "dirs": []})
                if d not in b["dirs"]:
                    b["dirs"].append(d)
            except ValueError:
                continue
        return sorted(found.values(), key=lambda b: b["mtime"], reverse=True)

    # ---- scheduled backups ------------------------------------------------
    # setup-backup.sh's schedule: backup-schedule says when (absent: off), a
    # systemd timer runs it, and backup-last-run says how the last run went
    # ("epoch|ok|text", or failed, skipped, running while it works).
    def backup_schedule(self) -> dict:
        kv = dict(l.split("=", 1) for l in _read(self.p("backup-schedule")).splitlines()
                  if "=" in l and not l.startswith("#"))
        every = kv.get("every") if kv.get("every") in ("daily", "weekly") else "off"
        day = int(kv["day"]) if kv.get("day", "") in {str(i) for i in range(1, 8)} else 7
        t = kv.get("time", "").strip()
        last = None
        parts = _read(self.p("backup-last-run")).strip().split("|", 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1] in ("ok", "failed", "skipped", "running"):
            at, state = int(parts[0]), parts[1]
            if state == "running" and time.time() - at > 3600:
                state = "failed"      # stopped without saying why, as the watchdog reports it
            last = {"at": at, "status": state, "text": parts[2]}
        return {"every": every, "day": day, "time": t if TIME_RE.match(t) else "04:00", "keep": 7,
                "available": self.p("setup-backup.sh").exists(),
                "timer": every != "off" and self._systemd_active("aiostreams-backup.timer"),
                "timezone": self._host_timezone(), "last": last}

    def set_backup_schedule(self, every, day, t) -> dict:
        """Off, daily at a time, or weekly on a day (1 Monday .. 7 Sunday) at a
        time, through setup-backup.sh schedule, which writes the timer on the host."""
        if every == "off":
            args = ["off"]
        elif every == "daily" and isinstance(t, str) and TIME_RE.match(t.strip()):
            args = ["daily", t.strip()]
        elif every == "weekly" and type(day) is int and 1 <= day <= 7 and isinstance(t, str) and TIME_RE.match(t.strip()):
            args = ["weekly", str(day), t.strip()]
        else:
            raise ValueError("Pick daily or weekly, and a time.")
        if not self.p("setup-backup.sh").exists():
            raise ValueError("setup-backup.sh isn't on this server.")
        cmd = ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "env", "-i",
               f"HOME={self.home}", f"PATH={HOST_PATH}", "TERM=dumb", "LANG=C.UTF-8",
               "bash", str(config.INSTALL_DIR / "setup-backup.sh"), "schedule", *args]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            why = [ANSI.sub("", l).replace("XX", "", 1).strip() for l in (r.stdout + r.stderr).splitlines() if "XX" in l]
            raise ValueError(why[-1] if why else "Couldn't set it.")
        self._bsum = (0.0, None)
        return self.backup_schedule()

    # ---- scheduled reboot, the clock and the time zone -------------------
    # setup-maintenance.sh's restart-schedule says when (absent: off; mode needed
    # restarts only when an update waits for one), a systemd timer runs it, and
    # restart-last-run says how the last one went ("epoch|restarted|text", or skipped).
    # The panel sets it through setup-aiostreams.sh, which fetches setup-maintenance.sh
    # when it's missing.
    def restart_schedule(self) -> dict:
        kv = dict(l.split("=", 1) for l in _read(self.p("restart-schedule")).splitlines()
                  if "=" in l and not l.startswith("#"))
        mode = kv.get("mode") if kv.get("mode") in ("needed", "always") else "off"
        every = kv.get("every") if kv.get("every") in ("daily", "weekly") else "weekly"
        day = int(kv["day"]) if kv.get("day", "") in {str(i) for i in range(1, 8)} else 7
        t = kv.get("time", "").strip()
        last = None
        parts = _read(self.p("restart-last-run")).strip().split("|", 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1] in ("restarted", "skipped"):
            last = {"at": int(parts[0]), "status": parts[1], "text": parts[2]}
        timer = mode != "off" and self._systemd_active("aiostreams-restart.timer")
        nxt = None
        if timer:
            out = self._on_host("systemctl", "show", "aiostreams-restart.timer", "-p", "NextElapseUSecRealtime",
                                "--value", "--timestamp=unix").strip().lstrip("@")
            nxt = int(out) if out.isdigit() else None
        return {"available": "restart-schedule" in _read(self.p("setup-aiostreams.sh")),
                "mode": mode, "every": every, "day": day, "time": t if TIME_RE.match(t) else "04:30",
                "timer": timer, "next": nxt, "last": last, "needed": self.reboot_needed(),
                "timezone": self._host_timezone(), "clock": self.clock(), "toolkit": self._toolkit_reboot()}

    def set_restart_schedule(self, mode, every, day, t) -> dict:
        """Off, or when needed / always, daily or weekly (1 Monday .. 7 Sunday) at a time."""
        if mode == "off":
            args = ["off"]
        elif mode in ("needed", "always") and every == "daily" and isinstance(t, str) and TIME_RE.match(t.strip()):
            args = [mode, "daily", t.strip()]
        elif mode in ("needed", "always") and every == "weekly" and type(day) is int and 1 <= day <= 7 \
                and isinstance(t, str) and TIME_RE.match(t.strip()):
            args = [mode, "weekly", str(day), t.strip()]
        else:
            raise ValueError("Pick when needed or always, daily or weekly, and a time.")
        if "restart-schedule" not in _read(self.p("setup-aiostreams.sh")):
            raise ValueError("This server's setup-aiostreams.sh is from before scheduled reboots. Update it on the Scripts tab.")
        cmd = ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "env", "-i",
               f"HOME={self.home}", f"PATH={HOST_PATH}", "TERM=dumb", "LANG=C.UTF-8",
               "bash", str(config.INSTALL_DIR / "setup-aiostreams.sh"), "restart-schedule", *args]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            why = [ANSI.sub("", l).replace("XX", "", 1).strip() for l in (r.stdout + r.stderr).splitlines() if "XX" in l]
            raise ValueError(why[-1] if why else "Couldn't set it.")
        self._rsum = (0.0, None)
        return self.restart_schedule()

    # ---- Caddy and the Cloudflare Tunnel's cloudflared, for Maintenance's card and the
    # Overview's updates pill: what runs now, the newest release on GitHub, and whether
    # they update by themselves (setup-maintenance.sh auto-updates, off unless chosen).

    def _caddy_version(self) -> str | None:
        """The running Caddy's release ("v2.11.9"), from its image's CADDY_VERSION; with Caddy
        stopped, from the caddy:2 image it would start."""
        env = None
        try:
            env = self.client.containers.get("caddy").attrs.get("Config", {}).get("Env")
        except Exception:
            try:
                env = self.client.images.get("caddy:2").attrs.get("Config", {}).get("Env")
            except Exception:
                pass
        for e in env or []:
            if str(e).startswith("CADDY_VERSION="):
                v = str(e).split("=", 1)[1].strip()
                return v if re.fullmatch(r"v\d+\.\d+\.\d+", v) else None
        return None

    _cfd_cache: tuple[str, str | None] = ("", None)

    def _cloudflared_version(self) -> str | None:
        """The running cloudflared's release ("2026.11.2"). Its image has no version label, so
        it's asked once per container image and kept."""
        try:
            c = self.client.containers.get("cloudflared")
            img = c.attrs.get("Image") or ""
            if img and self._cfd_cache[0] == img:
                return self._cfd_cache[1]
            r = c.exec_run(["cloudflared", "--version"])
            m = re.search(r"version (\d{4}\.\d{1,2}\.\d+)", r.output.decode(errors="replace"))
            v = m.group(1) if m else None
            if v:
                Backend._cfd_cache = (img, v)
            return v
        except Exception:
            return None

    # A release counts as out once it's a day old: the images (caddy:2, cloudflared:latest)
    # follow GitHub's release by some hours, and Update would find nothing new before then.
    RELEASE_SETTLE = 24 * 3600
    # Cloudflare supports a cloudflared release for about a year: from 10 months the pill says so
    CFD_OLD_MONTHS = 10

    @staticmethod
    def _settled(rels: list[dict], now: float) -> dict | None:
        for r in rels:
            try:
                at = datetime.strptime(str(r.get("published") or ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                continue
            if now - at >= Backend.RELEASE_SETTLE:
                return r
        return None

    @staticmethod
    def _ver_key(v: str) -> tuple:
        return tuple(int(x) for x in re.findall(r"\d+", v or ""))

    def proxies_info(self) -> dict:
        from . import releases
        now = time.time()
        tunnel = _read(self.p("tunnel-state/token.env")).strip() != ""
        rows = [("caddy", "Caddy", "serves your sites", self._caddy_version())]
        if tunnel:
            rows.append(("cloudflared", "Cloudflare", "cloudflared", self._cloudflared_version()))
        items, checked, errors = [], [], []
        for key, name, what, running in rows:
            got = releases.get(channel=key)
            checked.append(got["checked_at"])
            if got["error"]:
                errors.append(got["error"])
            rel = self._settled(got["releases"], now)
            latest = rel["tag"] if rel else None
            newer = bool(running and latest and self._ver_key(latest) > self._ver_key(running))
            item = {"id": key, "name": name, "what": what, "running": running, "latest": latest,
                    "newer": newer, "url": rel.get("url") if rel else None}
            if key == "cloudflared" and running:
                y, mo = (int(x) for x in running.split(".")[:2])
                t = time.gmtime(now)
                item["old"] = (t.tm_year * 12 + t.tm_mon) - (y * 12 + mo) >= self.CFD_OLD_MONTHS
            items.append(item)
        main, maint = _read(self.p("setup-aiostreams.sh")), _read(self.p("setup-maintenance.sh"))
        last = None
        parts = _read(self.p("auto-update-last-run")).strip().split("|", 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1] in ("updated", "nothing", "failed", "skipped"):
            last = {"at": int(parts[0]), "status": parts[1], "text": parts[2]}
        auto = "monthly" if "mode=monthly" in _read(self.p("auto-updates")).splitlines() else "off"
        return {"items": items, "tunnel": tunnel, "checked_at": min(checked) if checked else None,
                "error": errors[0] if errors else None, "auto": auto,
                "timer": auto == "monthly" and self._systemd_active("aiostreams-auto-update.timer"),
                "can_auto": "auto-updates" in main and "auto_apply()" in maint, "last": last}

    def set_auto_updates(self, mode) -> dict:
        """Caddy and cloudflared: "off" (only when Update is pressed) or "monthly"."""
        if mode not in ("off", "monthly"):
            raise ValueError("Pick off or monthly.")
        if "auto-updates" not in _read(self.p("setup-aiostreams.sh")) or "auto_apply()" not in _read(self.p("setup-maintenance.sh")):
            raise ValueError("This server's scripts are from before automatic updates. Update them on the Scripts tab.")
        cmd = ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "env", "-i",
               f"HOME={self.home}", f"PATH={HOST_PATH}", "TERM=dumb", "LANG=C.UTF-8",
               "bash", str(config.INSTALL_DIR / "setup-aiostreams.sh"), "auto-updates", mode]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            why = [ANSI.sub("", l).replace("XX", "", 1).strip() for l in (r.stdout + r.stderr).splitlines() if "XX" in l]
            raise ValueError(why[-1] if why else "Couldn't set it.")
        return self.proxies_info()

    def server_facts(self) -> dict:
        """What serverlog.py looks at once a minute: this boot, the scheduled runs' last
        lines, and whether Phone alerts is set up and switched on (it logs these itself then;
        Stop disables its timer and boot unit, so a stopped one logs nothing)."""
        try:
            up = float(open("/proc/uptime").read().split()[0])
        except Exception:
            up = 0.0
        from .serverlog import host_tz
        return {"boot_id": _read(Path("/proc/sys/kernel/random/boot_id")).strip(), "uptime": up, "starts": self.last_starts(),
                "backup_last": _read(self.p("backup-last-run")), "restart_last": _read(self.p("restart-last-run")),
                "auto_last": _read(self.p("auto-update-last-run")),
                "quiet": self.p("watchdog-state/config").exists() and self.watchdog_enabled(), "tz": host_tz()}

    @staticmethod
    def watchdog_enabled() -> bool:
        # The enable symlink on the host. lexists: its target is a host path, not one in this container
        return os.path.lexists("/proc/1/root/etc/systemd/system/timers.target.wants/aiostreams-watchdog.timer")

    def clock(self) -> dict:
        """Whether the server's clock is kept right: synced, and whether time sync is on at all."""
        kv = dict(l.split("=", 1) for l in self._on_host("timedatectl", "show").splitlines() if "=" in l)
        return {"synced": kv.get("NTPSynchronized") == "yes", "ntp": kv.get("NTP") == "yes",
                "can_ntp": kv.get("CanNTP", "yes") == "yes", "known": bool(kv)}

    def ntp_on(self) -> dict:
        """Switches on whichever time sync the server has. Installs and removes nothing."""
        r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "timedatectl", "set-ntp", "true"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise ValueError("This server has no time sync service to switch on (systemd-timesyncd or chrony).")
        return self.clock()

    _zones: list[str] | None = None

    def timezones(self) -> list[str]:
        if not self._zones:
            self._zones = [z for z in self._on_host("timedatectl", "list-timezones").split() if z]
        return self._zones

    def set_timezone(self, tz) -> str:
        if not isinstance(tz, str) or not re.fullmatch(r"[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+)*", tz.strip()):
            raise ValueError("Pick a time zone from the list, like Europe/London.")
        tz = tz.strip()
        zones = self.timezones()
        if zones and tz not in zones:
            match = next((z for z in zones if z.lower() == tz.lower()), None)
            if not match:
                raise ValueError(f"{tz} isn't a time zone this server knows. Pick one from the list, like Europe/London.")
            tz = match
        r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "timedatectl", "set-timezone", tz],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise ValueError(f"Couldn't set the time zone to {tz}.")
        return tz

    def _toolkit_reboot(self) -> str | None:
        """linux-aio-toolkit's own scheduled reboot, a line in root's crontab, in words."""
        line = next((l for l in self._on_host("crontab", "-l", "-u", "root").splitlines()
                     if "# aio-toolkit: scheduled-reboot" in l), "")
        return cron_words(line) if line else None


    # For the Overview: when the newest backup was made and the schedule. The
    # status is asked for every few seconds, so this is kept for a minute.
    _bsum: tuple[float, dict | None] = (0.0, None)

    def backup_summary(self) -> dict | None:
        now = time.time()
        at, hit = self._bsum
        if hit is not None and now - at < 60:
            return hit
        try:
            items = self.backups()
            sched = self.backup_schedule()
        except Exception:
            return hit
        hit = {"newest": items[0]["mtime"] if items else None, "every": sched["every"], "day": sched["day"],
               "time": sched["time"], "last": sched["last"]}
        self._bsum = (now, hit)
        return hit

    # For the Overview's Next reboot: the schedule, and whether an update waits for a reboot.
    # None with a setup-aiostreams.sh from before scheduled reboots. Kept for a minute too.
    _rsum: tuple[float, dict | None] = (0.0, None)

    def reboot_summary(self) -> dict | None:
        now = time.time()
        at, hit = self._rsum
        if now - at < 60:
            return hit
        hit = None
        try:
            if "restart-schedule" in _read(self.p("setup-aiostreams.sh")):
                kv = dict(l.split("=", 1) for l in _read(self.p("restart-schedule")).splitlines()
                          if "=" in l and not l.startswith("#"))
                t = kv.get("time", "").strip()
                hit = {"mode": kv.get("mode") if kv.get("mode") in ("needed", "always") else "off",
                       "every": kv.get("every") if kv.get("every") in ("daily", "weekly") else "weekly",
                       "day": int(kv["day"]) if kv.get("day", "") in {str(i) for i in range(1, 8)} else 7,
                       "time": t if TIME_RE.match(t) else "04:30", "needed": self.reboot_needed()}
        except Exception:
            hit = None
        self._rsum = (now, hit)
        return hit

    def backup_build(self, b: dict) -> dict | None:
        """The AIOStreams build a backup holds, from its backup-info, or None
        when it doesn't say (made before setup-backup.sh recorded it). Backups
        are written sorted, so tar finds backup-info near the start and stops."""
        path = f"{b['dirs'][0]}/{b['name']}"
        r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "tar", "-xzOf", path,
                            "--occurrence=1", f"{config.INSTALL_DIR.name}/backup-info"],
                           capture_output=True, text=True, timeout=180)
        return parse_backup_info(r.stdout) if r.returncode == 0 else None

    def _vpn_previous(self) -> dict | None:
        """The config used before the last change (Previous config), and the address it used."""
        if not (self.p("vpn-state/previous/endpoint-ip").exists() and self.p("vpn-state/previous/wireguard.conf").exists()):
            return None
        try:
            changed = int(_read(self.p("vpn-state/previous/changed-at")).strip())
        except ValueError:
            changed = None
        host = _read(self.p("vpn-state/previous/endpoint-host")).strip()
        ip = _read(self.p("vpn-state/previous/endpoint-ip")).strip()
        return {"changed_at": changed, "endpoint_host": host if re.fullmatch(r"[A-Za-z0-9.-]+", host) else None,
                "endpoint_ip": ip if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip) else None}

    def vpn_stage_config(self, conf: str) -> dict:
        """Checks a pasted config and saves it where only root can read it,
        for the script's use-config. Raises ValueError with a reason."""
        if not self.p("vpn-state/active").exists():
            raise ValueError("The VPN isn't set up on this server.")
        body, info = check_wireguard_conf(conf)
        # The install folder is mounted read-only here, so it's written on the host,
        # through stdin (never a command line, where the key would show in ps).
        path = str(config.INSTALL_DIR / "vpn-state" / "upload.conf")
        r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "sh", "-c",
                            'umask 077 && cat > "$1" && chmod 600 "$1"', "sh", path],
                           input=body, capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            raise ValueError("Couldn't save it on the server.")
        return info

    def vpn_staged_addresses(self) -> dict:
        """The addresses the saved new config's endpoint name has, fastest first."""
        try:
            _, info = check_wireguard_conf(_read(self.p("vpn-state/upload.conf")))
        except ValueError:
            return {"host": None, "addresses": [], "error": "Paste the config again."}
        if not info["endpoint_host"]:
            return {"host": None, "addresses": [], "error": "Its Endpoint is already an address."}
        return {"host": info["endpoint_host"], **self._run_addresses(info["endpoint_host"])}

    # Who is at the keyboard, for the scripts (see run): the owner of the home with a ~/aiostreams shortcut
    _WHO = ('u=""; for h in /home/*/; do [ -d "${h}aiostreams" ] && u=$(stat -c %U "$h" 2>/dev/null) && break; done; '
            'if [ -n "$u" ] && [ "$u" != root ] && id "$u" >/dev/null 2>&1; then '
            'export SUDO_USER="$u" SUDO_UID="$(id -u "$u")" SUDO_GID="$(id -g "$u")"; fi; ')

    def _vpn_script(self, args: list[str], timeout: int) -> subprocess.CompletedProcess:
        """A quick, question-free setup-vpn-gluetun.sh command, as the login user would run it."""
        inner = self._WHO + "cd {d} && exec bash setup-vpn-gluetun.sh {a}".format(
            d=shlex.quote(str(config.INSTALL_DIR)), a=" ".join(shlex.quote(x) for x in args))
        cmd = ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "env", "-i",
               f"HOME={self.home}", f"PATH={HOST_PATH}", "TERM=dumb", "LANG=C.UTF-8", "bash", "-c", inner]
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)

    def _run_addresses(self, host: str | None = None) -> dict:
        try:
            r = self._vpn_script(["addresses", *([host] if host else [])], 90)
            return parse_vpn_addresses(r.stdout + r.stderr, r.returncode)
        except subprocess.TimeoutExpired:
            return {"addresses": [], "error": "The lookup took too long."}

    def addon_set_up(self, script_id: str) -> bool:
        """Whether an add-on is set up: its state folder has something in it. Each script makes
        the folder before its first question, so a setup cancelled part-way leaves it empty.
        The VPN saves files there before its questions, so it counts once its setup finished."""
        if script_id == "vpn":
            return (self.p("vpn-state/active").exists()
                    or "container_name: gluetun" in _read(self.p("docker-compose.yml")))
        d = self.p(ADDON_STATE[script_id])
        try:
            return d.is_dir() and any(d.iterdir())
        except OSError:
            return d.exists()

    def remove_script(self, script_id: str) -> str:
        """Deletes an add-on's script from the install folder once the add-on
        isn't set up, and the empty state folder a cancelled setup leaves (rmdir
        only ever removes an empty one). The VPN's can hold files from a setup
        that never finished, a pasted private key among them, so it all goes.
        Never the AIOStreams script."""
        found = next(((i, f) for i, _, f in SCRIPTS if i == script_id), None)
        if not found or script_id not in ADDON_STATE:
            raise ValueError("Only an add-on's script can be removed.")
        if self.addon_set_up(script_id):
            raise ValueError("It's still set up. Uninstall it with its own menu first.")
        host = ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--"]
        path = str(config.INSTALL_DIR / found[1])
        r = subprocess.run([*host, "rm", "-f", "--", path], capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            raise ValueError("Couldn't remove it.")
        state = self.p(ADDON_STATE[script_id])
        if state.is_dir():
            remove = ["rm", "-rf"] if script_id == "vpn" else ["rmdir"]
            subprocess.run([*host, *remove, "--", str(state)], capture_output=True, text=True, timeout=20)
        return found[1]

    def watchdog_info(self) -> dict:
        """The Phone alerts page: the watchdog's state, its recent events and
        daily tally (setup-watchdog.sh writes them), what it watches, and the
        topic masked. The topic itself never leaves the server."""
        d = self.p("watchdog-state")
        if not (d / "config").exists():
            return {"configured": False}
        topic = (re.search(r"^NTFY_TOPIC=(.*)$", _read(d / "config"), re.M) or [None, ""])[1].strip()
        last = _read(d / "last-check").strip()
        events = []
        for line in _read(d / "events").splitlines()[-100:]:
            parts = line.split("|", 2)
            if len(parts) == 3 and parts[0].isdigit():
                events.append({"at": int(parts[0]), "kind": parts[1], "text": parts[2]})
        tally = []
        for line in _read(d / "tally").splitlines()[-14:]:
            parts = line.split()
            if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                tally.append({"day": parts[0], "passed": int(parts[1]), "failed": int(parts[2])})
        domain = None
        # The first site with a dot: a Cloudflare Tunnel's settings block comes before it
        m = re.search(r"^([A-Za-z0-9.-]+\.[A-Za-z0-9-]+)\s*\{", _read(self.p("Caddyfile")), re.M)
        if m:
            domain = m.group(1)
        sites = self._caddy_sites(domain)
        n_sites = len(sites)
        tunnel = self.p("tunnel-state/token.env").exists()
        # A Cloudflare Tunnel first, as the way in (like the request flow); then the site, the AIO add-ons,
        # the VPN, MediaFlow, disk; the certificates last, since their line unfolds downwards
        watches = (["Cloudflare"] if tunnel else []) + ([f"https://{domain}"] if domain else ["The site"])
        img = re.search(r"^\s*image:\s*viren070/aiostreams:(\S+)\s*$", _read(self.p("docker-compose.yml")), re.M)
        vpn = self.vpn_mode() == "on"
        if vpn:
            watches.append("AIOStreams through the VPN")
        if (self.p("aiometadata-state") / "config").exists():
            watches.append("AIOMetadata")
        if (self.p("aiomanager-state") / "config").exists():
            watches.append("AIOManager")
        if vpn:
            watches.append("VPN")
        if (self.p("mediaflow-state") / "config").exists():
            watches.append("MediaFlow")
        watches.append("Disk space")
        if not tunnel:
            watches.append(f"HTTPS certificates ({n_sites} sites)" if n_sites > 1 else "HTTPS certificate")
        # The same checks as rows for the panel, a site and its certificate together: the main site is loaded by
        # address, an add-on gets its health check (inside Docker) and is loaded by its own address too, and a
        # certificate check each unless a Tunnel
        host_of: dict[str, str] = {}
        for lbl, host in sites:
            host_of.setdefault(lbl, host)
        cert = not tunnel
        tail = ", certificate" if cert else ""
        rows: list[dict] = [{"name": "Cloudflare"}] if tunnel else []
        rows.append({"name": "AIOStreams", "host": domain, "what": "loads" + tail} if domain else {"name": "The site"})
        if vpn:
            rows.append({"name": "AIOStreams through the VPN"})
        for label, state in (("AIOMetadata", "aiometadata-state"), ("AIOManager", "aiomanager-state")):
            if (self.p(state) / "config").exists():
                rows.append({"name": label, "host": host_of.get(label), "what": "loads, health check" + tail})
        if vpn:
            rows.append({"name": "VPN"})
        if (self.p("mediaflow-state") / "config").exists():
            rows.append({"name": "MediaFlow", "host": host_of.get("MediaFlow"), "what": "loads, health check" + tail})
        rows.append({"name": "Disk space"})
        if cert:
            # any other site Caddy serves (the control panel's own): only its certificate is checked
            named = {r.get("host") for r in rows}
            rows += [{"name": lbl, "host": host, "what": "certificate"} for lbl, host in sites if host not in named]
        return {
            "configured": True,
            "running": self._systemd_active("aiostreams-watchdog.timer"),
            "last_check": last or None,
            "alert_state": _read(d / "alert-state").strip() or "up",
            "fails": int(_read(d / "failcount").strip() or 0) if _read(d / "failcount").strip().isdigit() else 0,
            # warnings that stand until they clear: disk nearly full, certificate not renewing
            "warnings": [w for w, f in (("disk", "disk-state"), ("cert", "cert-state")) if _read(d / f).strip() == "bad"],
            "topic": mask_topic(topic),
            "events": events[::-1],
            "tally": tally,
            "watches": watches,
            "watch_rows": rows,
            # which sites' certificates it checks, for the fold under "HTTPS certificates (n sites)"
            "cert_sites": [{"label": lbl, "host": host} for lbl, host in sites] if n_sites > 1 and not tunnel else [],
            # through a Cloudflare Tunnel the watchdog doesn't check certificates: the panel says why, under its own line
            "cert_note": "Cloudflare handles the certificates" if tunnel else None,
            "every_min": 2, "threshold": 2,
            "options": self._watchdog_options(),
            "timezone": self._host_timezone(),
            # the release alert follows the channel; a pinned version gets none
            "channel": {"latest": "stable", "nightly": "nightly"}.get(img.group(1)) if img else None,
            # its release switch only shows once it's installed
            "aiometadata": (self.p("aiometadata-state") / "config").exists(),
            "aiomanager": (self.p("aiomanager-state") / "config").exists(),
            "mediaflow": (self.p("mediaflow-state") / "config").exists(),
            # Caddy's and cloudflared's release switches, only once the copy the timer runs has those checks
            "proxy_alerts": "check_caddy_updates()" in _read(d / "watchdog.sh"),
            "tunnel": tunnel,
            "auto_updates": "mode=monthly" in _read(self.p("auto-updates")).splitlines(),
        }

    def _host_timezone(self) -> str | None:
        """The server's time zone (Europe/London), which the weekly check-in's
        Sunday 10:00 goes by. Asked of the host; the container has its own."""
        try:
            r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "readlink", "-f", "/etc/localtime"],
                               capture_output=True, text=True, timeout=5)
        except Exception:
            return None
        tz = r.stdout.strip().split("/zoneinfo/")[-1] if r.returncode == 0 and "/zoneinfo/" in r.stdout else ""
        return tz or None

    def _watchdog_options(self) -> dict:
        kv = dict(l.split("=", 1) for l in _read(self.p("watchdog-state/options")).split() if "=" in l)
        day = kv.get("weekly_day", "7")
        # reboots: off for new setups (the script saves reboots=off); a watchdog set up
        # before the switch existed has no line, and keeps the restart alerts it had
        return {"updates": kv.get("updates") == "on", "reboots": kv.get("reboots", "on") == "on",
                "scripts": kv.get("scripts") == "on", "backups": kv.get("backups") == "on",
                "security": kv.get("security") == "on",
                "weekly": kv.get("weekly") == "on", "metadata": kv.get("metadata") == "on",
                "manager": kv.get("manager") == "on", "mediaflow": kv.get("mediaflow") == "on",
                "caddy": kv.get("caddy") == "on", "cloudflared": kv.get("cloudflared") == "on",
                "weekly_day": int(day) if day in {str(i) for i in range(1, 8)} else 7,
                "weekly_time": weekly_time(kv)}

    def phone_alert(self, name: str) -> bool | None:
        """Whether one of the Phone alerts switches is on; None without a watchdog."""
        if not self.p("watchdog-state/config").exists():
            return None
        return bool(self._watchdog_options().get(name))

    def set_watchdog_option(self, name: str, value) -> None:
        """The Phone alerts page's switches (update available, weekly check-in)
        and the check-in's day and hour. Kept in watchdog-state/options, which
        the script reads; written on the host, since the install folder is
        read-only here."""
        if name in ("updates", "reboots", "scripts", "backups", "security", "weekly", "metadata", "manager", "mediaflow", "caddy", "cloudflared") and isinstance(value, bool):
            text = "on" if value else "off"
        elif name == "weekly_day" and isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 7:
            text = str(value)
        elif name == "weekly_time" and isinstance(value, str) and TIME_RE.match(value.strip()):
            hh, mm = value.strip().split(":")
            text = f"{int(hh):02d}:{int(mm):02d}"
        else:
            raise ValueError("Unknown option.")
        if not self.p("watchdog-state/config").exists():
            raise ValueError("The watchdog isn't set up on this server.")
        # a new time replaces an older script's weekly_hour, as the script's set-option does
        drop = f"^({name}|weekly_hour)=" if name == "weekly_time" else f"^{name}="
        path = str(config.INSTALL_DIR / "watchdog-state" / "options")
        r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "sh", "-c", SET_OPTION_SH,
                            "sh", path, drop, f"{name}={text}"], capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            raise ValueError("Couldn't save it.")

    def clear_watchdog_events(self, which: str = "events") -> None:
        """Clear history (the event list) or Reset (the daily tally) on the
        Phone alerts page. The install folder is read-only here, so it's done
        on the host."""
        if which not in ("events", "tally"):
            raise ValueError("Unknown list.")
        path = str(config.INSTALL_DIR / "watchdog-state" / which)
        if not self.p("watchdog-state/config").exists():
            raise ValueError("The watchdog isn't set up on this server.")
        r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "sh", "-c",
                            '[ ! -e "$1" ] || : > "$1"', "sh", path], capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            raise ValueError("Couldn't clear it.")

    def remove_watchdog_event(self, at: int, kind: str, text: str) -> None:
        """One event's bin on the Phone alerts page: drops the line "epoch|kind|text" from the
        events file (an exact, whole-line match). Done on the host, as Clear history is; the file
        is rewritten in place so its owner and mode stay."""
        if type(at) is not int or not isinstance(kind, str) or not isinstance(text, str) or "\n" in kind + text or "|" in kind:
            raise ValueError("Unknown event.")
        if not self.p("watchdog-state/config").exists():
            raise ValueError("The watchdog isn't set up on this server.")
        path = str(config.INSTALL_DIR / "watchdog-state" / "events")
        r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "sh", "-c", REMOVE_EVENT_SH,
                            "sh", path, f"{at}|{kind}|{text}"], capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            raise ValueError("Couldn't remove it.")

    def update_script(self, script_id: str) -> dict:
        """The Scripts tab's Update: replaces a script (and, for the AIOStreams
        menu, setup-backup.sh and setup-maintenance.sh, fetched too when missing)
        with GitHub's main copy, verified, on the host.
        The watchdog's timer runs a copy of its script, so that's refreshed too."""
        from . import scriptsync
        found = next(((i, f) for i, _, f in SCRIPTS if i == script_id), None)
        if not found:
            raise ValueError("Unknown script.")
        extra = list(WITH_MAIN) if script_id == "aiostreams" and self.p(found[1]).exists() else []
        files = [f for f in [found[1]] if self.p(f).exists()] + extra
        if not files:
            raise ValueError("It isn't on this server. Use Get and run instead.")
        try:
            got = {f: scriptsync.fetch_main(f) for f in files}     # all downloaded and checked before any is replaced
        except RuntimeError as e:
            raise ValueError(str(e))
        for f, data in got.items():
            path = str(config.INSTALL_DIR / f)
            # Mode and owner from the file it replaces; a helper new to this server (setup-tunnel.sh
            # on an older install) takes setup-aiostreams.sh's, which an install always has
            r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "sh", "-c",
                                'ref="$1"; [ -e "$ref" ] || ref="$2"; '
                                'cat > "$1.new" && chmod --reference="$ref" "$1.new" && chown --reference="$ref" "$1.new" && mv -f "$1.new" "$1"',
                                "sh", path, str(config.INSTALL_DIR / "setup-aiostreams.sh")],
                               input=data, capture_output=True, timeout=30)
            if r.returncode != 0:
                raise ValueError(f"Couldn't write {f}.")
        note = None
        if script_id == "watchdog" and self.p("watchdog-state/config").exists():
            r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "env", "-i",
                                f"HOME={self.home}", f"PATH={HOST_PATH}", "LANG=C.UTF-8", "bash",
                                str(config.INSTALL_DIR / "setup-watchdog.sh"), "refresh"],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            note = None if r.returncode == 0 else "The script is updated, but the watchdog's running copy wasn't. Use Start on the Phone alerts page."
        return {"updated": files, "note": note}

    def vpn_mode(self) -> str:
        """on, off or none, from the files alone (quick, unlike vpn_info)."""
        if "container_name: gluetun" in _read(self.p("docker-compose.yml")):
            return "on"
        return "off" if self.p("vpn-state/active").exists() else "none"

    def vpn_configs(self) -> list[dict]:
        """Every WireGuard config on the server (vpn-state, /root, the login
        user's home), which is in use, and each one's endpoint. Never the keys."""
        if not self.p("vpn-state/active").exists():
            return []
        try:
            r = self._vpn_script(["list-configs"], 30)
        except subprocess.TimeoutExpired:
            return []
        return parse_vpn_configs(r.stdout, r.returncode)

    def vpn_host_addresses(self, host: str) -> dict:
        """The addresses a listed config's endpoint name has, fastest first."""
        return {"host": host, **self._run_addresses(host)}

    def vpn_addresses(self) -> dict:
        """The VPN config's server addresses, fastest first, timed from this
        server by setup-vpn-gluetun.sh. Changes nothing."""
        host = _read(self.p("vpn-state/endpoint-host")).strip() or None
        return {"host": host, **self._run_addresses()}

    def restore_check(self, b: dict) -> dict:
        """Asks setup-backup.sh whether this backup restores here without
        questions (restore --check). Changes nothing."""
        cmd = ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "env", "-i",
               f"HOME={self.home}", f"PATH={HOST_PATH}", "TERM=dumb", "LANG=C.UTF-8",
               "bash", str(config.INSTALL_DIR / "setup-aiostreams.sh"), "restore", "--check", backup_path(b)]
        try:
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
            out = r.stdout + r.stderr
        except subprocess.TimeoutExpired:
            return {"ok": False, "reasons": ["The check took too long."], "notes": []}
        return parse_restore_check(out, r.returncode)

    def delete_backup(self, name: str) -> list[str]:
        """Remove every copy of one backup. Only a name that backups() just
        found is accepted, and only in the folders it was found in."""
        if not BACKUP_NAME.fullmatch(name):
            raise ValueError("Not a backup file name.")
        item = next((b for b in self.backups() if b["name"] == name), None)
        if not item:
            raise FileNotFoundError(name)
        gone = []
        for d in item["dirs"]:
            r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "rm", "-f", "--", f"{d}/{name}"],
                               capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                gone.append(d)
        if not gone:
            raise OSError("Couldn't delete it.")
        self._bsum = (0.0, None)
        return gone

    # ---- folders a restore set aside ------------------------------------
    # The restore moves the old install to aiostreams.pre-restore-<stamp>,
    # right next to the install folder, as a rollback copy and never removes
    # it. Listed here so they can be cleared from the panel. Only real
    # directories with exactly that name, next to the install folder, are
    # ever touched.
    def set_asides(self) -> list[dict]:
        out = self._set_asides_in(str(config.INSTALL_DIR.parent))
        return sorted(out, key=lambda x: x["name"], reverse=True)

    def _set_asides_in(self, parent: str) -> list[dict]:
        try:
            r = subprocess.run(
                ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "find", parent,
                 "-mindepth", "1", "-maxdepth", "1", "-type", "d", "-name", "aiostreams.pre-restore-*", "-printf", "%f\t%C@\n"],
                capture_output=True, text=True, timeout=10)
            # %C@ is the change time, which the restore's mv sets: when it was set aside
            found = dict(l.split("\t", 1) for l in r.stdout.splitlines() if "\t" in l)
            names = [n for n in found if SET_ASIDE_NAME.fullmatch(n)]
        except Exception:
            return []
        sizes: dict[str, int] = {}
        if names:
            try:
                r = subprocess.run(
                    ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "du", "-sxb", "--",
                     *[f"{parent}/{n}" for n in names]],
                    capture_output=True, text=True, timeout=30)
                for line in r.stdout.splitlines():
                    size, _, path = line.partition("\t")
                    sizes[path.rsplit("/", 1)[-1]] = int(size)
            except Exception:
                pass
        out = []
        for n in names:
            try:
                when = int(float(found[n]))
            except ValueError:
                when = None
            out.append({"name": n, "dir": parent, "size": sizes.get(n), "when": when})
        return out

    def delete_set_aside(self, name: str) -> None:
        if not SET_ASIDE_NAME.fullmatch(name):
            raise ValueError("Not a set-aside folder name.")
        item = next((x for x in self.set_asides() if x["name"] == name), None)
        if not item:
            raise FileNotFoundError(name)
        r = subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--",
                            "rm", "-rf", "--one-file-system", "--", f"{item['dir']}/{name}"],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise OSError("Couldn't delete it.")

    def restart_service(self, key: str) -> str:
        """Restart one container and nothing else. Returns its display name."""
        if key not in RESTARTABLE:
            raise KeyError(key)
        _, cname, title, *_ = next(x for x in SERVICES if x[0] == key)
        c = self.client.containers.get(cname)      # NotFound when it isn't installed
        if c.status != "running":
            raise RuntimeError(f"{title} isn't running. Use Start instead.")
        c.restart(timeout=15)
        return title

    def reboot_needed(self) -> bool:
        """Whether an installed update is waiting for a restart (REBOOT_CHECK)."""
        return bool(self._on_host("sh", "-c", REBOOT_CHECK).strip())

    def updates_running(self) -> bool:
        """Whether apt or dpkg is running on the server (this container shares the host's
        processes), so the panel can tell when an update it lost track of has finished."""
        for d in Path("/proc").iterdir():
            if not d.name.isdigit():
                continue
            try:
                if (d / "comm").read_text().strip() in ("apt", "apt-get", "dpkg"):
                    return True
            except OSError:
                continue
        return False

    def reboot_host(self) -> None:
        """Reboot the whole server through the host's own systemd. Everything
        here has restart: unless-stopped, so the stack and this panel come back."""
        subprocess.run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "systemctl", "reboot"],
                       capture_output=True, text=True, timeout=30, check=True)

    # ---- logs ------------------------------------------------------------
    def _cleared_path(self):
        return config.STATE_DIR / "logs-cleared.json"

    def _cleared(self) -> dict:
        try:
            return json.loads(self._cleared_path().read_text())
        except Exception:
            return {}

    def log_warnings(self, loggable, windows: list[tuple[float, float]] = ()) -> list[dict]:
        """For each running service the Logs page can show: its name and the lines of the last
        day (since a Clear, if later) that may be warnings or errors. Read in parallel, once."""
        cleared = self._cleared()
        since = int(time.time()) - WARN_DAY
        want = [(cname, title) for _, cname, title, *_ in [PANEL, *SERVICES] if cname in loggable]

        def one(item):
            cname, title = item
            try:
                c = self.client.containers.get(cname)
                if c.status != "running":
                    return None
                raw = c.logs(stream=False, timestamps=True, tail=WARN_TAIL, since=max(since, int(cleared.get(cname) or 0)))
                return {"container": cname, "name": title, "lines": warn_hints(raw, vpn=cname == "gluetun", windows=windows, cname=cname)}
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            return [r for r in pool.map(one, want) if r]

    def backup_resume_times(self) -> list[float]:
        """Each time a backup resumed the containers it paused: setup-backup.sh's backup-resumes
        (see resumes). Without it, the guess from backup files is kept a minute, as the status
        asks every few seconds and the files are found by a search of the host."""
        rec = self.p("backup-resumes")
        if rec.exists():
            return [float(x) for x in _read(rec).split() if x.isdigit()]
        cache = getattr(self, "_resume_guess", None)
        if cache and time.time() - cache[0] < 60:
            return cache[1]
        times = [float(b["mtime"]) for b in self.backups()]
        last = _read(self.p("backup-last-run")).split("|", 1)[0].strip()
        if last.isdigit():
            times.append(float(last))
        self._resume_guess = (time.time(), times)
        return times

    def resumes(self) -> dict[str, list[float]]:
        """When containers came back in the last day: "*" (every one) each time a backup resumed
        the ones it paused, and each container at its own last start.

        Backups: setup-backup.sh's backup-resumes, one time per line, written by every backup
        (panel, schedule, SSH, before updates and restores), never in a backup and cleared by
        nothing here. Without it (scripts older than this panel, or deleted by hand) a best
        guess: the backup files still on the server, whose archive is written the second the
        containers resume, and the last scheduled run. Not Docker's events: it keeps only the
        last 256, which its health checks fill within the hour."""
        since = time.time() - WARN_DAY
        out: dict[str, list[float]] = {"*": [t for t in self.backup_resume_times() if t >= since]}
        out.update({name: [t] for name, t in self.last_starts().items() if t >= since})
        return out

    def last_starts(self) -> dict[str, float]:
        """When each running container of the stack last started. Asked by name: cheaper for Docker
        than its container list, and serverlog.py asks every minute (it keeps the earlier starts)."""
        out = {}
        for _, cname, *_ in [PANEL, *SERVICES]:
            try:
                state = self.client.containers.get(cname).attrs.get("State") or {}
                if state.get("Running"):
                    out[cname] = datetime.strptime((state.get("StartedAt") or "")[:19], "%Y-%m-%dT%H:%M:%S") \
                        .replace(tzinfo=timezone.utc).timestamp()
            except Exception:
                continue
        return out

    def log_stream(self, container: str, tail: int) -> LogStream:
        c = self.client.containers.get(container)
        kw = {}
        since = self._cleared().get(container)
        if since:
            kw["since"] = since
        return LogStream(c.logs(stream=True, follow=True, tail=tail, timestamps=True, **kw))

    def log_problems(self, container: str) -> list[str]:
        """The last day's possible warnings in one log (since its Clear, if later), from as far
        back as log_warnings reads, so the Logs page has every line the Overview's card shows."""
        since = max(int(time.time()) - WARN_DAY, int(self._cleared().get(container) or 0))
        return problem_entries(self.client.containers.get(container).logs(
            stream=False, timestamps=True, tail=WARN_TAIL, since=since))

    def clear_logs(self, container: str) -> str:
        """Hide everything logged so far, and keep it hidden after a reload.

        This only records a 'show only newer than' time. It never touches
        Docker's own log file: emptying that file behind Docker's back leaves
        Docker believing it is still the old size, and `docker logs --tail`
        then hangs and spins the daemon."""
        self.client.containers.get(container)          # NotFound if it doesn't exist
        marks = self._cleared()
        marks[container] = int(time.time())
        path = self._cleared_path()
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(marks))
        os.replace(tmp, path)
        return "hidden"

    # ---- run an action on the host ---------------------------------------
    def run(self, action: Action, emit: Callable[[str], None]) -> int:
        for need in action.needs:
            if not self.p(need).exists():
                emit(f"XX {need} was not found in {config.INSTALL_DIR}. Nothing was run.")
                return 127
        if action.detached:
            return self._run_detached(action, emit)
        # The scripts learn who is at the keyboard from SUDO_USER, which sudo sets. The panel has no sudo,
        # so pass on the same user here (the owner of the home with a ~/aiostreams shortcut). That is
        # what makes a backup also land in that user's home, exactly as from the menu.
        who = ('u=""; for h in /home/*/; do [ -d "${h}aiostreams" ] && u=$(stat -c %U "$h" 2>/dev/null) && break; done; '
               'if [ -n "$u" ] && [ "$u" != root ] && id "$u" >/dev/null 2>&1; then '
               'export SUDO_USER="$u" SUDO_UID="$(id -u "$u")" SUDO_GID="$(id -g "$u")"; fi; ')
        inner = who + "cd {d} && exec bash {s} {a}".format(
            d=shlex.quote(str(config.INSTALL_DIR)), s=shlex.quote(action.script),
            a=" ".join(shlex.quote(x) for x in action.args))
        cmd = ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--", "env", "-i",
               f"HOME={self.home}", f"PATH={HOST_PATH}", "TERM=dumb", "LANG=C.UTF-8", *action.env,
               "bash", "-c", inner]
        # Pseudo-terminal for stdin only (stdout stays a pipe so docker compose
        # prints plain progress, not cursor-movement escapes). Echo is off so
        # our typed answers don't show up in the output.
        master, slave = pty.openpty()
        attrs = termios.tcgetattr(slave)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
        proc = subprocess.Popen(cmd, stdin=slave, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1,
                                start_new_session=True)
        os.close(slave)
        timed_out = threading.Event()

        def killer():
            # SIGTERM first; whatever is left of the process group 10 s later gets SIGKILL (the
            # script itself may have ended while a child it started still holds the output pipe),
            # so the pipe closes and the job ends with 124 instead of hanging.
            timed_out.set()
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                return
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass                # the whole group already ended
        timer = threading.Timer(action.timeout, killer)
        timer.start()
        try:
            os.write(master, action.stdin.encode())
            last_blank = True
            for raw in proc.stdout:
                line = clean_line(raw)
                if line is None:
                    continue
                blank = not line.strip()
                if blank and last_blank:
                    continue            # collapse the gaps the hidden menus leave behind
                last_blank = blank
                emit(line)
            code = proc.wait()
        finally:
            timer.cancel()
            try:
                os.close(master)
            except OSError:
                pass
        if timed_out.is_set():
            emit(f"XX Stopped after {action.timeout}s without finishing.")
            return 124
        return code

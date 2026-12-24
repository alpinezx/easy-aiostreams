"""The ONLY things this UI can run on the server.

Each action maps to one of the existing setup-*.sh scripts, driven the same
way a person would drive it: either through the script's own non-interactive
entry point (e.g. 'backup', 'start-mediaflow') or by typing the menu choices.
The scripts get a pseudo-terminal for stdin, exactly like an SSH session.
That matters: do_backup ends with '[[ -t 0 ]] && read ...', which returns
failure (and kills the script under set -e) when stdin is not a terminal.
On a terminal it waits for Enter, which the "\n" answers below supply.
Nothing here accepts free text from the browser; the only inputs are an
action id and, for update, two validated options (for the VPN's Change
server, one validated IPv4 address).
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Action:
    id: str
    label: str            # shown on buttons and in activity history
    running: str          # "Restarting"
    done: str             # "Restart finished"
    script: str           # file inside INSTALL_DIR
    args: tuple[str, ...] = ()
    stdin: str = ""
    timeout: int = 600
    confirm: str | None = None   # confirmation text; None = no modal
    needs: tuple[str, ...] = ()  # paths (relative to INSTALL_DIR) that must exist
    script_has: str = ""         # text the script must contain: a command older copies lack
    backup_has: str = ""         # the same for its Back up first choice: offered only when present
    env: tuple[str, ...] = ()    # extra NAME=value for the script
    # Run on the host as a systemd unit of its own rather than under the panel:
    # for anything that restarts Docker, which restarts this container too
    detached: bool = False


# Extra "N" before the final exit choice absorbs the one y/N prompt that
# setup-aiostreams.sh may show ("VPN is OFF, continue in direct mode?").
# Answering N cancels safely. If the prompt doesn't appear, the "N" lands on
# the menu, which prints "Not a valid option" (filtered from the output).
_PAD = "N\n"

AIO = "setup-aiostreams.sh"

# Add-ons a VPN page switch can send through the VPN, in the page's order. MediaFlow
# fetches video, so it's the one that matters; another needs a line in setup-vpn-gluetun.sh too.
ROUTABLE = ("mediaflow",)

_STATIC: dict[str, Action] = {a.id: a for a in [
    # Each runs the script's own command; the typed menu answers after it are
    # only read by an older script that doesn't know the command (it falls
    # through to its menu). tests/test_menus.py checks those numbers still match.
    Action("stack.start", "Start", "Starting", "Start finished", AIO,
           args=("start",), stdin="3\n" + _PAD + "10\n", timeout=300, needs=(AIO,)),
    Action("stack.stop", "Stop", "Stopping", "Stop finished", AIO,
           args=("stop",), stdin="2\n10\n", timeout=180, needs=(AIO,),
           confirm="Stop AIOStreams? Caddy stays up, so visitors get a 502 until you start it again."),
    Action("stack.restart", "Restart", "Restarting", "Restart finished", AIO,
           args=("restart",), stdin="4\n" + _PAD + "10\n", timeout=420, needs=(AIO,),
           # the panel puts "Restart AIOStreams, Caddy, the VPN and the Cloudflare Tunnel?" in front, naming only what's on
           confirm="Streams stop loading for a few seconds."),
    Action("stack.backup", "Back up now", "Backing up", "Backup finished", AIO,
           args=("backup",), stdin="\n", timeout=300, needs=(AIO,),
           confirm="Make a backup of your AIOStreams setup now? It is saved on this server and takes a few seconds."),

    Action("mediaflow.start", "Start", "Starting", "Start finished", "setup-mediaflow.sh",
           args=("start-mediaflow",), timeout=300,
           needs=("setup-mediaflow.sh", "mediaflow-state/docker-compose.yml")),
    Action("mediaflow.stop", "Stop", "Stopping", "Stop finished", "setup-mediaflow.sh",
           args=("stop-mediaflow",), stdin="3\n10\n", timeout=120,
           needs=("setup-mediaflow.sh", "mediaflow-state/docker-compose.yml"),
           confirm="Stop MediaFlow? Streams that use it will stop playing."),

    # The webhook relay was retired in October 2026; this only removes one that's
    # still installed, with setup-aiostreams.sh (setup-webhook.sh is off GitHub)
    Action("webhook.uninstall", "Uninstall the webhook relay", "Uninstalling the webhook relay", "Webhook relay uninstalled",
           AIO, args=("remove-webhook-relay",), timeout=300, needs=(AIO, "webhook-relay-state"),
           script_has="remove-webhook-relay"),

    Action("aiometadata.start", "Start", "Starting", "Start finished", "setup-aiometadata.sh",
           args=("start-aiometadata",), timeout=300,
           needs=("setup-aiometadata.sh", "aiometadata-state/docker-compose.yml")),
    Action("aiometadata.stop", "Stop", "Stopping", "Stop finished", "setup-aiometadata.sh",
           args=("stop-aiometadata",), stdin="3\n10\n", timeout=120,
           needs=("setup-aiometadata.sh", "aiometadata-state/docker-compose.yml"),
           confirm="Stop AIOMetadata? Catalogs and metadata from it stop loading in Stremio and Nuvio."),

    Action("aiomanager.start", "Start", "Starting", "Start finished", "setup-aiomanager.sh",
           args=("start-aiomanager",), timeout=300,
           needs=("setup-aiomanager.sh", "aiomanager-state/docker-compose.yml")),
    Action("aiomanager.stop", "Stop", "Stopping", "Stop finished", "setup-aiomanager.sh",
           args=("stop-aiomanager",), timeout=120,
           needs=("setup-aiomanager.sh", "aiomanager-state/docker-compose.yml"),
           confirm="Stop AIOManager? Its site goes offline and its autopilot rules stop running. Your apps keep their addons."),
    # Sign-ups: open for 30 minutes (the script's timer closes them), or closed now.
    # Either recreates the container, a few seconds.
    Action("aiomanager.signups_open", "Open sign-ups", "Opening sign-ups", "Sign-ups open", "setup-aiomanager.sh",
           args=("signups", "open", "30"), timeout=180,
           needs=("setup-aiomanager.sh", "aiomanager-state/docker-compose.yml")),
    Action("aiomanager.signups_close", "Close sign-ups", "Closing sign-ups", "Sign-ups closed", "setup-aiomanager.sh",
           args=("signups", "close"), timeout=180,
           needs=("setup-aiomanager.sh", "aiomanager-state/docker-compose.yml")),

    # The VPN's own checks run in the script: the tunnel is confirmed before
    # AIOStreams starts, the boot hook follows the mode, and a failed switch
    # stops with the stack as it was. "off" keeps AIOStreams live throughout.
    Action("vpn.on", "Turn VPN on", "Turning the VPN on", "VPN on", "setup-vpn-gluetun.sh",
           args=("on",), timeout=420, needs=("setup-vpn-gluetun.sh", "vpn-state/active"),
           confirm="AIOStreams waits for the tunnel to connect before it starts again, "
                   "so streams pause for up to a minute. This page reconnects by itself."),
    Action("vpn.off", "Turn VPN off", "Turning the VPN off", "VPN off", "setup-vpn-gluetun.sh",
           args=("off",), timeout=420, needs=("setup-vpn-gluetun.sh", "vpn-state/active"),
           confirm="AIOStreams switches to a direct connection, so its traffic leaves from "
                   "this server's own IP from now on. Streams pause for a few seconds, and this page reconnects by itself."),
    # The Maintenance page. The two that can restart Docker run outside the panel.
    Action("maint.space", "Free up space", "Freeing up space", "Cleanup finished", AIO,
           args=("free-space",), timeout=900, needs=(AIO,),
           confirm="Removes old images nothing uses, build leftovers from panel rebuilds, and system logs beyond "
                   "the newest 100 MB. Nothing running, none of your settings and none of your backups are touched."),
    Action("maint.updates", "Install updates", "Installing updates", "Updates installed", AIO,
           args=("system-updates",), timeout=1800, needs=(AIO,), detached=True,
           confirm="Installs the system's waiting updates, as apt upgrade would over SSH, keeping any config files "
                   "you've changed. If Docker itself is updated, every container restarts for a few seconds, "
                   "this page included; the install carries on by itself."),
    Action("maint.logs", "Set limits", "Setting log limits", "Log limits set", AIO,
           args=("log-limits",), timeout=900, needs=(AIO,), detached=True,
           confirm="Caps each container's log at 10 MB. Docker restarts and every container is recreated once: "
                   "a few seconds of downtime, and this page reconnects by itself."),
    # Caddy and the Cloudflare Tunnel's cloudflared, each on its own. Each keeps its earlier
    # release until the new one answers (Caddy) or connects (cloudflared), and goes back if not.
    Action("maint.caddy", "Update Caddy", "Updating Caddy", "Caddy update finished", AIO,
           args=("update-caddy",), timeout=600, needs=(AIO,), script_has="update-caddy)",
           confirm="Downloads the newest Caddy and restarts it: your sites pause for a few seconds. "
                   "If the new one doesn't answer within a minute, the earlier one comes back."),
    Action("maint.cloudflared", "Update Cloudflare", "Updating Cloudflare", "Cloudflare update finished", "setup-tunnel.sh",
           args=("update",), timeout=600, needs=("setup-tunnel.sh", "tunnel-state/token.env"),
           confirm="Downloads the newest cloudflared and reconnects the tunnel: visitors wait a few seconds. "
                   "If the new one doesn't connect, the earlier one comes back."),
    Action("watchdog.start", "Start", "Starting", "Start finished", "setup-watchdog.sh",
           args=("install-timer",), timeout=60,
           needs=("setup-watchdog.sh", "watchdog-state/config")),
    # "stop" for scripts that have it; an older script ignores it and reads the menu answers
    Action("watchdog.stop", "Stop", "Stopping", "Stop finished", "setup-watchdog.sh",
           args=("stop",), stdin="3\n7\n", timeout=60,
           needs=("setup-watchdog.sh", "watchdog-state/config")),
    Action("watchdog.test", "Send test alert", "Sending", "Test alert sent", "setup-watchdog.sh",
           args=("test",), timeout=60,
           needs=("setup-watchdog.sh", "watchdog-state/config")),
    Action("watchdog.uninstall", "Uninstall phone alerts", "Uninstalling phone alerts", "Phone alerts uninstalled", "setup-watchdog.sh",
           args=("uninstall",), timeout=60,
           confirm="Stops the checks and removes the watchdog's timer, its restart alert, and everything it saved: "
                   "the topic, the event history and the daily stats. Your subscription in the ntfy app isn't touched; "
                   "unsubscribe there if you won't set it up again. Setting it up again is the script's Start, over SSH.",
           needs=("setup-watchdog.sh", "watchdog-state/config")),
]}


class BadAction(ValueError):
    pass


def build_update(backup: bool, channel: str | None) -> Action:
    """Update flow of setup-aiostreams.sh option 5, answered up front."""
    if not isinstance(backup, bool):
        raise BadAction("backup must be true or false")
    if channel not in (None, "latest", "nightly"):
        raise BadAction("channel must be latest or nightly")
    # Nightly can migrate AIOStreams' database past what stable understands; the backup is the way back.
    if channel == "nightly" and not backup:
        raise BadAction("Switching to nightly needs Back up first: that backup is the way back to stable.")
    answers = ["5", "1" if backup else "2"]
    if backup:
        answers.append("")   # Enter at "Continue now that you've read this..." after the backup
    if channel:
        # "Switch build channel?" y, choose, confirm y
        answers += ["y", "1" if channel == "latest" else "2", "y"]
    else:
        answers += ["N"]
    answers += ["N", "10"]  # VPN-off prompt absorber, then exit
    confirm = "Pull the latest AIOStreams image and recreate the container? "
    confirm += "Streams stop loading for a minute." if not channel else (
        f"This also switches the build channel to {channel}.")
    args = ("update",) + (("--backup",) if backup else ()) + (("--channel", channel) if channel else ())
    return Action("stack.update", "Update", "Updating", "Update finished", AIO,
                  args=args, stdin="\n".join(answers) + "\n", timeout=1200, needs=(AIO,),
                  confirm=confirm)


def build_meta_update(backup: bool) -> Action:
    """AIOMetadata to its newest release: the script's question-free update-aiometadata,
    which puts the previous release back by itself if the new one doesn't start."""
    if not isinstance(backup, bool):
        raise BadAction("backup must be true or false")
    return Action("aiometadata.update", "Update", "Updating", "Update finished", "setup-aiometadata.sh",
                  args=("update-aiometadata",) + (("--backup",) if backup else ()), timeout=1200,
                  needs=("setup-aiometadata.sh", "aiometadata-state/docker-compose.yml"),
                  confirm="Update AIOMetadata to its newest release? Its catalogs stop loading for a minute or so.")


def build_manager_update(backup: bool) -> Action:
    """AIOManager to its newest release, as AIOMetadata's: update-aiomanager puts the
    previous release back by itself if the new one doesn't start."""
    if not isinstance(backup, bool):
        raise BadAction("backup must be true or false")
    return Action("aiomanager.update", "Update", "Updating", "Update finished", "setup-aiomanager.sh",
                  args=("update-aiomanager",) + (("--backup",) if backup else ()), timeout=1200,
                  needs=("setup-aiomanager.sh", "aiomanager-state/docker-compose.yml"),
                  confirm="Update AIOManager to its newest release? Its site is offline for a minute or so.")


def build_mediaflow_update(backup: bool) -> Action:
    """MediaFlow Proxy Light to its newest release, as the others: update-mediaflow puts
    the previous release back by itself if the new one doesn't answer. On a setup from
    before pinning it pins to the newest."""
    if not isinstance(backup, bool):
        raise BadAction("backup must be true or false")
    return Action("mediaflow.update", "Update", "Updating", "Update finished", "setup-mediaflow.sh",
                  args=("update-mediaflow",) + (("--backup",) if backup else ()), timeout=600,
                  needs=("setup-mediaflow.sh", "mediaflow-state/docker-compose.yml"), script_has="update-mediaflow",
                  confirm="Update MediaFlow to its newest release? Streams through it pause for a few seconds.")


def build_vpn_update(backup: bool) -> Action:
    """The newest gluetun v3: the script puts the earlier release back by itself if the
    new one doesn't connect. --backup only for scripts that know it (backup_has); older
    ones would ignore it and update without the backup."""
    if not isinstance(backup, bool):
        raise BadAction("backup must be true or false")
    return Action("vpn.update", "Update VPN", "Updating the VPN", "VPN update finished", "setup-vpn-gluetun.sh",
                  args=("update",) + (("--backup",) if backup else ()), timeout=900,
                  needs=("setup-vpn-gluetun.sh", "vpn-state/active"), backup_has="update [--backup]",
                  confirm="Pulls the newest gluetun v3 release. If there is one and the VPN is on, the stack restarts "
                          "and streams pause for up to a minute. Already on the newest, nothing restarts.")


def build_restore(path: str, without_vpn: bool = False) -> Action:
    """A same-server rollback to the backup at path, which the caller has
    matched against the backups actually on the server. --same-server runs
    the check first and refuses rather than asks. AIOS_FROM_PANEL tells it
    the panel is running it, so it leaves the panel running; AIOS_UI_TERMINAL
    says the same to scripts from before panel 1.59.0 (drop it in 2027)."""
    return Action("stack.restore", "Restore", "Restoring", "Restore finished", AIO,
                  args=("restore", "--same-server") + (("--without-vpn",) if without_vpn else ()) + (path,),
                  timeout=1800, needs=(AIO,),
                  env=("AIOS_FROM_PANEL=1", "AIOS_UI_TERMINAL=1"))


def build_use_address(ip) -> Action:
    """Points the VPN config in use at another of its server's addresses (the
    script re-checks it's an IPv4 address and that the config's endpoint is a
    name). The address list on the VPN page is the confirmation, so no modal."""
    try:
        addr = ipaddress.IPv4Address(str(ip))
    except ValueError:
        raise BadAction("Pick one of the listed addresses.")
    return Action("vpn.use", "Change server", "Switching server", "Server switched", "setup-vpn-gluetun.sh",
                  args=("use-address", str(addr)), timeout=420,
                  needs=("setup-vpn-gluetun.sh", "vpn-state/active", "vpn-state/endpoint-host"))


def build_route(service, on) -> Action:
    """Sends one add-on through the VPN, or back to this server's own address.
    The VPN page's switch asks first, so no modal here."""
    if service not in ROUTABLE:
        raise BadAction("That can't go through the VPN.")
    word = "on" if on is True else "off"
    return Action("vpn.route", "Through the VPN", "Moving it", "Done", "setup-vpn-gluetun.sh",
                  args=("route", service, word), timeout=180, needs=("setup-vpn-gluetun.sh", "vpn-state/active"))


def build_use_config(ip, on: bool = False) -> Action:
    """Switches to the config the VPN page checked and staged in vpn-state,
    at the server address picked (IPv4 only); the script keeps the old one."""
    try:
        addr = ipaddress.IPv4Address(str(ip))
    except ValueError:
        raise BadAction("Pick one of the listed addresses.")
    return Action("vpn.config", "Change config", "Changing the VPN config", "VPN config changed", "setup-vpn-gluetun.sh",
                  args=("use-config", str(addr), *(("on",) if on is True else ())), timeout=420,
                  needs=("setup-vpn-gluetun.sh", "vpn-state/active"))


def build_delete_config(path: str) -> Action:
    """Deletes one config from the VPN page's list. main.py has matched the
    path against the list just made, and the script checks it again."""
    return Action("vpn.delete", "Delete this config", "Deleting a VPN config", "VPN config deleted", "setup-vpn-gluetun.sh",
                  args=("delete-config", path), timeout=60, needs=("setup-vpn-gluetun.sh", "vpn-state/active"))


def build_use_file(path: str, ip, on: bool = False) -> Action:
    """Switches to a listed config not in use (a .conf file, the previous config,
    an earlier paste) at the address picked; like Change config."""
    try:
        addr = ipaddress.IPv4Address(str(ip))
    except ValueError:
        raise BadAction("Pick one of the listed addresses.")
    return Action("vpn.file", "Use this config", "Changing the VPN config", "VPN config changed", "setup-vpn-gluetun.sh",
                  args=("use-file", path, str(addr), *(("on",) if on is True else ())), timeout=420, needs=("setup-vpn-gluetun.sh", "vpn-state/active"))


def build_vpn_uninstall(remove_image: bool, delete_confs: bool) -> Action:
    """Uninstall VPN layer (the script's option 7), its two questions answered up front.
    main.py also wants "uninstall" typed, like the restore's "restore"."""
    opts = (("remove-image",) if remove_image is True else ()) + (("delete-confs",) if delete_confs is True else ())
    return Action("vpn.uninstall", "Uninstall VPN", "Uninstalling the VPN", "VPN uninstalled", "setup-vpn-gluetun.sh",
                  args=("uninstall", *opts), timeout=600, needs=("setup-vpn-gluetun.sh", "vpn-state/active"))


# The Add-ons page's Uninstall for the add-ons in Docker: each script's question-free
# "uninstall", with "remove-image" where it has images of its own. main.py also
# wants "uninstall" typed, like the VPN's.
ADDON_UNINSTALL = {
    "aiometadata": ("AIOMetadata", "setup-aiometadata.sh", "aiometadata-state/config", True),
    "aiomanager": ("AIOManager", "setup-aiomanager.sh", "aiomanager-state/config", True),
    "mediaflow": ("MediaFlow", "setup-mediaflow.sh", "mediaflow-state/config", True),
}


def build_addon_uninstall(addon: str, remove_image: bool) -> Action:
    name, script, conf, images = ADDON_UNINSTALL[addon]
    opts = ("remove-image",) if images and remove_image is True else ()
    return Action(f"{addon}.uninstall", f"Uninstall {name}", f"Uninstalling {name}", f"{name[0].upper()}{name[1:]} uninstalled",
                  script, args=("uninstall", *opts), timeout=300, needs=(script, conf))


# ntfy topics: letters, digits, - and _; at least 12 so it stays private (the script checks the same)
TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{12,64}$")


def build_set_topic(topic) -> Action:
    """Phone alerts' Change topic: the script's set-topic, then a test alert to the
    new topic. The topic goes in on stdin, so it's never in a command line, the
    panel's Activity or its history."""
    topic = str(topic or "").strip()
    if not TOPIC_RE.match(topic):
        raise BadAction("Use 12 to 64 letters, numbers, - and _ for the topic.")
    return Action("watchdog.topic", "Change alert topic", "Changing the alert topic", "Alert topic changed", "setup-watchdog.sh",
                  args=("set-topic",), stdin=topic + "\n", timeout=60,
                  needs=("setup-watchdog.sh", "watchdog-state/config"))


# Each add-on script's state folder: while it's there, the add-on is set up and its script stays
ADDON_STATE = {"vpn": "vpn-state", "mediaflow": "mediaflow-state", "watchdog": "watchdog-state",
               "aiometadata": "aiometadata-state", "aiomanager": "aiomanager-state"}


# Start, Restart and Update ask before going on with the VPN set up but switched off, which
# a panel job can't answer; the panel asks in its own dialog and sends without_vpn instead.
WITHOUT_VPN = ("stack.start", "stack.restart", "stack.update")


def resolve(action_id: str, params: dict | None = None) -> Action:
    act = _resolve(action_id, params or {})
    if action_id in WITHOUT_VPN and (params or {}).get("without_vpn") is True:
        act = replace(act, env=act.env + ("AIOS_ALLOW_DIRECT=1",))
    return act


def _resolve(action_id: str, params: dict) -> Action:
    if action_id == "stack.update":
        return build_update(params.get("backup", True), params.get("channel"))
    if action_id == "aiometadata.update":
        return build_meta_update(params.get("backup", True))
    if action_id == "aiomanager.update":
        return build_manager_update(params.get("backup", True))
    if action_id == "mediaflow.update":
        return build_mediaflow_update(params.get("backup", True))
    if action_id == "vpn.update":
        return build_vpn_update(params.get("backup", False))
    if action_id == "vpn.use":
        return build_use_address(params.get("ip"))
    if action_id == "vpn.route":
        return build_route(params.get("service"), params.get("on"))
    if action_id == "vpn.uninstall":
        return build_vpn_uninstall(params.get("remove_image") is True, params.get("delete_confs") is True)
    if action_id == "watchdog.topic":
        return build_set_topic(params.get("topic"))
    if action_id.endswith(".uninstall") and action_id.split(".")[0] in ADDON_UNINSTALL:
        return build_addon_uninstall(action_id.split(".")[0], params.get("remove_image") is True)
    if action_id == "vpn.config":
        return build_use_config(params.get("ip"), params.get("on") is True)
    act = _STATIC.get(action_id)
    if act is None:
        raise BadAction("unknown action")
    return act


def catalog() -> list[Action]:
    return list(_STATIC.values()) + [build_update(True, None), build_meta_update(True), build_manager_update(True), build_mediaflow_update(True), build_vpn_update(False), build_use_address("192.0.2.1"), build_use_config("192.0.2.1"),
                                     build_delete_config("/"), build_use_file("/", "192.0.2.1"), build_vpn_uninstall(False, False),
                                     build_set_topic("aios-example-topic"), build_route("mediaflow", True)] + [build_addon_uninstall(a, False) for a in ADDON_UNINSTALL]


# The stack's scripts, in the order the Scripts tab lists them. Only the first
# is always there; the others are downloaded on their own, so the panel checks.
# setup-backup.sh isn't listed: the AIOStreams menu runs it (options 7 and 8)
# and the Scripts tab updates it together with setup-aiostreams.sh.
SCRIPTS = [
    ("aiostreams", "AIOStreams", "setup-aiostreams.sh"),
    ("aiometadata", "AIOMetadata", "setup-aiometadata.sh"),
    ("aiomanager", "AIOManager", "setup-aiomanager.sh"),
    ("watchdog", "Phone alerts", "setup-watchdog.sh"),
    ("vpn", "VPN (Gluetun)", "setup-vpn-gluetun.sh"),
    ("mediaflow", "MediaFlow", "setup-mediaflow.sh"),   # short, so the Scripts row has room for its badge
]

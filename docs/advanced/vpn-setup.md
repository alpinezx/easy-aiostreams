# VPN Setup (optional: server-side WireGuard via gluetun)

> In a hurry? [Basic guide](../basic/vpn-setup.md) covers the same steps with no deep explanations.

## What this is for

The [Proxy Setup](./proxy-setup.md) guide covers routing debrid traffic
through your VPS to dodge ISP blocking. This guide covers a different
layer: what to do if your **VPS's own IP** gets blocked, by a scraper,
by a debrid provider, or by several things at once.

If it's specifically **one scraper or addon** that's blocked (Torrentio
returning nothing, a 403 in the logs, etc.), try
[Addon Proxy Setup](./addon-proxy-setup.md) first: it's free, takes a few
minutes, and fixes just that addon without touching anything else about
your setup. This VPN layer is the broader tool: instead of routing one
addon's traffic, it puts *everything* AIOStreams does behind a VPN tunnel
at once: every scraper, every debrid API call, all of it, unconditionally.
That's more than most single-blocked-scraper situations actually need, but
it's the right call if multiple things are getting blocked at once, or
you'd rather route everything through a VPN by default instead of managing
proxy rules addon-by-addon.

`setup-vpn-gluetun.sh` adds this VPN tunnel that only the
AIOStreams container uses. Flip it on, and AIOStreams' outbound traffic (to
TorBox, scrapers, etc.) exits through a WireGuard VPN server instead of
your VPS's own IP. Flip it off, and it goes back to exiting through your
VPS directly.

> ⚠️ **Two things worth knowing before you set this up:**
>
> 1. **The proxy and the VPN protect different traffic.** AIOStreams'
>    own outbound calls (scraper searches, debrid API calls, metadata
>    lookups) always exit through your VPS, and therefore through this VPN
>    once it's on, regardless of whether the [proxy](./proxy-setup.md) is
>    enabled. The proxy is a separate, additional layer that only matters
>    for the final video-data hop to your playback device: turn it on too
>    if you also want your debrid provider to see the VPN's IP rather than
>    your VPS's during actual playback.
> 2. **Proxied video data uses real bandwidth**, on both ends now: your
>    VPS's own allowance, and potentially your VPN provider's too if they
>    cap data (many don't, but check). This was already true with the
>    proxy alone; adding the VPN tunnel doesn't change the *amount* of data,
>    just where it counts against.

> [!NOTE]
> This is an unblocking layer, not an anonymity layer: see
> [Anonymity, if that's actually your goal](#anonymity-if-thats-actually-your-goal)
> below if you're after the stricter goal of your debrid provider never
> seeing your real IP at all.

**Can't lock you out:** SSH, Caddy, and everything else stay on your VPS's normal network. Only the AIOStreams container's traffic is affected. See [How it works](#how-it-works) for the full picture.

---

## Prerequisites

- This project's main setup already run (`setup-aiostreams.sh`): you need
  a working AIOStreams install first.
- A VPN provider that supports **WireGuard**, with a way to export a
  `.conf` config file (most major providers support this: check their
  site or app for an "advanced," "manual setup," or "WireGuard" section).
- That `.conf` file on your computer. You paste its contents into the script,
  or upload it if you prefer (see
  [Giving the script your config](#giving-the-script-your-config)).

---

## Getting a WireGuard config from your VPN provider

Steps vary by provider, but you're looking for a **WireGuard configuration
file** (not their regular desktop app installer). Most providers offer this
under an "advanced," "manual setup," or "router setup" section of their
site or app, often letting you generate one for a specific server/location.

⚠️ **Test the file works before uploading it to the VPS.** Import it into
any WireGuard-compatible client on your desktop first (the official
WireGuard app, or a third-party client) and confirm it connects. This
confirms the file itself is valid before we involve Docker at all: if
something's wrong, it's much easier to diagnose on a desktop client than
inside a container.

If you test it locally, **disconnect it on your desktop before running it on
the VPS**: using the identical key from two places at once can cause the
provider to disconnect one side.

---

## Endpoint names and IPs

Open your `.conf` file and look at the `Endpoint =` line under `[Peer]`. It's
either an IP:
```
Endpoint = 212.15.80.116:51820
```
or a name:
```
Endpoint = new-york.us.wg.someprovider.net:51820
```

gluetun's custom-provider mode only accepts an IP here (a known gluetun
limitation, not a bug in this script). You don't have to look it up yourself:
when the endpoint is a name, the script does it.

1. It asks Cloudflare, Google, AdGuard and NextDNS over HTTPS (three times
   each), plus the server's own resolver. Many providers hand out a different
   address on every lookup, so this collects a spread of their servers.
2. It pings up to 8 of those addresses at once, from the server, and lists
   them fastest first:
   ```
     1) 203.0.113.16     0.9 ms  (recommended)
     2) 203.0.113.151    0.9 ms
     3) 203.0.113.230    1.9 ms
   ```
   Press **Enter** for the recommended one, or type a number. Some providers
   don't answer pings; those show "no reply", go last, and can still be picked.
3. It uses that IP with the port from your file. The `.conf` file itself isn't
   changed, and the name is remembered in `vpn-state/endpoint-host`.

Asking from the server gets the addresses meant for the server's location,
which suit it better than a DNS checking website's answers.

A name like this points at several servers, and they change over time. If
the one you picked becomes slow, flaky or blocked, run **Reconfigure** and
choose **3) Keep the current config, just pick a different server address**:
it looks the name up again, marks the address in use now, and lets you pick
another. Server-specific names and plain IPs don't need this.

---

## Giving the script your config

The script asks how you'd like to give it the config:

- **Paste it** (the default, just press Enter). Open the `.conf` file on your
  computer in a text editor, copy everything, paste it into the SSH window,
  then press **Enter** and **Ctrl+D**. Nothing shows on screen while you
  paste, since it holds your private key. The script checks it's a WireGuard
  config (`[Interface]`, `[Peer]`, `PrivateKey`, `Endpoint`) and saves it as
  `vpn-state/wireguard.conf`, readable only by root. The one before is kept
  as `wireguard.conf.prev`.
- **Use a file already on the server.** Upload the `.conf` file with any
  SFTP app (Termius, FileZilla, WinSCP) into your home folder:
  `/root/myvpn.conf` if you log in as root, or `/home/your_user/myvpn.conf`
  if you log in as yourself and use `sudo`. The script finds `.conf` files in
  both places, or you can type a path.

---

## Installing the script

Download it into your AIOStreams install folder (`/opt/aiostreams`) and run it:

```bash
sudo curl -fsSL https://raw.githubusercontent.com/alpinezx/easy-aiostreams/refs/heads/main/scripts/others/setup-vpn-gluetun.sh -o /opt/aiostreams/setup-vpn-gluetun.sh
sudo bash /opt/aiostreams/setup-vpn-gluetun.sh
```

## First-time setup

The first run detects it hasn't been configured yet and walks you through
setup automatically:

1. Reads your existing domain/login straight out of your current
   `docker-compose.yml`: nothing to re-enter.
2. Asks for your config (paste it, or point at a file), and if its endpoint
   is a name, lets you pick an address.
3. Backs up your current config.
4. Builds both a "direct" and a "VPN" version of your stack, and switches
   you into VPN mode.
5. Waits for the tunnel to connect and shows you gluetun's detected exit IP.

If the tunnel doesn't confirm within the wait period, the script tells you
exactly which log command to check and which commands would roll you back.

## Day-to-day usage

Run the script again any time and you'll get a menu instead of the setup
flow:

```bash
sudo bash /opt/aiostreams/setup-vpn-gluetun.sh
```

```
1) Status
2) Turn VPN ON
3) Turn VPN OFF
4) Reconfigure VPN (server or config)
5) Update gluetun
6) Force cleanup (if a switch got stuck)
7) Uninstall VPN layer
8) MediaFlow through the VPN: on/off (only with MediaFlow set up)
9) Exit
```

- **Status**: shows current mode, container health, and (in VPN mode)
  gluetun's live exit IP. It also cross-checks that the live config still
  matches the mode it claims to be in, and warns you with instructions if
  something else has rewritten it (see
  [Changing your domain or login later](#changing-your-domain-or-login-later)).
- **Turn VPN ON / OFF**: instantly swaps between your two saved configs and
  restarts the stack (a few seconds of downtime either way). Switching modes
  fully removes whatever the other mode was running: nothing is left idling
  in the background.
- **Reconfigure**: switch to a different config (for example a different
  country or server) without redoing the whole setup. Paste it or point at a
  file, pick an address, and with the VPN on, it offers to use it straight
  away (a stack restart). When the current config's endpoint is a name, a
  third choice keeps the config and just picks a different server address.
- **Update gluetun**: pulls the newest gluetun v3 release (the `v3` tag,
  gluetun's stable line, never `latest`). In VPN mode, if a new image came
  down, it then safely restarts the stack so it takes effect; already on the
  newest, nothing restarts. The release in use is kept under a spare tag
  (`qmcgaw/gluetun:aios-previous`) until the new one has connected. If the
  new one doesn't connect, the earlier one is put back and the stack restarts
  on it; once the new one works, the earlier image is deleted. A backup
  couldn't do this: images aren't in backups, and `v3` would fetch the same
  release again. In direct mode nothing restarts: the fresh image simply
  gets used next time you turn the VPN on. This is the only thing that
  updates gluetun: the main script's **Update** leaves it alone. `update
  --backup` makes a backup first (the panel's **Back up first**).
- **Force cleanup**: a recovery tool, **not** routine maintenance. Only
  reach for it if a mode switch got interrupted (Ctrl+C, dropped SSH,
  reboot mid-switch) and containers look stuck or mismatched. It removes
  any stray containers by name so a normal toggle can bring things back
  cleanly. If everything is behaving, you should never need it.
- **Uninstall VPN layer**: removes gluetun and its saved state entirely,
  switching back to a plain AIOStreams + Caddy stack first if VPN mode is
  currently on. Along the way it offers to also remove the gluetun Docker
  image and, if you used a file you uploaded, to delete it (both are
  optional, but the `.conf` file holds your private key in plain text, so
  deleting it once you're done is worth doing). A pasted config is removed
  with the saved state. AIOStreams and Caddy themselves are
  untouched; running the script again afterward starts first-time VPN
  setup from scratch.

The same switch works without the menu: `sudo bash
/opt/aiostreams/setup-vpn-gluetun.sh on` or `off`. They're the same steps as
options 2 and 3; `off` keeps AIOStreams live through the switch (the menu's
"Continue anyway"). Both do nothing when the VPN is already that way, and
neither sets the VPN up for the first time. The control panel's VPN page
and its Overview card run these.

The panel's other VPN buttons use more commands, also without questions
and only once the VPN is set up: `update` (option 5), `addresses [name]`
(lists the current config's server addresses, or a name's, fastest first,
one per line: the address, its ping in ms or `-`, then `in-use` and
`recommended` where they apply), `use-address <ip>` (option 4's choice 3:
points the current config at that address, and uses it straight away when
the VPN is on), `use-config <ip>` (switches to a config the panel saved as
`vpn-state/upload.conf`, keeping the one in use in `vpn-state/previous/`),
`revert-config` (puts that one back at its old address), `forget-config` (deletes it instead),
`list-configs` (every WireGuard config on the server, one per line:
`kind|path|endpoint|in-use`), `use-file <path> <ip>` (switches to any
listed config not in use, copying it into `vpn-state`) and `delete-config <path>`
(deletes a listed config that isn't in use; with the VPN off, also the one
it would use, which leaves no config saved), and `uninstall [remove-image]
[delete-confs]` (option 7 without its questions; `delete-confs` deletes
the `.conf` files `list-configs` finds in `/root` and the login user's
home). With no config saved, **Turn
VPN ON** asks for one first, the same way Reconfigure does.

The menu's **4) Reconfigure VPN** offers two of these too: **Go back to the
previous config** runs `use-file` on `vpn-state/previous/wireguard.conf` at
its saved address, as the panel's **Use** on Previous config does, so the
config you leave becomes the previous one and you can swap back again.
**Delete configs kept on this server** numbers what `list-configs` finds
and deletes the one you pick with `delete-config`.

---

## After a reboot

Nothing to do: **whatever mode you were in before the reboot comes back
automatically**, in both directions. In VPN mode, all three containers
(gluetun included) restart on their own and AIOStreams reconnects through
the tunnel. In direct mode, the gluetun container doesn't exist at all (the
toggle removes it entirely, rather than just stopping it), so a reboot can
never accidentally resurrect the VPN: only AIOStreams and Caddy come back.

One rare edge case: on a slow boot in VPN mode, AIOStreams can occasionally
come up before the tunnel is fully ready and get stuck. If your site isn't
responding a minute or two after a reboot, just run the script, check
**Status**, or do a quick **Turn VPN ON**: the toggle recreates everything
in the right order and fixes it every time.

---

## Changing your domain or login later

If you ever change your domain or login using the **main** script's
Reconfigure option (`setup-aiostreams.sh`, option 6), be aware it rewrites
`docker-compose.yml` in the plain no-VPN layout: it doesn't know about the
VPN layer's saved configs.

> ⚠️ **After any main-script Reconfigure, run this script and choose
> option 4 (Reconfigure VPN)**, then toggle to whichever mode you want.
> That refreshes the VPN layer's saved configs with your new domain/login.
> If you forget, nothing breaks silently: the **Status** option detects the
> mismatch and tells you exactly this, and it also catches the subtler case
> where the saved configs have merely gone stale.

---

## Verifying it's actually working

The quickest check: run the script and choose **Status**, which prints
gluetun's exit IP directly. For the full side-by-side comparison against
your VPS's own IP:

From the VPS terminal:

```bash
# Your VPS's own IP: should NOT change, ever, regardless of VPN mode
curl ifconfig.me
echo

# The AIOStreams/gluetun container's IP: changes based on VPN mode
docker exec gluetun wget -qO- ifconfig.me/ip
echo
```

The `echo` after each command just forces a clean newline before the next
prompt. Without it, the IP and your next shell prompt can print on the same
line and look like the terminal is stuck when it isn't: the command has
actually already finished.

In VPN mode, these two should be different. In direct mode, they'll match
(since without the tunnel, the container just uses the VPS's own IP).

Then confirm end to end: load `https://yourdomain`, log in, and try a stream
that previously needed a client-side VPN to work, with any VPN on your
playback device turned off.

---

## Confirming DNS is actually encrypted (not just the tunnel)

The IP check above proves your *traffic* exits through the VPN. It doesn't
prove your *DNS lookups* are encrypted on the way out, and this is the part
that trips people up, because gluetun's own startup log looks alarming even
when everything is fine.

**As of this version of the script, you don't need to check this by hand.**
Every time you turn VPN mode on, and every time you run **Status**, the
script itself checks for a live connection on port 853 and prints one of:

```
DNS: encrypted (live connection on :853/DoT)
```
or a warning if it isn't. Everything below is what that check is doing
under the hood, and how to run it yourself if you ever want to double-check
independently of the script.

### The log line that looks like a leak but isn't

Every time gluetun boots, you'll see something like this near the top of
`sudo docker compose logs gluetun`:

```
INFO [dns] using plaintext DNS at address 1.1.1.1
```

That reads like DNS-over-TLS (DoT) isn't working. It's not. This is a
one-time bootstrap step: gluetun needs to resolve a couple of its own
hostnames (to download its ad/malware block lists) before its internal DoT
resolver has finished starting up, so that first lookup happens in plain
UDP by necessity. Right after it you should see gluetun finish setting up
its own resolver:

```
INFO [dns] downloading hostnames and IP block lists
INFO [dns] DNS server listening on [::]:53
```

Once that's up, every DNS query AIOStreams actually makes goes through
gluetun's resolver and out over DoT. The early "plaintext" line is
startup housekeeping, not a description of your ongoing traffic. It shows
up on essentially every gluetun install, VPN provider, and version, this
isn't specific to this project's setup.

### The one command that actually proves it

Logs describe what gluetun *says* it's doing. To confirm what's actually
happening on the wire, check for live connections to port `853`, the
standard DNS-over-TLS port:

```bash
docker exec gluetun sh -c "apk add --no-cache iproute2 2>/dev/null; ss -tn | grep ':853'"
```

**Encrypted (what you want to see):**
```
ESTAB  0  0  10.5.0.2:42600  1.0.0.1:853
ESTAB  0  0  10.5.0.2:39334  9.9.9.9:853
```
At least one `ESTAB` line ending in `:853`, connecting to a known DNS
provider IP. That's the actual proof: port 853 is the TLS-encrypted DNS
port, so a live connection there means queries are leaving encrypted.

**Plaintext leak (worth investigating):**
```
ESTAB  0  0  10.5.0.2:51234  1.1.1.1:53
```
Port `53` instead of `853` going out to an external IP means DNS is
genuinely leaving unencrypted. This is the case to actually chase down,
not the log line above.

If the command shows nothing on `:853` at all, not even an attempted
connection, the WireGuard tunnel itself may be down rather than DNS being
misconfigured specifically. Check `sudo docker compose logs gluetun --tail=30`
for repeated `[wireguard] Connecting to ...` lines or `i/o timeout`
errors, which point at the handshake, not DNS.

`iproute2` (which provides `ss`) isn't in the gluetun image by default and
doesn't persist across container recreates, so the `apk add` in the
command above reinstalls it each time. That's expected and only takes a
second.

### Known DoT provider IPs

| Provider | IPs |
|---|---|
| Cloudflare | `1.1.1.1`, `1.0.0.1` |
| Quad9 | `9.9.9.9`, `149.112.112.112` |

These should match whatever `DNS_UPSTREAM_RESOLVERS` is set to in
gluetun's config (this script sets Cloudflare and Quad9). If `ss` shows a connection to an
IP that isn't one of your configured providers, that's worth a second
look too.

> [!NOTE]
> Don't check `docker exec gluetun cat /etc/unbound/unbound.conf` looking
> for the DNS config directly. Gluetun v3.40 and later replaced Unbound
> with its own internal Go-based resolver, so that file no longer exists.
> The `ss` check above works regardless of which resolver version you're
> on.

---

## Proving the kill switch actually blocks traffic

The IP comparison above confirms the tunnel is up *right now*. It doesn't
confirm what happens if it ever goes *down*, and that's the scenario that
actually matters, since a VPN that silently falls back to your VPS's real
IP the moment it drops is arguably worse than no VPN layer at all (it looks
protected when it isn't).

The only way to actually know is to break it on purpose and watch what
happens:

```bash
docker stop gluetun
```

Since AIOStreams shares gluetun's network namespace
(`network_mode: "service:gluetun"`), this doesn't just kill the tunnel: it
removes AIOStreams' only network path entirely. Try loading
`https://yourdomain` or playing a stream:

- **A Caddy 502 Bad Gateway**, or the stream simply failing to load: this
  is the kill switch working. Caddy tried to reach the aiostreams/gluetun
  bubble and found nothing there. No partial success, no fallback to your
  VPS's real IP.
- **The site or stream keeps working anyway**: this would mean something
  is bypassing the VPN layer entirely, and is worth investigating
  immediately (double-check `sudo docker compose ps` shows the `aiostreams`
  service really is using gluetun's network, and that you're testing while
  VPN mode is genuinely active: see Status above).

The logic here matters as much as the result: if killing the tunnel breaks
playback, that's proof playback was *actually* routed through the tunnel
under normal conditions: not just that the kill switch works in
isolation. A silent leak the whole time would mean stopping gluetun changes
nothing.

Restore properly afterward (**not** a plain `docker start gluetun`):
```bash
sudo bash /opt/aiostreams/setup-vpn-gluetun.sh
```
Choose **2) Turn VPN ON**. This does a full teardown/recreate and verifies
all three containers actually come back running, rather than trusting a
lone container restart to leave things in a consistent state.

What this test covers: stopping gluetun entirely tests the strongest guarantee. It doesn't exercise gluetun's internal iptables kill switch (for a WireGuard tunnel dropping while the container stays up), but that's harder to trigger cleanly. The practical question most people care about ("can a dead tunnel leak my real IP") is already answered by stopping the whole container.

**Want this checked automatically instead of by hand?** See
[Watchdog Alerts](./watchdog.md): a separate script that polls gluetun's
health every couple of minutes and pushes a phone notification if it ever
goes down for real, so you find out immediately rather than the next time
you happen to test it.

---

## Anonymity, if that's actually your goal
<a id="anonymity-if-thats-actually-your-goal"></a>

Everything above is about **unblocking**: getting your VPS's own IP off scrapers' and debrid providers' block lists. If what you actually want is for your debrid provider to never see your real IP at all, that's a stricter, different goal, and this VPN layer alone doesn't achieve it.

It hides your VPS's IP going forward. It does not retroactively hide an account that's ever connected from somewhere else, and it isn't a one-time setup: it needs to hold on *every* connection to that account, forever:

- **Opening the debrid provider's app or website directly** on your phone, laptop, or any device that isn't going through this VPS uses your real residential IP.
- **Logging into the account from anywhere not behind a VPN** (mobile data, a friend's house, a work laptop) does the same.

Either one, even once, puts your real IP on that provider's logs against that account, permanently: nothing here can undo it afterward. For the goal to actually hold, the account itself would need to be created and always used from behind a VPN from the very first login, ideally paid for in a way that doesn't tie back to you (e.g. Monero).

This VPN layer only closes one piece of that: it guarantees the VPS side never connects unprotected (see [the kill switch proof](#proving-the-kill-switch-actually-blocks-traffic) above). It's an ingredient, not the whole recipe: treat true anonymity as its own research topic, separate from this script.

---

## How it works

Two independent things are happening on your server, working separately:

- **The host** (SSH, Caddy, the firewall, the VPS itself): always on your
  VPS's normal IP. None of this setup ever touches it.
- **The AIOStreams container**: shares its network with the `gluetun`
  container (`network_mode: "service:gluetun"` in Docker terms). When VPN
  mode is on, this whole bubble's outbound traffic exits through gluetun's
  WireGuard tunnel. When it's off, this bubble just uses the VPS's own
  network like everything else.

Because SSH was never part of that bubble, toggling VPN mode on/off can
never affect your ability to access the server: worst case if something's
wrong with the tunnel is that AIOStreams itself stops responding, which you
fix by switching back to direct mode from the menu.

### Traffic flow, with Proxy + VPN both on

```
┌────────────┐        HTTPS         ┌───────────────────────────────┐
│  Playback  │ ───────────────────▶ │  Your VPS                     │
│  device    │ ◀─────────────────── │  ┌───────────┐  ┌───────────┐ │
│ (Stremio)  │   video data back     │  │  Caddy    │─▶│ AIOStreams│ │
└────────────┘                       │  └───────────┘  └─────┬─────┘ │
                                      │                       │       │
                                      │            shares network with│
                                      │                       ▼       │
                                      │                  ┌─────────┐  │
                                      │                  │ gluetun │  │
                                      │                  └────┬────┘  │
                                      └───────────────────────┼───────┘
                                                               │ WireGuard
                                                               ▼ tunnel
                                                      ┌──────────────────┐
                                                      │   VPN provider    │
                                                      │  (exit IP shown)  │
                                                      └─────────┬──────────┘
                                                                │
                                                                ▼
                                                      ┌──────────────────┐
                                                      │  Debrid provider  │
                                                      └──────────────────┘
```

**Who sees what:**

| Party                | Sees                                            | Does NOT see                          |
|-----------------------|--------------------------------------------------|----------------------------------------|
| Your ISP              | You connecting to your VPS domain (HTTPS)        | Anything past your VPS: debrid, VPN, etc. |
| Debrid provider       | The VPN provider's exit IP + your account        | Your VPS's IP, your home IP            |
| VPN provider          | Your VPS's IP connecting to the tunnel           | What's inside the tunnel (which service, which account: it's encrypted) |
| VPS provider          | Everything running on the box (it's their box)   | Nothing on the box                     |

Each hop only sees the party immediately adjacent to it: nobody in the
chain sees the full picture end-to-end (device → debrid account).

If the Proxy is off, delete the whole left/middle section of the diagram:
the playback device talks to the debrid provider directly, and neither your
VPS nor gluetun are involved in that traffic at all.

## Relationship to the Proxy setting

This VPN layer only affects traffic that already passes through your VPS.
If the [built-in AIOStreams proxy](./proxy-setup.md) is turned **off**,
playback devices connect to your debrid service directly, bypassing your
VPS (and therefore gluetun) entirely for that traffic. The proxy needs to
be on for VPN mode to have any effect on your actual stream playback.

> ⚠️ **Using [MediaFlow Proxy](./mediaflow-proxy.md) instead of the
> built-in proxy?** Everything above assumes the built-in proxy
> specifically. MediaFlow runs as its own separate container, so turning
> gluetun on does **not** pull its video traffic into the tunnel by itself.
> Video would still exit on your VPS's real IP, while everything else
> (scraping, metadata, debrid API calls) exits via the VPN, two different
> IPs for the same session. Send it through with its switch: see
> [Add-ons through the VPN](#add-ons-through-the-vpn). For the other
> options, see [MediaFlow Proxy: which setup actually matches your
> goal](./mediaflow-proxy.md#which-setup-actually-matches-your-goal).

### Add-ons through the VPN

AIOStreams always uses the VPN. MediaFlow can join it: option 8 in this
script's menu, the switch under **Through the VPN** on the control panel's
VPN page, or from the command line:

```bash
sudo bash /opt/aiostreams/setup-vpn-gluetun.sh route mediaflow on
sudo bash /opt/aiostreams/setup-vpn-gluetun.sh route mediaflow off
```

The other add-ons don't handle video or debrid, so a VPN gains them very
little and they have no switch.

- **Off by default.** Flipping it restarts gluetun, AIOStreams and MediaFlow,
  so streams pause for a few seconds.
- **Same address either way.** MediaFlow keeps its name, so Caddy and
  AIOStreams' settings don't change.
- **Kill switch.** On the VPN, MediaFlow stops if the tunnel drops, so
  nothing leaves from your server's own IP. Streams pause until it's back.
- **VPN off.** With the VPN turned off, MediaFlow uses your server's own
  IP, as AIOStreams does, and goes back through the VPN when it's turned on.

How it works: `vpn-state/routed` lists it, and
`docker-compose.override.yml`, which Compose reads by itself, opens its
port and gives gluetun its name while the VPN is on. Docker ties an
attached container to one gluetun, so a small service,
`aiostreams-vpn-routes`, watches for gluetun starting and re-attaches
whatever lost its network, whatever restarted gluetun. It runs while the
VPN is on, and looks after AIOStreams too, so a gluetun crash no longer
leaves your site down. Backups carry the switch, and a restore puts it back.

That said, this only applies to the final video-data hop to your playback
device. Every scraper addon call and debrid API call AIOStreams itself
makes (searching, resolving links, checking your account) always goes
through this VPN layer regardless of the Proxy setting, since the whole
AIOStreams container shares gluetun's network. For the full breakdown of
what's covered where, and the two viable ways to combine these two
settings, see [Proxy Setup: does the VPN layer cover addons and scrapers
too?](./proxy-setup.md#does-the-vpn-layer-cover-addons-and-scrapers-too-or-just-proxied-streams)

If you only need to fix one specific blocked scraper rather than route
everything, [Addon Proxy Setup](./addon-proxy-setup.md) is the lighter,
free alternative: see [Where this leaves the VPN
layer](./addon-proxy-setup.md#where-this-leaves-the-vpn-layer) for how the
two compare directly.

---

## Troubleshooting

*(Run these from `/opt/aiostreams`: `cd /opt/aiostreams` first if you're not already there.)*

**"Couldn't confirm the tunnel came up" / status shows unhealthy**
Check the raw logs: `sudo docker compose logs gluetun`. Look for connection
errors near the `[wireguard] Connecting to ...` line. A stale endpoint IP
is the most common cause: run **Reconfigure**, choose **3** and pick a
different address (see [Endpoint names and IPs](#endpoint-names-and-ips)).

**Orphan container warnings when switching modes**
Mode switches tear down the currently running stack *before* swapping
configs (with `--remove-orphans` on both the way down and the way back up),
so switching to direct mode fully removes gluetun rather than leaving it
idling in the background. If a switch ever gets interrupted partway
(Ctrl+C, dropped SSH, reboot mid-toggle) and containers look stuck or don't
match the current mode, use **Force cleanup** (option 6) from the menu,
then toggle to the mode you want.

**Rolling back entirely**
Choose option 3 (Turn VPN OFF) from the menu: this returns you to a plain
AIOStreams + Caddy stack, identical to before this script ever ran.

---

## Knowing if the tunnel goes down without checking manually

Everything above covers confirming the VPN is working *right now*. If you'd
rather get a phone notification the moment it isn't, rather than finding
out when a stream fails to load, see
[Watchdog Alerts](./watchdog.md), a separate bolt-on script that polls
gluetun's health and pings you via [ntfy.sh](https://ntfy.sh) on both the
way down and the way back up.

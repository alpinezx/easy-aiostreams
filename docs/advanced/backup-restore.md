# Backup & Restore (same-server restore or server migration)

> In a hurry? [Basic guide](../basic/backup-restore.md) covers the same steps with no deep explanations.

> ⚠️ **Treat the backup file like a password.** It contains your
> `SECRET_KEY`, every login on the box, and (if present) your WireGuard
> private key. Store it encrypted, never share it, and delete old copies you
> no longer need: on both the server and wherever you copy it to.

## What this is for

Most of the time, this isn't about moving servers at all: it's a safety
net for the server you're already on: a tarball you take before an update
or a config change, in case you want to roll back. `setup-aiostreams.sh`
has a built-in **Backup** and **Restore** pair that covers that in two
commands, and the exact same tarball also happens to be everything needed
to move to a new VPS (a provider switch, a resize that needs a rebuild, or
just replacing an aging box) with your domain, login, `SECRET_KEY`, and
every stored user config coming back exactly as they were. Nothing to
recreate, no Stremio manifest URLs to reissue, whichever reason you're
using it for.

## Where backup and restore live

Backup and restore have their own script, `setup-backup.sh`, next to the
others in `/opt/aiostreams`. You don't need to download it yourself:
`setup-aiostreams.sh backup`, `setup-aiostreams.sh restore <file>` and menu
options 7 and 8 hand over to it, and fetch it from GitHub the first time if
it isn't there yet. You can also run it directly:

```bash
sudo bash /opt/aiostreams/setup-backup.sh                  # menu
sudo bash /opt/aiostreams/setup-backup.sh backup
sudo bash /opt/aiostreams/setup-backup.sh restore aiostreams-backup-YYYYMMDD-HHMMSS.tar.gz
sudo bash /opt/aiostreams/setup-backup.sh schedule        # scheduled backups, below
sudo bash /opt/aiostreams/setup-backup.sh list            # every backup here, newest first
sudo bash /opt/aiostreams/setup-backup.sh keep aiostreams-backup-YYYYMMDD-HHMMSS.tar.gz   # or unkeep
```

`list` covers `/root`, the install folder and each user's home, marking
scheduled backups and kept ones. `keep` is the control panel's **Lock**: it
writes the same list, `ui-state/backup-meta.json`, leaving any note the panel
holds alone, so a backup kept over SSH shows as Locked in the panel and the
other way round. Scheduled backups never remove a kept one. The menu's
**4) List backups, and keep one for good** does both by number.

A restore puts the newest copies of both scripts you have into the restored
folder, so restoring an older backup never leaves you on older scripts. The
control panel works the same way on a same-server restore: when the server's
panel is newer than the backup's, its files stay, and only its settings and
login come from the backup. Backups
made before `setup-backup.sh` existed (but after the move to `/opt`) restore the
same way.

## What's included in a backup

- Both compose files (`docker-compose.yml`): these hold your `SECRET_KEY`
  and login
- `Caddyfile` and any drop-in site configs (`caddy.d/`)
- AIOStreams' own data directory (`./data`): every stored user config
- `vpn-state/`, if you ever set up the [VPN layer](./vpn-setup.md): this
  contains your WireGuard **private key**
- `watchdog-state/`, if you ever set up [Watchdog Alerts](./watchdog.md) . 
  this contains your ntfy topic name
- `backup-schedule`, if [scheduled backups](#scheduled-backups) are on
- `restart-schedule`, if Maintenance's scheduled reboot is on
- `auto-updates`, if Maintenance's automatic updates for Caddy and the tunnel are on
- AIOMetadata's `aiometadata-state/` (settings, database, a note of whether it was running), without the lookup files it downloads again by itself; Redis is only a cache and isn't included. See the [AIOMetadata guide](./aiometadata.md#backups)
- AIOManager's `aiomanager-state/` (settings, database with every login, `server_secret.key`, a note of whether it was running). See the [AIOManager guide](./aiomanager.md#backups)
- Every install script (`setup-aiostreams.sh`, `setup-backup.sh`, `setup-maintenance.sh`, `setup-vpn-gluetun.sh`, `setup-watchdog.sh`, `setup-mediaflow.sh`, `setup-aiometadata.sh`, `setup-aiomanager.sh`): any `.sh` file in `/opt/aiostreams` is included automatically, which is why all install commands download there first

**Not included:** Caddy's HTTPS certificates. They're in Docker volumes, and Caddy re-issues them automatically once DNS resolves on the new server. No point bundling them.

## Creating a backup

From the management menu (existing install detected):

```
7) Backup
```

Or non-interactively, without going through the menu at all:

```bash
sudo bash /opt/aiostreams/setup-aiostreams.sh backup
```

While the tarball is written (a few seconds), AIOStreams is paused so its
database is copied in one piece rather than caught mid-write, and so are
AIOMetadata and AIOManager if they're running. They're frozen, not stopped:
nothing restarts, and they carry on as soon as the copy is done. If one was
stopped on purpose, it's left stopped.

Either way, this writes a timestamped tarball, e.g.
`aiostreams-backup-YYYYMMDD-HHMMSS.tar.gz`, and prints the `scp` command
to copy it off the server. **Use the exact command it prints**: it depends
on how you're logged in:

- **Logged in as root:** written to `/root`, printed as
  ```bash
  scp root@your-server-ip:~/aiostreams-backup-YYYYMMDD-HHMMSS.tar.gz .
  ```
- **Logged in as yourself, using `sudo`:** written to `/root` *and* to your
  own home directory (owned by you, not root), printed as
  ```bash
  scp your_user@your-server-ip:~/aiostreams-backup-YYYYMMDD-HHMMSS.tar.gz .
  ```
  The second copy exists specifically so you're not stuck needing root SSH
  access, which your box may not even permit if root login has been locked
  down. Both copies contain your `SECRET_KEY` and logins, so delete both
  once you're done, not just the one you copied off.

Do this now, before you decommission the old server: the tarball on disk
is not itself an off-site backup. Any SFTP client (FileZilla, WinSCP,
Termius) works just as well as `scp` if you'd rather not use a terminal for
the transfer: the file lives in the same place either way.

### Backing up as part of an update

The most common reason to reach for a backup isn't migration: it's a
safety net right before an image update, in case a new release changes
something you'd rather roll back. Rather than running `backup` separately
beforehand, option **5) Update** in the management menu now asks first:

```
Update AIOStreams:
  1) Backup first, then update
  2) Update without backing up
  3) Cancel
```

Choosing **1** runs the exact same backup routine described above (same
tarball, same off-server `scp` instructions, same contents) and then
proceeds straight into the pull + recreate. Choosing **2** skips straight to
updating, and **3** returns to the menu without doing anything. This doesn't
change what's captured or how restore works: it's the same backup, just
offered at a moment you're likely to want it.

Right after this backup prompt (either choice), Update also asks whether to
switch build channel: `latest` (stable) or `nightly`. Switching *to* nightly
is low-risk. Switching *from* nightly back to stable is flagged as a
downgrade and prompts you again with a stronger warning, since nightly can
move ahead of stable on config/database format before a given change lands
in a stable release; a backup taken just before that switch is your rollback
if the downgrade doesn't read stored data cleanly. The image tag itself is
just the `image:` line in `docker-compose.yml`: restoring a backup brings
back whatever tag was active when that backup was taken.

### Backing up as part of Reconfigure

Option **6) Reconfigure** offers the same prompt before changing your domain
or login. Note this is *in addition to* Reconfigure's existing automatic
backup of just `docker-compose.yml`/`Caddyfile` (kept as `.bak_TIMESTAMP`
files): that lightweight one always happens regardless of your choice here.
Picking **1) Backup first** on top of it also gets you the full tarball
(`./data`, `vpn-state`, everything) for a real off-server safety net.

## Scheduled backups

Off until switched on, from the control panel's Backup & Restore page, the
`setup-backup.sh`'s menu (**3) Scheduled backups**), or directly:

```bash
sudo bash /opt/aiostreams/setup-backup.sh schedule daily 04:00
sudo bash /opt/aiostreams/setup-backup.sh schedule weekly 7 04:00   # 1 Monday .. 7 Sunday
sudo bash /opt/aiostreams/setup-backup.sh schedule off
sudo bash /opt/aiostreams/setup-backup.sh schedule                  # what's set, and the last run
```

Times are 24-hour, by the server's clock (`timedatectl` shows its time zone).
The setting is saved in `/opt/aiostreams/backup-schedule`, so a backup carries
it. The schedule itself is a systemd timer, `aiostreams-backup.timer`, which
runs `setup-backup.sh scheduled` (the service `aiostreams-backup.service`,
logged in `journalctl -u aiostreams-backup`). It has `Persistent=true`: one
missed while the server was off runs soon after it's back, once it has been
up 5 minutes so the containers have started. Changing the time can do the
same, if the new time has already passed today.

Each run:

1. **Skips** if a restore is running, or the disk holding `/root` is 90% full
   or more, or has less free space than twice the newest backup.
2. **Backs up** as `setup-backup.sh backup` does, pausing AIOStreams for the
   few seconds the archive takes, as `aiostreams-backup-scheduled-YYYYMMDD-HHMMSS.tar.gz`
   in `/root` only (no copy in a login user's home).
3. **Checks it** reads back (`tar -tzf`). One that doesn't is removed, and
   nothing older is touched.
4. **Keeps the newest 7 scheduled ones.** Only files with `-scheduled-` in the
   name are ever removed, so backups you make and ones made before an update
   never are. Locked ones (the control panel's Lock, kept in
   `ui-state/backup-meta.json`) are skipped and don't count towards the 7.
   If the lock list can't be read, nothing is removed.

How it went is written to `/opt/aiostreams/backup-last-run`
(`epoch|status|text`: `ok`, `failed`, `skipped`, or `running` while it
works), which the backup itself leaves out. The [watchdog](./watchdog.md)
reads it: a failed or skipped run always alerts, a good one only with its
**backup made** switch on, and one still `running` after an hour counts as
failed. The control panel shows it on Backup & Restore, and the newest
backup's age on the Overview.

## Restoring onto the same server (rollback, no migration)

This is the everyday case: rolling an existing install back to an earlier
backup, on the same box, with no new server and no DNS change involved. The
script detects the existing install folder, warns you that
restoring will **replace** it (including its `SECRET_KEY`), and moves the
current one aside, right next to it (e.g.
`/opt/aiostreams.pre-restore-YYYYMMDD-HHMMSS`) rather than deleting it
outright, so you can recover if you picked the wrong tarball. AIOMetadata's
caches (its poster cache and cold store, which a backup leaves out) are moved
from that folder into the restored install, so they stay warm and don't pile
up in the folder set aside. To start them fresh instead, stop AIOMetadata and
delete `data/poster-cache` and `data/metacache.sqlite*` in its `aiometadata-state`
folder, then start it again.

Nothing is moved until the backup has been checked. The restore first makes
sure the disk has room for the unpacked backup (and, if not, lists the
`pre-restore-*` folders earlier restores set aside, which you can delete).
It then unpacks the backup into a folder of its own next to the install
(`/opt/aiostreams.restoring-<date>-<time>`) and checks that it unpacked
whole and has a `SECRET_KEY`. Every question that can stop the restore (the
DNS check, the add-ons' subdomains, at home the site names and tunnel token,
and starting without a VPN that was switched off) is asked against that
copy, before the install is replaced. Abort, No or Ctrl+C at any of them, or a
backup that fails the checks, leaves the server as it was. A `restoring-*`
folder left by a restore that was killed midway is removed by the next restore.

Its add-ons go first: AIOMetadata, AIOManager (and its sign-ups timer), MediaFlow,
the webhook relay, the watchdog timer, the VPN boot hook, MediaFlow's fail2ban jail
and the control panel are stopped
and removed before the folder moves, and the restore warns you which ones it
found. Their settings stay in the set-aside copy. Then the **backup's** own
add-ons come back (see [Add-ons on restore](#add-ons-on-restore)), so you
end up with exactly what the backup had, and nothing left running against a
folder that moved. The one exception is the control panel when the restore
runs from its own **Restore** button: stopping it would cut off the restore,
so it stays up and restarts itself once the restore finishes.

Backups made before October 2026, when installs lived in
`/root/aiostreams`, are restored once with the
[migrate-to-opt](https://github.com/alpinezx/easy-aiostreams/tree/migrate-to-opt)
version, which brings them into `/opt/aiostreams`. The restore spots one
and prints the exact commands, without changing anything.

From the management menu, choose **8) Restore from backup**, then pick your
tarball from the list. That's it: the script finds tarballs sitting in the
same directory or your home folder automatically (newest first, if there's
more than one).

Prefer to skip the menu entirely? This does the same thing
non-interactively:
```bash
sudo bash setup-aiostreams.sh restore aiostreams-backup-YYYYMMDD-HHMMSS.tar.gz
```

---

## Migrating to a new server

Everything below is specific to moving your install to a *different* VPS.
If you're restoring on the same server, you're already done: see above.

### Update your DNS record: do this before restoring, not after

(Through a [Cloudflare Tunnel](./home-hosting.md#backups-and-restores) there's nothing to change: the domain points at Cloudflare. Switch the old server off instead, so the two don't share the tunnel.)

This is the one step the script *can't* do for you, and it's worth doing
**before** you run the restore on the new server rather than after.

Your domain's DNS A record still points at the **old** server's IP until you
change it:

1. Log in to your domain/DNS provider and update the A record for your
   domain to point at the **new** server's IP address.
2. DNS propagation isn't instant: give it a few minutes, and check with
   `dig +short yourdomain.com` to confirm it's pointing at the new IP.

⚠️ **Why order matters here:** Caddy requests an HTTPS certificate as soon
as the stack comes up on the new server. If DNS is still pointing at the
old server at that moment, the certificate request fails, and you're left
troubleshooting a site that "won't load" for a reason that has nothing to
do with the restore itself. Kicking off the DNS change first, while you
transfer the backup file over in the next step, means propagation has
usually already finished by the time you actually restore, so Caddy gets a
valid certificate on the first try.

### Restoring on a new server

This is **one run of the script**, not two, and it does not involve
Reconfigure. Restore recreates your compose files, Caddyfile, and data
directory exactly as they were on the old server: domain, login, and
`SECRET_KEY` all come back with them. Reconfigure is a separate,
unrelated option for deliberately *changing* your domain or login on an
already-running install; there's nothing to reconfigure right after a
restore, since nothing about your setup has changed.

1. **Get the script and the tarball onto the new server.** Any transfer
   method works: `scp`, or an SFTP app (FileZilla, WinSCP, Termius) if
   you'd rather not use a terminal. Drop both into `/root` if you're
   logging in as root, or your own home directory if you're using `sudo`
   (wherever you'll run the script from either way):
   ```bash
   scp setup-aiostreams.sh aiostreams-backup-YYYYMMDD-HHMMSS.tar.gz root@your-new-server-ip:~
   # or, without root SSH access:
   scp setup-aiostreams.sh aiostreams-backup-YYYYMMDD-HHMMSS.tar.gz your_user@your-new-server-ip:~
   ```
2. **Before running the script, double-check DNS has caught up:**
   ```bash
   dig +short yourdomain.com
   ```
   It should already show your new server's IP, from the DNS step above. If
   it doesn't yet, it's fine to wait a bit longer here: there's no rush on
   the restore itself.
3. **Run the script.** Which menu you land on depends on whether this
   server already has AIOStreams installed:

   - **Brand-new server, nothing installed yet**: you'll land on the
     first-run screen:
     ```bash
     sudo bash setup-aiostreams.sh
     ```
     Choose **2) Restore from a backup**.

   - **Server already has an install on it** (e.g. you ran a fresh install
     here earlier, or you're rolling back on the same box): you'll land on
     the management menu instead:
     ```bash
     sudo bash setup-aiostreams.sh
     ```
     Choose **8) Restore from backup**.

   Either way, if the tarball is sitting in the same directory or your home
   folder, the script finds it automatically and lists it (newest first, if
   there's more than one): just pick it by number instead of typing a path.

   Prefer to skip the prompts entirely? This does the same thing
   non-interactively:
   ```bash
   sudo bash setup-aiostreams.sh restore aiostreams-backup-YYYYMMDD-HHMMSS.tar.gz
   ```
4. **That's it for the script.** It installs Docker if needed, extracts the
   backup, and starts the stack. Because DNS is already pointing at this
   server and the `SECRET_KEY` and data came over intact, Caddy issues a
   valid HTTPS certificate immediately and every existing user config and
   installed Stremio manifest URL keeps working without you touching
   anything else.

### Verifying the move worked

- Visit `https://yourdomain.com` and confirm it loads over HTTPS with a
  valid certificate.
- Log in with your existing username/password.
- Play a stream from a device that already had the Stremio addon installed
  from before the move: if it plays, the manifest URL and `SECRET_KEY`
  carried over correctly.
- **Keep the old server running** until this is confirmed. It's your
  rollback if anything looks wrong: just point DNS back at it.

If the backup was taken while the [VPN layer](./vpn-setup.md) was active,
gluetun comes back up automatically as part of the restored stack: no
extra step needed there either.

## Add-ons on restore

A backup records which add-ons were **installed** (their settings are in it)
and which were **running** when it was made. The restore uses both:

- **Every installed add-on gets its subdomain checked**, running or not:
  AIOMetadata, AIOManager, MediaFlow Proxy and the control panel. One that's
  switched off today still needs DNS pointing here the day you switch it on.
- If a subdomain points here, nothing to do. If it points somewhere else
  (usually the old server) or doesn't resolve, the restore says so with both
  IPs and asks:
  ```
  1) Move it to a different subdomain (one whose A record points here)
  2) Keep it and point its DNS here yourself (it starts now)
  3) Keep it but leave it switched off for now
  ```
  Enter picks 2. Option 3 only appears for one that was running; one that was
  off stays off either way. Moving it updates its saved settings and its
  Caddy site on the spot. Nothing here stops the restore, and AIOStreams
  itself comes up regardless.
- **What was running starts again**, the control panel included (it's rebuilt
  from its folder in the backup). What was off stays off.
- **The summary at the end** lists each add-on: running, waiting for DNS
  (started, and its certificate follows once DNS points here), or left off.
  It also lists what needs updating elsewhere:
  - AIOMetadata on a new subdomain: its configurations live at the new
    address, so install them in your apps (or AIOStreams) again.
  - AIOManager on a new subdomain: sign in there with your UUID and
    password (and use **Pull from Cloud** in its Settings if your accounts
    don't appear). Its sign-ups come back closed, whatever the backup had.
  - MediaFlow on a new subdomain: set its **Public URL** in the AIOStreams
    dashboard to the new address.
  - The control panel's unlock link, to open once in each browser.
  - MediaFlow's fail2ban protection, if it was on: it lives outside the
    backup, so add it again with `setup-mediaflow.sh` option 7.

The watchdog has no subdomain. It comes back if it was running.

Scheduled backups follow the backup: on with its schedule if it had one,
off if not. Backups from before scheduled backups existed can't say, so if
this server had them on, the summary says they're off now and how to turn
them on again.

The scheduled reboot works the same way, from `restart-schedule` (backup
format 7 on). Its timer is outside `/opt/aiostreams`, so the restore makes
it again; with an older backup it's off, and the summary says so if this
server had it on. The time zone is the server's own setting, so it stays as
the new server has it.

Automatic updates for Caddy and the tunnel follow `auto-updates` the same
way (backup format 8 on): the restore makes their timer again, and with an
older backup they're off, and the summary says so if this server had them on.

The webhook relay was retired in October 2026, so it never comes back from a
backup: the restore drops its settings and Caddy site, and the summary says
so. Older backups that have it restore fine otherwise.

MediaFlow from a backup made before its releases were pinned (October 2026)
runs "latest". When the restore starts it, it's pinned to the newest
release, which is what "latest" was anyway.

---

## Troubleshooting

**"That archive doesn't look like a backup made by this script"**
The restore command validates that the tarball actually contains
`aiostreams/docker-compose.yml` before touching anything. This means either
the wrong file was passed in, or the archive is corrupted: re-copy it from
source and try again.

**Restored, but the site won't load**
Almost always DNS. Confirm the A record actually points at the new server's
IP (`dig +short yourdomain.com`) before assuming anything else is wrong . 
Caddy can't get a certificate for a domain that isn't resolving to it yet.
Not applicable if you restored on the same server: DNS never changed.

**Restored fine, but the VPN layer doesn't come back**
It's self-contained within the backup: as long as `vpn-state/` existed on
the old server, it's included automatically and starts along with the main
stack. If it's missing, the backup was likely taken before the
[VPN layer](./vpn-setup.md) was set up on the old server.

**Restored under a new domain, and an add-on still uses its old subdomain**
You chose to keep it when the restore asked. Point that subdomain's DNS at
this server (through a Cloudflare Tunnel, add its route), or move the add-on with its own script's Reconfigure option
(for MediaFlow, `setup-mediaflow.sh` option 4).

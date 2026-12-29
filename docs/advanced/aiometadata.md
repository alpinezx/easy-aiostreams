# AIOMetadata (advanced)

> New to this? Start with the [basic guide](../basic/aiometadata.md).

## What it runs

`setup-aiometadata.sh` adds a small stack of its own next to AIOStreams, the same way MediaFlow Proxy does:

- **`aiometadata`**: [AIOMetadata](https://github.com/cedya77/aiometadata)'s image (`ghcr.io/cedya77/aiometadata`), pinned to an exact release such as `3.6.1`, never `latest`. Updates change the pin (see [Updates](#updates-and-going-back)).
- **`aiometadata_redis`**: Redis 8 (AIOMetadata needs 8 or newer), capped at 512 MB. A cache only: nothing in it needs keeping.

Both sit on the shared `aios_shared` Docker network with no published ports. Caddy serves the subdomain (`caddy.d/55-aiometadata.caddy`) and reverse-proxies to `aiometadata:3232`, with the HTTPS certificate handled like your main site's.

Everything it keeps is in `/opt/aiostreams/aiometadata-state/`:

| | |
|---|---|
| `config` | subdomain, addon password, admin key and the pinned release (root only, mode 600) |
| `aiometadata.env` | the settings AIOMetadata reads (mode 600) |
| `docker-compose.yml` | its two containers |
| `data/` | its database (`db.sqlite`), plus lookup files it downloads itself (about 50 MB) |

On a first run it used about 440 MB of memory, and Redis about 20 MB.

### Cache memory limit

AIOMetadata keeps what it has looked up recently (titles, posters, ratings) in a cache called Redis, so pages load faster. The cache may use up to 512 MB. When it's full it drops the entries used least, and AIOMetadata looks them up again when they're needed, so a lower limit never breaks anything: it only makes some lookups a bit slower.

On a small server you may want less (say 256mb); with many catalogs on a big server, more (say 1gb). To change it, choose **10) Cache memory limit** in the menu. It shows the limit now, takes a whole number and `mb` or `gb` (at least `64mb`), or `d` for the default, and offers to restart AIOMetadata so it takes effect. Or, without questions:

```bash
sudo bash /opt/aiostreams/setup-aiometadata.sh set-redis-limit 1gb
```

The restart recreates Redis for a few seconds and keeps its data; a stopped AIOMetadata stays stopped and uses the new limit at its next Start. The limit is kept in `aiometadata-state/redis-maxmemory`. To check it, which is shown in bytes (`1073741824` for 1 GB), and how many entries Redis has dropped to stay under it (`0` means it never filled):

```bash
sudo docker exec aiometadata_redis redis-cli config get maxmemory
sudo docker exec aiometadata_redis redis-cli info stats | grep evicted_keys
```

To go back to 512 MB, use `set-redis-limit default` (or `d` in the menu). A value in the file the script can't read is ignored, with a message. A backup keeps the file, so a restore keeps the limit.

## Using it in AIOStreams

Give AIOStreams AIOMetadata's public address (`https://meta.yourdomain.com/...`), even though both run on the same server. The request goes through Caddy like any other visitor's, so it works with or without the VPN or a Cloudflare Tunnel.

The internal address (`http://aiometadata:3232`) doesn't work from AIOStreams. Container names only resolve between containers on the same Docker network, and AIOStreams isn't on `aios_shared` by default. [MediaFlow Proxy](./mediaflow-proxy.md#networking-why-aiostreams-needs-to-be-on-aios_shared) puts it there while it's set up, so an internal address can work for a while and then stop once MediaFlow is removed. The same goes for AIOManager (`http://aiomanager:1610`).

If you need the internal address for your setup, [open an issue](https://github.com/alpinezx/easy-aiostreams/issues) saying what you're trying to do, and I'll look into it.

## How it's kept private

The script sets two things AIOMetadata leaves open by default:

- **An addon password (`ADDON_PASSWORD`, always set).** Creating or deleting a configuration needs it, so nobody can piggyback on your instance, your server or your API keys. The configure page still opens, but won't save without it. Configurations you've made keep working in your apps through their install links. Change it with **4) Reconfigure**.
- **Guest mode off (`DISABLE_GUEST_MODE=true`).** AIOMetadata's Dashboard otherwise lets anyone read its stats, analytics and system pages. With guest mode off, it opens only with the **admin key** the script generates. The key is kept once made: AIOMetadata also signs its artwork links with it, so changing it would break links it has already handed out.

Two things it doesn't do:

- **No page-level login.** AIOMetadata's only whole-site lock (`AUTH_REQUIRE_SIGNIN`) needs a single sign-on provider, more than this setup takes on, and a password in front of the whole site would break your apps, which use the same addresses as the configure page.
- **It can't stop you publishing a key, but it checks.** In the Dashboard's API key settings, the **Built-in ...** rows stay on the server, but the plain rows (e.g. **TMDB API Key**) are handed to anyone who asks. **5) Test** asks AIOMetadata for the same answer a stranger gets and names any plain row holding a key (TMDB, TVDB, Fanart, RPDB, MDBList, Gemini), never the key itself. Trakt and Simkl appear there too, but those are sign-in app IDs, not secrets. To check by hand, ask as a stranger would:

  ```bash
  curl -s https://meta.yourdomain.com/api/config
  ```

  The plain keys (`tmdb` and so on) should be empty.

Everything else (catalogs, keys, configurations) is set up in AIOMetadata itself: see [its README](https://github.com/cedya77/aiometadata#readme).

## Updates and going back

Releases are pinned, so nothing changes until you update. Three ways, all the same underneath:

- The control panel: **Update** on AIOMetadata's card, with **Back up first** ticked.
- The menu: **7) Update**, which also lets you pick an older version.
- A command, which asks nothing:

```bash
sudo bash /opt/aiostreams/setup-aiometadata.sh update-aiometadata [--backup] [--version X.Y.Z]
```

It pulls the release, restarts AIOMetadata and waits up to 90 seconds for it to report healthy. If it doesn't, it shows the last log lines, puts the previous release back and removes the one that failed. A version that doesn't exist is refused before anything changes. Going back to an older release warns you first, since a newer release may have changed its database.

Restoring a backup made with **Back up first** brings back the release from before that update, as the backup is taken before switching.

The control panel checks GitHub for new releases at most every 3 hours, only while you have it open, like AIOStreams' own. Releases come out often (up to twice a day), so a newer one shows as a plain line on the card, not an amber one or a blue button.

## Backups

A backup holds `aiometadata-state/`: its settings, database (configurations, your Built-in keys, Dashboard settings) and a note of whether it was running. To get a consistent copy of the database, AIOStreams and AIOMetadata are paused together for a few seconds while it's copied.

Left out: the lookup files in `data/` (`*.cache`, `imdb-ratings.bin`), which AIOMetadata downloads again by itself after a restore, its poster cache (`data/poster-cache/`) and metadata cold store (`data/metacache.sqlite`), which exist only if you switch those on, and Redis, which is only a cache.

AIOMetadata's built-in image cache and meta cold store are off by default, and the script never switches them on. If you do, posters are stored in `data/poster-cache/` (up to 10 GB by default) and the cold store in `data/metacache.sqlite` (up to 2 GB by default), so set limits that suit your disk. Leave both at their default places so backups keep skipping them.

A restore checks AIOMetadata's subdomain points at the server, then starts it again if it was running. Restoring over SSH on a new server or domain offers to move it to a new subdomain: its address, its Caddy site and its certificate all follow. Its configurations then live at a new address, so install them in your apps again. The control panel's **Restore** is for rolling the same server back only, and refuses a backup whose AIOMetadata subdomain differs from this server's.

Backups from before AIOMetadata was added (format 4 or older) can't say whether it was running, so a restore leaves it off and prints the command to start it.

More on backups in general: [Backup & Restore (advanced)](./backup-restore.md).

## Phone alerts

With the [watchdog](./watchdog.md) set up, AIOMetadata joins its checks by itself once installed:

- **Every 2 minutes:** Caddy is running, AIOMetadata's container is running, and it answers its own health check (`/health/live`, asked through Caddy). Two failures in a row send the usual down alert, saying what failed; the all-clear follows when it passes again. **3) Stop** leaves a marker, so stopping it on purpose doesn't alert.
- **New releases (optional):** off until you switch it on, on the control panel's Phone alerts page or as option 8 in the watchdog's Extra alerts menu. At most one alert a day, naming the newest release, checked every 6 hours.

## Control panel

Once AIOMetadata is installed, the [control panel](./control-panel.md) shows:

- **Its own Overview card**, under AIOStreams': the release it runs, the newest one, **Update**, **Check now**, **All releases** (the release notes, in the same drawer as AIOStreams'), and **Dashboard** and **Configure** links beside its title. It folds and can be hidden or moved with **Edit**, like the other cards.
- **A row in Services** with **Logs**, **Restart** and **Stop** / **Start**, and its branch off Caddy in the request flow.
- **A row on the Scripts tab**, as an optional add-on.

The panel reads only the subdomain and the pinned release from `config`, never the password or key in the same file.

## Menu reference

```bash
sudo bash /opt/aiostreams/setup-aiometadata.sh
```

1. **Status**: running or not, address, release, and whether a newer one is out
2. **Start**: brings it up (installs it, the first time)
3. **Stop**: stops both containers, keeping everything, and leaves the "stopped on purpose" marker
4. **Reconfigure**: change the subdomain or addon password
5. **Test**: checks it answers inside the server and over HTTPS, and that no API key is published
6. **Show address, password and admin key**
7. **Update**: the newest release, or an older one, with a backup first if you like
8. **Uninstall**: type `uninstall` to confirm. Removes both containers, the Redis cache, the Caddy site and `aiometadata-state/`, and optionally the downloaded images. Only the script itself stays.
9. **Show recent logs**
10. **Cache memory limit (Redis)**: how much memory its cache may use, see [Cache memory limit](#cache-memory-limit)
11. **Exit**

The commands the control panel uses ask nothing: `start-aiometadata`, `stop-aiometadata` and `update-aiometadata`. So does `set-redis-limit <size|default>`.

---

[← Basic guide](../basic/aiometadata.md) · [All guides](../troubleshooting.md#all-guides)

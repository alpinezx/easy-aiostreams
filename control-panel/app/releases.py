"""AIOStreams releases from GitHub, the same list AIOStreams' own dashboard
reads: stable tags (v2.35.9) or nightly ones (2026.10.10.1200-nightly), and
AIOMetadata's (v3.6.1), AIOManager's (v2.0.0), gluetun's v3 line, Caddy's v2 line
and cloudflared's (2026.11.2). Kept for a few hours: GitHub
allows 60 unauthenticated requests an hour per IP."""
from __future__ import annotations

import ctypes
import json
import re
import threading
import time
from pathlib import Path

import requests

URL = "https://api.github.com/repos/viren070/aiostreams/releases"
META_URL = "https://api.github.com/repos/cedya77/aiometadata/releases"
MANAGER_URL = "https://api.github.com/repos/sonicx161/aiomanager/releases"
MEDIAFLOW_URL = "https://api.github.com/repos/mhdzumair/MediaFlow-Proxy-Light/releases"
GLUETUN_URL = "https://api.github.com/repos/qdm12/gluetun/releases"
CADDY_URL = "https://api.github.com/repos/caddyserver/caddy/releases"
CLOUDFLARED_URL = "https://api.github.com/repos/cloudflare/cloudflared/releases"
# cloudflared's GitHub releases hold only a checksum list; what changed is in this file, a section per version
CLOUDFLARED_NOTES = "https://raw.githubusercontent.com/cloudflare/cloudflared/master/RELEASE_NOTES"
FRESH = 3 * 3600
RETRY = 10 * 60
MAX_PAGES = 5
KEEP = 20
BODY_MAX = 20000
STABLE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
# Not the desktop app's "desktop-nightly".
NIGHTLY = re.compile(r"^\d{4}\.\d{2}\.\d{2}\.\d{4}-nightly$")
CHANNELS = ("stable", "nightly")
# Each list: where it comes from and which tags count. The add-ons have one channel each;
# AIOManager's build releases (v1.8.5+build.2) have no image of their own, so they don't count.
SOURCES = {"stable": (URL, STABLE), "nightly": (URL, NIGHTLY), "aiometadata": (META_URL, STABLE),
           "aiomanager": (MANAGER_URL, STABLE), "mediaflow": (MEDIAFLOW_URL, re.compile(r"^v?\d+\.\d+\.\d+$")),
           # Only v3: the image's v3 tag, which Update VPN pulls, never moves to a v4
           "gluetun": (GLUETUN_URL, re.compile(r"^v3\.\d+\.\d+$")),
           # Only v2, what caddy:2 follows; no betas or release candidates
           "caddy": (CADDY_URL, re.compile(r"^v2\.\d+\.\d+$")),
           # Year.month.patch, as cloudflared names its releases
           "cloudflared": (CLOUDFLARED_URL, re.compile(r"^\d{4}\.\d{1,2}\.\d+$"))}

# _lock guards the cache and its file for a moment; each list has its own lock for the slow GitHub
# fetch, so the cards don't queue behind each other (or a fresh one behind a stale one) on a first load.
# Added 28 November 2026 (panel 1.71.6): if it causes trouble, going back to one lock around all of
# get() is the rollback.
_lock = threading.Lock()
_fetch_locks = {ch: threading.Lock() for ch in SOURCES}
_cache: dict = {}
# Where the last good checks are kept (main.py sets it, demo mode doesn't), so a panel
# restart or update reuses them instead of asking GitHub again: each restart cost about
# eight of the 60 requests an hour, and a few updates in a row used them all up.
CACHE_FILE: Path | None = None
_loaded = False


def _load() -> None:
    global _loaded
    _loaded = True
    if CACHE_FILE is None:
        return
    try:
        saved = json.loads(CACHE_FILE.read_text())
    except Exception:
        return
    for ch, c in (saved if isinstance(saved, dict) else {}).items():
        if ch in SOURCES and ch not in _cache and isinstance(c, dict) and isinstance(c.get("releases"), list)                 and isinstance(c.get("at"), (int, float)):
            _cache[ch] = {"at": float(c["at"]), "releases": c["releases"], "error": None}


def _save() -> None:
    if CACHE_FILE is None:
        return
    good = {ch: {"at": c["at"], "releases": c["releases"]} for ch, c in _cache.items() if c.get("releases") is not None}
    try:
        tmp = CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(good))
        tmp.replace(CACHE_FILE)
    except OSError:
        pass


# Keeping the panel's memory down after a release check takes three parts, all needed:
#   1. the MALLOC_ settings in the Dockerfile: Linux's C library keeps far less of what's been used
#   2. _slim: only the fields the panel uses are kept while GitHub's answer is read
#   3. _hand_back: after each check, asks for the leftover pieces back
# Measured over 10 to 20 checks (December 2026): 55 to 58 MB with all three. It ended at about 150 MB
# without 1, 78 without 2 or without 3, and 272 with 3 alone. Tests in test_releases.py cover each.
def _hand_back() -> None:
    """Part 3 above: the pieces left in between, which the Dockerfile's settings don't get back."""
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):   # not glibc: the demo on Windows
        pass


# What the panel uses of a release. GitHub sends far more (every download file, with its uploader).
FIELDS = ("tag_name", "draft", "published_at", "html_url", "body")


def _slim(obj: dict) -> dict | None:
    """Part 2 above: drops the rest while the answer is being read, so a list of 100 releases never
    sits in memory whole."""
    return {k: obj.get(k) for k in FIELDS} if "tag_name" in obj else None


class CheckFailed(Exception):
    pass


def _key(tag: str, channel: str):
    # Nightly tags are timestamps, so sorting them as text is chronological.
    return tag if channel == "nightly" else tuple(int(x) for x in re.findall(r"\d+", tag))


def _fetch(channel: str) -> list[dict]:
    api, wanted = SOURCES[channel]
    found = []
    # Nightlies far outnumber stable releases, so a page can hold only a few stable ones.
    for page in range(1, MAX_PAGES + 1):
        r = requests.get(api, params={"per_page": 100, "page": page}, timeout=10,
                         headers={"Accept": "application/vnd.github+json", "User-Agent": "easy-aiostreams-panel"})
        if r.status_code in (403, 429):
            raise CheckFailed("GitHub's rate limit was reached. Try again in a while.")
        if not r.ok:
            raise CheckFailed(f"GitHub answered {r.status_code}.")
        for rel in filter(None, r.json(object_hook=_slim)):   # None: an entry without a tag
            tag = str(rel.get("tag_name") or "")
            if rel.get("draft") or not wanted.match(tag):
                continue
            # MediaFlow tags its releases 1.1.2: listed as v1.1.2, like the rest
            if channel == "mediaflow" and not tag.startswith("v") and STABLE.match("v" + tag):
                tag = "v" + tag
            url = str(rel.get("html_url") or "")
            found.append({"tag": tag, "published": rel.get("published_at"),
                          "url": url if url.startswith("https://github.com/") else None,
                          "body": str(rel.get("body") or "")[:BODY_MAX]})
        if len(found) >= KEEP or 'rel="next"' not in r.headers.get("link", ""):
            break
    found.sort(key=lambda x: _key(x["tag"], channel), reverse=True)
    found = found[:KEEP]
    if channel == "cloudflared":
        _add_cloudflared_notes(found)
    return found


_NOTES_VERSION = re.compile(r"^\d{4}\.\d{1,2}\.\d+$")
_NOTES_DATE = re.compile(r"^- \d{4}-\d\d-\d\d\s+")


def cloudflared_notes(text: str) -> dict[str, str]:
    """RELEASE_NOTES as {version: bullet list}: a version on a line of its own, then its dated lines."""
    out: dict[str, list[str]] = {}
    cur = None
    for line in text.splitlines():
        line = line.strip()
        if _NOTES_VERSION.match(line):
            cur = out.setdefault(line, [])
        elif cur is not None and line.startswith("- "):
            cur.append(_NOTES_DATE.sub("- ", line))
    return {v: "\n".join(lines) for v, lines in out.items() if lines}


def _add_cloudflared_notes(found: list[dict]) -> None:
    # Best effort: if the file can't be had, a release keeps the text GitHub gave it
    try:
        r = requests.get(CLOUDFLARED_NOTES, timeout=10, headers={"User-Agent": "easy-aiostreams-panel"})
        if not r.ok:
            return
        r.encoding = "utf-8"   # raw files can come without a charset
        notes = cloudflared_notes(r.text)
    except Exception:
        return
    for rel in found:
        if rel["tag"] in notes:
            rel["body"] = notes[rel["tag"]][:BODY_MAX]


def get(channel: str = "stable") -> dict:
    if channel not in SOURCES:
        raise ValueError(channel)
    with _fetch_locks[channel]:
        with _lock:
            if not _loaded:
                _load()
            c = _cache.setdefault(channel, {"at": 0.0, "releases": None, "error": None})
            now = time.time()
            age = now - c["at"]
            never = c["releases"] is None and c["error"] is None
            due = never or age > (RETRY if c["error"] else FRESH)
        if due:
            # outside _lock: other lists answer (or fetch) meanwhile; this list's callers wait here
            try:
                got, err = _fetch(channel), None
            except CheckFailed as e:
                got, err = None, str(e)
            except Exception:
                got, err = None, "Couldn't reach GitHub."
            with _lock:
                if err is None:
                    c["releases"] = got
                c["error"] = err
                c["at"] = now
                if err is None:
                    _save()
            _hand_back()
        with _lock:
            return {"channel": channel, "checked_at": c["at"], "releases": c["releases"] or [], "error": c["error"], "keep": KEEP}


def demo(channel: str = "stable") -> dict:
    now = time.time()
    if channel == "aiometadata":
        iso = lambda h: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - h * 3600))
        notes = {"v3.6.2": "## What's Changed\n\n* Fix MDBList catalogs paging past 100 items\n* Faster poster lookups when Fanart is down\n",
                 "v3.6.1": "## What's Changed\n\n* Fix TVDB episode titles for anime\n",
                 "v3.6.0": "## What's Changed\n\n* New: Gemini-powered search catalogs\n* Dashboard: per-key usage graphs\n"}
        rels = [{"tag": t, "published": iso(h), "url": f"https://github.com/cedya77/aiometadata/releases/tag/{t}", "body": notes[t]}
                for t, h in (("v3.6.2", 4), ("v3.6.1", 30), ("v3.6.0", 32))]
        return {"channel": channel, "checked_at": now, "error": None, "keep": KEEP, "releases": rels}
    if channel == "mediaflow":
        notes = {"v1.1.2": "## What's Changed\n\n* Faster HLS segment proxying\n", "v1.1.1": "## What's Changed\n\n* Fix range requests on some hosts\n"}
        rels = [{"tag": t, "published": p, "url": f"https://github.com/mhdzumair/MediaFlow-Proxy-Light/releases/tag/{t[1:]}", "body": notes[t]}
                for t, p in (("v1.1.2", "2026-06-03T04:19:34Z"), ("v1.1.1", "2026-05-19T10:59:20Z"))]
        return {"channel": channel, "checked_at": now, "error": None, "keep": KEEP, "releases": rels}
    if channel == "gluetun":
        notes = {"v3.41.3": "## Fixes\n\n- WireGuard: retry the handshake sooner after a network change\n",
                 "v3.41.2": "## Fixes\n\n- DNS: keep the DoT connection alive across restarts\n"}
        rels = [{"tag": t, "published": p, "url": f"https://github.com/qdm12/gluetun/releases/tag/{t}", "body": notes[t]}
                for t, p in (("v3.41.3", "2026-07-30T14:56:14Z"), ("v3.41.2", "2026-06-12T09:10:00Z"))]
        return {"channel": channel, "checked_at": now, "error": None, "keep": KEEP, "releases": rels}
    if channel == "caddy":
        notes = {"v2.11.9": "## Changelog\n\n* reverseproxy: keep upstream health checks running across config reloads\n"
                            "* tls: renew certificates a little earlier when the CA asks to\n",
                 "v2.11.8": "## Changelog\n\n* http: fix a rare panic on very long request headers\n"}
        rels = [{"tag": t, "published": p, "url": f"https://github.com/caddyserver/caddy/releases/tag/{t}", "body": notes[t]}
                for t, p in (("v2.11.9", "2026-11-12T18:02:11Z"), ("v2.11.8", "2026-10-21T15:40:00Z"))]
        return {"channel": channel, "checked_at": now, "error": None, "keep": KEEP, "releases": rels}
    if channel == "cloudflared":
        notes = {"2026.11.2": "## 2026.11.2\n\n* Fix QUIC connections stalling after a network change\n",
                 "2026.11.1": "## 2026.11.1\n\n* Update Go to 1.26.4\n"}
        rels = [{"tag": t, "published": p, "url": f"https://github.com/cloudflare/cloudflared/releases/tag/{t}", "body": notes[t]}
                for t, p in (("2026.11.2", "2026-11-23T13:15:59Z"), ("2026.11.1", "2026-11-10T10:00:00Z"))]
        return {"channel": channel, "checked_at": now, "error": None, "keep": KEEP, "releases": rels}
    if channel == "aiomanager":
        notes = {"v2.0.0": "# AIOManager 2.0.0\n\n* Nuvio, RealStream and Hydra as connections\n* End-to-end encrypted cloud sync\n",
                 "v1.8.5": "## What's Changed\n\n* Fix autopilot failover for disabled addons\n"}
        rels = [{"tag": t, "published": p, "url": f"https://github.com/sonicx161/aiomanager/releases/tag/{t}", "body": notes[t]}
                for t, p in (("v2.0.0", "2026-09-24T03:51:17Z"), ("v1.8.5", "2026-03-10T13:30:32Z"))]
        return {"channel": channel, "checked_at": now, "error": None, "keep": KEEP, "releases": rels}
    if channel == "nightly":
        def stamp(hours_ago):
            return time.strftime("%Y.%m.%d.%H%M-nightly", time.gmtime(now - hours_ago * 3600))
        tags = [(stamp(h), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - h * 3600))) for h in (0.2, 5, 30, 54)]
        body = "## {v}\n\n* **jellyfin:** page Next Up through up to 200 recent shows ([4f51dc1](https://github.com/Viren070/AIOStreams/commit/4f51dc1))\n* **core:** keep busy instances responsive\n"
        rels = [{"tag": t, "published": p, "url": f"https://github.com/Viren070/AIOStreams/releases/tag/{t}", "body": body.format(v=t)} for t, p in tags]
        return {"channel": channel, "checked_at": now, "error": None, "keep": KEEP, "releases": rels}
    tags = [("v2.36.1", "2026-10-10T12:00:00Z"), ("v2.36.0", "2026-10-07T12:00:00Z"), ("v2.35.9", "2026-10-03T12:00:00Z")]
    body = ("## [{v}](https://github.com/Viren070/AIOStreams/compare/v2.35.8...v{v}) ({d})\n\n### Features\n\n"
            "* **jellyfin:** add watchlisted shows and films to Upcoming ([7814d09](https://github.com/Viren070/AIOStreams/commit/7814d09))\n"
            "* **watch-state:** read `airsAt` on pulled next episodes\n\n### Bug Fixes\n\n"
            "* **desktop:** load a bundled vulkan-1.dll when Windows has none\n")
    return {"channel": channel, "checked_at": now, "error": None, "keep": KEEP,
            "releases": [{"tag": t, "published": p, "url": f"https://github.com/Viren070/AIOStreams/releases/tag/{t}",
                          "body": body.format(v=t[1:], d=p[:10])} for t, p in tags]}

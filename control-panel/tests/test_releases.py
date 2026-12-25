import json
from pathlib import Path

import pytest

from app import releases


class FakeResp:
    def __init__(self, data, status=200, link=""):
        self._data, self.status_code, self.headers = data, status, {"link": link}
        self.ok = status < 400

    def json(self, **kw):
        return json.loads(json.dumps(self._data), **kw)   # as requests does: options go to json.loads


def rel(tag, draft=False):
    return {"tag_name": tag, "draft": draft, "published_at": "2026-10-03T12:00:00Z",
            "html_url": f"https://github.com/Viren070/AIOStreams/releases/tag/{tag}"}


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch):
    monkeypatch.setattr(releases, "_cache", {})


def fake_get(pages, calls, urls=None):
    def get(url, params, **kw):
        calls.append(params["page"])
        if urls is not None:
            urls.append(url)
        data = pages[params["page"] - 1]
        more = params["page"] < len(pages)
        return FakeResp(data, link='<x>; rel="next"' if more else "")
    return get


def test_keeps_only_stable_tags_across_pages(monkeypatch):
    calls = []
    pages = [[rel("2026.10.10.1200-nightly"), rel("v2.36.0"), rel("desktop-nightly")],
             [rel("v2.35.9"), rel("v2.37.0", draft=True), rel("2026.10.01.0800-nightly")]]
    urls = []
    monkeypatch.setattr(releases.requests, "get", fake_get(pages, calls, urls))
    out = releases.get()
    assert [r["tag"] for r in out["releases"]] == ["v2.36.0", "v2.35.9"]
    assert out["error"] is None and calls == [1, 2]
    # every page from GitHub's API, not a release's own page (a variable once got reused)
    assert urls == [releases.URL, releases.URL]


def test_aiometadata_list_comes_from_its_own_repo(monkeypatch):
    calls, urls = [], []
    pages = [[rel("v3.7.0"), rel("v3.7.0-beta.1")], [rel("v3.6.1")]]
    monkeypatch.setattr(releases.requests, "get", fake_get(pages, calls, urls))
    out = releases.get(channel="aiometadata")
    assert [r["tag"] for r in out["releases"]] == ["v3.7.0", "v3.6.1"]
    assert urls == [releases.META_URL, releases.META_URL]


def test_gluetun_list_keeps_only_the_v3_line(monkeypatch):
    # Update VPN pulls the v3 tag, so a v4 (or a test build) is never "available"
    calls, urls = [], []
    pages = [[rel("v4.0.0"), rel("v3.41.4-rc1"), rel("v3.41.3"), rel("v3.40.0")]]
    monkeypatch.setattr(releases.requests, "get", fake_get(pages, calls, urls))
    out = releases.get(channel="gluetun")
    assert [r["tag"] for r in out["releases"]] == ["v3.41.3", "v3.40.0"]
    assert urls == [releases.GLUETUN_URL]


def test_answer_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(releases.requests, "get", fake_get([[rel("v2.35.9")]], calls))
    releases.get()
    releases.get()
    assert calls == [1]
    releases._cache["stable"]["at"] -= releases.FRESH + 1
    releases.get()
    assert calls == [1, 1]


def test_rate_limit_is_reported(monkeypatch):
    monkeypatch.setattr(releases.requests, "get", lambda *a, **k: FakeResp({}, status=403))
    out = releases.get()
    assert out["releases"] == [] and "rate limit" in out["error"]


def test_failed_refresh_keeps_the_last_list(monkeypatch):
    monkeypatch.setattr(releases.requests, "get", fake_get([[rel("v2.35.9")]], []))
    releases.get()
    releases._cache["stable"]["at"] -= releases.FRESH + 1
    def boom(*a, **k):
        raise OSError("no network")
    monkeypatch.setattr(releases.requests, "get", boom)
    out = releases.get()
    assert [r["tag"] for r in out["releases"]] == ["v2.35.9"] and out["error"] == "Couldn't reach GitHub."


def test_notes_are_kept_and_capped(monkeypatch):
    big = {**rel("v2.35.9"), "body": "x" * (releases.BODY_MAX + 500)}
    none = {**rel("v2.35.8"), "body": None}
    monkeypatch.setattr(releases.requests, "get", fake_get([[big, none]], []))
    out = releases.get()["releases"]
    assert len(out[0]["body"]) == releases.BODY_MAX and out[1]["body"] == ""


def test_nightly_channel_keeps_only_server_nightlies_newest_first(monkeypatch):
    pages = [[rel("v2.36.0"), rel("2026.10.09.0800-nightly"), rel("desktop-nightly"),
              rel("2026.10.10.1200-nightly"), rel("2026.10.08.2300-nightly", draft=True)]]
    monkeypatch.setattr(releases.requests, "get", fake_get(pages, []))
    out = releases.get(channel="nightly")
    assert [r["tag"] for r in out["releases"]] == ["2026.10.10.1200-nightly", "2026.10.09.0800-nightly"]
    assert out["channel"] == "nightly"


def test_channels_are_cached_separately(monkeypatch):
    calls = []
    pages = [[rel("v2.35.9"), rel("2026.10.10.1200-nightly")]]
    monkeypatch.setattr(releases.requests, "get", fake_get(pages, calls))
    assert releases.get()["releases"][0]["tag"] == "v2.35.9"
    assert releases.get(channel="nightly")["releases"][0]["tag"] == "2026.10.10.1200-nightly"
    releases.get(); releases.get(channel="nightly")
    assert calls == [1, 1]


def test_unknown_channel_is_refused():
    with pytest.raises(ValueError):
        releases.get(channel="dev")


def test_non_github_links_are_dropped(monkeypatch):
    bad = {**rel("v2.35.9"), "html_url": "javascript:alert(1)"}
    monkeypatch.setattr(releases.requests, "get", fake_get([[bad]], []))
    assert releases.get()["releases"][0]["url"] is None


def test_checks_survive_a_panel_restart(monkeypatch, tmp_path):
    """The last good checks are kept on disk, so a restart or update doesn't ask GitHub again."""
    calls = []
    monkeypatch.setattr(releases, "CACHE_FILE", tmp_path / "release-cache.json")
    monkeypatch.setattr(releases.requests, "get", fake_get([[rel("v2.37.0")]], calls))
    assert releases.get(channel="stable")["releases"][0]["tag"] == "v2.37.0"
    assert len(calls) == 1
    # A restart: nothing in memory, GitHub refusing
    monkeypatch.setattr(releases, "_cache", {})
    monkeypatch.setattr(releases, "_loaded", False)
    monkeypatch.setattr(releases.requests, "get", lambda *a, **k: FakeResp([], status=403))
    got = releases.get(channel="stable")
    assert got["releases"][0]["tag"] == "v2.37.0" and got["error"] is None
    # A broken file is ignored, never fatal
    (tmp_path / "release-cache.json").write_text("{nope")
    monkeypatch.setattr(releases, "_cache", {})
    monkeypatch.setattr(releases, "_loaded", False)
    assert releases.get(channel="stable")["releases"] == []


NOTES = """2026.12.0
- 2026-12-03 TUN-11560: Run push-github in CI image with openssh-client
- 2026-12-02 TUN-11063: Add rate limit error

2026.11.2
- 2026-11-23 chore: Update Google Distroless image digests
"""


def test_cloudflared_notes_are_split_by_version_without_dates():
    out = releases.cloudflared_notes(NOTES)
    assert out == {"2026.12.0": "- TUN-11560: Run push-github in CI image with openssh-client\n- TUN-11063: Add rate limit error",
                   "2026.11.2": "- chore: Update Google Distroless image digests"}


def _cloudflared_get(notes_resp):
    def get(url, params=None, **kw):
        if url == releases.CLOUDFLARED_NOTES:
            if isinstance(notes_resp, Exception):
                raise notes_resp
            return notes_resp
        rels = [dict(rel("2026.12.0"), body="### SHA256 Checksums: abc"), dict(rel("2026.11.9"), body="### SHA256 Checksums: def")]
        return FakeResp(rels)
    return get


def test_cloudflared_releases_show_what_changed_instead_of_checksums(monkeypatch):
    resp = FakeResp(None)
    resp.text = NOTES
    monkeypatch.setattr(releases.requests, "get", _cloudflared_get(resp))
    out = {r["tag"]: r["body"] for r in releases.get("cloudflared")["releases"]}
    assert out["2026.12.0"].startswith("- TUN-11560: Run push-github")
    # a version the notes file doesn't have yet keeps GitHub's own text
    assert out["2026.11.9"] == "### SHA256 Checksums: def"


@pytest.mark.parametrize("notes", [FakeResp(None, status=404), OSError("down")])
def test_cloudflared_notes_failing_leaves_the_github_text_and_no_error(monkeypatch, notes):
    monkeypatch.setattr(releases.requests, "get", _cloudflared_get(notes))
    out = releases.get("cloudflared")
    assert out["error"] is None and out["releases"][0]["body"] == "### SHA256 Checksums: abc"


def test_memory_handed_back_after_a_fetch_and_not_for_a_kept_list(monkeypatch):
    asked = []
    monkeypatch.setattr(releases, "_cache", {})
    monkeypatch.setattr(releases, "_loaded", True)
    monkeypatch.setattr(releases, "CACHE_FILE", None)
    monkeypatch.setattr(releases, "_fetch", lambda channel: [])
    monkeypatch.setattr(releases, "_hand_back", lambda: asked.append(1))
    releases.get("stable")
    releases.get("stable")
    assert asked == [1]


def test_only_the_used_parts_of_a_release_are_kept_while_reading():
    full = {**rel("v2.35.9"), "body": "notes", "author": {"login": "x", "html_url": "https://github.com/x"},
            "assets": [{"name": "a.zip", "uploader": {"login": "x"}}] * 3}
    got = json.loads(json.dumps([full]), object_hook=releases._slim)
    assert got == [{k: full[k] for k in releases.FIELDS}]


def test_a_fetch_reads_with_slim_and_skips_an_entry_without_a_tag(monkeypatch):
    hooks = []

    class Resp(FakeResp):
        def json(self, **kw):
            hooks.append(kw.get("object_hook"))
            return super().json(**kw)
    monkeypatch.setattr(releases.requests, "get", lambda *a, **k: Resp([{"id": 1}, rel("v2.35.9")]))
    out = releases.get()
    assert [r["tag"] for r in out["releases"]] == ["v2.35.9"] and out["error"] is None
    assert hooks == [releases._slim]


def test_the_image_limits_the_memory_kept_after_use():
    """Without these the panel grew by up to 200 MB over a few days of release checks."""
    docker = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    for setting in ("MALLOC_ARENA_MAX=2", "MALLOC_MMAP_THRESHOLD_=131072", "MALLOC_TRIM_THRESHOLD_=131072"):
        assert setting in docker

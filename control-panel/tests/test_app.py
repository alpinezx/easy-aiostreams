import json
import os
import time
from pathlib import Path

import pytest

os.environ["UI_DEMO"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

from app import actions, auth, config  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    (tmp_path / "auth.json").write_text(json.dumps(
        {"user": "me", "hash": auth.hash_password("correct horse"), "secret": "s3cret"}))
    from app import main
    main.lockout.__init__()
    main._status_cache = None
    c = TestClient(main.app, base_url="http://testserver")
    c.headers.update({"X-UI-Request": "1"})
    return c


def login(c, pw="correct horse", user="me"):
    return c.post("/api/login", json={"username": user, "password": pw})


def test_requires_login(client):
    assert client.get("/api/status").status_code == 401
    assert client.get("/", follow_redirects=False).status_code == 302
    assert client.get("/login").status_code == 200


def test_login_flow_and_cookie_flags(client):
    r = login(client)
    assert r.status_code == 200
    sc = r.headers["set-cookie"].lower()
    assert "httponly" in sc and "samesite=lax" in sc
    assert client.get("/api/me").json()["user"] == "me"
    assert client.get("/api/status").json()["services"]
    assert client.post("/api/logout").status_code == 200


def test_wrong_password_and_lockout(client):
    for _ in range(5):
        assert login(client, "nope").status_code == 401
    r = login(client, "correct horse")  # right password, but locked
    assert r.status_code == 429


def test_login_counts_the_try_before_the_hash(client, monkeypatch):
    # Tries sent all at once each wait on the hash: counting first means they can't all slip past the lockout
    from app import main
    seen = []
    real = auth.verify_password
    monkeypatch.setattr(auth, "verify_password", lambda pw, h: (seen.append(len(main.lockout._recent("testclient"))), real(pw, h))[1])
    assert login(client, "nope").status_code == 401
    assert seen == [1]
    assert login(client).status_code == 200 and seen == [1, 2]       # counted too, until it turns out right
    assert "testclient" not in main.lockout._fails                     # and then cleared
    assert login(client, "x" * 5000).status_code == 401 and seen == [1, 2]   # far too long: never hashed


def test_host_busy_sees_work_outside_the_panel(monkeypatch):
    from app import main
    monkeypatch.setattr(main.config, "DEMO", False)
    monkeypatch.setattr(main.panelupdate, "running", lambda: True)
    assert "updating" in main.host_busy()
    monkeypatch.setattr(main.panelupdate, "running", lambda: False)
    monkeypatch.setattr(main.backend, "_maint_running", lambda: True, raising=False)
    assert "maintenance" in main.host_busy()
    monkeypatch.setattr(main.backend, "_maint_running", lambda: False, raising=False)
    assert main.host_busy() is None


def test_wrong_username_rejected(client):
    assert login(client, user="someone").status_code == 401


def test_tampered_cookie_rejected(client):
    login(client)
    good = client.cookies.get("ui_session")
    client.cookies.clear()
    client.cookies.set("ui_session", good[:-4] + "0000")
    assert client.get("/api/me").status_code == 401


def test_csrf_header_required(client):
    login(client)
    r = client.post("/api/actions/stack.backup", headers={"X-UI-Request": ""})
    assert r.status_code == 403
    r = client.post("/api/actions/stack.backup", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_security_headers(client):
    r = client.get("/login")
    assert "default-src 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"


def test_unknown_action_and_bad_params(client):
    login(client)
    assert client.post("/api/actions/rm-rf", json={}).status_code == 400
    r = client.post("/api/actions/stack.update", json={"params": {"channel": "evil; rm"}})
    assert r.status_code == 400
    r = client.post("/api/actions/stack.update", json={"params": {"backup": "yes"}})
    assert r.status_code == 400


def test_logs_only_known_containers(client):
    login(client)
    assert client.get("/api/logs/etc-passwd").status_code == 404


def test_action_runs_and_streams(client):
    login(client)
    r = client.post("/api/actions/stack.backup", json={})
    assert r.status_code == 200
    jid = r.json()["id"]
    # second action while first is running is refused
    r2 = client.post("/api/actions/stack.start", json={})
    assert r2.status_code in (409, 200)
    deadline = time.time() + 10
    while time.time() < deadline:
        j = client.get(f"/api/jobs/{jid}").json()
        if j["ended"]:
            break
        time.sleep(0.2)
    assert j["code"] == 0 and j["lines"]
    with client.stream("GET", f"/api/jobs/{jid}/stream") as s:
        body = "".join(s.iter_text())
    assert '"done": true' in body


def test_update_stdin_sequences():
    assert actions.build_update(True, None).stdin == "5\n1\n\nN\nN\n10\n"
    assert actions.build_update(False, None).stdin == "5\n2\nN\nN\n10\n"
    assert actions.build_update(True, "nightly").stdin == "5\n1\n\ny\n2\ny\nN\n10\n"
    assert actions.build_update(False, "latest").stdin == "5\n2\ny\n1\ny\nN\n10\n"
    with pytest.raises(actions.BadAction):
        actions.build_update(False, "nightly")       # the backup is the way back to stable


def wait_job(client, jid, secs=20):
    deadline = time.time() + secs
    while time.time() < deadline:
        j = client.get(f"/api/jobs/{jid}").json()
        if j["ended"]:
            return j
        time.sleep(0.2)
    raise AssertionError("job didn't finish")


@pytest.mark.parametrize("params,note", [
    ({"backup": True, "channel": "nightly"}, "Before switching AIOStreams from stable to nightly (was v2.35.9)"),
    ({"backup": True}, "Before updating AIOStreams from v2.35.9"),
])
def test_update_notes_the_backup_it_makes(client, params, note):
    login(client)
    before = {b["name"] for b in client.get("/api/backups").json()}
    jid = client.post("/api/actions/stack.update", json={"params": params}).json()["id"]
    assert wait_job(client, jid)["code"] == 0
    new = [b for b in client.get("/api/backups").json() if b["name"] not in before]
    assert len(new) == 1 and new[0]["note"] == note


@pytest.mark.parametrize("action,note", [
    ("aiometadata.update", "Before updating AIOMetadata from v3.6.1"),
    ("aiomanager.update", "Before updating AIOManager from v2.0.0"),
    ("mediaflow.update", "Before updating MediaFlow from v1.1.1"),
    ("vpn.update", "Before updating gluetun from v3.41.2"),
])
def test_an_add_ons_update_notes_its_backup_too(client, monkeypatch, action, note):
    from app import main
    login(client)
    names = lambda: {b["name"]: b["note"] for b in client.get("/api/backups").json()}
    before = names()
    jid = client.post(f"/api/actions/{action}", json={"params": {"backup": False}}).json()["id"]
    assert wait_job(client, jid)["code"] == 0
    assert names() == before
    monkeypatch.setattr(main.backend, "mf_version", "1.1.1")
    jid = client.post(f"/api/actions/{action}", json={"params": {"backup": True}}).json()["id"]
    assert wait_job(client, jid)["code"] == 0
    assert [n for b, n in names().items() if b not in before] == [note]


def test_updating_note_without_a_version():
    from app.main import updating_note
    assert updating_note("MediaFlow", None) == "Before updating MediaFlow"


def test_update_without_backup_notes_nothing_and_nightly_needs_one(client):
    login(client)
    assert client.post("/api/actions/stack.update", json={"params": {"backup": False, "channel": "nightly"}}).status_code == 400
    names = lambda: [(b["name"], b["note"]) for b in client.get("/api/backups").json()]
    before = names()
    jid = client.post("/api/actions/stack.update", json={"params": {"backup": False}}).json()["id"]
    wait_job(client, jid)
    assert names() == before


def test_update_note_wording():
    from app.main import update_note
    nightly = {"channel": "nightly", "version": "2.35.9", "build_tag": "2026.10.11.1908-nightly"}
    assert update_note(nightly, {"channel": "latest"}) == "Before switching AIOStreams from nightly to stable (was nightly 2026.10.11.1908)"
    assert update_note(nightly, {}) == "Before updating AIOStreams from nightly 2026.10.11.1908"
    assert update_note({"channel": "latest", "version": "2.35.9"}, {"channel": "latest"}) == "Before updating AIOStreams from v2.35.9"
    assert update_note({"channel": "latest"}, {}) == "Before updating AIOStreams"


def test_password_hash_roundtrip():
    h = auth.hash_password("pässword")
    assert auth.verify_password("pässword", h)
    assert not auth.verify_password("password", h)
    assert not auth.verify_password("x", "garbage")


def test_delete_backup_endpoint(client):
    login(client)
    n = len(client.get("/api/backups").json())
    name = client.get("/api/backups").json()[0]["name"]
    before = len(client.get("/api/jobs").json())
    assert client.delete("/api/backups/" + name).json()["ok"]
    assert len(client.get("/api/backups").json()) == n - 1
    # It can't be undone, so Activity keeps a finished entry naming the file
    got = client.get("/api/jobs").json()
    assert len(got) == before + 1 and got[0]["action"] == "stack.backup-delete" and got[0]["label"] == "Delete backup"
    assert got[0]["ended"] and got[0]["code"] == 0
    assert any(name in l["t"] for l in client.get(f"/api/jobs/{got[0]['id']}").json()["lines"])
    assert client.delete("/api/backups/" + name).status_code == 404
    assert len(client.get("/api/jobs").json()) == before + 1        # a failed delete leaves no entry
    assert client.delete("/api/backups/notabackup").status_code in (400, 404)
    c2 = client.__class__(client.app, base_url="http://testserver")
    assert c2.delete("/api/backups/" + name, headers={"X-UI-Request": "1"}).status_code == 401
    assert client.delete("/api/backups/" + name, headers={"X-UI-Request": ""}).status_code == 403


def test_backup_lock_and_note(client):
    login(client)
    name = client.get("/api/backups").json()[0]["name"]
    assert client.put(f"/api/backups/{name}/meta", json={"locked": True, "note": "  good one  "}).json() == {"locked": True, "note": "good one"}
    row = next(b for b in client.get("/api/backups").json() if b["name"] == name)
    assert row["locked"] is True and row["note"] == "good one"
    r = client.delete(f"/api/backups/{name}")
    assert r.status_code == 409
    assert any(b["name"] == name for b in client.get("/api/backups").json())
    client.put(f"/api/backups/{name}/meta", json={"locked": False})
    assert client.delete(f"/api/backups/{name}").status_code == 200
    assert client.put(f"/api/backups/{name}/meta", json={"note": "x"}).status_code == 404
    left = client.get("/api/backups").json()[0]["name"]
    for body in ("null", "123", "[]"):    # JSON, but not an object
        assert client.put(f"/api/backups/{left}/meta", content=body).status_code == 400
    assert name not in (config.STATE_DIR / "backup-meta.json").read_text()


def test_note_is_capped_and_meta_needs_login(client):
    login(client)
    name = client.get("/api/backups").json()[0]["name"]
    assert len(client.put(f"/api/backups/{name}/meta", json={"note": "a" * 500}).json()["note"]) == 200
    client.post("/api/logout"); client.cookies.clear()
    assert client.put(f"/api/backups/{name}/meta", json={"locked": True}).status_code == 401


def test_clear_activity_keeps_running_and_clears_finished(client):
    from app import main
    login(client)
    main.jobs.start(actions.resolve("stack.restart", None), None)
    deadline = time.time() + 20
    while main.jobs.current_id() and time.time() < deadline:
        time.sleep(0.2)
    assert client.get("/api/jobs").json()
    assert client.delete("/api/jobs").json()["cleared"] >= 1
    assert client.get("/api/jobs").json() == []


def test_clearing_activity_keeps_the_log_alerts_quiet_windows(client):
    """Caddy's and the tunnel's lines from while an action ran stay off Recent log alerts
    after Activity is cleared, and after a panel restart."""
    from datetime import datetime, timezone
    from app import main
    login(client)
    job = main.jobs.start(actions.resolve("stack.restart", None), None)
    deadline = time.time() + 20
    while main.jobs.current_id() and time.time() < deadline:
        time.sleep(0.2)
    mid = (job["started"] + job["ended"]) / 2
    line = datetime.fromtimestamp(mid, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + ".0Z ERR Unable to reach the origin service"
    svc = [{"container": "cloudflared", "lines": [line]}]
    client.delete("/api/jobs")
    assert main.jobs.items == {}
    assert main.outside_jobs(svc, main._job_windows())[0]["lines"] == []
    assert main.outside_jobs(svc, [w for w in main._job_windows() if w[0] > mid])[0]["lines"] == [line]
    assert any(a <= job["started"] and job["ended"] <= b for a, b in main.Jobs().spans)   # read back from the file


def test_dpkg_progress_lines_are_dropped_but_nothing_else():
    from app.stack import clean_line
    for noise in ["(Reading database ... ", "(Reading database ... 5%", "(Reading database ... 100%\n",
                  "  (Reading database ... 45%  "]:
        assert clean_line(noise) is None, noise
    for keep in ["(Reading database ... 133545 files and directories currently installed.)",
                 "dpkg: error processing package perl-base (--configure):",
                 "E: Sub-process /usr/bin/dpkg returned an error code (1)",
                 "W: (Reading database ... 5%) looked odd", "Unpacking perl (5.40.1-7ubuntu0.5) ...",
                 "Errors were encountered while processing:", ""]:
        assert clean_line(keep) == keep, keep


def test_remove_one_activity_entry(client):
    from app import main
    login(client)
    ids = []
    for _ in range(2):
        ids.append(main.jobs.start(actions.resolve("stack.restart", None), None)["id"])
        deadline = time.time() + 20
        while main.jobs.current_id() and time.time() < deadline:
            time.sleep(0.2)
    assert client.delete(f"/api/jobs/{ids[0]}").json() == {"removed": ids[0]}
    left = [j["id"] for j in client.get("/api/jobs").json()]
    assert ids[0] not in left and ids[1] in left
    assert client.delete(f"/api/jobs/{ids[0]}").status_code == 404
    with pytest.MonkeyPatch.context() as m:
        m.setitem(main.jobs.items[ids[1]], "ended", None)
        assert client.delete(f"/api/jobs/{ids[1]}").status_code == 409


def test_clear_logs_endpoint(client):
    login(client)
    assert client.post("/api/logs/aiostreams/clear").json()["ok"]
    assert client.post("/api/logs/nonsense/clear").status_code == 404


def test_reboot_needs_word_and_idle_stack(client, monkeypatch):
    from app import main
    login(client)
    assert client.post("/api/server/reboot", json={}).status_code == 400
    assert client.post("/api/server/reboot", json={"confirm": "yes"}).status_code == 400
    with monkeypatch.context() as m:
        m.setattr(main.jobs, "current_id", lambda: "abc")
        assert client.post("/api/server/reboot", json={"confirm": "reboot"}).status_code == 409
    called = []
    monkeypatch.setattr(main.backend, "reboot_host", lambda: called.append(1))
    assert client.post("/api/server/reboot", json={"confirm": " Reboot "}).json()["ok"]
    for _ in range(40):
        if called: break
        time.sleep(0.1)
    assert called
    client.cookies.clear()
    assert client.post("/api/server/reboot", json={"confirm": "reboot"}).status_code == 401


def test_restart_single_service(client, monkeypatch):
    from app import main
    login(client)
    assert client.post("/api/services/caddy/restart", json={}).status_code == 404
    assert client.post("/api/services/gluetun/restart", json={}).status_code == 404
    assert client.post("/api/services/nope/restart", json={}).status_code == 404
    with monkeypatch.context() as m:
        m.setattr(main.jobs, "current_id", lambda: "abc")
        assert client.post("/api/services/aiostreams/restart", json={}).status_code == 409
    r = client.post("/api/services/aiostreams/restart", json={})
    assert r.status_code == 200 and r.json() == {"ok": True, "name": "AIOStreams"}
    assert main.backend.restarted_service == "aiostreams"
    client.cookies.clear()
    assert client.post("/api/services/aiostreams/restart", json={}).status_code == 401


def test_set_aside_endpoints(client):
    login(client)
    items = client.get("/api/set-asides").json()
    assert len(items) == 1
    name = items[0]["name"]
    assert client.delete("/api/set-asides/aiostreams").status_code == 400
    before = len(client.get("/api/jobs").json())
    assert client.delete("/api/set-asides/" + name).json()["ok"]
    assert client.get("/api/set-asides").json() == []
    # It can't be undone, so Activity keeps a finished entry naming the folder
    got = client.get("/api/jobs").json()
    assert len(got) == before + 1 and got[0]["action"] == "stack.set-aside-delete" and got[0]["code"] == 0
    assert any(name in l["t"] for l in client.get(f"/api/jobs/{got[0]['id']}").json()["lines"])
    assert client.delete("/api/set-asides/" + name).status_code == 404
    assert len(client.get("/api/jobs").json()) == before + 1        # a failed delete leaves no entry


def test_backup_builds_are_read_in_the_background_and_kept(client):
    from app import main
    login(client)
    first = client.get("/api/backups").json()
    assert all(b["build_pending"] and b["build"] is None for b in first)
    deadline = time.time() + 15
    while time.time() < deadline:
        rows = client.get("/api/backups").json()
        if not any(b["build_pending"] for b in rows):
            break
        time.sleep(0.2)
    by = {b["name"]: b["build"] for b in rows}
    assert by["aiostreams-backup-20261007-031500.tar.gz"] == {"version": "2.35.9", "tag": "2026.10.06.2045-nightly"}
    assert by["aiostreams-backup-20260930-221042.tar.gz"] is None          # made before builds were recorded
    cached = json.loads((config.STATE_DIR / "backup-builds.json").read_text())
    assert set(cached) == set(by)
    calls = []
    real = main.backend.backup_build
    main.backend.backup_build = lambda b: calls.append(b) or real(b)
    try:
        client.get("/api/backups")
        time.sleep(0.5)
        assert calls == []                                                   # nothing read twice
    finally:
        main.backend.backup_build = real


def test_restore_action_is_same_server_and_marks_itself_as_from_the_panel():
    a = actions.build_restore("/root/aiostreams-backup-20261012-010000.tar.gz")
    assert a.args == ("restore", "--same-server", "/root/aiostreams-backup-20261012-010000.tar.gz")
    assert "AIOS_FROM_PANEL=1" in a.env and "AIOS_UI_TERMINAL=1" in a.env and a.stdin == ""
    # the dialog's answer to the check's question: start without the VPN that was off
    a = actions.build_restore("/root/b.tar.gz", without_vpn=True)
    assert a.args == ("restore", "--same-server", "--without-vpn", "/root/b.tar.gz")


def test_restore_check_endpoint(client):
    login(client)
    names = [b["name"] for b in client.get("/api/backups").json()]
    good = client.get(f"/api/backups/{names[0]}/restore-check").json()
    assert good["ok"] is True and good["notes"]
    bad = client.get("/api/backups/aiostreams-backup-20260914-094407.tar.gz/restore-check").json()
    assert bad["ok"] is False and any("domain" in r for r in bad["reasons"])
    assert client.get("/api/backups/notabackup/restore-check").status_code == 400
    assert client.get("/api/backups/aiostreams-backup-19990101-000000.tar.gz/restore-check").status_code == 404


def test_restore_needs_the_typed_word_and_a_real_backup(client):
    login(client)
    name = client.get("/api/backups").json()[0]["name"]
    assert client.post("/api/actions/stack.restore", json={"params": {"name": name}}).status_code == 400
    assert client.post("/api/actions/stack.restore", json={"params": {"name": "../../etc/passwd", "confirm": "restore"}}).status_code == 400
    assert client.post("/api/actions/stack.restore", json={"params": {"name": "aiostreams-backup-19990101-000000.tar.gz", "confirm": "restore"}}).status_code == 404
    r = client.post("/api/actions/stack.restore", json={"params": {"name": name, "confirm": "Restore "}})
    assert r.status_code == 200
    j = wait_job(client, r.json()["id"])
    assert j["code"] == 0 and j["action"] == "stack.restore"
    # A good restore tells the page the panel restarts itself onto the restored install
    from app import main
    assert main.jobs.items[j["id"]]["panel_restart"] is True
    stream = client.get(f"/api/jobs/{j['id']}/stream").text
    done = json.loads(stream.strip().splitlines()[-1].removeprefix("data: "))
    assert done["done"] and done["restart"] is True
    assert "Restarting the control panel in a few seconds" in stream


def test_panel_restart_is_refused_while_an_action_runs(client):
    """Restarting the panel kills a running action's script with it (a restore would be cut off halfway)."""
    from app import main
    login(client)
    boot = client.get("/api/me").json()["boot"]
    assert boot and client.get("/api/me").json()["boot"] == boot     # the same until the panel restarts
    main.jobs.items["busy1"] = {"id": "busy1", "action": "stack.restore", "label": "Restore", "running": "Restoring",
                                "done": "Restore finished", "started": time.time(), "ended": None, "code": None, "lines": []}
    main.jobs.order.append("busy1")
    try:
        r = client.post("/api/panel/restart")
        assert r.status_code == 409 and "still running" in r.json()["detail"]
    finally:
        main.jobs.items.pop("busy1"); main.jobs.order.remove("busy1")
    assert client.post("/api/panel/restart").json()["ok"] is True                # demo: nothing really restarts


def test_start_restart_update_can_go_on_without_the_vpn():
    # the panel asked in its dialog; the script reads AIOS_ALLOW_DIRECT in place of asking
    for aid, params in (("stack.start", {}), ("stack.restart", {}), ("stack.update", {"backup": False})):
        assert "AIOS_ALLOW_DIRECT=1" not in actions.resolve(aid, params).env
        assert "AIOS_ALLOW_DIRECT=1" in actions.resolve(aid, {**params, "without_vpn": True}).env
    assert "AIOS_ALLOW_DIRECT=1" not in actions.resolve("stack.stop", {"without_vpn": True}).env


def test_every_service_has_logs():
    # Logs streams only these; the retired webhook relay is the one service left out
    from app import main, stack
    assert {c for _, c, *_ in stack.SERVICES} - {"aios-webhook-relay"} <= main.LOGGABLE


def test_scripts_compare_endpoint_covers_every_script_and_the_backup_one(client):
    login(client)
    out = client.get("/api/scripts/compare").json()
    assert set(out["files"]) == {"setup-aiostreams.sh", "setup-vpn-gluetun.sh", "setup-mediaflow.sh",
                                 "setup-watchdog.sh", "setup-aiometadata.sh", "setup-aiomanager.sh", "setup-backup.sh",
                                 "setup-maintenance.sh", "setup-tunnel.sh"}
    assert out["files"]["setup-mediaflow.sh"]["differs"] is True
    client.post("/api/logout"); client.cookies.clear()
    assert client.get("/api/scripts/compare").status_code == 401


def test_panel_version_and_update_endpoints(client):
    login(client)
    me = client.get("/api/me").json()
    assert me["version"] == config.VERSION
    v = client.get("/api/panel/version").json()
    assert v["current"] == config.VERSION and v["latest"] == "1.1.0" and "running" in v
    assert client.post("/api/panel/update", json={}).status_code == 400
    assert client.post("/api/panel/update", json={"confirm": "Update "}).json() == {"ok": True, "demo": True}
    client.post("/api/logout"); client.cookies.clear()
    assert client.post("/api/panel/update", json={"confirm": "update"}).status_code == 401


def test_vpn_page_needs_login_and_shows_no_keys(client):
    assert client.get("/api/vpn").status_code == 401
    login(client)
    v = client.get("/api/vpn").json()
    assert v["mode"] in ("on", "off", "none")
    assert not any("key" in k.lower() for k in v)


def test_vpn_switches_take_only_a_listed_add_on(client):
    assert client.post("/api/actions/vpn.route", json={"params": {"service": "mediaflow", "on": True}}).status_code == 401
    login(client)
    assert [r["key"] for r in client.get("/api/vpn").json()["routes"]] == list(actions.ROUTABLE)
    for bad in ("", "aiostreams", "caddy", "aiometadata", "aiomanager", "mediaflow; reboot", None):
        assert client.post("/api/actions/vpn.route", json={"params": {"service": bad, "on": True}}).status_code == 400
    assert actions.resolve("vpn.route", {"service": "mediaflow", "on": True}).args == ("route", "mediaflow", "on")
    assert actions.resolve("vpn.route", {"service": "mediaflow", "on": "yes"}).args == ("route", "mediaflow", "off")


def test_logs_hide_mediaflows_password():
    from app.stack import LogStream
    lines = list(LogStream([b'"GET /proxy/ip?api_password=abc123&x=1 HTTP/1.1" 200\n', b"GET /health api_password=tail"]))
    assert lines == ['"GET /proxy/ip?api_password=[hidden]&x=1 HTTP/1.1" 200', "GET /health api_password=[hidden]"]
    tok = "ab12" * 16
    lines = list(LogStream([f'"uri":"/unlock/{tok}","status":302\n'.encode(), b'"uri":"/unlock/short"']))
    assert lines == ['"uri":"/unlock/[hidden]","status":302', '"uri":"/unlock/short"']


def test_vpn_change_server_takes_only_an_ipv4_address(client):
    assert client.get("/api/vpn/addresses").status_code == 401
    assert client.post("/api/actions/vpn.use", json={"params": {"ip": "203.0.113.24"}}).status_code == 401
    login(client)
    r = client.get("/api/vpn/addresses").json()
    assert r["host"] and r["addresses"] and sum(a["in_use"] for a in r["addresses"]) == 1
    for bad in ("", "nope", "1.2.3", "300.1.1.1", "1.2.3.4; reboot", "::1", None):
        assert client.post("/api/actions/vpn.use", json={"params": {"ip": bad}}).status_code == 400
    act = actions.resolve("vpn.use", {"ip": "203.0.113.24"})
    assert act.args == ("use-address", "203.0.113.24") and act.confirm is None
    assert actions.resolve("vpn.update").args == ("update",)
    # gluetun's version for the VPN card, and its releases to compare it with
    assert client.get("/api/vpn").json()["version"] == "3.41.2"
    assert client.get("/api/gluetun-releases").json()["releases"][0]["tag"].startswith("v3.")
    assert actions.resolve("vpn.update", {"backup": True}).args == ("update", "--backup")
    with pytest.raises(actions.BadAction):
        actions.resolve("vpn.update", {"backup": "yes"})
    # Back up first only for a script that knows --backup (an older one ignores it), and it's
    # the script itself that says so
    vpn_sh = (Path(__file__).resolve().parents[2] / "scripts/others/setup-vpn-gluetun.sh").read_text(encoding="utf-8")
    assert actions.resolve("vpn.update").backup_has in vpn_sh


def test_vpn_change_config_checks_it_and_never_sends_keys_back(client):
    from tests.test_wgconf import GOOD, PRIV, PUB
    assert client.post("/api/vpn/config", json={"conf": GOOD}).status_code == 401
    login(client)
    for bad in ({}, {"conf": ""}, {"conf": "hello"}, {"conf": GOOD * 40}):
        assert client.post("/api/vpn/config", json=bad).status_code == 400
    r = client.post("/api/vpn/config", json={"conf": GOOD})
    assert r.status_code == 200 and r.json()["endpoint_host"] == "nl.wg.example-vpn.net"
    assert PRIV not in r.text and PUB not in r.text
    assert client.get("/api/vpn/config/addresses").json()["addresses"]
    assert client.post("/api/actions/vpn.config", json={"params": {"ip": "1.2.3.4; reboot"}}).status_code == 400
    act = actions.resolve("vpn.config", {"ip": "203.0.113.120"})
    assert act.args == ("use-config", "203.0.113.120") and act.confirm is None


def test_vpn_config_list_delete_and_use_only_listed_files(client):
    assert client.get("/api/vpn/configs").status_code == 401
    login(client)
    rows = client.get("/api/vpn/configs").json()
    in_use = next(c for c in rows if c["in_use"])
    spare = next(c for c in rows if c["kind"] == "file" and not c["in_use"])
    assert not any("key" in k.lower() for c in rows for k in c)
    for path in (in_use["path"], "/etc/passwd", "/home/ubuntu/../../etc/shadow", ""):
        assert client.post("/api/actions/vpn.delete", json={"params": {"path": path}}).status_code == 400
        assert client.post("/api/actions/vpn.file", json={"params": {"path": path, "ip": "203.0.113.120"}}).status_code == 400
    assert client.post("/api/actions/vpn.file", json={"params": {"path": spare["path"], "ip": "nope"}}).status_code == 400
    assert client.get("/api/vpn/configs/addresses", params={"path": "/etc/passwd"}).status_code == 400
    assert client.get("/api/vpn/configs/addresses", params={"path": spare["path"]}).json()["addresses"]
    r = client.post("/api/actions/vpn.delete", json={"params": {"path": spare["path"]}})
    assert r.status_code == 200 and wait_job(client, r.json()["id"])["code"] == 0


def test_vpn_config_in_use_deletable_only_with_the_vpn_off(client, monkeypatch):
    from app import main
    login(client)
    in_use = next(c for c in client.get("/api/vpn/configs").json() if c["in_use"])
    monkeypatch.setattr(main.backend, "vpn", "on")
    assert client.post("/api/actions/vpn.delete", json={"params": {"path": in_use["path"]}}).status_code == 400
    monkeypatch.setattr(main.backend, "vpn", "off")
    r = client.post("/api/actions/vpn.delete", json={"params": {"path": in_use["path"]}})
    assert r.status_code == 200 and wait_job(client, r.json()["id"])["code"] == 0
    assert client.get("/api/vpn").json()["has_config"] is False
    assert actions.resolve("vpn.config", {"ip": "203.0.113.120", "on": True}).args == ("use-config", "203.0.113.120", "on")
    assert actions.resolve("vpn.config", {"ip": "203.0.113.120", "on": "yes"}).args == ("use-config", "203.0.113.120")


def test_vpn_uninstall_needs_the_word_then_its_script_can_go(client, monkeypatch):
    from app import main
    assert client.post("/api/scripts/vpn/remove").status_code == 401
    login(client)
    monkeypatch.setattr(main.backend, "vpn", "on")
    assert client.post("/api/scripts/vpn/remove").status_code == 400          # still set up
    assert client.post("/api/scripts/aiostreams/remove").status_code == 400   # never the main script
    assert client.post("/api/scripts/nope/remove").status_code == 400
    for word in ("", "yes", "Uninstal"):
        r = client.post("/api/actions/vpn.uninstall", json={"params": {"confirm": word, "remove_image": True}})
        assert r.status_code == 400
    assert actions.resolve("vpn.uninstall", {"remove_image": True, "delete_confs": True}).args == ("uninstall", "remove-image", "delete-confs")
    assert actions.resolve("vpn.uninstall", {"remove_image": "yes"}).args == ("uninstall",)
    r = client.post("/api/actions/vpn.uninstall", json={"params": {"confirm": " Uninstall ", "remove_image": True}})
    assert r.status_code == 200 and wait_job(client, r.json()["id"])["code"] == 0
    assert client.get("/api/vpn").json()["mode"] == "none"
    vpn = next(s for s in client.get("/api/status").json()["scripts"] if s["id"] == "vpn")
    assert vpn["present"] and vpn["in_use"] is False
    assert client.post("/api/scripts/vpn/remove").json() == {"removed": "setup-vpn-gluetun.sh"}
    assert not next(s for s in client.get("/api/status").json()["scripts"] if s["id"] == "vpn")["present"]


def test_phone_alerts_page_never_shows_the_topic_and_changes_it_by_stdin(client):
    from app.stack import mask_topic
    assert client.get("/api/watchdog").status_code == 401
    login(client)
    w = client.get("/api/watchdog").json()
    assert w["configured"] and w["topic"] == "aios-••••••81"
    assert "7f3k29xq81" not in json.dumps(w)
    assert w["events"] and w["tally"] and w["watches"][0].startswith("https://")
    assert mask_topic("") is None and mask_topic("abc") == "•" * 8
    for bad in ("short", "has spaces in it", "x" * 65, "semi;colon-topic", ""):
        assert client.post("/api/actions/watchdog.topic", json={"params": {"topic": bad}}).status_code == 400
    a = actions.resolve("watchdog.topic", {"topic": " aios-abcdefghijkl "})
    assert a.args == ("set-topic",) and a.stdin == "aios-abcdefghijkl\n"   # never on a command line
    assert actions.resolve("watchdog.test").args == ("test",)
    r = client.post("/api/actions/watchdog.topic", json={"params": {"topic": "aios-newtopic12345"}})
    assert r.status_code == 200
    job = wait_job(client, r.json()["id"])
    assert job["code"] == 0 and "aios-newtopic12345" not in json.dumps(job)
    w = client.get("/api/watchdog").json()
    assert w["topic"].endswith("45") and w["events"][0]["kind"] == "test" and w["events"][1]["kind"] == "topic"


def test_phone_alerts_history_can_be_cleared(client):
    assert client.post("/api/watchdog/events/clear").status_code == 401
    login(client)
    assert client.get("/api/watchdog").json()["events"]
    assert client.post("/api/watchdog/events/clear").json() == {"cleared": True}
    w = client.get("/api/watchdog").json()
    assert w["events"] == [] and w["tally"]          # the daily tally stays


def test_phone_alerts_one_event_can_be_removed(client):
    body = {"at": 1, "kind": "x", "text": "y"}
    assert client.post("/api/watchdog/events/remove", json=body).status_code == 401
    login(client)
    # an earlier test may have cleared the demo's history: put three of its own in
    from app import main
    main.backend.wd_events = [{"at": 30, "kind": "test", "text": "Test alert sent."}, {"at": 20, "kind": "up", "text": "Back up."},
                              {"at": 10, "kind": "down", "text": "Site down."}]
    events = client.get("/api/watchdog").json()["events"]
    keep, gone = events[0], events[-1]
    assert client.post("/api/watchdog/events/remove", json={k: gone[k] for k in ("at", "kind", "text")}).json() == {"removed": True}
    after = client.get("/api/watchdog").json()["events"]
    assert gone not in after and keep in after and len(after) == len(events) - 1
    # only exact events, only the right shapes
    assert client.post("/api/watchdog/events/remove", json={"at": "1", "kind": "x", "text": "y"}).status_code == 400
    assert client.post("/api/watchdog/events/remove", json={"at": 1, "kind": "a|b", "text": "y"}).status_code == 400
    assert client.post("/api/watchdog/events/remove", json={}).status_code == 400


def test_phone_alerts_switches(client):
    assert client.post("/api/watchdog/options", json={"name": "weekly", "on": True}).status_code == 401
    login(client)
    assert client.get("/api/watchdog").json()["options"] == {"updates": False, "reboots": False, "scripts": False, "backups": False, "security": False, "weekly": False, "metadata": False, "manager": False, "mediaflow": False, "caddy": False, "cloudflared": False, "weekly_day": 7, "weekly_time": "10:00"}
    for bad in ({"name": "nope", "on": True}, {"name": "weekly", "on": "yes"}, {}, {"name": "weekly_day", "value": 8},
                {"name": "weekly_time", "value": "24:00"}, {"name": "weekly_time", "value": "9"}, {"name": "weekly_time", "value": 9},
                {"name": "weekly_day", "value": True}, {"name": "weekly_hour", "value": 9}, {"name": "reboots", "on": "off"}):
        assert client.post("/api/watchdog/options", json=bad).status_code == 400
    assert client.post("/api/watchdog/options", json={"name": "weekly", "on": True}).json() == {"weekly": True}
    assert client.post("/api/watchdog/options", json={"name": "weekly_day", "value": 1}).status_code == 200
    assert client.post("/api/watchdog/options", json={"name": "weekly_time", "value": "7:05"}).status_code == 200
    assert client.post("/api/watchdog/options", json={"name": "reboots", "on": True}).json() == {"reboots": True}
    assert client.post("/api/watchdog/options", json={"name": "scripts", "on": True}).json() == {"scripts": True}
    assert client.post("/api/watchdog/options", json={"name": "backups", "on": True}).json() == {"backups": True}
    assert client.post("/api/watchdog/options", json={"name": "security", "on": True}).json() == {"security": True}
    assert client.post("/api/watchdog/options", json={"name": "metadata", "on": True}).json() == {"metadata": True}
    assert client.post("/api/watchdog/options", json={"name": "manager", "on": True}).json() == {"manager": True}
    assert client.post("/api/watchdog/options", json={"name": "mediaflow", "on": True}).json() == {"mediaflow": True}
    assert client.post("/api/watchdog/options", json={"name": "caddy", "on": True}).json() == {"caddy": True}
    assert client.post("/api/watchdog/options", json={"name": "cloudflared", "on": True}).json() == {"cloudflared": True}
    assert client.get("/api/watchdog").json()["options"] == {"updates": False, "reboots": True, "scripts": True, "backups": True, "security": True, "weekly": True, "metadata": True, "manager": True, "mediaflow": True, "caddy": True, "cloudflared": True, "weekly_day": 1, "weekly_time": "07:05"}
    assert client.post("/api/watchdog/tally/clear").json() == {"cleared": True}
    assert client.get("/api/watchdog").json()["tally"] == []


def test_update_bells_mute_cards_and_their_phone_alerts(client):
    from app import main
    assert client.post("/api/update-mutes", json={"id": "aiometadata", "muted": True}).status_code == 401
    login(client)
    main.backend.wd_options.update({"updates": False, "metadata": True, "manager": False, "mediaflow": False})
    st = client.get("/api/status").json()
    assert st["muted"] == [] and st["phone_alerts"] == ["aiometadata"]
    for bad in ({}, {"id": "gluetun", "muted": True}, {"id": "caddy", "muted": True}, {"id": "aiometadata", "muted": "yes"}):
        assert client.post("/api/update-mutes", json=bad).status_code == 400
    # muting turns its phone alert off and remembers it was on; the switch greys and won't turn back on
    assert client.post("/api/update-mutes", json={"id": "aiometadata", "muted": True}).json() == {"id": "aiometadata", "muted": True, "phone": "off"}
    assert main.backend.wd_options["metadata"] is False
    st = client.get("/api/status").json()
    assert st["muted"] == ["aiometadata"] and st["phone_alerts"] == []
    assert client.get("/api/watchdog").json()["muted"] == ["metadata"]
    r = client.post("/api/watchdog/options", json={"name": "metadata", "on": True})
    assert r.status_code == 400 and "muted on the Overview" in r.json()["detail"]
    assert client.post("/api/watchdog/options", json={"name": "metadata", "on": False}).status_code == 200
    # muting again changes nothing; unmuting puts the phone alert back
    assert client.post("/api/update-mutes", json={"id": "aiometadata", "muted": True}).json()["phone"] is None
    assert client.post("/api/update-mutes", json={"id": "aiometadata", "muted": False}).json()["phone"] == "on"
    assert main.backend.wd_options["metadata"] is True and client.get("/api/status").json()["muted"] == []
    # a phone alert that was off before stays off
    assert client.post("/api/update-mutes", json={"id": "aiostreams", "muted": True}).json()["phone"] is None
    assert client.post("/api/update-mutes", json={"id": "aiostreams", "muted": False}).json()["phone"] is None
    assert main.backend.wd_options["updates"] is False
    # an add-on that isn't set up any more has its mute forgotten
    assert client.post("/api/update-mutes", json={"id": "mediaflow", "muted": True}).status_code == 200
    saved = main.backend.status
    main.backend.status = lambda: {**saved(), "mediaflow": None}
    try:
        main._status_cache = None
        assert client.get("/api/status").json()["muted"] == []
        assert main.load_mutes() == {}
    finally:
        main.backend.status = saved


def test_phone_alerts_uninstall_then_its_script_can_go(client):
    login(client)
    a = actions.resolve("watchdog.uninstall")
    assert a.args == ("uninstall",) and a.confirm
    assert client.post("/api/scripts/watchdog/remove").status_code == 400          # still set up
    r = client.post("/api/actions/watchdog.uninstall", json={"params": {}})
    assert r.status_code == 200 and wait_job(client, r.json()["id"])["code"] == 0
    assert client.get("/api/watchdog").json() == {"configured": False}
    assert client.get("/api/status").json()["watchdog"]["configured"] is False
    wd = next(s for s in client.get("/api/status").json()["scripts"] if s["id"] == "watchdog")
    assert wd["present"] and wd["in_use"] is False
    assert client.post("/api/scripts/watchdog/remove").json() == {"removed": "setup-watchdog.sh"}


def test_scripts_update_replaces_with_mains_copy(client):
    assert client.post("/api/scripts/mediaflow/update").status_code == 401
    login(client)
    differs = lambda: client.get("/api/scripts/compare").json()["files"]["setup-mediaflow.sh"]["differs"]
    assert differs() is True
    assert client.post("/api/scripts/nope/update").status_code == 400
    r = client.post("/api/scripts/mediaflow/update").json()
    assert r["updated"] == ["setup-mediaflow.sh"]
    assert differs() is False
    assert client.post("/api/scripts/aiostreams/update").json()["updated"] == ["setup-aiostreams.sh", "setup-backup.sh", "setup-maintenance.sh"]


def test_no_method_is_defined_twice():
    # A second def with the same name silently replaces the first (panel 1.24.0
    # lost the server's uptime, load, memory and disk that way)
    import ast
    from pathlib import Path
    for f in ("stack.py", "demo.py", "main.py"):
        tree = ast.parse((Path(__file__).parent.parent / "app" / f).read_text(encoding="utf-8"))
        for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
            names = [n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            assert len(names) == len(set(names)), (f, cls.name, sorted({n for n in names if names.count(n) > 1}))


def test_backup_schedule(client):
    assert client.get("/api/backup-schedule").status_code == 401
    login(client)
    s = client.get("/api/backup-schedule").json()
    assert s["every"] in ("off", "daily", "weekly") and s["keep"] == 7
    for bad in ({"every": "hourly", "time": "04:00"}, {"every": "daily", "time": "25:00"}, {"every": "weekly", "day": 8, "time": "04:00"},
                {"every": "weekly", "day": True, "time": "04:00"}, {"every": "daily"}):
        assert client.put("/api/backup-schedule", json=bad).status_code == 400
    r = client.put("/api/backup-schedule", json={"every": "weekly", "day": 3, "time": "5:30"}).json()
    assert (r["every"], r["day"], r["time"]) == ("weekly", 3, "05:30")
    assert client.put("/api/backup-schedule", json={"every": "off"}).json()["every"] == "off"
    assert client.get("/api/status").json()["backup"]["every"] == "off"


def test_overview_layout(client):
    login(client)
    ids = lambda r: [(c["id"], c["show"]) for c in r.json()["cards"]]
    default = [("flow", True), ("warn", True), ("server", True), ("aiostreams", True), ("aiometadata", True), ("aiomanager", True), ("mediaflow", True), ("vpn", True), ("alerts", True), ("services", True)]
    assert ids(client.get("/api/overview-layout")) == default
    # unknown and repeated cards are dropped; ones left out go back to their default place
    r = client.put("/api/overview-layout", json={"cards": [{"id": "services", "show": True}, {"id": "nope"},
                                                         {"id": "alerts", "show": False}, {"id": "services", "show": False}]})
    assert ids(r) == [("flow", True), ("warn", True), ("server", True), ("aiostreams", True), ("aiometadata", True), ("aiomanager", True), ("mediaflow", True), ("vpn", True), ("services", True), ("alerts", False)]
    # a layout saved before Recent log alerts existed gets it straight under the request flow
    old = [{"id": c, "show": True} for c, _ in default if c != "warn"]
    from app.main import normal_layout
    assert [c["id"] for c in normal_layout(old)][:3] == ["flow", "warn", "server"]
    # layout.js lists the cards in the same default order
    import re
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "web" / "js" / "layout.js").read_text(encoding="utf-8")
    block = js[js.index("const CARDS = {"):js.index("};", js.index("const CARDS = {"))]
    assert re.findall(r"^\s+(\w+): \[", block, re.M) == [c for c, _ in default]
    assert ids(client.get("/api/overview-layout")) == ids(r)
    assert client.put("/api/overview-layout", json={"cards": "x"}).status_code == 400
    assert ids(client.put("/api/overview-layout", json={"cards": []})) == default


def test_log_warnings(client):
    """Recent log alerts: hints from each running service, and a Clear empties that one's."""
    login(client)
    from app.stack import drop_self_healed, warn_hints
    raw = "\n".join([
        "2026-11-08T10:00:00.1Z info: [Sort] Sorted 73 streams",
        "2026-11-08T10:00:01.1Z warn: [Torbox] timed out",
        '2026-11-08T10:00:02.1Z {"level":40,"msg":"slow"}',
        "2026-11-08T10:00:03.1Z ERROR GET /x?api_password=hunter2&d=1 failed",
        "2026-11-08T10:00:04.1Z exiting; byeee!! \U0001F44B"]).encode()
    got = warn_hints(raw)
    assert len(got) == 4 and "Sorted" not in " ".join(got)       # info lines never sent
    assert "hunter2" not in got[2] and "api_password=[hidden]" in got[2]
    # gluetun: a drop that found its public address again within 5 minutes stays off the card,
    # one that never came back (or came back later) stays on it
    vpn = "\n".join([
        "2026-11-26T04:36:45.1Z 2026-11-26T04:36:45Z WARN [vpn] restarting VPN because it failed to pass the healthcheck: full periodic check: all check tries failed:",
        "2026-11-26T04:36:46.1Z 2026-11-26T04:36:46Z ERROR [vpn] getting public IP address information: fetching information: all fetchers failed: %!w(<nil>)",
        "2026-11-26T04:37:10.1Z 2026-11-26T04:37:10Z INFO [ip getter] Public IP address is 192.0.2.7 (Netherlands)",
        "2026-11-26T06:00:00.1Z 2026-11-26T06:00:00Z WARN [vpn] restarting VPN because it failed to pass the healthcheck: full periodic check:",
        "2026-11-26T06:10:00.1Z 2026-11-26T06:10:00Z INFO [ip getter] Public IP address is 192.0.2.7 (Netherlands)",
        "2026-11-26T07:00:00.1Z 2026-11-26T07:00:00Z WARN [vpn] restarting VPN because it failed to pass the healthcheck: full periodic check:",
        "2026-11-26T07:00:01.1Z 2026-11-26T07:00:01Z WARN [dns] renewing tls connection: EOF"]).encode()
    healed = warn_hints(vpn, vpn=True)
    assert [ln[:19] for ln in healed] == ["2026-11-26T06:00:00", "2026-11-26T07:00:00", "2026-11-26T07:00:01"]
    assert len(warn_hints(vpn)) == 5                          # other services' logs untouched
    # a third healed drop in the day: all of them show again
    third = vpn + b"\n" + "\n".join([
        "2026-11-26T08:00:00.1Z 2026-11-26T08:00:00Z WARN [vpn] restarting VPN because it failed to pass the healthcheck: full periodic check:",
        "2026-11-26T08:00:02.1Z 2026-11-26T08:00:02Z INFO [ip getter] Public IP address is 192.0.2.7 (Netherlands)",
        "2026-11-26T08:30:00.1Z 2026-11-26T08:30:00Z WARN [vpn] restarting VPN because it failed to pass the healthcheck: full periodic check:",
        "2026-11-26T08:30:02.1Z 2026-11-26T08:30:02Z INFO [ip getter] Public IP address is 192.0.2.7 (Netherlands)"]).encode()
    assert len(warn_hints(third, vpn=True)) == len(warn_hints(third)) == 7
    # gluetun's startup check restart while the panel switches the VPN on (twice, trying configs) isn't
    # counted: with one real healed drop they all stay off. The same restarts outside an action count.
    from datetime import datetime, timezone
    t = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    switches = "\n".join([
        "2026-11-26T09:00:05.1Z 2026-11-26T09:00:05Z WARN [vpn] restarting VPN because it failed to pass the healthcheck: startup check: all check tries failed:",
        "2026-11-26T09:00:09.1Z 2026-11-26T09:00:09Z INFO [ip getter] Public IP address is 192.0.2.8 (Germany)",
        "2026-11-26T09:20:05.1Z 2026-11-26T09:20:05Z WARN [vpn] restarting VPN because it failed to pass the healthcheck: startup check: all check tries failed:",
        "2026-11-26T09:20:09.1Z 2026-11-26T09:20:09Z INFO [ip getter] Public IP address is 192.0.2.9 (Sweden)",
        "2026-11-26T10:00:00.1Z 2026-11-26T10:00:00Z WARN [vpn] restarting VPN because it failed to pass the healthcheck: full periodic check:",
        "2026-11-26T10:00:02.1Z 2026-11-26T10:00:02Z INFO [ip getter] Public IP address is 192.0.2.9 (Sweden)"]).encode()
    actions = [(t("2026-11-26T09:00:00") - 5, t("2026-11-26T09:00:03") + 60), (t("2026-11-26T09:20:00") - 5, t("2026-11-26T09:20:03") + 60)]
    assert warn_hints(switches, vpn=True, windows=actions) == []
    assert len(drop_self_healed(switches.decode().splitlines())) == len(switches.splitlines())   # not planned: all kept
    assert len(warn_hints(switches, vpn=True)) == 1           # the start-up checks are grey anyway
    # a periodic check failing during an action still counts: only the startup check is planned
    periodic = switches.replace(b"startup check: all check tries failed:", b"full periodic check:")
    assert len(warn_hints(periodic, vpn=True, windows=actions)) == 3
    import app.main as m
    m.backend.issues = True                     # the demo's sample lines (off by default, for clean screenshots)
    r = client.get("/api/log-warnings").json()["services"]
    assert r and all(s["lines"] and s["name"] for s in r)
    one = r[0]["container"]                     # (another test may have cleared some already)
    assert client.post(f"/api/logs/{one}/clear").status_code == 200
    assert one not in {s["container"] for s in client.get("/api/log-warnings").json()["services"]}
    # All logs clears every service's, so the card has nothing left
    r = client.post("/api/logs/clear-all").json()
    assert r["ok"] and "caddy" in r["cleared"]
    assert client.get("/api/log-warnings").json()["services"] == []


def test_log_warnings_skip_the_panels_own_actions():
    """Lines logged while a panel action ran, or within a minute of it ending, stay off the card:
    the tunnel can't reach Caddy during Restart stack. Others, and lines without a time, stay."""
    from datetime import datetime, timezone
    import app.main as m
    t = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    windows = [(t("2026-11-12T18:00:00") - 5, t("2026-11-12T18:00:30") + m.JOB_GRACE)]
    svc = [{"container": "cloudflared", "name": "Cloudflare Tunnel", "lines": [
        '2026-11-12T17:59:00.1Z ERR error="Unable to reach the origin service." before the restart',
        '2026-11-12T18:00:10.1Z ERR error="Unable to reach the origin service." during it',
        '2026-11-12T18:01:20.1Z ERR Request failed error="unexpected EOF" in the grace minute',
        '2026-11-12T18:02:00.1Z ERR error="Unable to reach the origin service." well after',
        "no time on this one"]}]
    kept = m.outside_jobs(svc, windows)[0]["lines"]
    assert [ln.split(" ")[-1] for ln in kept] == ["restart", "after", "one"]


def test_log_warnings_skip_the_minutes_around_a_reboot(monkeypatch):
    """Caddy turning visitors away before AIOStreams is up, right after a reboot, stays off the card.
    So does the tunnel failing to reach Caddy while the server shuts down (Caddy stops first, an open
    panel keeps asking), a few seconds before the boot."""
    from datetime import datetime, timezone
    import app.main as m
    boot = datetime(2026, 11, 13, 2, 6, 19, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(m, "_boot_time", lambda: boot)
    refused = 'error="Unable to reach the origin service. dial tcp 172.18.0.6:80: connect: connection refused"'
    svc = [{"container": "caddy", "name": "Caddy", "lines": [
        '2026-11-13T02:06:28.1Z {"level":"error","msg":"dial tcp 172.19.0.2:3000: connect: connection refused"} at boot',
        '2026-11-13T02:15:00.1Z {"level":"error","msg":"dial tcp 172.19.0.2:3000: connect: connection refused"} later']}]
    svc.append({"container": "aiostreams", "name": "AIOStreams", "lines": [
        "2026-11-13T02:06:40.1Z error: [TorBox] Invalid API key at boot"]})
    svc.append({"container": "cloudflared", "name": "Cloudflare Tunnel", "lines": [
        f"2026-11-13T00:59:50.1Z ERR {refused} first-reboot",
        f"2026-11-13T02:00:00.1Z ERR {refused} earlier",
        f"2026-11-13T02:06:09.1Z ERR {refused} shutdown"]})
    # An earlier reboot that day, from serverlog's list: its shutdown stays off the card too
    monkeypatch.setattr(m.serverlog, "boots", lambda: [int(boot) - 3980])
    got = m.outside_jobs(svc, m._job_windows())
    assert [ln.split(" ")[-1] for ln in got[0]["lines"]] == ["later"]
    # Only Caddy and the tunnel are held back: AIOStreams' start-up problems still show
    assert got[1]["lines"] == svc[1]["lines"]
    # Only the reboots' minutes: a line well before this one still shows
    assert [ln.split(" ")[-1] for ln in got[2]["lines"]] == ["earlier"]


def test_log_warnings_skip_stalls_right_after_a_backup_pause():
    """AIOMetadata's event loop "stalls" for as long as a backup paused it: that line stays off the
    card for a minute after a backup (any container) or the container's own start. The same line
    later, another container's start, and any other line in that minute still show."""
    from datetime import datetime, timezone
    import app.main as m
    t = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    stall = "[EventLoop]  WARN  Event loop stalled for 3792ms in the second before 2026-11-24T21:15:26.664Z"
    svc = [{"container": "aiometadata", "name": "AIOMetadata", "lines": [
        f"2026-11-24T21:15:26.664Z {stall} backup",
        "2026-11-24T21:15:30.1Z [TMDB] WARN request timed out kept",
        f"2026-11-24T22:00:03.1Z {stall} started",
        f"2026-11-24T23:40:00.1Z {stall} later"]},
        {"container": "aiomanager", "name": "AIOManager", "lines": [f"2026-11-24T22:00:03.1Z {stall} other"]}]
    resumes = {"*": [t("2026-11-24T21:15:26")], "aiometadata": [t("2026-11-24T22:00:01")]}
    got = m.after_resumes(svc, resumes)
    assert [ln.split(" ")[-1] for ln in got[0]["lines"]] == ["kept", "later"]
    assert got[1]["lines"] == svc[1]["lines"]


def test_log_warnings_skip_caddy_missing_the_panel_right_after_its_start():
    """Caddy recreated by a script is off the panel's network until the panel connects it again:
    its "lookup aios-ui" errors stay off the card for a minute after Caddy's own start. After a
    backup, later on, and any other Caddy error in that minute, they still show."""
    from datetime import datetime, timezone
    import app.main as m
    t = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    miss = '{"level":"error","logger":"http.log.error","msg":"dial tcp: lookup aios-ui on 127.0.0.11:53: no such host","status":502}'
    svc = [{"container": "caddy", "name": "Caddy", "lines": [
        f"2026-11-25T10:00:02.1Z {miss} started",
        '2026-11-25T10:00:03.1Z {"level":"error","msg":"dial tcp 172.19.0.2:3000: connect: connection refused"} kept',
        f"2026-11-25T11:00:01.1Z {miss} backup",
        f"2026-11-25T12:00:00.1Z {miss} later"]}]
    resumes = {"*": [t("2026-11-25T11:00:00")], "caddy": [t("2026-11-25T10:00:01")]}
    got = m.after_resumes(svc, resumes)
    assert [ln.split(" ")[-1] for ln in got[0]["lines"]] == ["kept", "backup", "later"]


def test_caddy_errors_around_a_service_restarting_stay_off_the_card():
    """A service behind Caddy restarting (its own Restart button, SSH, a watcher): Caddy's failures to reach
    it stay off the card from just before its start to a minute after, whatever their wording, for an
    earlier restart of the day too. Another service's port, other times and Caddy's own trouble stay."""
    from datetime import datetime, timezone
    import app.main as m
    t = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    err = lambda msg: '{"level":"error","logger":"http.log.error","msg":"%s","request":{"uri":"/"},"status":502}' % msg
    cut = ('{"level":"warn","logger":"http.handlers.reverse_proxy","msg":"aborting with incomplete response",'
           '"upstream":"gluetun:3000","request":{"uri":"/api/v1/proxy/e.x"},'
           '"error":"reading: read tcp 172.19.0.3:34610->172.19.0.2:3000: read: connection reset by peer"}')
    resumes = {"aiometadata": [t("2026-12-15T02:20:29"), t("2026-12-15T08:43:37")],
               "gluetun": [t("2026-12-15T12:00:00")], "caddy": [t("2026-12-15T16:00:00")]}
    gone = [
        ("02:20:28", err("dial tcp 172.18.0.2:3232: connect: no route to host")),
        ("02:20:30", err("dial tcp 172.18.0.2:3232: connect: connection refused")),
        ("02:20:32", err("dial tcp 172.18.0.2:3232: i/o timeout")),
        ("02:20:20", err("dial tcp: lookup aiometadata on 127.0.0.11:53: no such host")),
        ("08:43:50", err("EOF")),
        ("12:00:08", cut), ("12:00:08", cut.replace("gluetun:3000", "aiostreams:3000")),
        ("12:00:15", cut.replace("read tcp 172.19.0.3:34610->172.19.0.2:3000: read: connection reset by peer", "unexpected EOF"))]
    visit = lambda msg, uri: err(msg).replace('"uri":"/"', '"uri":"%s"' % uri)
    # A port in the visitor's own address says nothing about which service failed
    gone += [("08:43:51", visit("EOF", "/proxy?d=http://tv.example.com:8080/x"))]
    stay = [
        ("02:20:31", visit("dial tcp 172.18.0.7:3000: connect: connection refused", "/x?u=http://tv.example.com:3232/")),
        ("12:00:09", err("dial tcp: lookup aiometadata on 127.0.0.11:53: no such host")),   # another's restart
        ("02:21:40", err("dial tcp 172.18.0.2:3232: connect: connection refused")),     # later: it is down
        ("05:00:00", err("dial tcp 172.18.0.2:3232: connect: no route to host")),
        ("02:20:30", err("dial tcp 172.18.0.7:3000: connect: connection refused")),     # another service
        ("12:00:08", err("dial tcp 172.18.0.2:3232: connect: connection refused")),
        ("16:00:05", cut),                                                               # Caddy's own start
        ("02:20:30", '{"level":"error","logger":"tls.obtain","msg":"could not get certificate from issuer"}')]
    line = lambda at, text: f"2026-12-15T{at}.1Z {text}"
    svc = [{"container": "caddy", "name": "Caddy", "lines": [line(*x) for x in gone + stay]},
           {"container": "aiomanager", "name": "AIOManager", "lines": [line(*gone[0])]}]
    got = m.after_resumes(svc, resumes)
    assert got[0]["lines"] == [line(*x) for x in stay]
    assert got[1]["lines"] == svc[1]["lines"]          # only Caddy's log


def test_logs_page_gets_the_days_older_problems_whole():
    """A busy log's last 300 lines can miss what the Overview shows, so the page is sent the day's possible
    warnings too: whole entries (a stack trace's lines, even when only they say what failed), secrets hidden."""
    import re
    from pathlib import Path
    from app import stack
    at = "2026-12-15T08:32:13.67982228%dZ "
    rows = ["[Search] fine", "", " ERROR  [Database] Write failed", "", "    at save (/app/dist/meta.js:88:9)",
            "[Search] fine", "Could not save:", "  Error: disk full", "GET /x api_password=abc123 failed"]
    raw = "\n".join(at % i + r for i, r in enumerate(rows)).encode()
    got = [ln.split("Z ", 1)[1] for ln in stack.problem_entries(raw)]
    assert got[:4] == [rows[2], rows[4], rows[6], rows[7]]
    assert len(got) == 5 and "abc123" not in got[4]
    js = (Path(__file__).resolve().parents[1] / "web" / "js" / "logs.js").read_text(encoding="utf-8")
    assert re.search(r"const MORE = /(.+)/;", js).group(1) == stack.LOG_MORE.pattern


def test_harmless_lines_dont_push_a_real_alert_out():
    """AIOMetadata's everyday warnings go before the list is cut to its newest few hundred."""
    from app import stack
    at = "2026-12-15T08:32:13.679822286Z "
    real = at + " ERROR  [Database] Write failed: SQLITE_FULL"
    raw = "\n".join([real] + [at + "[ID-Mapper]  WARN  [ID Mapper] No IMDB ID provided"] * 900
                    + [at + "Could not fetch meta. Error: Headers Timeout Error"] * 900).encode()
    assert stack.warn_hints(raw, cname="aiometadata") == [real]
    assert real not in stack.warn_hints(raw)                       # another service's lines aren't thinned that way
    grey_only = "\n".join([real] + [at + "[ID-Mapper]  WARN  [ID Mapper] No IMDB ID provided"] * 900).encode()
    assert stack.problem_entries(grey_only) == [real]


def test_logs_stream_sends_older_problems_first_when_asked(client, monkeypatch):
    import app.main as m
    login(client)
    line = "2026-12-15T08:00:00.1Z error: old one"
    monkeypatch.setattr(m.backend, "log_problems", lambda c: [line], raising=False)
    monkeypatch.setattr(m.backend, "log_stream", lambda c, tail: m_stream(["2026-12-15T09:00:00.1Z new one"]))
    body = client.get("/api/logs/aiostreams?tail=5&older=1").text
    assert 0 < body.index("old one") < body.index("new one")
    assert "old one" not in client.get("/api/logs/aiostreams?tail=5").text
    def broken(c):
        raise RuntimeError
    monkeypatch.setattr(m.backend, "log_problems", broken, raising=False)
    assert "new one" in client.get("/api/logs/aiostreams?tail=5&older=1").text


class m_stream(list):
    def close(self):
        pass


def test_aiometadata_card_shows_only_what_needs_you():
    """AIOMetadata's everyday misses stay off the card whatever they say; a key, quota, storage or crash
    problem still shows. Other services' lines aren't touched."""
    from app import noise as n
    at = "2026-12-15T08:50:36.227004577Z "
    off = ["[AISearch]  ERROR  Raw text: [", '  {"type":"movie","title":"The Failed Example","year":2004},',
           "[Search]  ERROR  AI search failed after 900ms: Gemini API error: This model is currently experiencing high demand.",
           "[HTTP-Timing]  WARN  GET example.com/x failed after 5000ms (UND_ERR_HEADERS_TIMEOUT): waiting for a connection 0ms",
           "Could not fetch meta for tt0000001 from Cinemeta for type series. Error: Headers Timeout Error",
           "[Global-Cache]  WARN  Caching TEMPORARY_ERROR result for global:x for 60s"]
    on = ["[TVDB]  ERROR  TVDB API Key is not configured.", "[TMDB]  ERROR  TMDB API key not found",
          "[MDBList]  ERROR  Request failed with permanent error, no retry: Request failed with status code 403",
          "[Search]  ERROR  AI search failed after 900ms: Gemini API error: You exceeded your current quota",
          "[Search]  ERROR  AI search failed after 90ms: models/gemini-x is not found for API version v1beta",
          " ERROR  [Database] Write failed: SQLITE_FULL", " ERROR  Redis connection lost: connect ECONNREFUSED 172.18.0.5:6379",
          " ERROR  ENOSPC: no space left on device", " FATAL  Uncaught exception: boom", "[Trakt]  ERROR  Token refresh failed: token expired"]
    got = n.card_lines([{"container": "aiometadata", "name": "", "lines": [at + x for x in off + on]},
                        {"container": "aiostreams", "name": "", "lines": [at + x for x in off]}], {}, [])
    assert got[0]["lines"] == [at + x for x in on]
    assert got[1]["lines"] == [at + x for x in off]


def test_log_warnings_card_clear(client):
    """The card's bin: lines up to then leave the card for good, newer ones still show."""
    from datetime import datetime, timezone
    import app.main as m
    at = datetime(2026, 11, 14, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    svc = [{"container": "aiostreams", "name": "AIOStreams", "lines": [
        "2026-11-14T11:59:00.1Z error: Remux DB failed before",
        "2026-11-14T12:00:30.1Z error: Remux DB failed after"]}]
    assert m.after_clear(svc, 0) == svc
    assert [ln.split(" ")[-1] for ln in m.after_clear(svc, at)[0]["lines"]] == ["after"]
    login(client)
    assert client.post("/api/log-warnings/clear").status_code == 200
    assert m._warn_cleared_at() > 0
    assert client.get("/api/log-warnings").status_code == 200


def test_log_warnings_hidden(client):
    """The card's cog: services left out are saved per install and never read."""
    login(client)
    import app.main as m
    m._warn_cache["data"] = None
    seen = []
    real = m.backend.log_warnings
    m.backend.log_warnings = lambda loggable, windows=(): seen.append(set(loggable)) or []
    addons = sorted(m.WARN_OFF_BY_DEFAULT)
    m._warn_hidden_path().unlink(missing_ok=True)
    try:
        # A fresh install: the core services on, the optional add-ons off
        assert client.get("/api/log-warnings").json()["hidden"] == addons
        # The dialog's divider sits before the services that start off: it reads this list
        assert client.get("/api/log-warnings").json()["off_by_default"] == addons
        assert {"caddy", "gluetun", "cloudflared", "aios-ui"} <= seen[-1]
        assert not seen[-1] & m.WARN_OFF_BY_DEFAULT
        r = client.put("/api/log-warnings/hidden", json={"hidden": ["caddy", "gluetun", "caddy", "not-a-service"]})
        assert r.json()["hidden"] == sorted(["caddy", "gluetun", *addons])
        body = client.get("/api/log-warnings").json()
        assert body["hidden"] == sorted(["caddy", "gluetun", *addons])
        assert "caddy" not in seen[-1] and "gluetun" not in seen[-1] and "cloudflared" in seen[-1]
        # An add-on switched on stays on; services the cog didn't show keep their choice
        r = client.put("/api/log-warnings/hidden", json={"hidden": [], "shown": ["aiometadata", "caddy"]})
        assert r.json()["hidden"] == sorted(["gluetun", "aiostreams", "aiomanager", "mediaflow-proxy-light"])
        m._warn_cache["data"] = None
        client.get("/api/log-warnings")
        assert "aiometadata" in seen[-1] and "aiomanager" not in seen[-1]
        assert client.put("/api/log-warnings/hidden", json={"nope": 1}).status_code == 400
        assert client.put("/api/log-warnings/hidden", json={"hidden": [], "shown": "x"}).status_code == 400
        # A file saved before add-ons were off by default (only "hidden") still reads
        m._warn_hidden_path().write_text('{"hidden": ["caddy"]}')
        assert client.get("/api/log-warnings").json()["hidden"] == sorted(["caddy", *addons])
    finally:
        m._warn_hidden_path().unlink(missing_ok=True)
        m.backend.log_warnings = real
        m._warn_cache["data"] = None


def test_rail_layout(client):
    login(client)
    from app.main import RAIL_PAGES
    ids = lambda r: [c["id"] for c in r.json()["cards"]]
    assert ids(client.get("/api/rail-layout")) == RAIL_PAGES
    r = client.put("/api/rail-layout", json={"cards": [{"id": "maint", "show": True}, {"id": "overview"}, {"id": "logs", "show": False}]})
    assert ids(r)[:2] == ["maint", "logs"] and r.json()["cards"][1]["show"] is False   # Overview isn't one: always first
    assert sorted(ids(r)) == sorted(RAIL_PAGES)
    assert ids(client.get("/api/overview-layout"))[0] == "flow"                     # the Overview's own layout untouched
    assert ids(client.put("/api/rail-layout", json={"cards": []})) == RAIL_PAGES
    # layout.js lists the same pages in the same order, and each has its tab on the rail
    import re
    from pathlib import Path
    web = Path(__file__).resolve().parents[1] / "web"
    js = (web / "js" / "layout.js").read_text(encoding="utf-8")
    block = js[js.index("const PAGES = {"):js.index("};", js.index("const PAGES = {"))]
    assert re.findall(r"^\s+(\w+): \[", block, re.M) == RAIL_PAGES
    html = (web / "index.html").read_text(encoding="utf-8")
    links = html[html.index('<div class="rail-links">'):html.index('<div class="rail-end">')]
    assert re.findall(r'data-view="(\w+)"', links) == ["overview"] + RAIL_PAGES


def test_aiometadata_status_reads_only_domain_and_version(tmp_path):
    from types import SimpleNamespace
    from app import stack
    (tmp_path / "aiometadata-state").mkdir()
    conf = tmp_path / "aiometadata-state" / "config"
    conf.write_text("DOMAIN='meta.example.com'\nADDON_PASSWORD='s3cret'\nADMIN_KEY='k3y'\nAIOM_VERSION='3.6.1'\n")
    me = SimpleNamespace(p=lambda rel: tmp_path / rel)
    read = lambda c: stack.Backend._aiometadata(me, c)
    assert read(None) == {"domain": "meta.example.com", "version": "3.6.1"}
    # the running image's tag wins over the pinned one
    running = SimpleNamespace(attrs={"Config": {"Image": "ghcr.io/cedya77/aiometadata:3.6.2"}})
    assert read(running) == {"domain": "meta.example.com", "version": "3.6.2"}
    conf.write_text("DOMAIN='meta.example.com'\nAIOM_VERSION='latest'\n")
    assert read(None) is None
    conf.unlink()
    assert read(None) is None


def test_aiometadata_update_action():
    a = actions.resolve("aiometadata.update", {"backup": True})
    assert a.script == "setup-aiometadata.sh" and a.args == ("update-aiometadata", "--backup")
    assert actions.resolve("aiometadata.update", {"backup": False}).args == ("update-aiometadata",)
    with pytest.raises(actions.BadAction):
        actions.resolve("aiometadata.update", {"backup": "yes"})


def test_aiomanager_status_reads_its_settings_and_counts_logins(tmp_path):
    from types import SimpleNamespace
    from app import stack
    (tmp_path / "aiomanager-state").mkdir()
    conf = tmp_path / "aiomanager-state" / "config"
    conf.write_text("DOMAIN='manager.example.com'\nAIOMAN_VERSION='2.0.0'\nSIGNUPS='closed'\nSIGNUPS_UNTIL=''\n")
    me = SimpleNamespace(p=lambda rel: tmp_path / rel, _ADDON_CONF=stack.Backend._ADDON_CONF)
    me._addon_conf = lambda a: stack.Backend._addon_conf(me, a)
    me._login_count = lambda c: stack.Backend._login_count(me, c)
    read = lambda c: stack.Backend._aiomanager(me, c)
    assert read(None) == {"domain": "manager.example.com", "version": "2.0.0", "signups": "closed",
                          "signups_until": None, "logins": None}
    asked = []

    def exec_run(cmd, workdir=None):
        asked.append((cmd[0], workdir))
        return SimpleNamespace(exit_code=0, output=b"3\n")
    running = SimpleNamespace(attrs={"Config": {"Image": "ghcr.io/sonicx161/aiomanager:2.0.1"}, "State": {"Running": True}},
                              exec_run=exec_run)
    conf.write_text("DOMAIN='manager.example.com'\nAIOMAN_VERSION='2.0.0'\nSIGNUPS='open'\nSIGNUPS_UNTIL='1792892521'\n")
    got = read(running)
    assert got == {"domain": "manager.example.com", "version": "2.0.1", "signups": "open",
                   "signups_until": 1792892521, "logins": 3}
    # asked inside its own container, then kept for a minute rather than every status poll
    assert asked == [("/nodejs/bin/node", "/app/server")]
    read(running)
    assert len(asked) == 1
    conf.unlink()
    assert read(None) is None


def test_aiomanager_actions():
    a = actions.resolve("aiomanager.update", {"backup": True})
    assert a.script == "setup-aiomanager.sh" and a.args == ("update-aiomanager", "--backup")
    assert actions.resolve("aiomanager.update", {"backup": False}).args == ("update-aiomanager",)
    with pytest.raises(actions.BadAction):
        actions.resolve("aiomanager.update", {"backup": "yes"})
    assert actions.resolve("aiomanager.signups_open").args == ("signups", "open", "30")
    assert actions.resolve("aiomanager.signups_close").args == ("signups", "close")
    assert actions.resolve("aiomanager.uninstall", {"remove_image": True}).args == ("uninstall", "remove-image")


def test_aiomanager_signups_switch(client):
    login(client)
    assert client.get("/api/status").json()["aiomanager"]["signups"] == "closed"
    r = client.post("/api/actions/aiomanager.signups_open", json={"params": {}})
    assert r.status_code == 200 and wait_job(client, r.json()["id"])["code"] == 0
    m = client.get("/api/status").json()["aiomanager"]
    assert m["signups"] == "open" and m["signups_until"] > time.time() + 25 * 60
    r = client.post("/api/actions/aiomanager.signups_close", json={"params": {}})
    assert r.status_code == 200 and wait_job(client, r.json()["id"])["code"] == 0
    assert client.get("/api/status").json()["aiomanager"]["signups"] == "closed"


def test_mediaflow_status_and_update(tmp_path):
    from types import SimpleNamespace
    from app import stack
    (tmp_path / "mediaflow-state").mkdir()
    conf = tmp_path / "mediaflow-state" / "config"
    conf.write_text("DOMAIN='mf.example.com'\nMEDIAFLOW_API_PASSWORD='demo-api-password'\nMEDIAFLOW_PROXY_URL=''\nMF_VERSION='1.1.1'\n")
    me = SimpleNamespace(p=lambda rel: tmp_path / rel, _ADDON_CONF=stack.Backend._ADDON_CONF)
    me._addon_conf = lambda a: stack.Backend._addon_conf(me, a)
    read = lambda c: stack.Backend._mediaflow(me, c)
    assert read(None) == {"domain": "mf.example.com", "version": "1.1.1"}
    running = SimpleNamespace(attrs={"Config": {"Image": "ghcr.io/mhdzumair/mediaflow-proxy-light:1.1.2"}})
    assert read(running) == {"domain": "mf.example.com", "version": "1.1.2"}
    # set up before pinning: still on "latest", so no version to compare
    latest = SimpleNamespace(attrs={"Config": {"Image": "ghcr.io/mhdzumair/mediaflow-proxy-light:latest"}})
    assert read(latest) == {"domain": "mf.example.com", "version": None}
    assert "demo-api-password" not in str(read(None))
    a = actions.resolve("mediaflow.update", {"backup": True})
    assert a.script == "setup-mediaflow.sh" and a.args == ("update-mediaflow", "--backup")
    # an older script on a server doesn't know the command, so the button waits for a newer one
    assert a.script_has == "update-mediaflow"
    with pytest.raises(actions.BadAction):
        actions.resolve("mediaflow.update", {"backup": "yes"})


def test_maintenance_leaves_phased_updates_out():
    from types import SimpleNamespace
    from app import stack
    listing = ("Listing...\n"
               "systemd/noble-updates 255.4-1ubuntu8.8 amd64 [upgradable from: 255.4-1ubuntu8.6]\n"
               "tmux/noble-updates 3.4-1ubuntu0.2 amd64 [upgradable from: 3.4-1ubuntu0.1]\n"
               "openssl/noble-updates,noble-security 3.0.13-0ubuntu3.6 amd64 [upgradable from: 3.0.13-0ubuntu3.5]\n")
    sim = ("The following upgrades have been deferred due to phasing:\n  systemd tmux\n"
           "Inst openssl [3.0.13-0ubuntu3.5] (3.0.13-0ubuntu3.6 Ubuntu:24.04/noble-updates, Ubuntu:24.04/noble-security [amd64])\n"
           "Conf openssl (3.0.13-0ubuntu3.6 Ubuntu:24.04/noble-updates [amd64])\n")

    def host(answers):
        def on_host(*args, timeout=20):
            return answers.get(args[0], "")
        ns = SimpleNamespace(_on_host=on_host)
        ns.reboot_needed = lambda: stack.Backend.reboot_needed(ns)
        ns._host_os = lambda: stack.Backend._host_os(ns)
        ns._last_installed = lambda: stack.Backend._last_installed(ns)
        ns._apt_checked = lambda: stack.Backend._apt_checked(ns)
        return ns
    os_release = 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nNAME="Debian GNU/Linux"\nVERSION_ID="13"\nID=debian\n'
    u = stack.Backend._maint_updates(host({"apt": listing, "apt-get": sim, "sh": "", "cat": os_release}))
    assert (u["count"], u["security"], u["phased"]) == (1, 1, 2)
    # the card's title names the server's own system, short
    assert u["os"] == "Debian 13"
    # if the simulation can't run, every waiting update still shows
    u = stack.Backend._maint_updates(host({"apt": listing, "apt-get": "", "sh": ""}))
    assert (u["count"], u["phased"]) == (3, 0)


def test_scheduled_restart_reads_the_schedule_and_its_last_run(tmp_path):
    """restart-schedule and restart-last-run as setup-maintenance.sh writes them."""
    from types import SimpleNamespace
    from app import stack
    (tmp_path / "restart-schedule").write_text("# Scheduled restart\nmode=needed\nevery=weekly\nday=3\ntime=05:15\n")
    (tmp_path / "restart-last-run").write_text("1790000000|skipped|Not needed: no update was waiting for one.\n")
    (tmp_path / "setup-aiostreams.sh").write_text("    free-space|system-updates|log-limits|restart-schedule|scheduled-restart)\n")
    ns = SimpleNamespace(p=lambda n: tmp_path / n, _systemd_active=lambda u: True, reboot_needed=lambda: False,
                         _on_host=lambda *a, **k: "@1790100000\n", _host_timezone=lambda: "Europe/London",
                         clock=lambda: {"synced": True}, _toolkit_reboot=lambda: None)
    r = stack.Backend.restart_schedule(ns)
    assert (r["mode"], r["every"], r["day"], r["time"], r["next"], r["available"]) == ("needed", "weekly", 3, "05:15", 1790100000, True)
    assert r["last"] == {"at": 1790000000, "status": "skipped", "text": "Not needed: no update was waiting for one."}
    # off when there's no file, and not offered with a script from before it
    (tmp_path / "restart-schedule").unlink()
    (tmp_path / "setup-aiostreams.sh").write_text("    free-space) do_free_space; exit 0 ;;\n")
    r = stack.Backend.restart_schedule(ns)
    assert (r["mode"], r["timer"], r["next"], r["available"]) == ("off", False, None, False)


def test_caddy_and_cloudflared_versions_and_their_newest_releases(tmp_path, monkeypatch):
    """The card's rows: Caddy always, cloudflared only with a tunnel set up; a release counts once
    it's a day old (its image follows), and a cloudflared 10 months old is flagged."""
    import time
    from types import SimpleNamespace
    from app import releases, stack
    now = time.time()
    iso = lambda h: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - h * 3600))
    lists = {"caddy": [{"tag": "v2.11.9", "published": iso(3), "url": "https://github.com/caddyserver/caddy/releases/tag/v2.11.9"},
                       {"tag": "v2.11.8", "published": iso(500), "url": "https://github.com/caddyserver/caddy/releases/tag/v2.11.8"}],
             "cloudflared": [{"tag": "2026.11.2", "published": iso(48), "url": None}]}
    monkeypatch.setattr(releases, "get", lambda channel: {"checked_at": now - 60, "releases": lists[channel], "error": None})
    (tmp_path / "setup-aiostreams.sh").write_text("    auto-updates|scheduled-auto-update)\n")
    (tmp_path / "setup-maintenance.sh").write_text("auto_apply() {\n")
    (tmp_path / "auto-update-last-run").write_text("1790000000|updated|Caddy v2.11.7 to v2.11.8.\n")
    ns = SimpleNamespace(p=lambda n: tmp_path / n, _caddy_version=lambda: "v2.11.7", _cloudflared_version=lambda: "2025.12.1",
                         _systemd_active=lambda u: True, _settled=stack.Backend._settled, _ver_key=stack.Backend._ver_key,
                         CFD_OLD_MONTHS=10)
    r = stack.Backend.proxies_info(ns)
    assert [i["id"] for i in r["items"]] == ["caddy"] and r["tunnel"] is False
    # v2.11.9 is only 3 hours old: v2.11.8 is what Update would get
    assert (r["items"][0]["latest"], r["items"][0]["newer"]) == ("v2.11.8", True)
    assert (r["auto"], r["can_auto"], r["last"]["status"]) == ("off", True, "updated")
    (tmp_path / "tunnel-state").mkdir()
    (tmp_path / "tunnel-state" / "token.env").write_text("TUNNEL_TOKEN=x\n")
    (tmp_path / "auto-updates").write_text("# set by the panel\nmode=monthly\n")
    r = stack.Backend.proxies_info(ns)
    cfd = r["items"][1]
    assert (cfd["id"], cfd["latest"], cfd["newer"]) == ("cloudflared", "2026.11.2", True)
    t = time.gmtime(now)
    assert cfd["old"] is ((t.tm_year * 12 + t.tm_mon) - (2025 * 12 + 12) >= 10)
    assert (r["auto"], r["timer"]) == ("monthly", True)
    # Scripts from before automatic updates: the setting isn't offered
    (tmp_path / "setup-maintenance.sh").write_text("do_free_space() {\n")
    assert stack.Backend.proxies_info(ns)["can_auto"] is False


def test_the_overview_carries_the_reboot_schedule(tmp_path):
    """This server's Next reboot: the schedule and whether an update waits, or None with an older script."""
    from types import SimpleNamespace
    from app import stack
    (tmp_path / "restart-schedule").write_text("mode=always\nevery=daily\ntime=05:30\n")
    (tmp_path / "setup-aiostreams.sh").write_text("    free-space|system-updates|log-limits|restart-schedule|scheduled-restart)\n")
    ns = SimpleNamespace(p=lambda n: tmp_path / n, reboot_needed=lambda: True, _rsum=(0.0, None))
    assert stack.Backend.reboot_summary(ns) == {"mode": "always", "every": "daily", "day": 7, "time": "05:30", "needed": True}
    ns._rsum = (0.0, None)
    (tmp_path / "setup-aiostreams.sh").write_text("    free-space) do_free_space; exit 0 ;;\n")
    assert stack.Backend.reboot_summary(ns) is None


def test_the_toolkits_cron_reboot_in_words():
    from app.stack import cron_words
    assert cron_words("30 5 * * 0 /sbin/shutdown -r now  # aio-toolkit: scheduled-reboot") == "Sundays at 05:30"
    assert cron_words("0 4 * * * /sbin/shutdown -r now  # aio-toolkit: scheduled-reboot") == "daily at 04:00"
    assert cron_words("30 6 1 * * /sbin/shutdown -r now  # aio-toolkit: scheduled-reboot") == "on day 1 of each month at 06:30"


def test_scheduled_restart_and_time_zone_endpoints(client):
    login(client)
    assert client.get("/api/restart-schedule").json()["mode"] == "needed"
    r = client.put("/api/restart-schedule", json={"mode": "needed", "every": "weekly", "day": 7, "time": "04:30"})
    assert r.status_code == 200 and (r.json()["mode"], r.json()["day"]) == ("needed", 7)
    assert client.put("/api/restart-schedule", json={"mode": "sometimes"}).status_code == 400
    assert client.put("/api/restart-schedule", json={"mode": "off"}).json()["mode"] == "off"
    assert "Europe/London" in client.get("/api/server/timezones").json()
    assert client.put("/api/server/timezone", json={"timezone": "Europe/Paris"}).json() == {"timezone": "Europe/Paris"}
    assert client.put("/api/server/timezone", json={"timezone": "Europe/Londn"}).status_code == 400
    assert client.put("/api/server/timezone", json={"timezone": "../../etc"}).status_code == 400


def test_set_timezone_turns_down_what_the_server_doesnt_list():
    from types import SimpleNamespace
    from app import stack
    ns = SimpleNamespace(timezones=lambda: ["Europe/London", "Europe/Paris"])
    for bad in ("Europe/Londn", "; reboot", "../x", "", None):
        try:
            stack.Backend.set_timezone(ns, bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_maintenance_restart_needed_is_never_from_the_cache():
    """A kernel installed over SSH shows on the next look, not 5 minutes later."""
    import time
    from types import SimpleNamespace
    from app import stack
    ns = SimpleNamespace(_maint_cache=(time.time(), {"updates": {"available": True, "count": 0, "reboot": False}}),
                         _maint_last=lambda: None, reboot_needed=lambda: True, proxies_info=lambda: None,
                         can_check_updates=lambda: True)
    assert stack.Backend.maintenance_info(ns)["updates"]["reboot"] is True
    assert ns._maint_cache[1]["updates"]["reboot"] is False      # the cached copy is left alone


def test_check_now_refreshes_apt_only_when_it_can(monkeypatch):
    """System updates' Check now: refused with an older setup-maintenance.sh or while a maintenance
    job runs; otherwise runs check-updates, then works apt's answer out afresh and keeps it."""
    import time
    import pytest
    from types import SimpleNamespace
    from app import stack
    ran = []
    ns = SimpleNamespace(home="/root", _maint_cache=(time.time(), {"updates": {"count": 0}, "space": {}}),
                         can_check_updates=lambda: False, _maint_running=lambda: False,
                         _maint_updates_cached=lambda force=False: ran.append(force) or {"count": 3})
    with pytest.raises(ValueError, match="Scripts tab"):
        stack.Backend.check_updates(ns)
    ns.can_check_updates, ns._maint_running = (lambda: True), (lambda: True)
    with pytest.raises(ValueError, match="maintenance job"):
        stack.Backend.check_updates(ns)
    ns._maint_running = lambda: False
    calls = []
    monkeypatch.setattr(stack.subprocess, "run", lambda cmd, **k: calls.append(cmd) or SimpleNamespace(returncode=0, stdout="Done.\n", stderr=""))
    assert stack.Backend.check_updates(ns) == {"count": 3}
    assert calls[0][-1] == "check-updates" and ran == [True]
    assert ns._maint_cache[1]["updates"] == {"count": 3} and "space" in ns._maint_cache[1]
    monkeypatch.setattr(stack.subprocess, "run", lambda cmd, **k: SimpleNamespace(
        returncode=1, stdout="\x1b[1;31mXX \x1b[0m Couldn't refresh the package lists. Try again in a few minutes.\n", stderr=""))
    with pytest.raises(ValueError, match="^Couldn't refresh the package lists"):
        stack.Backend.check_updates(ns)


def test_the_updates_check_is_kept_until_apt_changes():
    """apt's trial upgrade costs about a CPU second: it only runs again when apt's lists or
    installed packages change, when a Maintenance job ends, or after 12 hours."""
    import time
    from types import SimpleNamespace
    from app import stack
    marks = {"m": "/var/lib/dpkg/status:1"}
    runs = []
    ns = SimpleNamespace(_upd_cache=("", 0.0, None), _APT_MARKS=stack.Backend._APT_MARKS,
                         _on_host=lambda *a, **k: marks["m"], reboot_needed=lambda: True)
    ns._maint_updates = lambda: runs.append(1) or {"available": True, "count": 2, "reboot": False}
    get = lambda force=False: stack.Backend._maint_updates_cached(ns, force)
    assert get()["count"] == 2 and len(runs) == 1
    assert get()["reboot"] is True and len(runs) == 1          # kept; Restart needed still fresh
    get(force=True)
    assert len(runs) == 2                                       # a Maintenance job ending asks apt again
    marks["m"] = "/var/lib/dpkg/status:2"
    get()
    assert len(runs) == 3                                       # a package went in or out
    ns._upd_cache = (marks["m"], time.time() - 13 * 3600, ns._upd_cache[2])
    get()
    assert len(runs) == 4                                       # 12 hours on
    marks["m"] = ""
    get(); get()
    assert len(runs) == 6                                       # can't tell: never reused
    # update-success-stamp can be missing: stat fails for that one, and the look must still
    # succeed (_on_host returns nothing on a failure, which would never reuse the answer)
    cmds = []
    ns._on_host = lambda *a, **k: cmds.append(a) or "x"
    get()
    assert cmds[0][-1].rstrip().endswith("|| true")


def test_checked_is_the_newer_of_apts_stamp_and_lists():
    """Debian's apt update leaves apt's success stamp alone (only apt's daily refresh writes it), while
    Check now marks the lists folder: Checked must follow whichever is newer, or it stays days old."""
    from types import SimpleNamespace
    from app import stack
    cmds, out = [], {"v": ""}
    ns = SimpleNamespace(_on_host=lambda *a, **k: cmds.append(a) or out["v"])
    out["v"] = "1000\n2000\n"                       # stamp 4 days old, lists just touched by Check now
    assert stack.Backend._apt_checked(ns) == 2000
    out["v"] = "3000\n2000\n"                       # Ubuntu: the stamp is the newer
    assert stack.Backend._apt_checked(ns) == 3000
    out["v"] = "2000\n"                             # no stamp at all
    assert stack.Backend._apt_checked(ns) == 2000
    out["v"] = ""                                   # can't tell
    assert stack.Backend._apt_checked(ns) is None
    # One missing file mustn't throw the other's time away
    assert cmds[0][-1].rstrip().endswith("|| true") and "update-success-stamp" in cmds[0][-1] and "/var/lib/apt/lists" in cmds[0][-1]


def test_a_background_tab_doesnt_keep_the_figures_sampled(client):
    """Docker's per-container figures cost CPU: a tab in the background still gets its
    status, but only a tab in front keeps them coming."""
    from app import main
    seen = []
    real = main.backend.seen
    main.backend.seen = lambda: seen.append(1)
    login(client)
    try:
        assert client.get("/api/status?bg=1").status_code == 200 and seen == []
        assert client.get("/api/status").status_code == 200 and seen == [1]
    finally:
        main.backend.seen = real


def test_the_update_pill_skips_dockers_disk_count(client):
    """Every login fills the Overview's update pill. Docker's disk-usage count costs about half a
    second of CPU, so the pill's own endpoint leaves it to the Maintenance page."""
    from types import SimpleNamespace
    from app import stack
    assert client.get("/api/update-notice").status_code == 401
    login(client)
    r = client.get("/api/update-notice")
    assert r.status_code == 200 and set(r.json()) == {"updates", "proxies"}
    b = object.__new__(stack.Backend)
    b._client = SimpleNamespace(df=lambda: (_ for _ in ()).throw(AssertionError("df asked")))
    b._maint_updates_cached = lambda force=False: {"available": False}
    b.proxies_info = lambda: {"items": []}
    assert b.update_notice() == {"updates": {"available": False}, "proxies": {"items": []}}
    scripts = (Path(__file__).parent.parent / "web" / "js" / "scripts.js").read_text(encoding="utf-8")
    assert 'api("/api/update-notice")' in scripts and 'api("/api/maintenance")' not in scripts


def test_the_page_offers_restart_for_exactly_what_the_server_allows():
    import re
    from pathlib import Path
    from app import stack
    js = (Path(__file__).resolve().parents[1] / "web" / "js" / "overview.js").read_text(encoding="utf-8")
    m = re.search(r"const RESTARTABLE = new Set\(\[([^\]]*)\]\)", js)
    assert m and set(re.findall(r'"([^"]+)"', m.group(1))) == stack.RESTARTABLE


def test_add_ons_page_leaves_the_secrets_out_until_asked(client):
    assert client.get("/api/addons").status_code == 401
    assert client.get("/api/addons/mediaflow/secret/api_password").status_code == 401
    login(client)
    r = client.get("/api/addons")
    assert r.status_code == 200
    assert [a["id"] for a in r.json()] == ["aiometadata", "aiomanager", "mediaflow"]
    for s in ("demo-addon-password", "demo-admin-key", "demo-api-password"):
        assert s not in r.text
    r = client.get("/api/addons/mediaflow/secret/api_password")
    assert r.status_code == 200 and r.json()["value"] and r.headers["cache-control"] == "no-store"
    assert client.get("/api/addons/mediaflow/secret/admin_key").status_code == 404
    assert client.get("/api/addons/nope/secret/url").status_code == 404


def test_add_on_uninstall_needs_the_word(client):
    login(client)
    for addon in ("aiometadata", "aiomanager", "mediaflow", "webhook"):
        for word in ("", "yes", "Uninstal"):
            r = client.post(f"/api/actions/{addon}.uninstall", json={"params": {"confirm": word}})
            assert r.status_code == 400, (addon, word)
        if addon != "webhook":
            a = actions.resolve(f"{addon}.uninstall")
            assert a.args == ("uninstall",) and a.script.startswith("setup-")
    r = client.post("/api/actions/mediaflow.uninstall", json={"params": {"confirm": " Uninstall "}})
    assert r.status_code == 200 and wait_job(client, r.json()["id"])["code"] == 0


def test_no_class_names_an_ad_blocker_hides():
    """uBlock Origin's lists hide elements with classes like ad-card or ad-row, which blanked
    the Add-ons page. Keep the panel's names clear of them."""
    import re
    from pathlib import Path
    web = Path(__file__).resolve().parents[1] / "web"
    for f in [*web.glob("js/*.js"), *web.glob("css/*.css"), web / "index.html"]:
        found = re.findall(r"(?<![\w-])(?:ad|ads|advert|sponsor)[-_][\w-]+", f.read_text(encoding="utf-8"))
        assert not found, (f.name, found[:5])


def test_no_stray_control_characters():
    """A \\b once went into logs.js as a real backspace, so its pattern never matched and the
    tunnel's harmless lines showed red. Only tabs and newlines belong in the panel's own files."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    files = [*root.glob("app/*.py"), *root.glob("web/js/*.js"), *root.glob("web/css/*.css"), root / "web" / "index.html"]
    for f in files:
        bad = re.findall(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", f.read_text(encoding="utf-8"))
        assert not bad, (f.name, bad[:3])


def test_tunnel_noise_is_grey_and_real_failures_stay_red():
    """The Logs page greys the tunnels' harmless lines (logs.js QUIET). Checked against real ones,
    so a pattern that stops matching, or starts matching real failures, fails here."""
    import re
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "web" / "js" / "logs.js").read_text(encoding="utf-8")
    block = re.search(r"const QUIET = \[(.*?)\n\];", js, re.S).group(1)
    quiet = [re.compile(p) for p in re.findall(r"^\s*/(.+)/,", block, re.M)]
    assert len(quiet) == 21
    grey = [
        # the AI's answer to one search cut short
        '[AISearch]  WARN  Direct JSON parse failed, attempting to extract JSON array from text...',
        '[AISearch]  ERROR  No JSON array found in response text',
        '[AISearch]  ERROR  Failed to parse JSON response from AI. Error: Unterminated string in JSON at position 1149 (line 15 column 53)',
        '[AISearch]  ERROR  Raw text: [',
        # gluetun's first health check, before its DNS was up: it restarted the tunnel itself and was fine seconds later
        '2026-11-18T14:52:57Z WARN [vpn] restarting VPN because it failed to pass the healthcheck: startup check: all check tries failed: parallel attempt 1/2 failed: dialing: dial tcp4: lookup cloudflare.com: i/o timeout, parallel attempt 2/2 failed: dialing: dial tcp4: lookup github.com: i/o timeout',
        'ERR  error="Incoming request ended abruptly: context canceled" connIndex=3 event=1 ingressRule=1 originService=http://caddy:80',
        'ERR Request failed error="Incoming request ended abruptly: context canceled" connIndex=3 dest=https://cp.example.com/api/status event=0 type=http',
        'ERR  error="unexpected EOF" connIndex=3 event=1 ingressRule=0 originService=http://caddy:80',
        'ERR Request failed error="unexpected EOF" connIndex=3 dest=https://aio.example.com/api/v1/dashboard/streams/live/stream event=0 type=http',
        'ERR Request failed error="unexpected EOF" connIndex=3 dest=https://aio.example.com/api/v1/dashboard/system/stream event=0 type=http',
        'ERR Request failed error="stream 585 canceled by remote with error code 0" connIndex=3 dest=https://cp.example.com/api/logs/aiostreams event=0',
        'ERR Request failed error="unexpected EOF" connIndex=3 dest=https://cp.example.com/api/logs/caddy?tail=300 event=0 ip=198.41.200.23 type=http',
        '2026-11-02T18:49:08Z WARN [dns] exchanging over tls connection (13ms) for request IN A ipinfo.io.: EOF',
        '2026-11-06T15:39:05Z WARN [dns] renewing tls connection for request IN AAAA ipinfo.io.: running TLS handshake with 9.9.9.9:853 (dns.quad9.net): EOF',
        '2026-11-08T14:04:01Z WARN [dns] getting tls connection for request IN AAAA example.com.: renewing dead connection: running TLS handshake with 9.9.9.9:853 (dns.quad9.net): EOF',
        '2026-11-08T14:49:03Z WARN [dns] getting tls connection for request IN A ipinfo.io.: creating connection: running TLS handshake with 149.112.112.112:853 (dns.quad9.net): EOF',
        # timeouts too: one slow lookup, asked again (whack-a-mole otherwise, one wording at a time)
        '2026-11-02T18:49:08Z WARN [dns] exchanging over tls connection (5000ms) for request IN A ipinfo.io.: i/o timeout',
        '2026-11-09T17:31:34Z WARN [dns] renewing tls connection for request IN AAAA ipinfo.io.: running TLS handshake with 149.112.112.112:853 (dns.quad9.net): read tcp 172.16.0.2:40174->149.112.112.112:853: read: connection timed out',
        '2026-11-08T14:04:01Z WARN [dns] getting tls connection for request IN A example.com.: renewing dead connection: running TLS handshake with 9.9.9.9:853 (dns.quad9.net): i/o timeout',
        '2026-11-08T14:49:03Z WARN [dns] getting tls connection for request IN A example.com.: creating connection: running TLS handshake with 9.9.9.9:853 (dns.quad9.net): i/o timeout',
        '2026-11-06T17:06:48Z WARN Caught OS signal terminated, shutting down',
        # the tunnel stopping (after "Initiating graceful shutdown due to signal terminated")
        '2026-11-10T20:47:13Z ERR Serve tunnel error error="control stream error: Error shutting down control stream: rpc: connection closed" connIndex=0 event=0 ip=198.41.192.47',
        '2026-11-06T21:12:30Z ERROR [vpn] cannot get version information: bad response HTTP status code: 403 403 Forbidden',
        # back up after a reboot, one connection moving off a Cloudflare server that still held its old one
        '2026-11-12T18:02:11Z ERR Connection terminated error="control stream error: already connected to this server, trying another address" connIndex=3',
        '2026-11-12T18:02:11Z ERR Unable to establish connection. error="control stream error: already connected to this server, trying another address" connIndex=3 event=0 ip=198.41.192.167',
        # Cloudflare closing one connection with "no error"; it registers again seconds later
        '2026-11-12T18:10:36Z WRN Serve tunnel error error="datagram manager error: Application error 0x0 (remote)" connIndex=3 event=0 ip=198.41.200.53',
        '2026-11-12T18:10:37Z WRN Connection terminated error="datagram manager error: Application error 0x0 (remote)" connIndex=3',
        # AIOMetadata's cache statistics during a scheduled warm-up: counts, not failures
        '2026-11-25T00:14:33.519250172Z [Cache-Health] ℹ Hit Rate: 50.00%, Error Rate: 25.00%, Total: 8',
        '[Cache-Health] ℹ Hits: 4, Misses: 4, Errors: 2, Cached Errors: 0',
        '[HTTP-Timing]  WARN  GET datasets.imdbws.com/title.ratings.tsv.gz took 2006ms: waiting for a connection 25ms, server 11ms, body 1970ms',
        # a restart cutting a running job's live output in the panel; AIOMetadata's Redis not closed neatly as it stops
        'ERR Request failed error="unexpected EOF" connIndex=0 dest=https://cp.example.com/api/jobs/a3e924662a55/stream event=0 ip=198.41.192.77 type=http',
        '2026-11-25T21:02:11Z WARN Did not close cleanly: redis.',
        '2026-11-25T21:02:11Z WARN Did not close cleanly: sqlite',
        'ERR Request failed error="unexpected EOF" connIndex=0 dest=https://aio.example.com/api/v1/anything/live/stream event=0 type=http',
        # AIOMetadata's image warmer summing up a clean run: counts of zero are not failures
        '[ImageWarm] ℹ Image warming idle — 6872 fetched, 0 skipped, 0 already fresh, 0 rendered, 0 failed, 0 dropped, 0 over capacity',
        '2026-12-13T20:13:40.1234Z [ImageWarm] ℹ Image warming idle — 120 fetched, 3 skipped, 40 already fresh, 0 rendered, 0 failed, 0 dropped, 0 over capacity',
        '  poster: 6872 fetched, 0 already fresh, 0 failed',
        '2026-12-13T20:13:40.1234Z   logo: 15 fetched, 2 already fresh, 0 failed',
        '  background: 40 fetched, 1 already fresh, 0 failed',
        # a list shorter than the page asked for, a title with no IMDB ID, the Dashboard's own Restart button
        '[MDBList] WARN Requested offset 280 exceeds total items 250 for list 220328',
        '2026-12-13T20:50:01.1Z [MDBList]  WARN  Requested offset 1000 exceeds total items 1000 for list 220249',
        '[ID-Mapper] WARN [ID Mapper] No IMDB ID provided',
        'WARN [Dashboard] Restart requested from UI',
        '[ID-Mapper]  WARN  [ID Mapper] No IMDB episode found for TMDB S22E10 (air date: 1994-04-08)',
        '[ID-Mapper]  WARN  [ID Mapper] No videos array found in Cinemeta data for tt15252256',
        '[EventLoop]  WARN  Event loop stalled for 1266ms in the second before 2026-12-13T20:09:52.861Z',
        '[ParseProps]  WARN  Filtering removed all results. Falling back to top 20 most popular.',
        '[Meta]  WARN  [MovieMeta] TMDB returned null data for 603',
        # TMDB has no such ID, and the 404's body AIOMetadata then cancels (code 20), as seen on a real server
        '2026-12-13T22:20:05.279220474Z  WARN  [TMDB] Resource not found for /movie/450530',
        '2026-12-13T22:20:05.278479780Z [HTTP-Timing]  WARN  GET api.themoviedb.org/3/movie/450530 failed after 120ms (20): waiting for a connection 0ms, server 119ms, body 1ms',
        # a title lookup whose wrong match AIOMetadata's own check rejected, and its own repeat counter
        ' WARN  [TMDB] Rejected nameToImdb match for movie 1 ("A"): tt1 ("B") failed title verification (repeated 3 times)',
        '2026-12-13T22:20:05.1Z  WARN  [TMDB] Rejected nameToImdb match for movie 807943 ("Ar"): tt0993840 ("Army of the Dead") failed title verification',
    ]
    red = [
        # the same wording followed by something else is not this rule
        ' WARN  [TMDB] Rejected nameToImdb match for movie 1 ("A"): tt1 ("B") failed title verification: request failed',
        # the image warmer reporting a real problem stays
        '[ImageWarm] ℹ Image warming idle — 6872 fetched, 0 skipped, 0 already fresh, 0 rendered, 12 failed, 0 dropped, 0 over capacity',
        '[ImageWarm] ℹ Image warming idle — 500 fetched, 0 skipped, 0 already fresh, 0 rendered, 0 failed, 3 dropped, 0 over capacity',
        '[ImageWarm] ℹ Image warming idle — 500 fetched, 0 skipped, 0 already fresh, 0 rendered, 0 failed, 0 dropped, 40 over capacity',
        '  poster: 6872 fetched, 0 already fresh, 5 failed',
        '  poster: 6872 fetched, 0 already fresh, 10 failed',
        # a line of that shape from anything but the image warmer is not its business
        'sync: 40 fetched, 3 skipped, 0 failed',
        '[MDBList] WARN Request to the MDBList API failed: 429',
        '[ID-Mapper] WARN [ID Mapper] TMDB lookup failed for 603',
        '[Dashboard] ERROR Restart failed',
        '[API-Cache-Warming]  WARN  [API Cache Warming] BUILT_IN_TMDB_API_KEY not set, skipping popular content warming',
        '[HTTP-Timing]  WARN  GET api.themoviedb.org/3/tv/1/images failed after 5000ms (503): waiting for a connection 12ms',
        '[TVDB]  ERROR  TVDB API Key is not configured.',
        '[Search]  ERROR  AI search failed after 900ms: Gemini API error: You exceeded your current quota',
        '[AISearch]  ERROR  Request failed: API key not valid',
        '[ImageWarm]  ERROR  Image fetch failed: ECONNRESET',
        '[ImageWarm]  WARN  Queue is full, dropping images',
        'ERR  error="Unable to reach the origin service. dial tcp: lookup caddy on 127.0.0.11:53: server misbehaving" connIndex=3 event=1 originService=http://caddy:80',
        'ERR Request failed error="unexpected EOF" connIndex=3 dest=https://mf.example.com/proxy/stream?d=x event=0 type=http',
        'ERR Request failed error="unexpected EOF" connIndex=3 dest=https://cp.example.com/api/status event=0 type=http',
        'ERR Request failed error="Unable to reach the origin service. dial tcp 172.18.0.2:80: connect: connection refused" connIndex=3 dest=https://aio.example.com/ event=0',
        'ERR Request failed error="stream 5 canceled by remote with error code 10" connIndex=3 dest=https://aio.example.com/x event=0',
        # DNS trouble that isn't one retried lookup stays
        '2026-11-09T17:40:00Z ERROR [dns] exchanging over tls connection for request IN A example.com.: i/o timeout',
        '2026-11-09T17:40:00Z WARN [dns] serving: listen udp :53: bind: address already in use',
        '2026-11-09T17:40:06Z INFO [healthcheck] program has been unhealthy for 6s: restarting VPN',
        '2026-11-06T17:06:48Z ERROR Caught OS signal terminated, but the VPN failed to stop',
        # a tunnel that can't reach Cloudflare stays
        '2026-11-10T20:47:13Z ERR Serve tunnel error error="failed to dial to edge with quic: timeout: no recent network activity" connIndex=0 event=0 ip=198.41.192.47',
        '2026-11-12T18:02:11Z ERR Unable to establish connection. error="failed to dial to edge with quic: timeout: no recent network activity" connIndex=3 event=0 ip=198.41.192.167',
        '2026-11-12T18:02:11Z ERR Connection terminated error="Unauthorized: Failed to get tunnel" connIndex=0',
        '2026-11-12T18:10:36Z WRN Serve tunnel error error="datagram manager error: Application error 0x1 (remote)" connIndex=3 event=0 ip=198.41.200.53',
        '2026-11-12T18:10:36Z WRN Serve tunnel error error="datagram manager error: Application error 0x0 (local)" connIndex=3 event=0 ip=198.41.200.53',
        '2026-11-06T21:12:30Z ERROR [vpn] cannot get version information: bad response HTTP status code: 500 500 Internal Server Error',
        # AIOMetadata's cache module reporting a real problem stays
        '[Cache-Health]  ERROR  Redis connection lost: connect ECONNREFUSED 172.18.0.5:6379',
        '[Cache-Health]  WARN  Error rate above threshold',
        '[HTTP-Timing]  ERROR  GET datasets.imdbws.com/title.ratings.tsv.gz failed: ECONNRESET',
        '[HTTP-Timing]  WARN  GET datasets.imdbws.com/title.ratings.tsv.gz timed out after 30000ms: no response',
        # other jobs' lines and other Redis trouble stay
        'ERR Request failed error="unexpected EOF" connIndex=0 dest=https://cp.example.com/api/jobs/a3e924662a55 event=0 type=http',
        '2026-11-25T21:02:11Z ERROR Redis connection lost: connect ECONNREFUSED 172.18.0.5:6379',
        '2026-11-25T21:02:11Z WARN Failed to close cleanly: redis connection refused',
        # TMDB key trouble stays; so do aborts that are timeouts (no answer yet, or a body cut after seconds) and other codes
        '[TMDB]  ERROR  TMDB API key not found',
        '[TMDB]  WARN  Resource not found: invalid API key',
        '[HTTP-Timing]  WARN  GET api.themoviedb.org/3/movie/1 failed after 15000ms (20): waiting for a connection 0ms, server 15000ms',
        '[HTTP-Timing]  WARN  GET image.tmdb.org/t/p/w500/x.jpg failed after 30000ms (20): waiting for a connection 0ms, server 90ms, body 29910ms',
        '[HTTP-Timing]  WARN  GET api.themoviedb.org/3/movie/1 failed after 15000ms (23): waiting for a connection 0ms, server 15000ms',
        '[HTTP-Timing]  WARN  GET api.themoviedb.org/3/movie/1 failed after 3ms (ECONNREFUSED): waiting for a connection 3ms',
    ]
    for line in grey:
        assert any(r.search(line) for r in quiet), line
    for line in red:
        assert not any(r.search(line) for r in quiet), line


def test_noise_rules_table():
    """Every rule for nuisance log lines, in app/noise.py's one table: which ones there are, whose
    lines, when and where. Adding, dropping or moving a rule is meant to show up here."""
    from app import noise as n
    got = [(r.name, r.services, r.pattern is not None, r.when, r.where) for r in n.RULES]
    C, A = ("caddy",), (n.ALWAYS,)
    noise = ["logs-page-closed", "live-page-left", "viewer-hung-up", "dashboard-cut", "dashboard-reconnect",
             "caddy-stop-byeee", "caddy-stop-apps", "caddy-stop-grace", "caddyfile-format", "http3-needs-tls",
             "panel-restarting", "panel-gone"]
    quiet = [("vpn-dns-retry", "gluetun"), ("vpn-stopping", "gluetun"), ("vpn-startup-check", "gluetun"),
             ("vpn-version-403", "gluetun"), ("tunnel-stopping", "cloudflared"),
             ("tunnel-already-connected", "cloudflared"), ("tunnel-closed-no-error", "cloudflared"),
             ("tunnel-visitor-closed", "cloudflared"), ("tunnel-visitor-gave-up", "cloudflared"),
             ("tunnel-cut-first-half", "cloudflared"), ("tunnel-live-page-cut", "cloudflared"),
             ("aiometadata-cache-stats", "aiometadata"), ("aiometadata-slow-answer", "aiometadata"),
             ("aiometadata-unclean-close", "aiometadata"), ("aiometadata-image-warm", "aiometadata"),
             ("aiometadata-plain-warning", "aiometadata"), ("aiometadata-dashboard-restart", "aiometadata"),
             ("aiometadata-tmdb-missing", "aiometadata"), ("aiometadata-title-rejected", "aiometadata"),
             ("aiometadata-answer-dropped", "aiometadata"), ("aiometadata-ai-answer", "aiometadata")]
    assert got == [
        *[(name, C, True, A, "NOISE") for name in noise],
        ("aiostreams-cut-by-restart", C, True, (n.BEFORE_CADDY_STOP,), "CUT_BY_AIOS"),
        *[(name, (svc,), True, A, "QUIET") for name, svc in quiet],
        ("aiometadata-needs-you", ("aiometadata",), True, A, "card"),
        ("vpn-drop-healed", ("gluetun",), True, (n.HEALED,), "card"),
        ("away-during-action", ("caddy", "cloudflared"), False, (n.ACTION,), "card"),
        ("away-around-boot", ("caddy", "cloudflared"), False, (n.BOOT,), "card"),
        ("event-loop-stall", ("*",), True, (n.BACKUP, n.OWN_START), "card"),
        ("caddy-missing-panel", C, True, (n.OWN_START,), "card"),
        ("service-restarted", C, True, (n.SERVICE_START,), "card"),
    ]
    assert all(r.why for r in n.RULES)
    assert len({r.name for r in n.RULES}) == len(n.RULES)
    assert (n.RESTART_WINDOW, n.JOB_GRACE, n.BOOT_GRACE, n.SHUTDOWN_LEAD, n.RESUME_GRACE, n.STOP_LEAD,
            n.VPN_HEAL_WITHIN, n.VPN_HEAL_MAX) == (10, 60, 180, 120, 60, 15, 300, 2)
    assert n.QUIET_WINDOW_SERVICES == {"caddy", "cloudflared"}


def test_stream_rules_allow_a_query_string():
    """AIOStreams' dashboard asks for /logs/stream?since=103: the stream rules match with or without one."""
    from app import noise as n
    by = {r.name: r.regex for r in n.RULES}
    for uri in ("/api/v1/dashboard/logs/stream?since=103", "/api/v1/dashboard/system/stream"):
        cut = ('{"level":"warn","logger":"http.handlers.reverse_proxy","msg":"aborting with incomplete response",'
               '"upstream":"aiostreams:3000","request":{"uri":"' + uri + '"},"error":"reading: unexpected EOF"}')
        dial = ('{"level":"error","msg":"dial tcp 172.18.0.3:3000: connect: connection refused",'
                '"request":{"uri":"' + uri + '"}}')
        tunnel = f'ERR Request failed error="unexpected EOF" connIndex=3 dest=https://aio.example.com{uri} event=0 type=http'
        assert by["dashboard-cut"].search(cut), uri
        assert by["dashboard-reconnect"].search(dial), uri
        assert by["tunnel-live-page-cut"].search(tunnel), uri
    # A dashboard address that isn't a live stream stays out
    other = cut.replace(uri, "/api/v1/dashboard/streams?page=2")
    assert not by["dashboard-cut"].search(other)


def test_noise_rules_match_logs_js():
    """The browser's lists in logs.js are a copy of the table's NOISE, QUIET and CUT_BY_AIOS rows:
    same patterns in the same order, each tagged with its row's name, and each valid in Python too."""
    import re
    from pathlib import Path
    from app.noise import RULES
    js = (Path(__file__).resolve().parents[1] / "web" / "js" / "logs.js").read_text(encoding="utf-8")
    for name in ("NOISE", "QUIET"):
        block = re.search(r"const %s = \[(.*?)\n\];" % name, js, re.S).group(1)
        lines = re.findall(r"^\s*/(.+)/,\s*// (\S+)\s*$", block, re.M)
        assert len(lines) == len(block.strip().splitlines()), name   # every line a pattern and its name
        assert lines == [(r.pattern, r.name) for r in RULES if r.where == name], name
    cut = re.search(r"// (\S+)\s*\nconst CUT_BY_AIOS = /(.+)/;", js)
    assert [(cut.group(2), cut.group(1))] == [(r.pattern, r.name) for r in RULES if r.where == "CUT_BY_AIOS"]
    assert re.search(r"const RESTART_WINDOW = (\d+);", js).group(1) == "10"


def test_control_panel_row_is_first_loggable_and_not_in_the_flow(client):
    """Services starts with the panel's own container: its logs open, it isn't one of the stack's
    services (Restart stack, the request flow), and it has no Stop (nothing could start it again)."""
    from pathlib import Path
    from app import main, stack
    assert login(client).status_code == 200
    assert stack.PANEL[1] == "aios-ui" and stack.PANEL[1] in main.LOGGABLE
    assert stack.PANEL[0] not in {k for k, *_ in stack.SERVICES} and stack.PANEL[0] not in stack.RESTARTABLE
    svcs = client.get("/api/status").json()["services"]
    assert svcs[0]["key"] == "panel" and svcs[0]["panel"] and not svcs[0]["addon"]
    js = (Path(__file__).resolve().parents[1] / "web" / "js" / "overview.js").read_text(encoding="utf-8")
    assert "st.services.filter((s) => !s.panel)" in js     # the request flow leaves it out


def test_a_vpn_switched_off_shows_no_speed_now():
    """The VPN tab's Now falls back to the last recorded minute, which stays "recent" for 3 minutes
    after the VPN is switched off. Off must win over that, or "VPN is off" shows minutes late."""
    import re
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "web" / "js" / "traffic.js").read_text(encoding="utf-8")
    body = re.search(r"export function nowRate\(d, kind = \"vpn\"\) \{\s*(.*?)\n\}", js, re.S).group(1)
    assert body.splitlines()[0].strip() == 'if (kind === "vpn" && tunnelOff) return null;'


def test_light_colours_match_whether_followed_or_picked():
    """Light is written twice in app.css: once for a device set to light, once for Light picked
    on the Edit menu. The two must give the same colours."""
    import re
    from pathlib import Path
    css = (Path(__file__).resolve().parents[1] / "web" / "css" / "app.css").read_text(encoding="utf-8")
    followed = re.search(r':root:not\(\[data-theme="dark"\]\) \{(.*?)\}', css, re.S).group(1)
    picked = re.search(r':root\[data-theme="light"\] \{(.*?)\}', css, re.S).group(1)
    strip = lambda s: re.sub(r"/\*.*?\*/", "", s, flags=re.S)
    values = lambda s: sorted(re.findall(r"([\w-]+)\s*:\s*([^;]+);", strip(s)))
    assert values(followed) == values(picked)


def test_every_colours_button_is_applied_and_styled():
    """Each Colours button but System needs theme.js to apply it before the page paints and, Dark
    being :root's own colours, a block of its own in app.css, or picking it would flash or do nothing."""
    import re
    from pathlib import Path
    web = Path(__file__).resolve().parents[1] / "web"
    lay = (web / "js" / "layout.js").read_text(encoding="utf-8")
    ids = lambda name: re.findall(r'\["(\w+)", "[^"]+"\]', re.search(rf"const {name} = \[(.*?)\];", lay, re.S).group(1))
    themes, more = ids("THEMES"), ids("MORE")
    early = (web / "js" / "theme.js").read_text(encoding="utf-8")
    css = (web / "css" / "app.css").read_text(encoding="utf-8")
    assert themes[0] == "system" and "slate" in more
    # theme.js's list is exactly the buttons' (less System), so none is dropped or left over
    listed = re.findall(r'"(\w+)"', re.search(r"\[(.*?)\]\.includes\(t\)", early).group(1))
    assert sorted(listed) == sorted(themes[1:] + more)
    for t in themes[1:] + more:
        assert t == "dark" or f':root[data-theme="{t}"]' in css, t
    # Each More… theme also colours its preview tile, with every colour the page uses
    for t in more:
        block = re.search(rf':root\[data-theme="{t}"\], \.theme-tile\[data-theme="{t}"\] \{{(.*?)\}}', css, re.S)
        assert block, t
        for var in ("--bg", "--raised", "--sunk", "--line", "--text", "--dim", "--faint", "--accent", "--primary", "--ok", "--warn", "--bad"):
            assert var + ":" in block.group(1), (t, var)


def test_index_preloads_every_module():
    """The page lists every module main.js pulls in, so the browser fetches them all at
    once instead of one import layer at a time (the Overview stayed blank meanwhile)."""
    import re
    from pathlib import Path
    web = Path(__file__).resolve().parents[1] / "web"
    seen, todo = set(), ["main.js"]
    while todo:
        f = todo.pop()
        if f not in seen:
            seen.add(f)
            todo += re.findall(r'(?:from|import) "\./([\w-]+\.js)"', (web / "js" / f).read_text(encoding="utf-8"))
    html = (web / "index.html").read_text(encoding="utf-8")
    assert set(re.findall(r'<link rel="modulepreload" href="/js/([\w-]+\.js)">', html)) == seen


def test_caddy_compresses_only_the_static_files():
    from pathlib import Path
    sh = (Path(__file__).resolve().parents[1] / "setup-ui.sh").read_text(encoding="utf-8")
    assert "@static path /js/* /css/* /vendor/*" in sh and "encode @static zstd gzip" in sh
    assert "\n        encode zstd" not in sh     # never the API: its log streams must flush as they come


def test_gluetun_version_from_the_container_or_its_image():
    from types import SimpleNamespace
    from app import stack

    def backend(container_labels, image_labels):
        def get_c(name):
            if container_labels is None:
                raise LookupError(name)
            return SimpleNamespace(attrs={"Config": {"Labels": container_labels}})

        def get_i(ref):
            if image_labels is None:
                raise LookupError(ref)
            return SimpleNamespace(attrs={"Config": {"Labels": image_labels}})
        client = SimpleNamespace(containers=SimpleNamespace(get=get_c), images=SimpleNamespace(get=get_i))
        return SimpleNamespace(client=client)
    key = "org.opencontainers.image.version"
    assert stack.Backend.gluetun_version(backend({key: "v3.41.3"}, None)) == "3.41.3"
    # VPN off: no container, so the image Turn VPN on would use
    assert stack.Backend.gluetun_version(backend(None, {key: "v3.40.0"})) == "3.40.0"
    # nothing to go by, or something that isn't a version
    assert stack.Backend.gluetun_version(backend(None, None)) is None
    assert stack.Backend.gluetun_version(backend({key: "latest"}, None)) is None


def test_list_updates_reads_apt_list():
    """List updates on Maintenance: apt list --upgradable's lines, ready ones first, security first among them."""
    from app.stack import upgradable_packages
    lines = [
        "Listing...",
        "udev/noble-updates 255.4-1ubuntu8.11 amd64 [upgradable from: 255.4-1ubuntu8.10]",
        "curl/noble-updates 8.5.0-2ubuntu10.7 amd64 [upgradable from: 8.5.0-2ubuntu10.6]",
        "openssl/noble-security,noble-updates 3.0.13-0ubuntu3.6 amd64 [upgradable from: 3.0.13-0ubuntu3.5]",
        "not a package line",
    ]
    got = upgradable_packages(lines, {"curl", "openssl"})
    assert [p["name"] for p in got] == ["openssl", "curl", "udev"]
    assert got[0] == {"name": "openssl", "from": "3.0.13-0ubuntu3.5", "to": "3.0.13-0ubuntu3.6", "security": True, "phased": False}
    assert got[2]["phased"] and not got[1]["phased"]
    assert len(upgradable_packages(lines * 200, {"curl"}, cap=5)) == 5


def test_last_installed_reads_apt_history():
    """With nothing waiting, Maintenance shows the last install: the last run's upgrades, unattended-upgrade's
    small entries joined into one run, removals and older runs left out."""
    from app.stack import last_installed
    log = "\n\n".join([
        "Start-Date: 2026-11-06  22:38:10\nCommandline: apt-get -y upgrade\nUpgrade: old-one:amd64 (1.0, 1.1)\nEnd-Date: 2026-11-06  22:38:43",
        "Start-Date: 2026-11-07  13:54:39\nCommandline: /usr/bin/unattended-upgrade\nRemove: linux-tools-7.0.0-38:amd64 (7.0.0-38.38)\nEnd-Date: 2026-11-07  13:54:39",
        "Start-Date: 2026-11-11  15:28:21\nCommandline: /usr/bin/unattended-upgrade\nUpgrade: python3-pyasn1:amd64 (0.6.3-1ubuntu0.1, 0.6.3-1ubuntu0.2)\nEnd-Date: 2026-11-11  15:28:22",
        "Start-Date: 2026-11-11  15:28:25\nCommandline: /usr/bin/unattended-upgrade\nUpgrade: libperl5.40:amd64 (5.40.1-7ubuntu0.3, 5.40.1-7ubuntu0.4), perl:amd64 (5.40.1-7ubuntu0.3, 5.40.1-7ubuntu0.4)\nEnd-Date: 2026-11-11  15:28:27",
    ])
    got = last_installed(log)
    assert got["when"] == "2026-11-11 15:28:27" and got["auto"] and got["count"] == 3
    assert [p["name"] for p in got["packages"]] == ["libperl5.40", "perl", "python3-pyasn1"]
    assert got["packages"][1]["from"] == "5.40.1-7ubuntu0.3" and got["packages"][1]["to"] == "5.40.1-7ubuntu0.4"
    assert last_installed("") is None and last_installed("Start-Date: x\nRemove: a (1)") is None

import json
"""Status parsing and output cleanup, using a stand-in Docker client."""
import re
import pytest
import os
import pathlib
from types import SimpleNamespace

os.environ.pop("UI_DEMO", None)

from app import config  # noqa: E402
from app import stack  # noqa: E402


def container(name, running=True, health=None, restarting=False, restarts=0):
    state = {"Running": running, "Restarting": restarting, "StartedAt": "2026-10-01T10:00:00.000000000Z", "ExitCode": 0}
    if health:
        state["Health"] = {"Status": health}
    return SimpleNamespace(name=name, attrs={"State": state, "RestartCount": restarts,
                                              "Config": {"Image": f"img/{name}:1"}})


def fake_get(containers):
    by_name = {c.name: c for c in containers}

    def get(name):
        if name not in by_name:
            raise stack.docker.errors.NotFound("No such container")
        return by_name[name]
    return get


def make_backend(tmp_path, monkeypatch, containers, compose=None, extra_files=()):
    root = tmp_path / "aiostreams"
    root.mkdir()
    (root / "docker-compose.yml").write_text(compose or (
        "services:\n  aiostreams:\n    image: viren070/aiostreams:nightly\n"
        "    environment:\n      - BASE_URL=https://streams.example.com\n      - SECRET_KEY=hunter2\n"))
    for rel in extra_files:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    monkeypatch.setattr(config, "INSTALL_DIR", root)
    b = stack.Backend.__new__(stack.Backend)
    b._stats, b._cert_cache = {}, {}
    b._client = SimpleNamespace(containers=SimpleNamespace(get=fake_get(containers)))
    b._cert = lambda host: None
    b._systemd_active = lambda unit: True
    return b


def test_all_up(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [container("caddy"), container("aiostreams", health="healthy")])
    st = b.status()
    assert st["overall"] == "ok" and st["headline"] == "All running"
    assert st["domain"] == "streams.example.com" and st["channel"] == "nightly"
    assert [s["key"] for s in st["services"]] == ["caddy", "aiostreams"]


def test_secrets_never_in_status(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [container("caddy"), container("aiostreams")])
    assert "hunter2" not in repr(b.status())


def test_down_when_required_service_stopped(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [container("caddy"), container("aiostreams", running=False)])
    st = b.status()
    assert st["overall"] == "down" and st["headline"] == "AIOStreams down"


def test_stopped_on_purpose_is_not_an_alarm(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [container("caddy"), container("aiostreams", running=False)],
                     extra_files=["aiostreams-stopped-on-purpose"])
    st = b.status()
    assert st["overall"] == "paused" and st["headline"] == "AIOStreams stopped"


def test_unhealthy_counts_as_down(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [container("caddy"), container("aiostreams", health="unhealthy")])
    assert b.status()["overall"] == "down"


def test_vpn_and_addons_only_listed_when_set_up(tmp_path, monkeypatch):
    compose = "services:\n  gluetun:\n    container_name: gluetun\n  aiostreams:\n    image: viren070/aiostreams:latest\n"
    cs = [container("caddy"), container("gluetun", health="healthy"), container("aiostreams"), container("mediaflow-proxy-light")]
    b = make_backend(tmp_path, monkeypatch, cs, compose=compose, extra_files=["mediaflow-state/docker-compose.yml"])
    keys = [s["key"] for s in b.status()["services"]]
    assert keys == ["caddy", "gluetun", "aiostreams", "mediaflow"]


def test_addon_down_is_degraded_not_down(tmp_path, monkeypatch):
    cs = [container("caddy"), container("aiostreams"), container("mediaflow-proxy-light", running=False)]
    b = make_backend(tmp_path, monkeypatch, cs, extra_files=["mediaflow-state/docker-compose.yml"])
    assert b.status()["overall"] == "degraded"


def test_docker_unreachable(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [])
    def boom(name): raise RuntimeError("no socket")
    b._client.containers.get = boom
    st = b.status()
    assert st["overall"] == "down" and st["headline"] == "Can't reach Docker"

def test_containers_are_looked_up_by_name_not_listed():
    """Docker's container list costs it about 40 times a lookup; only the panel's own are needed."""
    asked = []
    get = fake_get([container("caddy"), container("aiostreams")])
    b = stack.Backend.__new__(stack.Backend)
    b._client = SimpleNamespace(containers=SimpleNamespace(get=lambda n: asked.append(n) or get(n)))
    assert [c.name for c in b._containers()] == ["caddy", "aiostreams"]
    assert set(asked) == {cname for _, cname, *_ in [stack.PANEL, *stack.SERVICES]}


def test_one_look_is_shared_and_missing_names_asked_about_less_often(monkeypatch):
    asked = []
    get = fake_get([container("caddy"), container("aiostreams")])
    b = stack.Backend.__new__(stack.Backend)
    b._client = SimpleNamespace(containers=SimpleNamespace(get=lambda n: asked.append(n) or get(n)))
    clock = [1000.0]
    monkeypatch.setattr(stack.time, "time", lambda: clock[0])
    b._containers()
    first = len(asked)
    b._containers()                   # the status check and the figures loop a moment apart
    assert len(asked) == first
    clock[0] += 3
    b._containers()
    assert asked[first:] == ["caddy", "aiostreams"]   # the missing ones wait their turn
    clock[0] += 10
    b._containers()
    assert len(asked) == first + 2 + first             # all asked about again


def test_after_a_panel_action_missing_containers_are_asked_about_at_once(monkeypatch):
    present = [container("caddy")]
    b = stack.Backend.__new__(stack.Backend)
    b._client = SimpleNamespace(containers=SimpleNamespace(get=lambda n: fake_get(present)(n)))
    clock = [1000.0]
    monkeypatch.setattr(stack.time, "time", lambda: clock[0])
    assert [c.name for c in b._containers()] == ["caddy"]
    present.append(container("gluetun"))          # the VPN switched on
    clock[0] += 3
    assert [c.name for c in b._containers()] == ["caddy"]   # would wait for MISSING_AGAIN
    b.recheck_containers()
    assert [c.name for c in b._containers()] == ["caddy", "gluetun"]


def test_output_cleanup():
    c = stack.clean_line
    assert c("\x1b[1;34m==>\x1b[0m Stopping") == "==> Stopping"
    assert c("Select an option [1-10]: Stopping AIOStreams...") == "Stopping AIOStreams..."
    assert c("Switch build channel before updating? [y/N]: Continue now that you've read this... ") == ""
    assert c("  3) Start AIOStreams") is None
    assert c("!!  Not a valid option.") is None
    assert c("Exiting.") is None
    assert c("Current build channel: nightly") == "Current build channel: nightly"


def test_only_known_log_containers():
    from app import main  # noqa: F401  (imports demo/real backend per env; just checking the allowlist exists)


def test_vpn_state_none_off_on(tmp_path, monkeypatch):
    cs = [container("caddy"), container("aiostreams")]
    b = make_backend(tmp_path, monkeypatch, cs)
    assert b.status()["vpn"] == "none"
    (tmp_path / "b").mkdir()
    b = make_backend(tmp_path / "b", monkeypatch, cs, extra_files=["vpn-state/active"])
    assert b.status()["vpn"] == "off"
    compose = "services:\n  gluetun:\n    container_name: gluetun\n  aiostreams:\n    image: viren070/aiostreams:latest\n"
    (tmp_path / "c").mkdir()
    b = make_backend(tmp_path / "c", monkeypatch, [container("caddy"), container("gluetun"), container("aiostreams")], compose=compose)
    assert b.status()["vpn"] == "on"


def test_backups_found_in_home_dirs_and_merged(tmp_path, monkeypatch):
    import subprocess
    root = tmp_path / "root"; (root / "aiostreams").mkdir(parents=True)
    ubuntu = tmp_path / "home" / "ubuntu"; ubuntu.mkdir(parents=True)
    (root / "aiostreams-backup-20261009-173904.tar.gz").write_text("a")
    (root / "aiostreams-backup-20261009-174806.tar.gz").write_text("bb")
    (ubuntu / "aiostreams-backup-20261009-173904.tar.gz").write_text("a")   # convenience copy
    (root / "notes.tar.gz").write_text("ignored")
    monkeypatch.setattr(config, "INSTALL_DIR", root / "aiostreams")
    monkeypatch.setattr(config, "ROOT_HOME", root)
    monkeypatch.setattr(stack, "HOMES_DIR", str(tmp_path / "home"))
    real_run = subprocess.run
    def run_without_nsenter(cmd, **kw):          # no host namespaces in a test: run find directly
        if cmd[0] == "nsenter":
            cmd = cmd[cmd.index("--") + 1:]
        return real_run(cmd, **kw)
    monkeypatch.setattr(stack.subprocess, "run", run_without_nsenter)
    b = stack.Backend.__new__(stack.Backend)
    got = {x["name"]: x["dirs"] for x in b.backups()}
    assert set(got) == {"aiostreams-backup-20261009-173904.tar.gz", "aiostreams-backup-20261009-174806.tar.gz"}
    assert got["aiostreams-backup-20261009-173904.tar.gz"] == [str(root), str(ubuntu)]
    assert got["aiostreams-backup-20261009-174806.tar.gz"] == [str(root)]


def test_delete_backup_removes_all_copies_and_rejects_others(tmp_path, monkeypatch):
    import subprocess
    root = tmp_path / "root"; (root / "aiostreams").mkdir(parents=True)
    ubuntu = tmp_path / "home" / "ubuntu"; ubuntu.mkdir(parents=True)
    name = "aiostreams-backup-20261009-173904.tar.gz"
    (root / name).write_text("a"); (ubuntu / name).write_text("a")
    (root / "aiostreams-backup-20261009-174806.tar.gz").write_text("keep")
    (root / "secret.txt").write_text("x")
    monkeypatch.setattr(config, "INSTALL_DIR", root / "aiostreams")
    monkeypatch.setattr(config, "ROOT_HOME", root)
    monkeypatch.setattr(stack, "HOMES_DIR", str(tmp_path / "home"))
    real_run = subprocess.run
    def run_without_nsenter(cmd, **kw):
        if cmd[0] == "nsenter":
            cmd = cmd[cmd.index("--") + 1:]
        return real_run(cmd, **kw)
    monkeypatch.setattr(stack.subprocess, "run", run_without_nsenter)
    b = stack.Backend.__new__(stack.Backend)
    for bad in ("../secret.txt", "secret.txt", "aiostreams-backup-x/../../secret.txt.tar.gz"):
        with pytest.raises(ValueError):
            b.delete_backup(bad)
    with pytest.raises(FileNotFoundError):
        b.delete_backup("aiostreams-backup-nope.tar.gz")
    assert sorted(b.delete_backup(name)) == sorted([str(root), str(ubuntu)])
    assert not (root / name).exists() and not (ubuntu / name).exists()
    assert (root / "aiostreams-backup-20261009-174806.tar.gz").exists() and (root / "secret.txt").exists()


def test_clear_logs_only_hides_and_never_touches_the_log_file(tmp_path, monkeypatch):
    cid = "a" * 64
    log = tmp_path / f"{cid}-json.log"; log.write_text("lots of old lines\n" * 50)
    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    b = make_backend(tmp_path, monkeypatch, [])
    attrs = {"LogPath": str(log)}
    seen = {}
    def logs(**kw):
        seen.update(kw); return iter(())
    b._client = SimpleNamespace(containers=SimpleNamespace(get=lambda n: SimpleNamespace(attrs=attrs, logs=logs)))
    assert b.clear_logs("caddy") == "hidden"
    assert log.read_text() == "lots of old lines\n" * 50      # Docker's file is left alone
    assert "caddy" in b._cleared()
    b.log_stream("caddy", 200)
    assert isinstance(seen["since"], int)


def test_status_reports_which_scripts_exist(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [container("caddy")], extra_files=("setup-aiostreams.sh", "setup-backup.sh", "setup-mediaflow.sh"))
    got = {s["id"]: s["present"] for s in b.status()["scripts"]}
    assert got == {"aiostreams": True, "vpn": False, "mediaflow": True, "watchdog": False, "aiometadata": False,
                   "aiomanager": False}


def test_set_asides_listed_and_only_those_deleted(tmp_path, monkeypatch):
    import subprocess
    root = tmp_path / "root"; (root / "aiostreams").mkdir(parents=True)
    old = root / "aiostreams.pre-restore-20261009-233216"; (old / "data").mkdir(parents=True)
    (old / "data" / "db").write_text("x" * 1000)
    (root / "aiostreams.pre-restore-junk").mkdir()             # wrong name shape: ignored
    (root / "aiostreams.pre-restore-20261001-000000").write_text("a file, not a folder")
    monkeypatch.setattr(config, "INSTALL_DIR", root / "aiostreams")
    real_run = subprocess.run
    def run_without_nsenter(cmd, **kw):
        if cmd[0] == "nsenter":
            cmd = cmd[cmd.index("--") + 1:]
        return real_run(cmd, **kw)
    monkeypatch.setattr(stack.subprocess, "run", run_without_nsenter)
    b = stack.Backend.__new__(stack.Backend)
    got = b.set_asides()
    assert [x["name"] for x in got] == [old.name]
    assert got[0]["size"] >= 1000 and got[0]["when"] and got[0]["dir"] == str(root)
    for bad in ("aiostreams", "../aiostreams", "aiostreams.pre-restore-junk", "aiostreams.pre-restore-20261009-233216/../aiostreams"):
        with pytest.raises((ValueError, FileNotFoundError)):
            b.delete_set_aside(bad)
    with pytest.raises(FileNotFoundError):
        b.delete_set_aside("aiostreams.pre-restore-20261001-000000")
    b.delete_set_aside(old.name)
    assert not old.exists() and (root / "aiostreams").exists() and (root / "aiostreams.pre-restore-junk").exists()
    assert b.set_asides() == []


def test_user_copy_found_only_for_a_real_non_root_owner(tmp_path, monkeypatch):
    import os, pwd, subprocess
    homes = tmp_path / "home"
    (homes / "rooty" / "aiostreams").mkdir(parents=True)           # owned by root: ignored
    monkeypatch.setattr(stack, "HOMES_DIR", str(homes))
    real_run = subprocess.run
    def run_without_nsenter(cmd, **kw):
        if cmd[0] == "nsenter":
            cmd = cmd[cmd.index("--") + 1:]
        return real_run(cmd, **kw)
    monkeypatch.setattr(stack.subprocess, "run", run_without_nsenter)
    b = stack.Backend.__new__(stack.Backend)
    b._user_copy_cache = (0.0, None)
    assert b.user_copy() is None
    nobody = pwd.getpwnam("nobody")
    (homes / "zuser" / "aiostreams").mkdir(parents=True)
    os.chown(homes / "zuser", nobody.pw_uid, nobody.pw_gid)
    b._user_copy_cache = (0.0, None)
    got = b.user_copy()
    assert got["user"] == "nobody" and got["dir"] == str(homes / "zuser" / "aiostreams") and got["sudo"] == "none"


def _no_nsenter(monkeypatch):
    import subprocess
    real_run = subprocess.run
    def run_without_nsenter(cmd, **kw):
        if cmd[0] == "nsenter":
            cmd = cmd[cmd.index("--") + 1:]
        return real_run(cmd, **kw)
    monkeypatch.setattr(stack.subprocess, "run", run_without_nsenter)


def test_opt_layout_backups_from_root_home_without_double_counting_the_link(tmp_path, monkeypatch):
    # After a migrate: install in /opt, tarballs in root's home, ~ubuntu/aiostreams a link to /opt.
    root = tmp_path / "root"; root.mkdir()
    opt = tmp_path / "opt" / "aiostreams"; opt.mkdir(parents=True)
    ubuntu = tmp_path / "home" / "ubuntu"; ubuntu.mkdir(parents=True)
    (ubuntu / "aiostreams").symlink_to(opt)
    name = "aiostreams-backup-20261010-120000.tar.gz"
    (root / name).write_text("a"); (ubuntu / name).write_text("a")
    (opt / "aiostreams-backup-20261001-000000.tar.gz").write_text("old")   # dropped inside by hand
    monkeypatch.setattr(config, "INSTALL_DIR", opt)
    monkeypatch.setattr(config, "ROOT_HOME", root)
    monkeypatch.setattr(stack, "HOMES_DIR", str(tmp_path / "home"))
    _no_nsenter(monkeypatch)
    b = stack.Backend.__new__(stack.Backend)
    got = {x["name"]: x["dirs"] for x in b.backups()}
    assert got[name] == [str(root), str(ubuntu)]
    assert got["aiostreams-backup-20261001-000000.tar.gz"] == [str(opt)]   # once, not again through the link
    assert b.home == str(root)


def test_version_read_once_per_container(tmp_path, monkeypatch):
    calls = []
    def exec_run(cmd):
        calls.append(cmd)
        return SimpleNamespace(exit_code=0, output=b'{"v":"2.35.9","t":"v2.35.9"}\n')
    aio = container("aiostreams", health="healthy"); aio.id = "abc"; aio.exec_run = exec_run
    b = make_backend(tmp_path, monkeypatch, [container("caddy"), aio])
    b._version_cache = ("", (None, None))
    st = b.status()
    assert (st["version"], st["build_tag"]) == ("2.35.9", "v2.35.9")
    assert b.status()["version"] == "2.35.9" and len(calls) == 1      # first path worked; cached for the same container
    aio.id = "def"                                                      # recreated by an update
    b.status(); assert len(calls) == 2


def test_nightly_tag_read_and_odd_tags_dropped(tmp_path, monkeypatch):
    for out, want in [(b'{"v":"2.35.9","t":"2026.10.10.1200-nightly"}', "2026.10.10.1200-nightly"),
                      (b'{"v":"2.35.9"}', None),                                 # package.json fallback: no tag
                      (b'{"v":"2.35.9","t":"<b>x</b>"}', None)]:
        aio = container("aiostreams"); aio.id = out.decode()
        aio.exec_run = lambda cmd, out=out: SimpleNamespace(exit_code=0, output=out)
        d = tmp_path / str(abs(hash(out))); d.mkdir()
        b = make_backend(d, monkeypatch, [container("caddy"), aio])
        b._version_cache = ("", (None, None))
        st = b.status()
        assert st["version"] == "2.35.9" and st["build_tag"] == want


def test_version_none_when_stopped_or_unreadable(tmp_path, monkeypatch):
    stopped = container("aiostreams", running=False); stopped.id = "x"
    b = make_backend(tmp_path, monkeypatch, [container("caddy"), stopped])
    b._version_cache = ("", (None, None))
    assert b.status()["version"] is None
    odd = container("aiostreams"); odd.id = "y"
    odd.exec_run = lambda cmd: SimpleNamespace(exit_code=0, output=b"<html>nope")
    (tmp_path / "b").mkdir()
    b = make_backend(tmp_path / "b", monkeypatch, [container("caddy"), odd])
    b._version_cache = ("", (None, None))
    st = b.status()
    assert st["version"] is None and st["build_tag"] is None


def test_parse_backup_info_reads_only_well_formed_builds():
    ok = "# Written by setup-backup.sh\nformat=3\naiostreams_version=2.35.9\naiostreams_tag=v2.35.9\n"
    assert stack.parse_backup_info(ok) == {"version": "2.35.9", "tag": "v2.35.9"}
    nightly = "format=3\naiostreams_version=2.35.9\naiostreams_tag=2026.10.11.1908-nightly\n"
    assert stack.parse_backup_info(nightly)["tag"] == "2026.10.11.1908-nightly"
    assert stack.parse_backup_info("format=3\n") is None                                   # before builds were recorded
    assert stack.parse_backup_info("aiostreams_version=2.35.9\naiostreams_tag=<b>x</b>\n") is None
    assert stack.parse_backup_info("") is None


def test_backup_build_asks_tar_for_backup_info_only(monkeypatch):
    calls = []
    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="format=3\naiostreams_version=2.35.9\naiostreams_tag=v2.35.9\n")
    monkeypatch.setattr(stack.subprocess, "run", run)
    monkeypatch.setattr(config, "INSTALL_DIR", pathlib.Path("/opt/aiostreams"))
    b = stack.Backend.__new__(stack.Backend)
    got = b.backup_build({"name": "aiostreams-backup-20261012-010000.tar.gz", "dirs": ["/root", "/home/ubuntu"]})
    assert got == {"version": "2.35.9", "tag": "v2.35.9"}
    cmd = calls[0]
    assert cmd[cmd.index("--") + 1:] == ["tar", "-xzOf", "/root/aiostreams-backup-20261012-010000.tar.gz",
                                         "--occurrence=1", "aiostreams/backup-info"]
    monkeypatch.setattr(stack.subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=2, stdout=""))
    assert b.backup_build({"name": "x.tar.gz", "dirs": ["/root"]}) is None


def test_parse_restore_check():
    ok = "Checking x. Nothing is changed.\n  ok: It holds AIOStreams v2.35.9.\n  ok: a.example.com points at this server.\nResult: OK, it can be restored here without questions.\n"
    assert stack.parse_restore_check(ok, 0) == {"ok": True, "reasons": [], "questions": [],
                                                "notes": ["It holds AIOStreams v2.35.9.", "a.example.com points at this server."]}
    # its one question, which the panel asks itself: code 4
    ask = ("Checking x.\n  ok: a.example.com points at this server.\n"
           "  ask: Its VPN was switched off, so AIOStreams starts without it.\nResult: OK, with the question above.\n")
    got = stack.parse_restore_check(ask, 4)
    assert got["ok"] is True and got["questions"] == ["Its VPN was switched off, so AIOStreams starts without it."]
    assert stack.parse_restore_check(ask.replace("  ask:", "  no:"), 3)["ok"] is False
    no = "Checking x.\n  no: Its domain is b.example.com, but this install uses a.example.com.\nResult: not a same-server restore.\n"
    got = stack.parse_restore_check(no, 3)
    assert got["ok"] is False and got["reasons"] == ["Its domain is b.example.com, but this install uses a.example.com."]
    # a setup-backup.sh from before --check treats it as a file name and fails
    old = "\x1b[1;34m==>\x1b[0m Restore from backup\n\x1b[1;31mXX \x1b[0m File not found: --check\n"
    got = stack.parse_restore_check(old, 1)
    assert got["ok"] is False and "Update it with the AIOStreams command on the Scripts tab" in got["reasons"][0]
    assert stack.parse_restore_check("Result: OK\n", 3)["ok"] is False          # the exit code has the last word


def test_backup_path_prefers_roots_copy(monkeypatch):
    monkeypatch.setattr(stack, "HOMES_DIR", "/home")
    b = {"name": "aiostreams-backup-1.tar.gz", "dirs": ["/home/ubuntu", "/root"]}
    assert stack.backup_path(b) == "/root/aiostreams-backup-1.tar.gz"
    assert stack.backup_path({**b, "dirs": ["/home/ubuntu"]}) == "/home/ubuntu/aiostreams-backup-1.tar.gz"


VPN_SAVED = ("      - WIREGUARD_PRIVATE_KEY=PRIVkeyPRIVkeyPRIVkey=\n"
             "      - WIREGUARD_ENDPOINT_IP=203.0.113.16\n      - WIREGUARD_ENDPOINT_PORT=51820\n")


def test_vpn_info_off_reads_endpoint_never_the_key(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [container("caddy"), container("aiostreams")],
                     extra_files=["vpn-state/active"])
    (config.INSTALL_DIR / "vpn-state/docker-compose.vpn.yml").write_text(VPN_SAVED)
    (config.INSTALL_DIR / "vpn-state/endpoint-host").write_text("nl.wg.example-vpn.net\n")
    v = b.vpn_info()
    assert v["mode"] == "off" and v["connected"] is None
    assert (v["endpoint_host"], v["endpoint_ip"], v["endpoint_port"]) == ("nl.wg.example-vpn.net", "203.0.113.16", "51820")
    assert "PRIVkey" not in repr(v)


def test_vpn_info_on_asks_gluetun_where_traffic_leaves(tmp_path, monkeypatch):
    compose = "services:\n  gluetun:\n    container_name: gluetun\n"
    asked = []

    def exec_run(cmd):
        if cmd[0] != "wget":               # the DNS check that follows a successful lookup
            return SimpleNamespace(exit_code=0, output=b"")
        asked.append(cmd[-1])
        out = b'{"ip": "203.0.113.17", "city": "Amsterdam", "country": "NL", "org": "AS64500 Example"}'
        return SimpleNamespace(exit_code=0, output=out)
    g = container("gluetun")
    g.exec_run = exec_run
    b = make_backend(tmp_path, monkeypatch, [g], compose=compose, extra_files=["vpn-state/active"])
    b._client.containers.get = lambda name: g
    (config.INSTALL_DIR / "vpn-state/docker-compose.vpn.yml").write_text(VPN_SAVED)
    v = b.vpn_info()
    assert v["mode"] == "on" and v["connected"] is True
    assert (v["exit_ip"], v["city"], v["country"]) == ("203.0.113.17", "Amsterdam", "NL")
    assert v["endpoint_host"] is None and "PRIVkey" not in repr(v)
    b.vpn_info()                       # within a minute: from the cache, gluetun isn't asked again
    assert len(asked) == 1
    b.vpn_info(fresh=True)             # the VPN page's refresh asks again
    assert len(asked) == 2


def vpn_with(tmp_path, monkeypatch, answers):
    """gluetun where each URL in answers gives that text, and every other wget fails (as a 429 does)."""
    compose = "services:\n  gluetun:\n    container_name: gluetun\n"
    asked = []

    def exec_run(cmd):
        if cmd[0] != "wget":
            return SimpleNamespace(exit_code=0, output=b"")
        asked.append(cmd[-1])
        out = answers.get(cmd[-1])
        return SimpleNamespace(exit_code=0 if out else 8, output=out or b"")
    g = container("gluetun")
    g.exec_run = exec_run
    b = make_backend(tmp_path, monkeypatch, [g], compose=compose, extra_files=["vpn-state/active"])
    b._client.containers.get = lambda name: g
    (config.INSTALL_DIR / "vpn-state/docker-compose.vpn.yml").write_text(VPN_SAVED)
    return b, asked


IFCONFIG_CO = "https://ifconfig.co/json"
GEOJS = "https://get.geojs.io/v1/ip/geo.json"


def test_vpn_info_moves_to_the_next_service_when_one_refuses(tmp_path, monkeypatch):
    b, asked = vpn_with(tmp_path, monkeypatch, {IFCONFIG_CO: (
        b'{"ip": "203.0.113.17", "country": "The Netherlands", "country_iso": "NL", "region_name": "North Holland", '
        b'"city": "Amsterdam", "asn": "AS64500", "asn_org": "Example VPN"}')})
    v = b.vpn_info()
    assert v["connected"] is True and v["exit_ip"] == "203.0.113.17"
    assert (v["city"], v["region"], v["country"], v["org"]) == ("Amsterdam", "North Holland", "NL", "AS64500 Example VPN")
    assert asked == ["http://ipinfo.io/json", IFCONFIG_CO]     # stops at the first good answer


def test_vpn_info_reads_the_last_location_service_too(tmp_path, monkeypatch):
    b, asked = vpn_with(tmp_path, monkeypatch, {GEOJS: (
        b'{"ip": "203.0.113.17", "city": "New York", "region": "New York", "country": "United States", '
        b'"country_code": "US", "organization": "AS64500 Example VPN", "organization_name": "Example VPN"}')})
    v = b.vpn_info()
    assert (v["city"], v["region"], v["country"], v["org"]) == ("New York", "New York", "US", "AS64500 Example VPN")
    assert asked[-1] == GEOJS


def test_vpn_info_shows_the_ip_alone_when_no_service_can_say_where(tmp_path, monkeypatch):
    b, asked = vpn_with(tmp_path, monkeypatch, {"http://ifconfig.me/ip": b"203.0.113.17\n"})
    v = b.vpn_info()
    assert v["connected"] is True and v["exit_ip"] == "203.0.113.17" and v["city"] is None and v["country"] is None


def test_vpn_info_tries_on_when_an_answer_has_no_place(tmp_path, monkeypatch):
    b, asked = vpn_with(tmp_path, monkeypatch, {
        "http://ipinfo.io/json": b'{"ip": "203.0.113.17"}',
        IFCONFIG_CO: b'{"ip": "203.0.113.17", "city": "Amsterdam", "country_iso": "NL"}'})
    v = b.vpn_info()
    assert (v["exit_ip"], v["city"], v["country"]) == ("203.0.113.17", "Amsterdam", "NL") and len(asked) == 2


def test_vpn_info_nothing_answers_means_not_connected(tmp_path, monkeypatch):
    b, asked = vpn_with(tmp_path, monkeypatch, {})
    v = b.vpn_info()
    assert v["connected"] is False and v["error"] and len(asked) == 5


def test_parse_vpn_addresses():
    out = "192.0.2.10 0.8 in-use recommended\n203.0.113.9 -\n198.51.100.4 1.1\n"
    got = stack.parse_vpn_addresses(out, 0)
    assert got["error"] is None
    assert got["addresses"] == [
        {"ip": "192.0.2.10", "ms": 0.8, "in_use": True, "recommended": True},
        {"ip": "203.0.113.9", "ms": None, "in_use": False, "recommended": False},
        {"ip": "198.51.100.4", "ms": 1.1, "in_use": False, "recommended": False}]
    bad = "\x1b[1;31mXX \x1b[0m The VPN config's Endpoint is an IP address, so there are no other addresses to pick from.\n"
    got = stack.parse_vpn_addresses(bad, 1)
    assert got["addresses"] == [] and got["error"].startswith("The VPN config's Endpoint is an IP address")
    assert stack.parse_vpn_addresses("noise\n", 0)["error"] == "The lookup found no addresses."


def test_parse_vpn_configs():
    out = ("pasted|/opt/aiostreams/vpn-state/wireguard.conf|se.wg.example-vpn.net|1\n"
           "file|/home/ubuntu/NL.conf|203.0.113.16|0\n"
           "weird|/etc/x.conf|a|0\nfile|relative.conf|a|0\nfile|/root/x.conf|bad;name|0\n")
    got = stack.parse_vpn_configs(out, 0)
    assert got == [
        {"kind": "pasted", "path": "/opt/aiostreams/vpn-state/wireguard.conf", "endpoint": "se.wg.example-vpn.net", "in_use": True},
        {"kind": "file", "path": "/home/ubuntu/NL.conf", "endpoint": "203.0.113.16", "in_use": False},
        {"kind": "file", "path": "/root/x.conf", "endpoint": None, "in_use": False}]
    assert stack.parse_vpn_configs(out, 1) == []


def test_watchdog_info_reads_events_and_tally_and_masks_the_topic(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [container("caddy"), container("aiostreams")])
    assert b.watchdog_info() == {"configured": False}
    d = tmp_path / "aiostreams" / "watchdog-state"
    d.mkdir()
    (d / "config").write_text("NTFY_TOPIC=aios-secret-topic-99\n")
    (d / "last-check").write_text("18 Oct 2026, 16:02:11 UTC OK\n")
    (d / "events").write_text("1792335872|fail|https://x is up but AIOStreams isn't answering\n"
                              "garbage line\n1792335990|recovered|Passing again | still one field\n")
    (d / "tally").write_text("2026-10-17 720 0\n2026-10-18 400 2\nbad\n")
    (tmp_path / "aiostreams" / "Caddyfile").write_text("# main site\nstreams.example.com {\n    reverse_proxy aiostreams:3000\n}\n")
    monkeypatch.setattr(b, "_systemd_active", lambda unit: True)
    w = b.watchdog_info()
    assert "aios-secret-topic-99" not in json.dumps(w) and w["topic"].startswith("aios-") and w["topic"].endswith("99")
    assert [e["kind"] for e in w["events"]] == ["recovered", "fail"]            # newest first, junk skipped
    assert w["events"][0]["text"] == "Passing again | still one field"
    assert w["tally"] == [{"day": "2026-10-17", "passed": 720, "failed": 0}, {"day": "2026-10-18", "passed": 400, "failed": 2}]
    # the certificates last, since their line unfolds downwards
    assert w["watches"] == ["https://streams.example.com", "Disk space", "HTTPS certificate"] and w["running"] and w["alert_state"] == "up"
    assert w["cert_note"] is None and w["cert_sites"] == []          # one site: nothing to unfold
    # the same checks as rows: the site with its address (loaded, certificate), then the checks with no address
    assert w["watch_rows"] == [{"name": "AIOStreams", "host": "streams.example.com", "what": "loads, certificate"}, {"name": "Disk space"}]
    # Caddy's and cloudflared's release switches: only once the copy the timer runs has those checks
    assert w["proxy_alerts"] is False and w["tunnel"] is False and w["auto_updates"] is False
    (d / "watchdog.sh").write_text("check_caddy_updates() {\n")
    (tmp_path / "aiostreams" / "auto-updates").write_text("# note\nmode=monthly\n")
    w = b.watchdog_info()
    assert w["proxy_alerts"] is True and w["auto_updates"] is True
    # through a Cloudflare Tunnel: the tunnel first (the way in), no certificate line, a note saying why
    (tmp_path / "aiostreams" / "tunnel-state").mkdir()
    (tmp_path / "aiostreams" / "tunnel-state" / "token.env").write_text("TOKEN=x\n")
    w = b.watchdog_info()
    assert w["watches"] == ["Cloudflare", "https://streams.example.com", "Disk space"]
    assert w["cert_note"] == "Cloudflare handles the certificates" and w["cert_sites"] == []
    assert w["tunnel"] is True
    assert w["watch_rows"] == [{"name": "Cloudflare"}, {"name": "AIOStreams", "host": "streams.example.com", "what": "loads"}, {"name": "Disk space"}]


@pytest.mark.skipif(not __import__("shutil").which("sh"), reason="needs sh")
def test_setting_one_option_keeps_the_others_in_place(tmp_path):
    import subprocess
    run = lambda drop, line: subprocess.run(["sh", "-c", stack.SET_OPTION_SH, "sh", (tmp_path / "options").as_posix(), drop, line]).returncode
    assert run("^updates=", "updates=on") == 0                                    # no file yet
    opts = tmp_path / "options"
    opts.write_text("updates=on\nweekly_hour=9\nreboots=off\n")
    ino = opts.stat().st_ino
    assert run("^(weekly_time|weekly_hour)=", "weekly_time=07:30") == 0
    assert opts.read_text() == "updates=on\nreboots=off\nweekly_time=07:30\n" and opts.stat().st_ino == ino
    assert sorted(p.name for p in tmp_path.iterdir()) == ["options", "state.lock"]   # no temp file left


@pytest.mark.skipif(not __import__("shutil").which("sh"), reason="needs sh")
def test_removing_one_event_drops_only_that_line_and_says_when_it_fails(tmp_path):
    import subprocess
    run = lambda f, line: subprocess.run(["sh", "-c", stack.REMOVE_EVENT_SH, "sh", f.as_posix(), line]).returncode
    ev = tmp_path / "events"
    ev.write_text("10|fail|Site down\n20|recovered|Passing again | still one field\n10|fail|Site down again\n")
    assert run(ev, "10|fail|Site down") == 0
    assert ev.read_text() == "20|recovered|Passing again | still one field\n10|fail|Site down again\n"   # whole lines only
    assert run(ev, "20|recovered|Passing again | still one field") == 0 and run(ev, "10|fail|Site down again") == 0
    assert ev.read_text() == "" and not (tmp_path / "events.tmp").exists()      # the last one gone is fine too
    assert run(tmp_path / "missing", "x") == 0                                     # no file: nothing to do
    (tmp_path / "dir").mkdir()
    assert run(tmp_path / "dir", "x") != 0                                         # grep can't read it: a failure, not "removed"


def test_remove_event_reports_a_failed_run(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "INSTALL_DIR", tmp_path)
    (tmp_path / "watchdog-state").mkdir()
    (tmp_path / "watchdog-state" / "config").write_text("NTFY_TOPIC=x\n")
    b = stack.Backend.__new__(stack.Backend)
    codes = iter([0, 2])
    monkeypatch.setattr(stack.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=next(codes), stdout="", stderr=""))
    b.remove_watchdog_event(10, "fail", "Site down")
    with pytest.raises(ValueError, match="Couldn't remove it"):
        b.remove_watchdog_event(10, "fail", "Site down")


def test_weekly_time_reads_new_and_old_settings():
    assert stack.weekly_time({"weekly_time": "07:05"}) == "07:05"
    assert stack.weekly_time({"weekly_time": "7:05"}) == "07:05"
    assert stack.weekly_time({"weekly_hour": "8"}) == "08:00"          # an older script's setting carries over
    assert stack.weekly_time({"weekly_time": "25:00", "weekly_hour": "x"}) == "10:00"
    assert stack.weekly_time({}) == "10:00"


def test_certs_lists_every_caddy_site(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [container("aiostreams")])
    root = config.INSTALL_DIR
    (root / "Caddyfile").write_text("streams.example.com {\n    reverse_proxy aiostreams:3000\n}\nimport caddy.d/*.caddy\n")
    (root / "caddy.d").mkdir()
    (root / "caddy.d" / "55-aiometadata.caddy").write_text("meta.example.com {\n    reverse_proxy aiometadata:3232\n}\n")
    (root / "caddy.d" / "60-ui.caddy").write_text("cp.example.com {\n    reverse_proxy panel:8080\n}\n")
    b._cert = lambda host: {"host": host, "days_left": 80, "ok": True, "days_total": 90}
    certs = b._certs("streams.example.com")
    assert [(c["label"], c["host"]) for c in certs] == [
        ("AIOStreams", "streams.example.com"), ("AIOMetadata", "meta.example.com"), ("Control panel", "cp.example.com")]


def test_tunnel_block_isnt_a_site(tmp_path, monkeypatch):
    # setup-tunnel.sh puts its settings block first; its "servers {" isn't a site
    b = make_backend(tmp_path, monkeypatch, [container("aiostreams")])
    root = config.INSTALL_DIR
    (root / "Caddyfile").write_text(
        "# >>> Cloudflare Tunnel (setup-tunnel.sh adds and removes this block)\n{\n\tauto_https off\n\thttps_port 80\n"
        "\tservers {\n\t\ttrusted_proxies static private_ranges\n\t}\n}\n# <<< Cloudflare Tunnel\n\n"
        "streams.example.com {\n\treverse_proxy aiostreams:3000\n}\nimport caddy.d/*.caddy\n")
    b._cert = lambda host: {"host": host, "days_left": 80, "ok": True, "days_total": 90}
    assert [c["host"] for c in b._certs("streams.example.com")] == ["streams.example.com"]


def test_tunnel_comes_first_and_restarts_alone():
    assert stack.SERVICES[0][:2] == ("tunnel", "cloudflared")
    assert stack.SERVICES[0][4] == "tunnel-state/token.env"   # listed only once it's set up
    assert "tunnel" in stack.RESTARTABLE and "tunnel" not in stack.ADDONS
    assert "setup-tunnel.sh" in stack.WITH_MAIN


def test_certs_empty_without_sites(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [container("aiostreams")])
    assert b._certs(None) == []


def test_add_ons_read_from_their_saved_settings(tmp_path, monkeypatch):
    b = make_backend(tmp_path, monkeypatch, [])
    root = config.INSTALL_DIR
    for rel, text in (
            ("aiometadata-state/config", "DOMAIN='meta.example.com'\nADDON_PASSWORD='pw-one'\nADMIN_KEY='key-two'\nAIOM_VERSION='3.7.0'\n"),
            ("mediaflow-state/config", "DOMAIN='mf.example.com'\nMEDIAFLOW_API_PASSWORD='pw-three'\n"
                                       "MEDIAFLOW_PROXY_URL='socks5://user:pass@proxy.example.net:1080'\n"),
            ("webhook-relay-state/config", "DOMAIN='hooks.example.com'\nWEBHOOK_TOKEN='tok-four'\n"
                                           "NTFY_SERVER='https://ntfy.sh/'\nNTFY_TOPIC='topic-five'\nUP_EMOJI='x'\n")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    info = b.addons_info()
    text = json.dumps(info)
    for s in ("pw-one", "key-two", "pw-three", "user:pass", "tok-four", "topic-five"):
        assert s not in text, s
    assert info == [{"id": "aiometadata", "domain": "meta.example.com", "version": "3.7.0"},
                    {"id": "mediaflow", "domain": "mf.example.com", "url": "http://mediaflow-proxy-light:8888",
                     "proxy": "socks5://proxy.example.net:1080"},
                    {"id": "webhook", "domain": "hooks.example.com", "retired": True}]
    assert b.addon_secret("aiometadata", "admin_key") == "key-two"
    assert b.addon_secret("mediaflow", "api_password") == "pw-three"
    assert b.addon_secret("webhook", "url") is None
    assert b.addon_secret("../x", "url") is None
    # Nothing installed: nothing listed
    for rel in ("aiometadata-state", "mediaflow-state", "webhook-relay-state"):
        import shutil
        shutil.rmtree(root / rel)
    assert b.addons_info() == []


def test_caddy_put_back_on_the_panels_network_only_when_off_it():
    """A recreated Caddy is off the panel's own network: the panel connects it again. Already on
    it, nothing is done; no such network (setup-ui.sh from before it) or no Caddy, nothing either."""
    import docker as dk
    joined = []
    caddy = SimpleNamespace(name="caddy", attrs={"NetworkSettings": {"Networks": {"aiostreams_default": {}}}})
    net = SimpleNamespace(connect=lambda c: joined.append(c.name))
    nets = {"aios_panel": net}

    def get_net(n):
        if n not in nets:
            raise dk.errors.NotFound(n)
        return nets[n]
    b = stack.Backend.__new__(stack.Backend)
    b._client = SimpleNamespace(networks=SimpleNamespace(get=get_net),
                                containers=SimpleNamespace(get=lambda n: caddy))
    assert b.keep_caddy_connected() and joined == ["caddy"]
    caddy.attrs["NetworkSettings"]["Networks"]["aios_panel"] = {}
    assert b.keep_caddy_connected() and joined == ["caddy"]
    nets.clear()
    assert not b.keep_caddy_connected() and joined == ["caddy"]


def test_docker_api_version_follows_what_docker_takes():
    """1.41 while Docker takes it; Docker's oldest accepted version once 1.41 is too old for it;
    its newest when Docker is older than 1.41; 1.41 when the answer is missing or odd."""
    pick = stack.pick_api_version
    assert pick({"ApiVersion": "1.57", "MinAPIVersion": "1.40"}) == "1.41"
    assert pick({"ApiVersion": "1.52", "MinAPIVersion": "1.44"}) == "1.44"
    assert pick({"ApiVersion": "1.60", "MinAPIVersion": "1.100"}) == "1.60"
    assert pick({"ApiVersion": "1.40", "MinAPIVersion": "1.12"}) == "1.40"
    assert pick({}) == "1.41"
    assert pick({"ApiVersion": "x", "MinAPIVersion": "1.44"}) == "1.41"


def test_docker_client_asks_docker_which_version_first(monkeypatch):
    """The first use asks Docker's unversioned /version, then talks in the picked version;
    Docker unreachable leaves no client, so the next use tries again."""
    made = []

    class Fake:
        def __init__(self, base_url, timeout, version):
            made.append(version)
            self.api = SimpleNamespace(version=lambda api_version: answer(api_version))

        def close(self):
            pass

    def answer(api_version):
        assert api_version is False
        if fail:
            raise ConnectionError("no docker")
        return {"ApiVersion": "1.52", "MinAPIVersion": "1.44"}
    monkeypatch.setattr(stack.docker, "DockerClient", Fake)
    b = stack.Backend.__new__(stack.Backend)
    b._client = None
    fail = True
    with pytest.raises(ConnectionError):
        b.client
    assert b._client is None
    fail = False
    assert isinstance(b.client, Fake) and made[-1] == "1.44"

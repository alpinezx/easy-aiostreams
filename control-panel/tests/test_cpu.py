"""This server's CPU figure: how busy all the cores were between two looks."""
import os

os.environ["UI_DEMO"] = "1"

from app import stack


def lines(*rows):
    it = iter(rows)
    return lambda: next(it)


def test_busy_share_between_two_looks(monkeypatch):
    # user nice system idle iowait irq softirq steal: 100 of 400 ticks busy
    monkeypatch.setattr(stack, "_proc_stat_cpu", lines("cpu 100 0 0 900 0 0 0 0 0 0",
                                                       "cpu 180 0 20 1200 0 0 0 0 0 0"))
    monkeypatch.setattr(stack.time, "sleep", lambda s: None)
    b = object.__new__(stack.Backend)
    assert b._cpu_pct() == 25.0


def test_iowait_counts_as_idle(monkeypatch):
    monkeypatch.setattr(stack, "_proc_stat_cpu", lines("cpu 0 0 0 0 0 0 0 0",
                                                       "cpu 10 0 0 50 40 0 0 0"))
    monkeypatch.setattr(stack.time, "sleep", lambda s: None)
    b = object.__new__(stack.Backend)
    assert b._cpu_pct() == 10.0


def test_a_recent_background_look_means_no_wait(monkeypatch):
    # _stats_loop keeps a look while nobody's watching, so the first status reading doesn't sleep
    monkeypatch.setattr(stack, "_proc_stat_cpu", lines("cpu 180 0 20 1200 0 0 0 0"))
    monkeypatch.setattr(stack.time, "sleep", lambda s: (_ for _ in ()).throw(AssertionError("waited")))
    b = object.__new__(stack.Backend)
    b._cpu_prev = (stack.time.monotonic() - 1.5, 1000, 900)
    assert b._cpu_pct() == 25.0


def test_a_look_under_a_second_old_uses_the_one_before(monkeypatch):
    # Coming back to a tab just after the background look: measured over that instant alone,
    # the panel answering the request was most of it and the figure read 90%
    monkeypatch.setattr(stack, "_proc_stat_cpu", lines("cpu 180 0 20 1200 0 0 0 0"))
    monkeypatch.setattr(stack.time, "sleep", lambda s: (_ for _ in ()).throw(AssertionError("waited")))
    b = object.__new__(stack.Backend)
    t = stack.time.monotonic()
    b._cpu_back = (t - 2.1, 1000, 900)
    b._cpu_prev = (t - 0.1, 1196, 1196)     # 4 ticks, all busy: 100% over that instant
    assert b._cpu_pct() == 25.0
    assert b._cpu_prev == (t - 0.1, 1196, 1196)   # too close to keep in place of it


def test_no_figure_over_an_instant_just_after_starting(monkeypatch):
    # Only one look so far, a moment old: the figure waits out the rest of a second, or keeps the last
    monkeypatch.setattr(stack, "_proc_stat_cpu", lines(*["cpu 180 0 20 1200 0 0 0 0"] * 3))
    waited = []
    monkeypatch.setattr(stack.time, "sleep", waited.append)
    b = object.__new__(stack.Backend)
    b._cpu_prev = (stack.time.monotonic() - 0.3, 1000, 900)
    assert b._cpu_pct() == 25.0 and 0.6 < waited[0] <= 0.7
    b._cpu_prev, b._cpu_back = (stack.time.monotonic() - 0.3, 1396, 1300), None
    assert b._cpu_pct() == 25.0 and len(waited) == 1     # the last figure, no wait


def test_looks_are_kept_a_second_apart():
    b = object.__new__(stack.Backend)
    b._keep_look((10.0, 1, 1))
    b._keep_look((10.4, 2, 2))
    assert (b._cpu_back, b._cpu_prev) == (None, (10.0, 1, 1))
    b._keep_look((12.0, 3, 3))
    assert (b._cpu_back, b._cpu_prev) == ((10.0, 1, 1), (12.0, 3, 3))


def test_no_ticks_keeps_last_figure(monkeypatch):
    monkeypatch.setattr(stack, "_proc_stat_cpu", lines("cpu 0 0 0 0 0 0 0 0", "cpu 10 0 0 90 0 0 0 0",
                                                       "cpu 10 0 0 90 0 0 0 0"))
    monkeypatch.setattr(stack.time, "sleep", lambda s: None)
    b = object.__new__(stack.Backend)
    assert b._cpu_pct() == 10.0
    assert b._cpu_pct() == 10.0


def test_container_cpu_from_two_one_shot_readings():
    """Docker is asked for one reading per container (one_shot); CPU % comes from it and the last one."""
    from types import SimpleNamespace
    readings = iter([(1_000, 10_000), (1_500, 12_000), (100, 14_000)])   # the third: restarted, counter back at 0
    asked = []

    def stats(**kw):
        asked.append(kw)
        total, system = next(readings)
        return {"cpu_stats": {"cpu_usage": {"total_usage": total}, "system_cpu_usage": system, "online_cpus": 2},
                "memory_stats": {"usage": 5_000, "stats": {"inactive_file": 400, "active_file": 600,
                                                        "file": 1_300, "shmem": 300}}}
    c = SimpleNamespace(name="aiostreams", stats=stats)
    b = object.__new__(stack.Backend)
    b._stats, b._cpuprev, b._netprev = {}, {}, {}
    b._sample(c)
    assert b._stats["aiostreams"] == {"mem": 4_000}   # no CPU figure from a first reading
    b._sample(c)
    assert b._stats["aiostreams"] == {"mem": 4_000, "cpu": 50.0}   # 500 of 2,000 on 2 CPUs
    b._sample(c)
    assert "cpu" not in b._stats["aiostreams"]
    assert all(kw == {"stream": False, "one_shot": True} for kw in asked)

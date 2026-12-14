"""Load manager tests (commit 42). No cluster: a fake HPA, a fake Prometheus
that replays a recorded day, and a clock the test moves."""

from __future__ import annotations

from types import SimpleNamespace as NS

from guardian.actions import Result
from guardian.loadmgr import BUCKETS, RATE_LAG_S, Config, Day, LoadManager, learn, parse_day

DAY = 600.0  # a 10 min rush: 25 s buckets
STEP = DAY / BUCKETS
RUN1, RUN2, NOW_RUN = 1_000_000.0, 1_001_000.0, 1_002_000.0
# The rush.js shape at a 120 req/s peak (rps_by_hour of a real run).
SHAPE = [7, 5, 4, 4, 5, 10, 18, 36, 60, 90, 120, 102, 66, 54, 48, 48, 54, 66, 72, 60, 42, 30, 18, 12]


def recorded(start, shape=SHAPE, noise=0.0):
    """Prometheus points every 5 s for one run, as the 30 s rate lags them."""
    return [(start + RATE_LAG_S + i * 5.0, shape[min(BUCKETS - 1, int(i * 5.0 / STEP))] + noise)
            for i in range(int(DAY / 5))]


class FakeProm:
    def __init__(self, runs):
        self.runs = runs  # start -> points
        self.queries = []

    def range(self, query, start, end, step=5.0):
        self.queries.append((query, start, end))
        return self.runs.get(start, [])


class FakeActions:
    def __init__(self, floor=2, max_=6):
        self.h = NS(floor=floor, max=max_, current=floor)
        self.sets = []

    def hpa(self):
        return self.h

    def set_floor(self, floor, *, dry_run, label="manual"):
        self.sets.append((floor, dry_run))
        old = self.h.floor
        if not dry_run:
            self.h.floor = floor
        return Result(label, "set_floor", dry_run, True, f"set HPA floor {old} -> {floor}", floor=floor)


def profile(day_start=NOW_RUN, runs=f"{RUN1:.0f}:600 {RUN2:.0f}:600"):
    return {"day_start": str(day_start), "day_seconds": "600", "runs": runs + f" {day_start:.0f}:600"}


def make(prof=None, prom_runs=None, floor=2, **cfg):
    clock = NS(t=NOW_RUN)
    actions = FakeActions(floor=floor)
    prom = FakeProm(prom_runs if prom_runs is not None else {RUN1: recorded(RUN1), RUN2: recorded(RUN2, noise=2)})
    lm = LoadManager(actions, Config(**cfg), read_profile=lambda: prof if prof is not None else profile(),
                     prom=prom, clock=lambda: clock.t)
    return lm, actions, prom, clock


def run_day(lm, clock, dry_run=False):
    """Tick every 10 s from the day start to 1 min after its end."""
    out = []
    t = NOW_RUN
    while t < NOW_RUN + DAY + 60:
        clock.t = t
        r = lm.tick(dry_run=dry_run)
        if r is not None:
            out.append((t - NOW_RUN, r))
        t += 10
    return out


# --- learning --------------------------------------------------------------------------


def test_learn_averages_runs_per_bucket():
    prof = learn([recorded(RUN1), recorded(RUN2, noise=2)], [(RUN1, DAY), (RUN2, DAY)])
    assert len(prof) == BUCKETS
    assert prof[10] == 121.0 and prof[2] == 5.0  # mean of 120/122 and 4/6
    assert max(range(BUCKETS), key=lambda b: prof[b]) == 10


def test_a_bucket_nobody_saw_stays_unknown():
    prof = learn([recorded(RUN1)[:30]], [(RUN1, DAY)])  # only the first 150 s
    assert prof[0] is not None and prof[23] is None


def test_only_finished_runs_before_the_day_are_learned():
    lm, _, prom, _ = make()
    lm.tick(dry_run=False)
    assert [q[1] for q in prom.queries] == [RUN1, RUN2]  # not the run that is starting now
    assert lm.learned_from == [RUN1, RUN2]


def test_parse_day():
    d = parse_day({"day_start": "100", "day_seconds": "240", "runs": "10:240 50"})
    assert d == Day(100.0, 240.0, ((10.0, 240.0), (50.0, 600.0)))
    assert d.bucket(99) is None and d.bucket(100) == 0 and d.bucket(339) == 23 and d.bucket(340) is None
    assert parse_day(None) is None and parse_day({}) is None


# --- acting ----------------------------------------------------------------------------


def test_floor_rises_one_bucket_before_the_peak_and_returns_after_the_day():
    lm, actions, _, clock = make(rps_per_pod=25)
    events = run_day(lm, clock)
    assert events[0][1].action == "learn"
    changes = [(round(t), r.floor) for t, r in events if r.action == "prescale_floor"]
    # 121 req/s / 25 per pod = 5 pods, set in bucket 9 (225-250 s): one bucket early.
    peak_set_at = next(t for t, f in changes if f == 5)
    assert 9 * STEP <= peak_set_at < 10 * STEP
    assert max(f for _, f in changes) == 5
    # It comes down after the peak (evening bump: 72 req/s -> 3 pods) and ends at the old floor.
    after_peak = [f for t, f in changes if t > 11 * STEP]
    assert 3 in after_peak and after_peak[-1] == 2
    assert actions.h.floor == 2
    assert all(not dry for _, dry in actions.sets)


def test_the_floor_never_goes_below_where_it_was():
    lm, actions, _, clock = make(floor=3)
    run_day(lm, clock)
    assert min(f for f, _ in actions.sets) >= 3 and actions.h.floor == 3


def test_capped_at_hpa_max():
    lm, actions, _, clock = make(rps_per_pod=10)  # 121 / 10 -> 13 pods wanted
    run_day(lm, clock)
    assert max(f for f, _ in actions.sets) == 6


def test_a_floor_the_overload_action_raised_comes_down_after_the_peak():
    lm, actions, _, clock = make(rps_per_pod=25)
    t = NOW_RUN
    while t < NOW_RUN + 10.5 * STEP:  # until just after the peak bucket begins
        clock.t = t
        lm.tick(dry_run=False)
        t += 10
    assert actions.h.floor == 5
    actions.h.floor = 6  # the overload action raised it at the peak
    clock.t = t
    lm.tick(dry_run=False)
    assert actions.h.floor == 6  # not undone while the plan stays the same
    while t < NOW_RUN + DAY + 60:
        clock.t = t
        lm.tick(dry_run=False)
        t += 10
    assert actions.h.floor == 2  # lowered with the plan, then back to the old floor


def test_day_end_resets_even_if_the_plan_was_already_at_the_old_floor():
    lm, actions, _, clock = make(rps_per_pod=25)
    t = NOW_RUN
    while t < NOW_RUN + 23.5 * STEP:  # last bucket: plan already back at 2
        clock.t = t
        lm.tick(dry_run=False)
        t += 10
    actions.h.floor = 4  # raised late in the day
    while t < NOW_RUN + DAY + 60:
        clock.t = t
        lm.tick(dry_run=False)
        t += 10
    assert actions.h.floor == 2


def test_dry_run_only_says_what_it_would_do():
    lm, actions, _, clock = make()
    events = run_day(lm, clock, dry_run=True)
    floors = [r for _, r in events if r.action == "prescale_floor"]
    assert floors and all(r.dry_run and "would set" in r.detail for r in floors)
    assert actions.sets == [] and actions.h.floor == 2


def test_quiet_between_bucket_edges():
    lm, _, _, clock = make()
    events = run_day(lm, clock)
    assert len(events) < 15  # ~70 ticks in the day, only changes are reported


def test_nothing_to_learn_is_reported_once_and_then_idle():
    lm, actions, _, clock = make(prom_runs={})
    events = run_day(lm, clock)
    assert len(events) == 1 and "no finished earlier run" in events[0][1].detail
    assert actions.sets == []


def test_no_profile_configmap_means_off():
    lm = LoadManager(FakeActions(), Config(), read_profile=lambda: None, prom=FakeProm({}), clock=lambda: NOW_RUN)
    assert lm.tick(dry_run=False) is None


def test_errors_become_a_failed_result():
    def boom():
        raise RuntimeError("apiserver down")

    lm = LoadManager(FakeActions(), Config(), read_profile=boom, prom=FakeProm({}), clock=lambda: NOW_RUN)
    r = lm.tick(dry_run=False)
    assert not r.ok and "apiserver down" in r.detail


def test_main_loop_calls_the_load_manager_unless_paused():
    from guardian.main import Guardian

    calls = []
    lm = NS(tick=lambda *, dry_run: calls.append(dry_run))
    features = NS(as_log=lambda: {}, since_deploy_s=None)
    g = Guardian(
        collector=NS(sample=lambda: None),
        actions=NS(),
        control=NS(read=lambda: NS(paused=False, dry_run=True, error=None)),
        builder=NS(build=lambda s: features),
        diagnoser=NS(diagnose=lambda f: NS(label="normal", confidence=1.0, source="rules", reason="-")),
        decisions=NS(emit=lambda *a, **k: None),
        loadmgr=lm,
    )
    g.cycle()
    g.control = NS(read=lambda: NS(paused=True, dry_run=False, error=None))
    g.cycle()
    assert calls == [True]


def test_a_day_that_ended_before_the_guardian_started_is_ignored():
    lm, actions, prom, clock = make(floor=6)
    clock.t = NOW_RUN + DAY + 300  # guardian restarted after the run
    assert lm.tick(dry_run=False) is None
    actions.h.floor = 2  # someone resets the floor
    for _ in range(5):
        clock.t += 10
        assert lm.tick(dry_run=False) is None
    assert actions.sets == [] and actions.h.floor == 2 and prom.queries == []

"""Collection runner tests (commit 45). A fake cluster and a fake clock: the
whole runner executes in milliseconds and the timing is checked exactly."""

from __future__ import annotations

import csv
from collections import Counter

import pytest

from guardian.collector import Sample
from guardian.features import FEATURES
from ml.collect import COLUMNS, Rows, Runner, RunSpec, StopCollecting, Timing, only, parse_rush_start, plan, rush_label

T0 = 1_765_000_000.0
STAGES = [  # what rush-short.js logs
    {"start_s": 0, "end_s": 70, "rate": 4, "label": "normal"},
    {"start_s": 70, "end_s": 85, "rate": 8, "label": "ramp"},
    {"start_s": 85, "end_s": 155, "rate": 8, "label": "normal"},
    {"start_s": 155, "end_s": 175, "rate": 120, "label": "ramp"},
    {"start_s": 175, "end_s": 285, "rate": 120, "label": "overload"},
    {"start_s": 285, "end_s": 300, "rate": 8, "label": "ramp"},
]


# --- the plan -------------------------------------------------------------------------------


def test_both_parts_make_the_guides_54_runs():
    runs = plan(1, "a") + plan(2, "b")
    assert len(runs) == 54 and len(plan(1, "a")) == 27
    per_class = Counter(s.label for s in runs)
    assert per_class == {"rush": 6, "cpu_hog": 12, "memory_leak": 12, "slow_dependency": 12, "bad_release": 12}
    for label in ("cpu_hog", "memory_leak", "slow_dependency", "bad_release"):
        assert Counter(s.load for s in runs if s.label == label) == {"low": 4, "steady": 4, "peak": 4}


def test_how_each_fault_is_caused():
    runs = plan(1, "a") + plan(2, "b")
    leak = Counter(s.method for s in runs if s.label == "memory_leak")
    assert leak == {"switch": 8, "deploy": 4}  # 4 leaks arrive as a release
    assert {s.method for s in runs if s.label == "bad_release"} == {"deploy"}
    assert {s.method for s in runs if s.label in ("cpu_hog", "slow_dependency")} == {"switch"}
    assert {(s.load, s.method) for s in runs if s.label == "rush"} == {("rush", "rush")}


def test_run_ids_are_unique_and_stable_across_resumes():
    a, b = plan(1, "laptopA"), plan(1, "laptopA")
    assert a == b  # same shuffled order every time
    ids = [s.run_id for s in a + plan(2, "laptopB")]
    assert len(set(ids)) == len(ids) and ids[0].startswith("laptopA-p1-01-")


def test_the_guides_fallback_of_8_runs_per_fault():
    runs = plan(1, "a", runs_per_fault=8) + plan(2, "b", runs_per_fault=8)
    assert Counter(s.label for s in runs)["cpu_hog"] == 8
    assert {s.load for s in runs if s.label == "cpu_hog"} == {"low", "steady", "peak"}


# --- labelling rush runs -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "t, label",
    [(5, None), (25, "normal"), (75, None), (100, None), (110, "normal"), (180, None),
     (200, "overload"), (284, "overload"), (290, None), (300, None)],
)
def test_rush_labels_holds_and_drops_ramps_and_settling(t, label):
    assert rush_label(t, STAGES, settle_s=20) == label


def test_k6_start_line_in_both_formats():
    plain = '{"event":"rush-short-start","epoch":1765000000.5,"stages":[]}'
    logfmt = ('time="2026-12-15T05:00:00Z" level=info msg="{\\"event\\":\\"rush-short-start\\",'
              '\\"epoch\\":1765000000.5,\\"stages\\":[]}" source=console')
    for line in (plain, logfmt):
        assert parse_rush_start(line)["epoch"] == 1765000000.5
    assert parse_rush_start('msg="{\\"event\\":\\"rush-start\\"}"') is None
    assert parse_rush_start("running (0m05.0s), 001/100 VUs") is None


# --- the runner, with a fake cluster -----------------------------------------------------------


class FakeOps:
    def __init__(self, missing_at=(), stop_after_runs=None):
        self.t = T0
        self.calls: list[tuple] = []
        self.missing_at = set(missing_at)
        self.samples = 0
        self.stop_after_runs = stop_after_runs
        self.runs_checked = 0

    # time
    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def sleep_until(self, t):
        self.t = max(self.t, t)

    def check(self):
        self.runs_checked += 1
        if self.stop_after_runs is not None and self.runs_checked > self.stop_after_runs:
            raise StopCollecting("low memory")

    # cluster
    def prepare(self):
        self.calls.append(("prepare",))

    def reset(self):
        self.calls.append(("reset",))
        self.t += 3  # the kubectl calls take a moment

    def fault(self, switch, on):
        self.calls.append(("fault", switch, on))

    def deploy(self, tag):
        self.calls.append(("deploy", tag))
        self.t += 40  # rollout
        return 7

    def rollback(self, rev):
        self.calls.append(("rollback", rev))

    def start_load(self, rps, seconds):
        self.calls.append(("load", rps))
        self.load_until = self.t + seconds
        return "k6"

    def start_rush(self, steady, peak):
        self.calls.append(("rush", steady, peak))
        self.t += 8  # k6 starting
        return "k6-rush", {"event": "rush-short-start", "epoch": self.t, "stages": STAGES}

    def stop_load(self, h):
        self.calls.append(("stop", h))

    def sample(self):
        self.samples += 1
        missing = self.samples in self.missing_at
        return Sample(ts=self.t, rps=None if missing else 8.0, p95_s=0.01, err=0.0, cpu=0.02, mem_slope=400_000.0,
                      restart_count=0, pod_restarts={"p": 0}, since_deploy_s=50.0, cpu_max=0.03, pods=2,
                      youngest_pod_age_s=60.0)


def runner(tmp_path, ops=None, **kw):
    ops = ops or FakeOps()
    r = Runner(ops, Rows(tmp_path / "data.csv"), "laptopA", 1,
               tags={"memory_leak": "leak1", "bad_release": "bad1"}, log=lambda m: None, **kw)
    return r, ops


def test_fault_run_timing_and_13_rows(tmp_path):
    r, ops = runner(tmp_path)
    rows = r.run_fault(RunSpec("x-01", "cpu_hog", "peak", "switch"))
    assert len(rows) == 13
    assert [row["t_s"] for row in rows] == [45 + 5 * i for i in range(13)]  # warm-up dropped
    assert {row["label"] for row in rows} == {"cpu_hog"}
    assert ops.calls == [("load", 120), ("reset",), ("fault", "cpu_hog", True),
                         ("fault", "cpu_hog", False), ("stop", "k6")]
    assert ops.samples == 9 + 13  # sampled through the warm-up too
    assert ops.t - T0 == pytest.approx(10 + 45 + 12 * 5)  # last window at 45 + 60 s


@pytest.mark.parametrize("method", ["switch", "deploy"])
def test_the_load_outlasts_a_slow_reset(tmp_path, method):
    # Seen on a slow VM: the reset and the fault switch took 76 s, k6 (started
    # with the run) stopped 61 s after the fault, and later windows had no load.
    ops = FakeOps()
    reset = ops.reset

    def slow_reset():
        reset()
        ops.t += 76

    ops.reset = slow_reset
    r, _ = runner(tmp_path, ops=ops)
    label = "cpu_hog" if method == "switch" else "bad_release"
    r.run_fault(RunSpec("x", label, "peak", method))
    assert ops.load_until >= ops.t  # still running at the last window; stop_load() ends it


def test_slow_dependency_uses_the_slow_db_switch(tmp_path):
    r, ops = runner(tmp_path)
    r.run_fault(RunSpec("x", "slow_dependency", "low", "switch"))
    assert ("fault", "slow_db", True) in ops.calls and ("load", 4) in ops.calls


def test_deploy_run_starts_warmup_after_the_rollout_and_rolls_back(tmp_path):
    r, ops = runner(tmp_path)
    rows = r.run_fault(RunSpec("x", "bad_release", "steady", "deploy"))
    assert ops.calls == [("load", 8), ("reset",), ("deploy", "bad1"), ("rollback", 7), ("stop", "k6")]
    assert len(rows) == 13 and rows[0]["t_s"] == 45  # measured from the end of the rollout
    r.run_fault(RunSpec("y", "memory_leak", "low", "deploy"))
    assert ("deploy", "leak1") in ops.calls


def test_cleanup_runs_even_when_the_run_stops(tmp_path):
    ops = FakeOps()
    wait = ops.sleep_until

    def stop_after_deploy(t):  # e.g. low memory during the warm-up
        if ("deploy", "leak1") in ops.calls:
            raise StopCollecting("low memory")
        wait(t)

    ops.sleep_until = stop_after_deploy
    r, _ = runner(tmp_path, ops=ops)
    with pytest.raises(StopCollecting):
        r.run_fault(RunSpec("x", "memory_leak", "low", "deploy"))
    assert ops.calls[-2:] == [("rollback", 7), ("stop", "k6")]  # back to the good release, load stopped


def test_windows_with_missing_features_are_skipped(tmp_path):
    r, ops = runner(tmp_path, ops=FakeOps(missing_at={10, 3}))  # one labelled, one in the warm-up
    rows = r.run_fault(RunSpec("x", "cpu_hog", "low", "switch"))
    assert len(rows) == 12 and r.skipped_windows == 1


def test_rush_run_labels_normal_and_overload(tmp_path):
    r, ops = runner(tmp_path)
    rows = r.run_rush(RunSpec("x", "rush", "rush", "rush"))
    labels = Counter(row["label"] for row in rows)
    # holds 0-70 and 85-155 minus 20 s settling each: 10 + 10 windows; peak 175-285 minus 20 s: 18
    assert labels == {"normal": 20, "overload": 18}
    assert ops.calls[:2] == [("reset",), ("rush", 8, 120)] and ops.calls[-1] == ("stop", "k6-rush")


# --- the CSV and resuming ---------------------------------------------------------------------------


def test_rows_go_to_the_csv_with_every_column(tmp_path):
    r, _ = runner(tmp_path)
    r.run_all([RunSpec("laptopA-p1-01-cpu_hog-low", "cpu_hog", "low", "switch")])
    with open(tmp_path / "data.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 13 and list(rows[0]) == COLUMNS
    assert set(FEATURES) <= set(rows[0]) and rows[0]["machine"] == "laptopA" and rows[0]["part"] == "1"


def test_resume_skips_finished_runs(tmp_path):
    specs = [RunSpec(f"r{i}", "cpu_hog", "low", "switch") for i in range(3)]
    ops = FakeOps(stop_after_runs=1)  # stops before the second run
    r, _ = runner(tmp_path, ops=ops)
    with pytest.raises(StopCollecting):
        r.run_all(specs)
    assert Rows(tmp_path / "data.csv").done() == {"r0"}

    r2, ops2 = runner(tmp_path)
    assert r2.run_all(specs) == 2  # only r1 and r2 run again
    assert Rows(tmp_path / "data.csv").done() == {"r0", "r1", "r2"}
    assert ops2.calls[0] == ("prepare",)  # the guardian is put in dry-run first


def test_timing_matches_the_guide():
    assert Timing().fault_run_s == 10 + 45 + 65


def test_a_failed_upgrade_rolls_back_before_raising(tmp_path):
    # Seen at peak load: `helm upgrade --wait` timed out, the demo image stayed
    # deployed, and run_fault's cleanup had no revision to roll back to.
    from ml.collect import LiveOps

    ops = LiveOps.__new__(LiveOps)
    ops.log = lambda m: None
    calls = []

    def fake_run(argv, timeout=120):
        calls.append(argv[:4])
        if argv[:2] == ["helm", "history"]:
            return '[{"revision": 44, "status": "superseded"}, {"revision": 45, "status": "deployed"}]'
        if argv[:2] == ["helm", "upgrade"]:
            raise RuntimeError("Error: UPGRADE FAILED: context deadline exceeded")
        return ""

    ops._run = fake_run
    with pytest.raises(RuntimeError, match="deadline"):
        ops.deploy("leak1")
    assert calls[-1] == ["helm", "rollback", "booking", "45"]  # back to the release before


def test_only_keeps_the_chosen_runs_with_their_ids():
    specs = plan(1, "m")
    kept = only(specs, {1, 2, 27})
    assert [s.run_id for s in kept] == [specs[0].run_id, specs[1].run_id, specs[26].run_id]
    assert only(specs, None) == specs
    with pytest.raises(ValueError):
        only(specs, {28})

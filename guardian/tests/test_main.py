"""Control loop tests (commit 38). Fakes for the collector, actions and control
settings, and a fake clock, so cooldown and lockout timing are exact. The last
tests replay the recorded fixtures through the real features and rules."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from guardian.actions import Result
from guardian.collector import Sample
from guardian.control import Control
from guardian.main import DecisionLog, Guardian, LoopConfig
from guardian.rules import Diagnosis, RuleDiagnoser, Thresholds

FIXTURES = Path(__file__).parent / "fixtures"
T0 = 1_765_000_000.0


# --- fakes ------------------------------------------------------------------------


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FakeCollector:
    def __init__(self, samples=None, clock=None):
        self.samples = list(samples or [])
        self.clock = clock

    def sample(self):
        if self.samples:
            return Sample(**self.samples.pop(0)) if isinstance(self.samples[0], dict) else self.samples.pop(0)
        return Sample(ts=T0 + self.clock.t, rps=8.0, p95_s=0.01, err=0.0, cpu=0.01, mem_slope=0.0,
                      restart_count=0, pod_restarts={"a": 0}, since_deploy_s=3000.0, youngest_pod_age_s=3000.0)


class Script:
    """Diagnoser that returns the next scripted label (the last one repeats)."""

    def __init__(self, *labels):
        self.labels = list(labels)

    def diagnose(self, f):
        label = self.labels.pop(0) if len(self.labels) > 1 else self.labels[0]
        return Diagnosis(label, 1.0, "rules", f"scripted {label}")


class FakeActions:
    def __init__(self, rolled_back_for=("bad_release",), ok=True):
        self.calls = []
        self.rolled_back_for = rolled_back_for
        self.ok = ok

    def apply(self, label, *, dry_run, since_deploy_s=None):
        self.calls.append((label, dry_run, since_deploy_s))
        recent = since_deploy_s is not None and since_deploy_s < 600
        rollback = label == "bad_release" or (label in ("memory_leak", "cpu_hog") and recent)
        action = "rollback" if rollback else {"memory_leak": "restart", "cpu_hog": "restart",
                                              "slow_dependency": "cache_on", "overload": "raise_floor"}[label]
        return Result(label, action, dry_run, self.ok, f"did {action}",
                      rolled_back=rollback and not dry_run, bad_tag="bad1" if rollback else None)


class FakeControl:
    def __init__(self, paused=False, dry_run=False):
        self.value = Control(paused, dry_run)

    def read(self):
        return self.value


def make(diagnoser, actions=None, control=None, samples=None):
    clock = Clock()
    out = io.StringIO()
    g = Guardian(
        collector=FakeCollector(samples, clock),
        actions=actions or FakeActions(),
        control=control or FakeControl(),
        diagnoser=diagnoser,
        cfg=LoopConfig(),
        decisions=DecisionLog(out, clock=lambda: T0 + clock.t),
        monotonic=clock,
    )
    g.clock, g.out = clock, out
    return g


def run(g, seconds):
    """Cycles every 10 s for `seconds` of fake time."""
    results = []
    for _ in range(int(seconds // 10)):
        results.append(g.cycle())
        g.clock.t += 10
    return results


def lines(g, event=None):
    out = [json.loads(line) for line in g.out.getvalue().splitlines()]
    return [x for x in out if event is None or x["event"] == event]


# --- cooldown, one action at a time ------------------------------------------------------


def test_normal_does_nothing_and_logs_only_changes_plus_a_heartbeat():
    g = make(Script("normal"))
    run(g, 180)  # 18 cycles
    assert g.actions.calls == []
    assert [x["event"] for x in lines(g) if x["event"] in ("decision", "heartbeat")] == [
        "decision", "heartbeat", "heartbeat"]  # t=0, 60, 120: not one line per cycle


def test_one_action_then_a_90_second_cooldown():
    g = make(Script("overload"))
    run(g, 200)
    assert len(g.actions.calls) == 3  # t=0, 90, 180
    actions = lines(g, "action")
    assert [a["time"][11:19] for a in actions] == ["05:46:40", "05:48:10", "05:49:40"]
    assert all(a["cooldown_s"] == 90 for a in actions)


class SlowActions(FakeActions):
    """An action that takes `took` s, like a restart waiting for its rollout."""

    def __init__(self, clock_ref, took):
        super().__init__()
        self.clock_ref, self.took = clock_ref, took

    def apply(self, label, **kw):
        r = super().apply(label, **kw)
        self.clock_ref().t += self.took
        return r


def test_the_cooldown_starts_when_a_slow_action_is_done():
    # commit 43: a 120 s restart used to use up the 90 s cooldown while it ran,
    # so the next cycle restarted again.
    g = make(Script("cpu_hog"))
    g.actions = SlowActions(lambda: g.clock, took=120)
    run(g, 80)  # one cycle at t=0 that ends at t=120, then t=130 .. 200
    assert len(g.actions.calls) == 1
    run(g, 20)  # t=210: 90 s after the restart finished
    assert len(g.actions.calls) == 2


def test_a_failed_action_also_starts_the_cooldown():
    g = make(Script("slow_dependency"), actions=FakeActions(ok=False))
    run(g, 80)
    assert len(g.actions.calls) == 1
    assert lines(g, "action")[0]["result"] == "failed" and lines(g, "action")[0]["level"] == "ERROR"


def test_decision_lines_show_the_cooldown_left():
    g = make(Script("normal", "overload", "overload", "overload", "overload", "overload", "overload", "normal"))
    run(g, 80)
    normal_again = lines(g, "decision")[-1]
    assert normal_again["diagnosis"] == "normal" and normal_again["cooldown_left_s"] == 30


# --- rollback lockout ---------------------------------------------------------------------


def test_no_second_rollback_within_ten_minutes():
    g = make(Script("bad_release"))
    run(g, 700)
    rollbacks = [c for c in g.actions.calls if c[0] == "bad_release"]
    assert len(rollbacks) == 2  # t=0, then not before t=600
    # Logged once per lockout (t=90 after the first, t=690 after the second), not every cycle.
    skipped = lines(g, "skipped")
    assert [x["time"][11:19] for x in skipped] == ["05:48:10", "05:58:10"]
    assert all(x["skipped"] == "lockout" for x in skipped)
    second = lines(g, "action")[1]
    assert second["time"][11:19] == "05:56:40"  # T0 + 600 s


def test_lockout_starts_even_when_the_rollback_failed():
    g = make(Script("bad_release"), actions=FakeActions(ok=False))
    run(g, 300)
    assert len(g.actions.calls) == 1
    assert lines(g, "action")[0]["rolled_back"] is True


def test_during_the_lockout_a_leak_is_restarted_not_rolled_back():
    # Deployed 100 s ago: apply() would roll back. Inside the lockout the loop
    # passes no deploy age, so the action is a rolling restart.
    samples = [dict(ts=T0 + i * 10, rps=8.0, p95_s=0.01, err=0.0, cpu=0.01, mem_slope=0.0, restart_count=0,
                    pod_restarts={"a": 0}, since_deploy_s=100.0 + i * 10, youngest_pod_age_s=900.0)
               for i in range(30)]
    g = make(Script("bad_release", *["memory_leak"] * 29), samples=samples)
    run(g, 300)
    assert g.actions.calls[0] == ("bad_release", False, 100.0)
    assert g.actions.calls[1] == ("memory_leak", False, None)  # t=90: after the cooldown, inside the lockout
    assert lines(g, "action")[1]["action"] == "restart"


def test_dry_run_rollbacks_do_not_lock_out():
    g = make(Script("bad_release"), control=FakeControl(dry_run=True))
    run(g, 200)
    assert len(g.actions.calls) == 3 and all(c[1] is True for c in g.actions.calls)  # every 90 s
    assert lines(g, "action")[0]["dry_run"] is True


# --- pause and dry-run -------------------------------------------------------------------


def test_paused_logs_decisions_but_never_acts():
    ctl = FakeControl(paused=True)
    g = make(Script("normal", "cpu_hog"), control=ctl)
    run(g, 100)
    assert g.actions.calls == []
    assert [x["diagnosis"] for x in lines(g, "decision")] == ["normal", "cpu_hog"]
    assert len(lines(g, "skipped")) == 1 and lines(g, "skipped")[0]["skipped"] == "paused"

    ctl.value = Control(paused=False, dry_run=False)  # make guardian-resume
    run(g, 10)
    assert g.actions.calls == [("cpu_hog", False, 3000.0)]  # acts within one cycle
    assert [x["paused"] for x in lines(g, "control")] == [True, False]


def test_control_change_takes_effect_next_cycle():
    ctl = FakeControl(dry_run=False)
    g = make(Script("overload"), control=ctl)
    run(g, 10)
    ctl.value = Control(paused=False, dry_run=True)
    g.clock.t += 90
    run(g, 10)
    assert [c[1] for c in g.actions.calls] == [False, True]


def test_unreadable_control_is_logged_as_a_warning():
    ctl = FakeControl()
    ctl.value = Control(paused=False, dry_run=True, error="guardian/guardian-control: 403 Forbidden")
    g = make(Script("overload"), control=ctl)
    run(g, 10)
    c = lines(g, "control")[0]
    assert c["level"] == "WARNING" and "403 Forbidden" in c["message"]
    assert g.actions.calls[0][1] is True


# --- the decision-log format ------------------------------------------------------------


def test_action_line_has_the_guide_fields():
    g = make(Script("bad_release"))
    run(g, 10)
    a = lines(g, "action")[0]
    for key in ("time", "level", "component", "event", "message", "diagnosis", "confidence", "source",
                "features", "action", "dry_run", "result", "cooldown_s"):
        assert key in a, key
    assert a["component"] == "guardian" and a["action"] == "rollback" and a["bad_tag"] == "bad1"
    assert set(a["features"]) == {"rps", "p95_s", "err", "cpu", "mem_slope", "restarts", "since_deploy_s"}
    assert a["time"].endswith("Z")  # Logstash dates the event from `time`


# --- the loop keeps going -----------------------------------------------------------------


def test_a_failing_cycle_is_logged_and_the_loop_continues():
    class Boom:
        calls = 0

        def diagnose(self, f):
            Boom.calls += 1
            if Boom.calls == 1:
                raise RuntimeError("bad sample")
            return Diagnosis("normal", 1.0, "rules", "ok")

    g = make(Boom())
    g.cfg = LoopConfig(interval_s=0)
    g.run(max_cycles=3)
    assert [x["event"] for x in lines(g)][0] == "start"
    assert lines(g, "error")[0]["message"] == "cycle failed: bad sample"
    assert lines(g, "stop") and Boom.calls == 3


def test_stop_ends_the_loop_after_the_current_cycle():
    g = make(Script("normal"))
    g.cfg = LoopConfig(interval_s=0)

    class StopAfterFirst(FakeControl):
        def read(self):
            g.stop()
            return self.value

    g.control = StopAfterFirst()
    g.run()
    assert len(lines(g, "decision")) == 1 and lines(g, "stop")


# --- end to end on the recordings ---------------------------------------------------------


def replay(name, **ctl):
    samples = [json.loads(line) for line in (FIXTURES / f"{name}.jsonl").read_text().splitlines() if line]
    g = make(RuleDiagnoser(Thresholds()), control=FakeControl(**ctl), samples=samples)
    run(g, 10 * len(samples))
    return g


def test_recorded_leak_under_load_gets_one_restart():
    g = replay("leak_under_load")
    label, dry_run, since_deploy = g.actions.calls[0]
    assert (label, dry_run) == ("memory_leak", False)
    assert since_deploy > 600  # deployed 15 min before the recording: restart, not rollback
    assert [a["action"] for a in lines(g, "action")][0] == "restart"
    assert len(g.actions.calls) <= 3  # 30 cycles = 300 s; the 90 s cooldown allows at most 3 (t=100, 190, 280)


@pytest.mark.parametrize("name", ["steady", "deploy", "restarts"])
def test_recorded_quiet_scenarios_never_act(name):
    g = replay(name)
    assert g.actions.calls == []
    assert len(lines(g, "decision")) == 1  # just the first "normal"

"""Rule tests (commit 35). The recorded fixtures (real Minikube samples, see
fixtures/README.md) are replayed cycle by cycle through features and rules,
as the control loop will. Bad release and overload have no recording yet, so
they are tested on steady samples with values changed."""

from __future__ import annotations

import dataclasses
import json
from collections import Counter
from pathlib import Path

import pytest

from guardian import rules
from guardian.features import replay
from guardian.rules import LABELS, RuleDiagnoser, Thresholds

FIXTURES = Path(__file__).parent / "fixtures"
T = Thresholds()  # the defaults, not the environment


def features_of(name):
    lines = (FIXTURES / f"{name}.jsonl").read_text().splitlines()
    return replay(json.loads(line) for line in lines if line)


def labels_of(name):
    d = RuleDiagnoser(T)
    return [d.diagnose(f).label for f in features_of(name)]


def steady(**changes):
    """A real steady sample with some features changed."""
    return dataclasses.replace(features_of("steady")[-1], **changes)


# --- the recorded scenarios -------------------------------------------------------------


def test_steady_is_always_normal():
    assert set(labels_of("steady")) == {"normal"}


def test_leak_under_load_is_a_memory_leak_not_overload():
    labels = labels_of("leak_under_load")
    assert "overload" not in labels
    assert set(labels) == {"normal", "memory_leak"}
    first = labels.index("memory_leak")
    assert all(label == "memory_leak" for label in labels[first:])  # stays diagnosed
    assert first <= 12  # within ~2 min of the fault (the 3m slope needs time to rise)


def test_leak_under_load_with_busy_cpu_is_still_a_leak():
    # Even if the load also made the pods busy (overload's CPU condition), the
    # leak rule comes first.
    d = RuleDiagnoser(T)
    for f in features_of("leak_under_load"):
        out = d.diagnose(dataclasses.replace(f, cpu=0.7))
    assert out.label == "memory_leak"


def test_cpu_hog():
    labels = labels_of("cpu_hog")
    assert "memory_leak" not in labels  # HPA scale-out pods grow fast, but are young
    assert labels[-6:] == ["cpu_hog"] * 6
    assert set(labels) <= {"normal", "cpu_hog"}


def test_slow_db_is_a_slow_dependency():
    labels = labels_of("slow_db")
    assert labels[0] == "normal"
    assert labels[-6:] == ["slow_dependency"] * 6
    assert set(labels) == {"normal", "slow_dependency"}


@pytest.mark.parametrize("name", ["restarts", "deploy"])
def test_restarts_and_a_normal_deploy_are_not_faults(name):
    # deploy: new pods grow up to 2.8 MB/s for ~2 min (the warm-up guard)
    assert set(labels_of(name)) == {"normal"}


# --- bad release and overload (no recording yet) --------------------------------------


def test_bad_release():
    d = RuleDiagnoser(T)
    out = d.diagnose(steady(err=0.12, since_deploy_s=140.0))
    assert out.label == "bad_release" and out.confidence == 1.0 and out.source == "rules"
    assert "12.0%" in out.reason


@pytest.mark.parametrize(
    "changes",
    [
        {"err": 0.12, "since_deploy_s": 900.0},  # errors, but the deploy is old (or a rollback restored the old stamp)
        {"err": 0.03, "since_deploy_s": 60.0},  # a fresh deploy with a few errors
    ],
)
def test_not_a_bad_release(changes):
    assert RuleDiagnoser(T).diagnose(steady(**changes)).label == "normal"


def test_bad_release_wins_over_everything():
    f = steady(err=0.2, since_deploy_s=30.0, cpu_max=0.9, p95_s=1.0, rps=30.0, cpu=0.8)
    assert RuleDiagnoser(T).diagnose(f).label == "bad_release"


def test_overload():
    out = RuleDiagnoser(T).diagnose(steady(rps=30.0, cpu=0.3, cpu_max=0.35, p95_s=0.08))
    assert out.label == "overload"
    assert "3.8 x baseline" in out.reason


@pytest.mark.parametrize(
    "changes",
    [
        {"rps": 30.0, "cpu": 0.05},  # more traffic, pods not busy: they cope
        {"rps": 30.0, "cpu": 0.3, "err": 0.05},  # failing: not plain overload
        {"rps": 10.0, "cpu": 0.3},  # busy without extra traffic
    ],
)
def test_not_overload(changes):
    assert RuleDiagnoser(T).diagnose(steady(**changes)).label != "overload"


def test_cpu_hog_under_heavy_traffic_is_not_called_a_hog():
    # The guide's known weakness: a hog during the rush. rps >= 1.3 x B means
    # the busy CPU may be traffic, so rule 3 stays quiet.
    out = RuleDiagnoser(T).diagnose(steady(rps=20.0, cpu=0.3, cpu_max=0.8))
    assert out.label == "overload"


# --- the leak streak --------------------------------------------------------------------


def test_leak_needs_three_cycles_in_a_row():
    d = RuleDiagnoser(T)
    grow = steady(mem_slope=400_000.0, youngest_pod_age_s=900.0)
    flat = steady(mem_slope=1_000.0, youngest_pod_age_s=900.0)
    assert [d.diagnose(f).label for f in (grow, grow, flat, grow, grow)] == ["normal"] * 5
    assert d.diagnose(grow).label == "memory_leak"


def test_young_pods_reset_the_leak_streak():
    d = RuleDiagnoser(T)
    for _ in range(5):
        out = d.diagnose(steady(mem_slope=2_000_000.0, youngest_pod_age_s=60.0))
    assert out.label == "normal" and d.leak_streak == 0


# --- missing features -------------------------------------------------------------------


def test_missing_features_never_fire_a_rule():
    f = steady(err=None, cpu=None, cpu_max=None, p95_s=None, mem_slope=None)
    out = RuleDiagnoser(T).diagnose(f)
    assert out.label == "normal" and out.confidence == 0.5
    assert "err" in out.reason


def test_every_label_is_one_of_six():
    seen = Counter()
    for name in ["steady", "leak_under_load", "cpu_hog", "slow_db", "restarts", "deploy"]:
        seen.update(labels_of(name))
    assert set(seen) <= set(LABELS) and len(LABELS) == 6


# --- configuration ----------------------------------------------------------------------


def test_thresholds_from_environment(monkeypatch):
    monkeypatch.setenv("GUARDIAN_BASE_RPS", "12")
    monkeypatch.setenv("GUARDIAN_LEAK_CYCLES", "5")
    t = Thresholds.from_env()
    assert t.base_rps == 12.0 and t.leak_cycles == 5 and isinstance(t.leak_cycles, int)
    assert t.hog_cpu_max == Thresholds().hog_cpu_max


def test_module_diagnose_keeps_the_streak(monkeypatch):
    monkeypatch.setattr(rules, "_default", RuleDiagnoser(T))
    grow = steady(mem_slope=400_000.0, youngest_pod_age_s=900.0)
    labels = [rules.diagnose(grow)[0] for _ in range(3)]
    assert labels == ["normal", "normal", "memory_leak"]

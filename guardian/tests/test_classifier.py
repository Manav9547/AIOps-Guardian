"""ML diagnosis with the rule fallback (commit 49): guardian/classifier.py."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from guardian import classifier
from guardian.classifier import HybridDiagnoser, load_model
from guardian.features import FEATURES, Features
from guardian.rules import RuleDiagnoser, Thresholds
from guardian.tests.test_main import FakeActions, lines, make, run

DATA = Path(__file__).resolve().parents[2] / "ml" / "data"


class FakeModel:
    """predict_proba always returns the same row; records what it was asked."""

    def __init__(self, **proba):
        self.classes_ = list(proba)
        self.row = list(proba.values())
        self.calls = []

    def predict_proba(self, X):
        self.calls.append(X)
        return [self.row]


def feats(**kw) -> Features:
    base = dict(ts=0.0, rps=8.0, p95_s=0.02, err=0.0, cpu=0.02, mem_slope=0.0, restarts=0,
                since_deploy_s=3600.0, cpu_max=0.03, pods=2, youngest_pod_age_s=3600.0)
    return Features(**{**base, **kw})


# Slow dependency during the rush (part 2, slow_dependency at 120 req/s): p95 ~2.9 s,
# CPU raised by the load but no pod above 0.39 cores. The rules say slow_dependency.
SLOW_IN_RUSH = dict(rps=120.0, p95_s=2.9, err=0.0, cpu=0.15, cpu_max=0.29, pods=6, mem_slope=50_000.0)


def hybrid(model, **kw):
    return HybridDiagnoser(model, rules=RuleDiagnoser(Thresholds()), **kw)


# --- who decides ------------------------------------------------------------------------


def test_without_a_model_the_rules_decide():
    d = hybrid(None).diagnose(feats(**SLOW_IN_RUSH))
    assert (d.label, d.source) == ("slow_dependency", "rules")


def test_a_confident_model_decides():
    d = hybrid(FakeModel(normal=0.1, overload=0.8, slow_dependency=0.1)).diagnose(feats(rps=120, cpu=0.3))
    assert (d.label, d.source, d.confidence) == ("overload", "ml", 0.8)
    assert "rules: overload" in d.reason


def test_the_model_gets_the_features_in_order():
    m = FakeModel(normal=1.0)
    f = feats(rps=1, p95_s=2, err=3, cpu=4, mem_slope=5, restarts=6, since_deploy_s=7)
    hybrid(m).diagnose(f)
    assert m.calls == [[[1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0]]]
    assert FEATURES == ("rps", "p95_s", "err", "cpu", "mem_slope", "restarts", "since_deploy_s")


@pytest.mark.parametrize("conf, source", [(0.59, "rules"), (0.6, "ml")])
def test_below_0_6_the_rules_decide(conf, source):
    d = hybrid(FakeModel(normal=1 - conf, overload=conf)).diagnose(feats(**SLOW_IN_RUSH))
    assert d.source == source
    if source == "rules":
        assert d.label == "slow_dependency"
        assert "model unsure: overload 0.59 < 0.60" in d.reason


def test_a_missing_feature_skips_the_model():
    m = FakeModel(cpu_hog=1.0)
    d = hybrid(m).diagnose(feats(p95_s=None))
    assert (d.source, m.calls) == ("rules", [])
    assert "model skipped, missing p95_s" in d.reason


def test_the_rules_see_every_cycle_while_the_model_decides():
    """The leak rule needs 3 cycles in a row; the streak must not restart when the model hands over."""
    m = FakeModel(normal=0.7, memory_leak=0.3)
    h = hybrid(m)
    leak = feats(mem_slope=420_000.0)
    assert [h.diagnose(leak).source for _ in range(3)] == ["ml"] * 3
    m.row = [0.5, 0.5]  # now unsure
    d = h.diagnose(leak)
    assert (d.label, d.source) == ("memory_leak", "rules")


# --- evidence checks: where the model is weak ----------------------------------------------


def test_cpu_hog_without_a_busy_pod_is_overruled():
    d = hybrid(FakeModel(cpu_hog=0.9, slow_dependency=0.1)).diagnose(feats(**SLOW_IN_RUSH))
    assert (d.label, d.source) == ("slow_dependency", "rules")
    assert "model overruled: cpu_hog 0.90 but busiest pod only 0.29 cores" in d.reason


def test_a_real_cpu_hog_stands():
    d = hybrid(FakeModel(cpu_hog=0.9, overload=0.1)).diagnose(feats(rps=120, p95_s=0.74, cpu=0.6, cpu_max=0.7))
    assert (d.label, d.source) == ("cpu_hog", "ml")


def test_cpu_hog_in_the_rush_with_low_latency_is_overload():
    """The model calls a third of the rush's overload windows cpu_hog (part 2, cross-validated).
    Under load a real hog shows in p95; plain overload does not, so the floor goes up."""
    rush = feats(rps=118.0, p95_s=0.15, cpu=0.45, cpu_max=0.58, pods=6)
    d = hybrid(FakeModel(cpu_hog=0.8, overload=0.2)).diagnose(rush)
    assert (d.label, d.source) == ("overload", "rules")
    assert "118 req/s with p95 only 150 ms (overload, not a hog)" in d.reason
    hog_at_peak = feats(rps=120.0, p95_s=0.74, cpu=0.58, cpu_max=0.7, pods=6)
    assert hybrid(FakeModel(cpu_hog=0.8, overload=0.2)).diagnose(hog_at_peak).source == "ml"


def test_bad_release_without_errors_is_overruled():
    leak_after_deploy = feats(mem_slope=430_000.0, since_deploy_s=200.0, err=0.0)
    d = hybrid(FakeModel(bad_release=0.8, memory_leak=0.2)).diagnose(leak_after_deploy)
    assert d.source == "rules"
    assert "error rate only 0.0%" in d.reason
    d = hybrid(FakeModel(bad_release=0.8, memory_leak=0.2)).diagnose(feats(err=0.1, since_deploy_s=200.0))
    assert (d.label, d.source) == ("bad_release", "ml")


# --- in the control loop ---------------------------------------------------------------------


def slow_rush_sample(clock_t: float) -> dict:
    return dict(ts=1_765_000_000.0 + clock_t, rps=120.0, p95_s=2.9, err=0.0, cpu=0.15, cpu_max=0.29,
                mem_slope=50_000.0, restart_count=0, pod_restarts={"a": 0}, since_deploy_s=3000.0,
                youngest_pod_age_s=3000.0, pods=6)


def test_slow_dependency_in_the_rush_still_turns_the_cache_on():
    """The model's known mistake (docs/guardian.md): slow dependency at peak called cpu_hog.
    It must not turn into a restart; the cache goes on."""
    g = make(hybrid(FakeModel(cpu_hog=0.85, overload=0.15)),
             samples=[slow_rush_sample(10 * i) for i in range(3)])
    run(g, 30)
    assert g.actions.calls[0][0] == "slow_dependency"
    action = lines(g, "action")[0]
    assert (action["action"], action["source"]) == ("cache_on", "rules")
    assert "model overruled" in action["reason"]


def test_the_log_says_which_source_decided():
    g = make(hybrid(FakeModel(normal=0.2, overload=0.8)), actions=FakeActions(),
             samples=[dict(slow_rush_sample(0), p95_s=0.1, cpu=0.3)])
    run(g, 10)
    d = lines(g, "decision")[0]
    assert (d["diagnosis"], d["source"], d["confidence"]) == ("overload", "ml", 0.8)
    assert lines(g, "action")[0]["source"] == "ml"


def test_the_start_line_names_the_model():
    info = {"path": "m.joblib", "trained_on": "x", "cv": {"mean": 0.8}, "sklearn": "1.9.1", "classes": ["normal"]}
    g = make(hybrid(FakeModel(normal=1.0), info=info))
    g.run(max_cycles=1)
    start = lines(g, "start")[0]
    assert start["model"]["cv"] == {"mean": 0.8}
    assert start["min_confidence"] == 0.6
    assert start["thresholds"]["hog_cpu_max"] == 0.4

    g = make(hybrid(None))
    g.run(max_cycles=1)
    assert lines(g, "start")[0]["model"] is None


# --- loading ---------------------------------------------------------------------------------


def test_no_model_file_means_rules_only(tmp_path):
    model, info, problem = load_model(tmp_path / "model.joblib")
    assert model is None and "no model at" in problem


def test_a_broken_model_file_means_rules_only(tmp_path):
    pytest.importorskip("joblib")
    p = tmp_path / "model.joblib"
    p.write_bytes(b"not a pickle")
    model, _, problem = load_model(p)
    assert model is None and "cannot load" in problem


def test_a_model_with_other_features_is_refused(tmp_path):
    joblib = pytest.importorskip("joblib")
    p = tmp_path / "model.joblib"
    joblib.dump({"model": PicklableModel(), "features": ("rps", "cpu")}, p)
    model, _, problem = load_model(p)
    assert model is None and "features" in problem


def test_a_good_bundle_loads(tmp_path):
    joblib = pytest.importorskip("joblib")
    sklearn = pytest.importorskip("sklearn")
    p = tmp_path / "model.joblib"
    joblib.dump({"model": PicklableModel(), "features": FEATURES, "labels": ["normal"], "cv": {"mean": 0.9},
                 "trained_on": "test", "sklearn": sklearn.__version__}, p)
    model, info, problem = load_model(p)
    assert problem is None and info["classes"] == ["normal", "cpu_hog"] and info["cv"] == {"mean": 0.9}


def test_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GUARDIAN_MODEL", str(tmp_path / "none.joblib"))
    monkeypatch.setenv("GUARDIAN_ML_MIN_CONFIDENCE", "0.7")
    h = HybridDiagnoser.from_env()
    assert h.model is None and h.min_confidence == 0.7
    monkeypatch.setenv("GUARDIAN_ML", "off")
    assert HybridDiagnoser.from_env().model is None
    assert classifier.DEFAULT_MODEL.name == "model.joblib"


class PicklableModel:
    classes_ = ["normal", "cpu_hog"]

    def predict_proba(self, X):
        return [[1.0, 0.0] for _ in X]


# --- with a real model ----------------------------------------------------------------------


def test_a_real_model_on_unseen_slow_dependency_at_peak_still_gets_the_cache():
    """Train the guide's forest on the collected data without any slow_dependency
    run at peak load, then replay those runs: every window must end up as
    slow_dependency (by the model or, when it is wrong, by the rules)."""
    pytest.importorskip("sklearn")
    from ml.train import model as forest

    rows = [r for p in sorted(DATA.glob("*-part*.csv")) for r in csv.DictReader(p.open())]
    held = [r for r in rows if r["label"] == "slow_dependency" and r["load"] == "peak"]
    if not held:
        pytest.skip("no slow_dependency peak runs in ml/data")
    train = [r for r in rows if r not in held]
    m = forest().fit([[float(r[k]) for k in FEATURES] for r in train], [r["label"] for r in train])

    h = hybrid(m)
    out = [h.diagnose(feats(**{k: float(r[k]) for k in (*FEATURES, "cpu_max", "youngest_pod_age_s")}))
           for r in held]
    assert {d.label for d in out} == {"slow_dependency"}

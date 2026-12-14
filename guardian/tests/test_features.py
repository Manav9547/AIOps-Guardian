"""Feature-vector tests (commit 34).

Two parts: small hand-made samples for the edge cases, and the recorded
fixtures in fixtures/*.jsonl (real collector output from Minikube, see
fixtures/README.md) for what each scenario looks like as features.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from guardian import features
from guardian.collector import Sample
from guardian.features import FEATURES, FeatureBuilder, replay

FIXTURES = Path(__file__).parent / "fixtures"
T0 = 1_765_000_000.0


def sample(t, pod_restarts=None, **kw):
    pod_restarts = {"a": 0, "b": 0} if pod_restarts is None else pod_restarts
    base = {"rps": 8.0, "p95_s": 0.02, "err": 0.0, "cpu": 0.02, "mem_slope": 1000.0, "since_deploy_s": 900.0}
    base.update(kw)
    return Sample(ts=T0 + t, pod_restarts=pod_restarts, restart_count=sum(pod_restarts.values()), **base)


# --- edge cases ---------------------------------------------------------------------


def test_vector_has_the_seven_features_in_order():
    f = FeatureBuilder().build(sample(0))
    assert FEATURES == ("rps", "p95_s", "err", "cpu", "mem_slope", "restarts", "since_deploy_s")
    assert f.vector() == [8.0, 0.02, 0.0, 0.02, 1000.0, 0.0, 900.0]
    assert f.complete


def test_a_recorded_dict_works_like_a_sample():
    s = sample(0)
    assert FeatureBuilder().build(s.to_dict()) == FeatureBuilder().build(s)


def test_restarts_are_a_rise_over_five_minutes():
    b = FeatureBuilder()
    assert b.build(sample(0, {"a": 0, "b": 0})).restarts == 0
    assert b.build(sample(10, {"a": 1, "b": 0})).restarts == 1
    assert b.build(sample(20, {"a": 2, "b": 1})).restarts == 3
    assert b.build(sample(305, {"a": 2, "b": 1})).restarts == 2  # t=0 has left the window
    assert b.build(sample(330, {"a": 2, "b": 1})).restarts == 0  # all three rises are older than 5 min


def test_restarts_from_before_the_guardian_started_do_not_count():
    b = FeatureBuilder()
    assert b.build(sample(0, {"old": 7})).restarts == 0
    assert b.build(sample(10, {"old": 8})).restarts == 1


def test_a_new_pod_counts_from_zero_and_a_replaced_pod_is_not_a_drop():
    b = FeatureBuilder()
    b.build(sample(0, {"a": 0}))
    assert b.build(sample(10, {"a": 0, "new": 2})).restarts == 2  # crash-looping since it started
    assert b.build(sample(20, {"new2": 0})).restarts == 0  # rolling restart: old pods gone


def test_kubernetes_api_not_read_leaves_restarts_missing():
    b = FeatureBuilder()
    b.build(sample(0, {"a": 1}))
    f = b.build(Sample(ts=T0 + 10, rps=8.0, p95_s=0.02, err=0.0, cpu=0.02, mem_slope=0.0))
    assert f.restarts is None and f.since_deploy_s is None
    assert f.missing == ("restarts", "since_deploy_s")
    with pytest.raises(ValueError, match="restarts, since_deploy_s"):
        f.vector()
    assert b.build(sample(20, {"a": 2})).restarts == 1  # history survives the gap


def test_no_traffic_means_no_latency_and_no_errors():
    f = FeatureBuilder().build(sample(0, rps=0.0, p95_s=None, err=None))
    assert (f.p95_s, f.err) == (0.0, 0.0)
    # With traffic, a missing value stays missing (Prometheus problem, not idle).
    f = FeatureBuilder().build(sample(0, rps=8.0, p95_s=None, err=None))
    assert f.missing == ("p95_s", "err")


def test_deploy_age_is_capped_at_an_hour():
    assert FeatureBuilder().build(sample(0, since_deploy_s=1.797e9)).since_deploy_s == 3600.0  # chart's "0" stamp
    assert FeatureBuilder().build(sample(0, since_deploy_s=142.4)).since_deploy_s == 142.4


def test_decision_log_format():
    f = FeatureBuilder().build(sample(0, rps=41.234, p95_s=0.18123, err=0.00412, cpu=0.5249, mem_slope=412000.6))
    assert f.as_log() == {"rps": 41.23, "p95_s": 0.181, "err": 0.0041, "cpu": 0.525,
                          "mem_slope": 412001, "restarts": 0, "since_deploy_s": 900}
    json.dumps(f.to_dict())


def test_module_build_keeps_history_between_calls(monkeypatch):
    monkeypatch.setattr(features, "_default", FeatureBuilder())
    features.build(sample(0, {"a": 0}))
    assert features.build(sample(10, {"a": 1})).restarts == 1


# --- recorded fixtures ----------------------------------------------------------------


def load(name):
    return [json.loads(line) for line in (FIXTURES / f"{name}.jsonl").read_text().splitlines() if line]


def tail(feats, n=6):
    """The last minute: the fault has filled Prometheus's 1m/3m windows by then."""
    return feats[-n:]


@pytest.fixture(scope="module")
def baseline():
    feats = replay(load("steady"))
    return {k: sum(getattr(f, k) for f in feats) / len(feats) for k in ("rps", "p95_s", "cpu")}


@pytest.mark.parametrize("name", ["steady", "leak_under_load", "cpu_hog", "slow_db", "restarts", "deploy"])
def test_every_recorded_sample_gives_a_complete_vector(name):
    feats = replay(load(name))
    assert len(feats) >= 20
    for f in feats:
        assert len(f.vector()) == 7, f.missing
        assert f.since_deploy_s <= 3600


def test_steady_is_the_quiet_baseline(baseline):
    assert 6 < baseline["rps"] < 10  # the 8 req/s of the recording
    assert baseline["p95_s"] < 0.1 and baseline["cpu"] < 0.1
    for f in replay(load("steady")):
        assert f.err == 0 and f.restarts == 0
        assert abs(f.mem_slope) < 50_000


def test_leak_under_load_grows_memory_without_errors(baseline):
    for f in tail(replay(load("leak_under_load"))):
        assert f.mem_slope > 300_000  # the fault adds ~400 KB/s; the leak threshold is 200 KB/s
        assert f.rps > 1.4 * baseline["rps"]  # it is also under load...
        assert f.err < 0.02 and f.cpu < 0.5  # ...but neither failing nor CPU-bound
        assert f.youngest_pod_age_s > 300  # not the warm-up of a new pod


def test_cpu_hog_shows_in_the_busiest_pod_not_the_average(baseline):
    for f in tail(replay(load("cpu_hog"))):
        assert f.cpu_max > 0.4  # the hog pod (the HPA scaled out, so `cpu` averages it away)
        assert f.cpu < f.cpu_max / 2
        assert f.rps < 1.3 * baseline["rps"]  # not more traffic


def test_hpa_scale_out_pods_look_like_a_leak_while_young():
    # Seen in cpu_hog: the new pods warm up at > 1 MB/s. The leak rule must
    # ignore samples whose youngest pod is only seconds old.
    young = [f for f in replay(load("cpu_hog")) if f.mem_slope > 200_000]
    assert young and all(f.youngest_pod_age_s < 300 for f in young)


def test_slow_db_is_slow_but_not_busy(baseline):
    for f in tail(replay(load("slow_db"))):
        assert f.p95_s > 3 * baseline["p95_s"]
        assert f.cpu < 0.5 and f.err < 0.02


def test_deploy_resets_the_deploy_age_and_new_pods_warm_up():
    feats = replay(load("deploy"))
    ages = [f.since_deploy_s for f in feats]
    reset = next(i for i in range(1, len(ages)) if ages[i] < ages[i - 1])
    assert ages[reset - 1] > 600 and ages[reset] < 60  # Jenkins stamp read within a cycle
    assert all(f.deployed_by == "jenkins" for f in feats)
    after = feats[reset:]
    assert all(f.restarts == 0 for f in feats)  # replaced pods are not restarts
    # New pods grow > 200 KB/s (the leak threshold) while young, then settle.
    warm = [f for f in after if f.mem_slope > 200_000]
    assert warm and max(f.youngest_pod_age_s for f in warm) < 300
    assert all(abs(f.mem_slope) < 50_000 for f in after if f.youngest_pod_age_s > 200)


def test_restarts_rise_then_leave_the_five_minute_window():
    feats = replay(load("restarts"))
    t0 = feats[0].ts
    seen = [(f.ts - t0, f.restarts) for f in feats]
    assert max(r for _, r in seen) == 2  # two crashes of one pod
    first = next(t for t, r in seen if r >= 1)
    assert seen[-1][1] == 1  # the first crash is older than 5 min by the end
    assert all(r == 2 for t, r in seen if first + 150 < t < first + 280)
    assert all(f.err < 0.02 for f in feats)  # a single pod restarting does not fail requests

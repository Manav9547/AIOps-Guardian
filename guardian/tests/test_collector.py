"""Collector tests (commit 33). No cluster needed: Prometheus is a local HTTP
server with canned answers, the Kubernetes API is faked with objects shaped
like the kubernetes client's models."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlparse

import pytest

from guardian.collector import SIGNALS, Collector, Config, Kube, Prometheus, PrometheusError, queries

NOW = 1_765_000_000.0
CFG = Config(prom_url="http://unused")


# --- a fake Prometheus HTTP API -------------------------------------------------


def vector(value):
    return {"status": "success", "data": {"resultType": "vector", "result": [{"metric": {}, "value": [NOW, value]}]}}


EMPTY = {"status": "success", "data": {"resultType": "vector", "result": []}}


@pytest.fixture
def prom_server():
    """Serves `answers[query]` (a JSON body, or (status, body)); records queries."""
    answers: dict[str, object] = {}
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlparse(self.path)
            assert url.path == "/api/v1/query"
            q = parse_qs(url.query)["query"][0]
            seen.append(q)
            answer = answers.get(q, EMPTY)
            status, body = answer if isinstance(answer, tuple) else (200, answer)
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield NS(url=f"http://127.0.0.1:{server.server_port}", answers=answers, seen=seen)
    server.shutdown()


def test_scalar_reads_one_series(prom_server):
    prom_server.answers["up"] = vector("41.25")
    assert Prometheus(prom_server.url).scalar("up") == 41.25


@pytest.mark.parametrize("body", [EMPTY, vector("NaN"), vector("+Inf")])
def test_scalar_no_number_is_none(prom_server, body):
    # e.g. p95 with no traffic is NaN, a query with no series is empty
    prom_server.answers["q"] = body
    assert Prometheus(prom_server.url).scalar("q") is None


def test_scalar_bad_query_raises_with_reason(prom_server):
    prom_server.answers["bad("] = (400, {"status": "error", "errorType": "bad_data", "error": "parse error"})
    with pytest.raises(PrometheusError, match="bad_data: parse error"):
        Prometheus(prom_server.url).scalar("bad(")


def test_scalar_unreachable_raises():
    with pytest.raises(PrometheusError):
        Prometheus("http://127.0.0.1:9", timeout_s=0.5).scalar("up")


# --- the queries ------------------------------------------------------------------


def test_queries_match_the_ones_tested_on_minikube():
    q = queries(Config())
    assert set(q) == {"rps", "p95_s", "err", "cpu", "mem_slope", "cpu_max"}
    assert q["rps"] == 'sum(rate(http_requests_total{namespace="booking"}[1m]))'
    assert q["err"].endswith("or vector(0)")  # 0 instead of nothing when there is no 5xx
    # Docker runtime: pod-level cAdvisor series only (docs/setup-monitoring.md)
    assert 'pod=~"booking-api-.+",container=""' in q["cpu"]
    assert q["mem_slope"].startswith("max(deriv(container_memory_working_set_bytes{") and "[3m]" in q["mem_slope"]


def test_cadvisor_selector_is_configurable():
    q = queries(Config(cadvisor_selector='container="booking-api"'))
    assert 'namespace="booking",container="booking-api"' in q["cpu"]


# --- a fake Kubernetes API ------------------------------------------------------------


def ts(seconds_ago):
    return datetime.fromtimestamp(NOW - seconds_ago, tz=UTC)


def pod(name, restarts=(0,), age=600, deleting=False):
    return NS(
        metadata=NS(name=name, deletion_timestamp=ts(0) if deleting else None),
        status=NS(start_time=ts(age), container_statuses=[NS(restart_count=r) for r in restarts]),
    )


class FakeCore:
    def __init__(self, pods):
        self.items = pods
        self.calls = []

    def list_namespaced_pod(self, namespace, label_selector):
        self.calls.append((namespace, label_selector))
        return NS(items=self.items)


class FakeApps:
    def __init__(self, annotations):
        self.annotations = annotations

    def read_namespaced_deployment(self, name, namespace):
        assert (name, namespace) == ("booking-api", "booking")
        return NS(spec=NS(template=NS(metadata=NS(annotations=self.annotations))))


def kube(pods=(), annotations=None):
    if annotations is None:  # deployed by Jenkins 142 s ago
        annotations = {"aiops/deployed-at": str(int(NOW - 142)), "aiops/deployed-by": "jenkins"}
    return Kube(CFG, core=FakeCore(list(pods)), apps=FakeApps(annotations))


def test_deploy_stamp():
    assert kube().deploy_stamp() == (NOW - 142, "jenkins")
    assert kube(annotations={}).deploy_stamp() == (None, None)
    assert kube(annotations={"aiops/deployed-at": "soon"}).deploy_stamp() == (None, None)


def test_pods_sum_restarts_and_skip_terminating():
    k = kube([pod("booking-api-a", restarts=(2, 1)), pod("booking-api-b", deleting=True)])
    assert k.pods() == [k.pods()[0]]
    assert k.pods()[0].name == "booking-api-a" and k.pods()[0].restarts == 3
    assert k.core.calls[0] == ("booking", "app.kubernetes.io/name=booking-api")


# --- the collector ------------------------------------------------------------------------


class FakeProm:
    def __init__(self, values):
        self.values = values

    def scalar(self, query):
        for name, q in queries(CFG).items():
            if q == query:
                v = self.values[name]
                if isinstance(v, Exception):
                    raise v
                return v
        raise AssertionError(query)


HEALTHY = {"rps": 41.2, "p95_s": 0.18, "err": 0.004, "cpu": 0.52, "mem_slope": 412000.0}
CONTEXT = {"cpu_max": 0.61}  # Prometheus context, not one of the seven


def test_sample_returns_the_seven_signals():
    k = kube([pod("booking-api-a", restarts=(1,), age=900), pod("booking-api-b", age=120)])
    s = Collector(CFG, prom=FakeProm(HEALTHY | CONTEXT), kube=k, clock=lambda: NOW).sample()

    assert s.cpu_max == 0.61
    assert s.signals() == {**HEALTHY, "restart_count": 1, "since_deploy_s": 142.0}
    assert tuple(s.signals()) == SIGNALS
    assert s.pod_restarts == {"booking-api-a": 1, "booking-api-b": 0}
    assert s.pods == 2 and s.youngest_pod_age_s == 120.0
    assert s.deployed_by == "jenkins" and s.errors == []
    json.dumps(s.to_dict())  # goes into the decision log as-is


def test_chart_default_stamp_reads_as_long_ago():
    # deploy.at "0" = unknown: a huge age, so the bad-release rule cannot fire
    k = kube(annotations={"aiops/deployed-at": "0", "aiops/deployed-by": "manual"})
    s = Collector(CFG, prom=FakeProm(HEALTHY | CONTEXT), kube=k, clock=lambda: NOW).sample()
    assert s.since_deploy_s == NOW


def test_one_failing_signal_does_not_stop_the_others():
    values = {**HEALTHY, **CONTEXT, "p95_s": PrometheusError("timed out"), "err": None}
    s = Collector(CFG, prom=FakeProm(values), kube=kube([pod("booking-api-a")]), clock=lambda: NOW).sample()
    assert s.p95_s is None and s.err is None
    assert s.rps == 41.2 and s.since_deploy_s == 142.0 and s.restart_count == 0
    assert s.errors == ["p95_s: timed out", "err: no data"]


class ForbiddenError(Exception):
    # Like kubernetes.client.ApiException: status and reason, a long message.
    status, reason = 403, "Forbidden"

    def __str__(self):
        return "(403)\nReason: Forbidden\nHTTP response headers: ..."


def test_kubernetes_api_down_leaves_prometheus_signals():
    class Down:
        def deploy_stamp(self):
            raise RuntimeError("connection refused")

        def pods(self):
            raise ForbiddenError()

    s = Collector(CFG, prom=FakeProm(HEALTHY | CONTEXT), kube=Down(), clock=lambda: NOW).sample()
    assert s.rps == 41.2
    assert s.since_deploy_s is None and s.restart_count is None and s.pods is None
    assert s.errors == ["since_deploy_s: connection refused", "restart_count: 403 Forbidden"]


def test_collector_against_the_http_prometheus(prom_server):
    for name, q in queries(CFG).items():
        prom_server.answers[q] = vector(str((HEALTHY | CONTEXT)[name]))
    cfg = Config(prom_url=prom_server.url)
    s = Collector(cfg, kube=kube([pod("booking-api-a")]), clock=lambda: NOW).sample()
    assert {k: s.signals()[k] for k in HEALTHY} == HEALTHY
    assert sorted(prom_server.seen) == sorted(queries(CFG).values())

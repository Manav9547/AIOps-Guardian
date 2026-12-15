"""Collector (commit 33): the seven raw signals the guardian decides on.

Five come from Prometheus, two from the Kubernetes API:

    rps             req/s     sum(rate(http_requests_total[1m]))
    p95_s           s         p95 of http_request_duration_seconds over 1m
    err             ratio     5xx share of requests over 1m
    cpu             cores     average CPU per booking-api pod (cAdvisor)
    mem_slope       bytes/s   steepest memory growth of a booking-api pod over 1m
    restart_count   count     container restarts summed over the booking-api pods
    since_deploy_s  s         now minus the aiops/deployed-at stamp (commit 19)

A signal that cannot be read is None and the reason is in `Sample.errors`;
`sample()` never raises, so one Prometheus hiccup cannot stop the control loop.
Turning these into the feature vector (e.g. the rise in restarts over 5 min)
is features.py's job (commit 34).

CPU and memory use the pod-level cAdvisor series (container=""): Minikube with
the Docker runtime has no per-container series (docs/setup-monitoring.md). On a
runtime that has them, set GUARDIAN_CADVISOR_SELECTOR='container="booking-api"'.

Run it once against the cluster:

    GUARDIAN_PROM_URL=http://$(minikube ip):30090 python -m guardian.collector
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any

log = logging.getLogger(__name__)

DEPLOYED_AT = "aiops/deployed-at"
DEPLOYED_BY = "aiops/deployed-by"

# The seven signals, in the order of the guide's feature table.
SIGNALS = ("rps", "p95_s", "err", "cpu", "mem_slope", "restart_count", "since_deploy_s")


@dataclass(frozen=True)
class Config:
    prom_url: str = "http://prometheus-server.monitoring.svc"
    namespace: str = "booking"
    deployment: str = "booking-api"
    pod_selector: str = "app.kubernetes.io/name=booking-api"
    cadvisor_selector: str = 'pod=~"booking-api-.+",container=""'
    timeout_s: float = 3.0

    @classmethod
    def from_env(cls) -> Config:
        env = os.environ.get
        d = cls()
        return cls(
            prom_url=env("GUARDIAN_PROM_URL", d.prom_url).rstrip("/"),
            namespace=env("GUARDIAN_NAMESPACE", d.namespace),
            deployment=env("GUARDIAN_DEPLOYMENT", d.deployment),
            pod_selector=env("GUARDIAN_POD_SELECTOR", d.pod_selector),
            cadvisor_selector=env("GUARDIAN_CADVISOR_SELECTOR", d.cadvisor_selector),
            timeout_s=float(env("GUARDIAN_PROM_TIMEOUT", str(d.timeout_s))),
        )


def queries(cfg: Config) -> dict[str, str]:
    """PromQL for the five Prometheus signals (tested in commit 30), plus cpu_max."""
    app = f'namespace="{cfg.namespace}"'
    pods = f'namespace="{cfg.namespace}",{cfg.cadvisor_selector}'
    return {
        "rps": f"sum(rate(http_requests_total{{{app}}}[1m]))",
        "p95_s": f"histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{{{app}}}[1m])))",
        # `or vector(0)`: with no 5xx at all the division has no series and
        # would return nothing instead of 0.
        "err": (
            f'sum(rate(http_requests_total{{{app},status=~"5.."}}[1m]))'
            f" / sum(rate(http_requests_total{{{app}}}[1m])) or vector(0)"
        ),
        "cpu": f"avg(rate(container_cpu_usage_seconds_total{{{pods}}}[1m]))",
        # 1m window (commit 45, guide v2): a leak shows within a minute, inside the
        # 45 s warm-up + 65 s windows of a collection run. The guardian and
        # ml/collect.py share this query, so training and live data match.
        "mem_slope": f"max(deriv(container_memory_working_set_bytes{{{pods}}}[1m]))",
        # Context, not one of the seven: the busiest pod. The CPU hog runs in one
        # pod, so with 3 pods the average shows about a third of it.
        "cpu_max": f"max(rate(container_cpu_usage_seconds_total{{{pods}}}[1m]))",
    }


class PrometheusError(RuntimeError):
    pass


class Prometheus:
    """Minimal instant-query client (standard library only)."""

    def __init__(self, url: str, timeout_s: float = 3.0):
        self.url = url.rstrip("/")
        self.timeout_s = timeout_s

    def scalar(self, query: str) -> float | None:
        """Value of a query that yields one series; None when it yields none
        or a value that is not a number (NaN, e.g. a p95 with no traffic)."""
        url = f"{self.url}/api/v1/query?{urllib.parse.urlencode({'query': query})}"
        try:
            with urllib.request.urlopen(url, timeout=self.timeout_s) as resp:
                body = json.load(resp)
        except urllib.error.HTTPError as e:  # 400 on a bad query carries a JSON reason
            try:
                body = json.load(e)
            except ValueError:
                raise PrometheusError(f"HTTP {e.code}") from e
        except (OSError, ValueError) as e:
            raise PrometheusError(str(e)) from e

        if body.get("status") != "success":
            raise PrometheusError(f"{body.get('errorType', 'error')}: {body.get('error', body)}")
        result = body["data"]["result"]
        if body["data"]["resultType"] == "scalar":
            raw = result[1]
        elif not result:
            return None
        else:
            if len(result) > 1:
                log.warning("query returned %d series, using the first: %s", len(result), query)
            raw = result[0]["value"][1]
        value = float(raw)
        return value if math.isfinite(value) else None


@dataclass(frozen=True)
class PodInfo:
    name: str
    restarts: int
    started_at: float | None  # unix seconds


class Kube:
    """Reads the booking Deployment and its pods.

    Uses the pod's ServiceAccount inside the cluster, ~/.kube/config outside.
    Needs get on deployments and list on pods in the booking namespace.
    """

    def __init__(self, cfg: Config, core: Any = None, apps: Any = None):
        self.cfg = cfg
        if core is None or apps is None:
            core, apps = _kube_clients()
        self.core, self.apps = core, apps

    def deploy_stamp(self) -> tuple[float | None, str | None]:
        """(aiops/deployed-at as unix seconds, aiops/deployed-by) from the pod
        template. "0" stays 0: the chart's "unknown", which reads as a deploy
        long ago, so the bad-release rule cannot fire on it."""
        dep = self.apps.read_namespaced_deployment(self.cfg.deployment, self.cfg.namespace)
        ann = (dep.spec.template.metadata.annotations or {}) if dep.spec.template.metadata else {}
        at = ann.get(DEPLOYED_AT)
        try:
            at_s = float(at) if at is not None else None
        except ValueError:
            log.warning("unreadable %s annotation: %r", DEPLOYED_AT, at)
            at_s = None
        return at_s, ann.get(DEPLOYED_BY)

    def pods(self) -> list[PodInfo]:
        """booking-api pods that are not being deleted."""
        listing = self.core.list_namespaced_pod(self.cfg.namespace, label_selector=self.cfg.pod_selector)
        out = []
        for p in listing.items:
            if p.metadata.deletion_timestamp is not None:
                continue
            statuses = (p.status.container_statuses or []) if p.status else []
            started = p.status.start_time if p.status else None
            out.append(
                PodInfo(
                    name=p.metadata.name,
                    restarts=sum(s.restart_count or 0 for s in statuses),
                    started_at=started.timestamp() if started else None,
                )
            )
        return out


def _kube_clients() -> tuple[Any, Any]:
    # Imported here so the tests and the Prometheus part need no kubernetes package.
    from kubernetes import client, config

    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return client.CoreV1Api(), client.AppsV1Api()


@dataclass(frozen=True)
class Sample:
    ts: float
    # The seven signals (None: could not be read, see `errors`).
    rps: float | None = None
    p95_s: float | None = None
    err: float | None = None
    cpu: float | None = None
    mem_slope: float | None = None
    restart_count: int | None = None
    since_deploy_s: float | None = None
    # Context for features.py and the decision log.
    pod_restarts: dict[str, int] = field(default_factory=dict)  # per pod, so a replaced pod is not a "drop"
    cpu_max: float | None = None  # busiest pod's CPU; `cpu` averages a one-pod fault away
    pods: int | None = None
    youngest_pod_age_s: float | None = None  # memory grows for ~3 min after a deploy (setup-monitoring.md)
    deployed_by: str | None = None
    errors: list[str] = field(default_factory=list)

    def signals(self) -> dict[str, float | int | None]:
        return {k: getattr(self, k) for k in SIGNALS}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Collector:
    def __init__(
        self,
        cfg: Config | None = None,
        prom: Any = None,
        kube: Any = None,
        clock: Callable[[], float] = time.time,
    ):
        self.cfg = cfg or Config.from_env()
        self.prom = prom or Prometheus(self.cfg.prom_url, self.cfg.timeout_s)
        self._kube = kube
        self.clock = clock
        self.queries = queries(self.cfg)
        self._pool = ThreadPoolExecutor(max_workers=len(self.queries), thread_name_prefix="prom")

    @property
    def kube(self) -> Any:
        # Created on first use, so a missing kubeconfig is reported as a
        # signal error instead of stopping the guardian at start-up.
        if self._kube is None:
            self._kube = Kube(self.cfg)
        return self._kube

    def sample(self) -> Sample:
        now = self.clock()
        errors: list[str] = []
        values: dict[str, Any] = {}

        # The five queries in parallel: one slow query costs one timeout, not five.
        futures = {name: self._pool.submit(self.prom.scalar, q) for name, q in self.queries.items()}
        for name, fut in futures.items():
            try:
                values[name] = fut.result()
                if values[name] is None:
                    errors.append(f"{name}: no data")
            except Exception as e:  # any failure is one missing signal
                values[name] = None
                errors.append(f"{name}: {e}")

        try:
            at, by = self.kube.deploy_stamp()
            values["since_deploy_s"] = max(0.0, now - at) if at is not None else None
            values["deployed_by"] = by
            if at is None:
                errors.append(f"since_deploy_s: no {DEPLOYED_AT} annotation")
        except Exception as e:
            errors.append(f"since_deploy_s: {_short(e)}")

        try:
            pods = self.kube.pods()
            values["pod_restarts"] = {p.name: p.restarts for p in pods}
            values["restart_count"] = sum(p.restarts for p in pods)
            values["pods"] = len(pods)
            ages = [now - p.started_at for p in pods if p.started_at is not None]
            values["youngest_pod_age_s"] = max(0.0, min(ages)) if ages else None
        except Exception as e:
            errors.append(f"restart_count: {_short(e)}")

        if errors:
            log.warning("collector: %s", "; ".join(errors))
        return Sample(ts=now, errors=errors, **values)


def _short(e: Exception) -> str:
    # kubernetes ApiException messages include all response headers.
    status, reason = getattr(e, "status", None), getattr(e, "reason", None)
    return f"{status} {reason}" if status else str(e).splitlines()[0][:200]


def main() -> None:
    parser = argparse.ArgumentParser(description="Print the guardian's raw signals as JSON.")
    parser.add_argument("--watch", type=float, metavar="SECONDS", help="sample again every SECONDS")
    args = parser.parse_args()
    logging.basicConfig(level=logging.ERROR)  # errors are in the JSON already

    collector = Collector()
    while True:
        print(json.dumps(collector.sample().to_dict()), flush=True)
        if not args.watch:
            break
        time.sleep(args.watch)


if __name__ == "__main__":
    main()

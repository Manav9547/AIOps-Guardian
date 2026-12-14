"""Feature vector (commit 34): the seven features the rules (commit 35) and the
model (commit 49) decide on, built from the collector's samples.

    rps             req/s    as collected
    p95_s           s        as collected; 0 when there is no traffic
    err             ratio    as collected; 0 when there is no traffic
    cpu             cores    as collected (average per booking-api pod)
    mem_slope       bytes/s  as collected (steepest pod)
    restarts        count    container restarts in the last 5 min, all booking-api pods
    since_deploy_s  s        as collected, capped at 1 h ("long ago")

Only `restarts` needs history: the collector reports restart counters, and a
counter is only useful as a rise. So one FeatureBuilder must see every sample
in order (the control loop's `features.build`), and ml/collect.py replays
recorded samples through `replay()` so training and live use the same code.

A feature that the collector could not read stays None and is listed in
`Features.missing`; the rules do not act on it and `vector()` refuses it.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

FEATURES = ("rps", "p95_s", "err", "cpu", "mem_slope", "restarts", "since_deploy_s")

RESTART_WINDOW_S = 300.0  # "rise in restartCount across booking-api pods over 5 min"
DEPLOY_CAP_S = 3600.0  # older deploys all look the same; keeps the chart's "0" stamp (1970) sane
IDLE_RPS = 0.05  # below this there is no latency or error rate to measure

# Decimal places in the decision log (the guide's format: "mem_slope": 412000).
_LOG_DIGITS = {"rps": 2, "p95_s": 3, "err": 4, "cpu": 3, "mem_slope": 0, "restarts": 0, "since_deploy_s": 0}


@dataclass(frozen=True)
class Features:
    ts: float
    rps: float | None
    p95_s: float | None
    err: float | None
    cpu: float | None
    mem_slope: float | None
    restarts: int | None
    since_deploy_s: float | None
    # Context the rules may use; not part of the vector.
    cpu_max: float | None = None
    pods: int | None = None
    youngest_pod_age_s: float | None = None
    deployed_by: str | None = None

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(k for k in FEATURES if getattr(self, k) is None)

    @property
    def complete(self) -> bool:
        return not self.missing

    def vector(self) -> list[float]:
        """The seven values in FEATURES order (the model's input)."""
        if self.missing:
            raise ValueError(f"features missing: {', '.join(self.missing)}")
        return [float(getattr(self, k)) for k in FEATURES]

    def as_log(self) -> dict[str, float | int | None]:
        """The `features` object of a decision-log line."""
        out: dict[str, float | int | None] = {}
        for k in FEATURES:
            v = getattr(self, k)
            out[k] = v if v is None else (int(round(v)) if _LOG_DIGITS[k] == 0 else round(v, _LOG_DIGITS[k]))
        return out

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class FeatureBuilder:
    """Turns samples, in time order, into Features. Keeps 5 min of restart
    counters per pod."""

    def __init__(self, restart_window_s: float = RESTART_WINDOW_S):
        self.window = restart_window_s
        self._history: deque[tuple[float, dict[str, int]]] = deque()
        self._last: dict[str, int] = {}  # newest counter per pod, outlives the window
        self._started = False  # a pod first seen after the first sample is new

    def build(self, sample: Any) -> Features:
        """`sample`: a collector.Sample, or its dict (a recorded JSON line)."""
        s: Mapping[str, Any] = sample if isinstance(sample, Mapping) else sample.to_dict()
        ts = float(s["ts"])

        rps, p95, err = s.get("rps"), s.get("p95_s"), s.get("err")
        if rps is not None and rps < IDLE_RPS:
            # No requests in the last minute: p95 is NaN and the error ratio 0/0.
            p95 = 0.0 if p95 is None else p95
            err = 0.0 if err is None else err

        since = s.get("since_deploy_s")
        return Features(
            ts=ts,
            rps=rps,
            p95_s=p95,
            err=err,
            cpu=s.get("cpu"),
            mem_slope=s.get("mem_slope"),
            restarts=self._restarts(ts, s.get("pod_restarts"), s.get("restart_count")),
            since_deploy_s=None if since is None else min(float(since), DEPLOY_CAP_S),
            cpu_max=s.get("cpu_max"),
            pods=s.get("pods"),
            youngest_pod_age_s=s.get("youngest_pod_age_s"),
            deployed_by=s.get("deployed_by"),
        )

    def _restarts(self, ts: float, per_pod: Mapping[str, int] | None, total: int | None) -> int | None:
        if total is None or per_pod is None:  # Kubernetes API not read this time
            return None

        while self._history and self._history[0][0] < ts - self.window:
            self._history.popleft()

        rise = 0
        for pod, now in per_pod.items():
            # Baseline: the pod's oldest counter inside the window. A pod that
            # appeared since the guardian started began at 0; one that was
            # already there at start counts from what it had then (so restarts
            # from before the guardian ran are not a "rise").
            base = next((counts[pod] for _, counts in self._history if pod in counts), None)
            if base is None:
                base = self._last.get(pod, 0 if self._started else now)
            rise += max(0, now - base)  # a counter only resets when the pod is replaced

        self._history.append((ts, dict(per_pod)))
        self._last = dict(per_pod)
        self._started = True
        return rise


_default = FeatureBuilder()


def build(sample: Any) -> Features:
    """For the control loop: `features.build(collector.sample())`."""
    return _default.build(sample)


def replay(samples: Iterable[Any], restart_window_s: float = RESTART_WINDOW_S) -> list[Features]:
    """Features for recorded samples, in order, with a fresh builder."""
    builder = FeatureBuilder(restart_window_s)
    return [builder.build(s) for s in samples]

"""Ordered rule-based diagnosis (commit 35): one of six labels per cycle.

The first rule that matches wins, in this order:

    1  bad_release      err > 5% and the last deploy < 600 s ago
    2  memory_leak      mem_slope > 200 KB/s for 3 cycles in a row, err < 2%,
                        and every pod older than 5 min (new pods grow ~2 min)
    3  cpu_hog          busiest pod > 0.4 cores and rps < 1.3 x baseline
    4  slow_dependency  p95 > 3 x baseline (and > 0.25 s) while CPU < 0.5 cores
    5  overload         rps > 1.5 x baseline, CPU > 0.12 cores, err < 2%
    6  normal           none of the above

Order matters: a leak under load also has a high request rate, but rule 2
comes before rule 5, so it is a memory_leak, not overload.

Changes from the guide's starting thresholds, measured on the recorded
fixtures (guardian/tests/fixtures, docs/guardian.md):
  * leak: ignores samples whose youngest pod is < 300 s old. After a deploy or
    an HPA scale-out, new pods grow 1-3 MB/s for about 2 min.
  * cpu_hog: uses the busiest pod (cpu_max) > 0.4, not the average > 0.8. The
    hog is in one pod and reaches 0.47-0.85 there; the average is 0.1-0.3.
  * slow_dependency: p95 must also be > 0.25 s. 3 x a 20 ms baseline is only
    60 ms, which a CPU hog or a deploy reaches as well.
  * overload: CPU > 0.12 cores (the HPA target, 60 % of the 200m request), not
    0.6. The app waits on the database far more than it computes. Steady
    traffic uses ~0.02 cores per pod; 0.6 is never reached. NOT measured yet:
    check against a rush.js run (Checkpoint 4) and tune.

B (the baseline) is set from the steady-state numbers of Checkpoint 4. Every
threshold can be overridden with an environment variable (Thresholds.from_env).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, fields
from typing import NamedTuple

from guardian.features import Features

LABELS = ("bad_release", "memory_leak", "cpu_hog", "slow_dependency", "overload", "normal")


@dataclass(frozen=True)
class Thresholds:
    # Baseline B: steady traffic (Checkpoint 4; recorded fixture steady.jsonl: 8 req/s, p95 ~20 ms).
    base_rps: float = 8.0
    base_p95_s: float = 0.02
    # 1 bad release
    release_err: float = 0.05
    release_window_s: float = 600.0
    # 2 memory leak
    leak_slope: float = 200_000.0  # bytes/s; the fault grows ~420 KB/s
    leak_cycles: int = 3
    leak_max_err: float = 0.02
    warmup_s: float = 300.0  # ignore memory growth while a pod is younger than this
    # 3 CPU hog
    hog_cpu_max: float = 0.4
    hog_max_rps_x: float = 1.3
    # 4 slow dependency
    slow_p95_x: float = 3.0
    slow_p95_min_s: float = 0.25
    slow_max_cpu: float = 0.5
    # 5 overload
    overload_rps_x: float = 1.5
    overload_cpu: float = 0.12
    overload_max_err: float = 0.02

    @classmethod
    def from_env(cls) -> Thresholds:
        """GUARDIAN_<NAME> overrides a field, e.g. GUARDIAN_BASE_RPS=12."""
        kw = {}
        for f in fields(cls):
            raw = os.environ.get(f"GUARDIAN_{f.name.upper()}")
            if raw is not None:
                kw[f.name] = int(raw) if f.type in (int, "int") else float(raw)
        return cls(**kw)


class Diagnosis(NamedTuple):
    label: str
    confidence: float
    source: str  # "rules" or "ml" (classifier.py, commit 49)
    reason: str


class RuleDiagnoser:
    """Applies the rules to one Features per cycle, in time order. Keeps one
    piece of state: how many cycles in a row memory has grown."""

    source = "rules"

    def __init__(self, thresholds: Thresholds | None = None):
        self.t = thresholds or Thresholds.from_env()
        self.leak_streak = 0

    def diagnose(self, f: Features) -> Diagnosis:
        t = self.t
        self.leak_streak = self.leak_streak + 1 if self._leak_signal(f) else 0

        if _known(f.err, f.since_deploy_s) and f.err > t.release_err and f.since_deploy_s < t.release_window_s:
            return self._hit("bad_release", f"error rate {f.err:.1%} {f.since_deploy_s:.0f} s after a deploy")

        if self.leak_streak >= t.leak_cycles:
            return self._hit("memory_leak", f"memory +{f.mem_slope / 1000:.0f} KB/s for {self.leak_streak} cycles")

        if _known(f.cpu_max, f.rps) and f.cpu_max > t.hog_cpu_max and f.rps < t.hog_max_rps_x * t.base_rps:
            return self._hit("cpu_hog", f"busiest pod {f.cpu_max:.2f} cores at {f.rps:.1f} req/s")

        if (
            _known(f.p95_s, f.cpu)
            and f.p95_s > max(t.slow_p95_x * t.base_p95_s, t.slow_p95_min_s)
            and f.cpu < t.slow_max_cpu
        ):
            return self._hit("slow_dependency", f"p95 {f.p95_s * 1000:.0f} ms with CPU {f.cpu:.2f} cores")

        if (
            _known(f.rps, f.cpu, f.err)
            and f.rps > t.overload_rps_x * t.base_rps
            and f.cpu > t.overload_cpu
            and f.err < t.overload_max_err
        ):
            return self._hit("overload", f"{f.rps:.1f} req/s ({f.rps / t.base_rps:.1f} x baseline), CPU {f.cpu:.2f}")

        if f.missing:
            # Nothing matched, but a rule may not have been checked: say so.
            return Diagnosis("normal", 0.5, self.source, f"features missing: {', '.join(f.missing)}")
        return Diagnosis("normal", 1.0, self.source, "no rule matched")

    def _leak_signal(self, f: Features) -> bool:
        t = self.t
        return (
            _known(f.mem_slope, f.err, f.youngest_pod_age_s)
            and f.mem_slope > t.leak_slope
            and f.err < t.leak_max_err
            and f.youngest_pod_age_s >= t.warmup_s
        )

    def _hit(self, label: str, reason: str) -> Diagnosis:
        return Diagnosis(label, 1.0, self.source, reason)


def _known(*values: object) -> bool:
    return all(v is not None for v in values)


_default: RuleDiagnoser | None = None


def diagnose(f: Features) -> Diagnosis:
    """For the control loop: `label, confidence, source, reason = rules.diagnose(f)`."""
    global _default
    if _default is None:
        _default = RuleDiagnoser()
    return _default.diagnose(f)

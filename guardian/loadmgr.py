"""Seasonal pre-scaling (commit 42): raise the HPA floor before a known peak.

The HPA reacts to load that is already there; new pods need ~30 s to be ready.
The load manager learns the shape of a day from earlier rush.js runs and puts
the pods in place one time bucket ahead of it:

  learn   For each earlier run: Prometheus request rate (sum over the booking
          pods) averaged per bucket; a day is 24 buckets (one simulated hour
          each, 25 s in the 10 min rush). The runs are averaged bucket by bucket.
  plan    During a run, in bucket b the wanted floor is
              ceil(max(rate[b], ..., rate[b+lead]) / rps_per_pod)
          never below the floor that was live when the day started, never
          above the HPA's max. lead=1: the floor for the peak bucket is set one
          bucket before it.
  act     Raise as soon as the wanted floor is above the live one. Lower only
          when the wanted floor changes (at bucket edges) or the day ends, via
          actions.set_floor (dry-run only logs). During its day the load
          manager owns the floor between where it started and the HPA max: a
          floor the overload action raised at the peak comes down with the
          plan afterwards (measured: the overload rule fires at nearly every
          rush peak, so "only lower my own changes" left the floor at max). If
          the load is really still too high, the overload rule raises it again
          after its cooldown. Never below the floor from before the day; back
          to exactly that floor when the day ends. Pause the guardian to stop
          it (a floor a person sets during a run would be lowered too).

The day clock and the runs come from the guardian-loadprofile ConfigMap in the
guardian namespace, written by `make load-rush` (one run = "start:seconds"):

    day_start    unix time the current run started (the "midnight" of its day)
    day_seconds  length of that day (600 for a 10 min rush)
    runs         "1797260313:600 1797266112:600 ..."  earlier runs, newest last

Runs are learned only once finished and only from what Prometheus still holds
(6 h retention, docs/setup-monitoring.md). Floor changes do not use the fault
cooldown (main.py calls tick() every cycle when not paused).

    python -m guardian.loadmgr show    # learned profile and the current plan
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from guardian.actions import Result

log = logging.getLogger(__name__)

BUCKETS = 24
# Request rate as the collector sees it, over a short window so a 25 s bucket
# is not smeared into the next one. The value at time t covers (t-30 s, t].
RPS_QUERY = 'sum(rate(http_requests_total{{namespace="{ns}"}}[30s]))'
RATE_LAG_S = 15  # centre of that window


@dataclass(frozen=True)
class Config:
    namespace: str = "booking"  # where the app (and its HPA) runs
    profile_namespace: str = "guardian"
    profile_configmap: str = "guardian-loadprofile"
    prom_url: str = "http://prometheus-server.monitoring.svc"
    # Per-pod CPU measured 0.005-0.007 cores per req/s, so 20 req/s per pod is
    # ~0.1-0.14 cores, around the overload rule's 0.12 (docs/setup-guardian.md).
    rps_per_pod: float = 20.0
    lead_buckets: int = 1
    max_runs: int = 5  # learn from the newest few finished runs

    @classmethod
    def from_env(cls) -> Config:
        env = os.environ.get
        d = cls()
        return cls(
            namespace=env("GUARDIAN_NAMESPACE", d.namespace),
            profile_namespace=env("GUARDIAN_CONTROL_NAMESPACE", d.profile_namespace),
            profile_configmap=env("GUARDIAN_LOADPROFILE_CONFIGMAP", d.profile_configmap),
            prom_url=env("GUARDIAN_PROM_URL", d.prom_url).rstrip("/"),
            rps_per_pod=float(env("GUARDIAN_PRESCALE_RPS_PER_POD", str(d.rps_per_pod))),
            lead_buckets=int(env("GUARDIAN_PRESCALE_LEAD", str(d.lead_buckets))),
            max_runs=int(env("GUARDIAN_PRESCALE_MAX_RUNS", str(d.max_runs))),
        )


@dataclass(frozen=True)
class Day:
    start: float
    seconds: float
    runs: tuple[tuple[float, float], ...]  # (start, seconds) of every recorded run

    def bucket(self, now: float) -> int | None:
        """Bucket of `now` in the current day, None before or after it."""
        if now < self.start or now >= self.start + self.seconds:
            return None
        return int((now - self.start) / (self.seconds / BUCKETS))


def parse_day(data: dict[str, str] | None) -> Day | None:
    if not data or not data.get("day_start"):
        return None
    runs = []
    for item in (data.get("runs") or "").split():
        start, _, secs = item.partition(":")
        runs.append((float(start), float(secs or 600)))
    return Day(float(data["day_start"]), float(data.get("day_seconds") or 600), tuple(runs))


def learn(series: Sequence[Sequence[tuple[float, float]]], runs: Sequence[tuple[float, float]]) -> list[float | None]:
    """Average request rate per bucket over the runs. `series[i]` holds the
    (time, req/s) points of run i; a bucket nobody saw stays None."""
    sums, counts = [0.0] * BUCKETS, [0] * BUCKETS
    for points, (start, secs) in zip(series, runs, strict=True):
        per = [[] for _ in range(BUCKETS)]
        for t, v in points:
            b = int((t - RATE_LAG_S - start) / (secs / BUCKETS))
            if 0 <= b < BUCKETS and math.isfinite(v):
                per[b].append(v)
        for b, vals in enumerate(per):
            if vals:
                sums[b] += sum(vals) / len(vals)
                counts[b] += 1
    return [round(sums[b] / counts[b], 2) if counts[b] else None for b in range(BUCKETS)]


class Prometheus:
    def __init__(self, url: str, timeout_s: float = 10.0):
        self.url, self.timeout_s = url.rstrip("/"), timeout_s

    def range(self, query: str, start: float, end: float, step: float = 5.0) -> list[tuple[float, float]]:
        qs = urllib.parse.urlencode({"query": query, "start": start, "end": end, "step": step})
        with urllib.request.urlopen(f"{self.url}/api/v1/query_range?{qs}", timeout=self.timeout_s) as resp:
            body = json.load(resp)
        result = body["data"]["result"]
        return [(float(t), float(v)) for t, v in result[0]["values"]] if result else []


class LoadManager:
    def __init__(
        self,
        actions: Any,
        cfg: Config | None = None,
        read_profile: Callable[[], dict[str, str] | None] | None = None,
        prom: Any = None,
        clock: Callable[[], float] = time.time,
    ):
        self.cfg = cfg or Config.from_env()
        self.actions = actions
        self.read_profile = read_profile or self._read_configmap
        self.prom = prom or Prometheus(self.cfg.prom_url)
        self.clock = clock
        self._core: Any = None
        # Per day:
        self.day_start: float | None = None
        self.profile: list[float | None] | None = None
        self.learned_from: list[float] = []
        self.floor_before: int | None = None  # live floor when the day began
        self.wanted: int | None = None  # last floor planned (lowering happens when it changes)
        self.closed = False  # the day's end was handled

    # --- inputs -----------------------------------------------------------------------

    def _read_configmap(self) -> dict[str, str] | None:
        if self._core is None:
            from guardian.actions import _kube_clients

            self._core = _kube_clients()[0]
        try:
            cm = self._core.read_namespaced_config_map(self.cfg.profile_configmap, self.cfg.profile_namespace)
        except Exception as e:
            if getattr(e, "status", None) == 404:
                return None
            raise
        return cm.data or {}

    def learn_runs(self, runs: Sequence[tuple[float, float]], before: float) -> tuple[list[float | None], list[float]]:
        """Profile from the newest finished runs that started before `before`."""
        done = [r for r in runs if r[0] + r[1] <= before][-self.cfg.max_runs :]
        series, used = [], []
        for start, secs in done:
            pts = self.prom.range(RPS_QUERY.format(ns=self.cfg.namespace), start, start + secs + RATE_LAG_S)
            if pts:
                series.append(pts)
                used.append((start, secs))
        return learn(series, used), [s for s, _ in used]

    # --- plan -------------------------------------------------------------------------

    def plan(self, bucket: int, hpa_max: int) -> int:
        assert self.profile is not None and self.floor_before is not None
        ahead = [self.profile[b] for b in range(bucket, min(BUCKETS, bucket + self.cfg.lead_buckets + 1))]
        rps = max((v for v in ahead if v is not None), default=0.0)
        pods = math.ceil(rps / self.cfg.rps_per_pod) if rps > 0 else 0
        return min(hpa_max, max(self.floor_before, pods))

    # --- one cycle ----------------------------------------------------------------------

    def tick(self, *, dry_run: bool) -> Result | None:
        """Called every guardian cycle. Returns a Result only when it acted (or,
        in dry-run, would have), so the decision log is not flooded. Never raises."""
        try:
            return self._tick(dry_run)
        except Exception as e:
            log.exception("load manager tick failed")
            return Result("prescale", "error", dry_run, False, f"load manager: {e}")

    def _tick(self, dry_run: bool) -> Result | None:
        now = self.clock()
        day = parse_day(self.read_profile())
        if day is None:
            return None

        if day.start != self.day_start:  # a new run began: learn from the ones before it
            self.day_start = day.start
            if now >= day.start + day.seconds:
                # Already over when first seen (guardian (re)started after it): not ours.
                # Taking today's floor as "the floor before" would wrongly restore it.
                self.profile, self.floor_before, self.closed = None, None, True
                return None
            self.profile, self.learned_from = self.learn_runs(day.runs, day.start)
            self.floor_before = self.actions.hpa().floor
            self.wanted = None
            self.closed = False
            if not any(v is not None for v in self.profile):
                self.profile = None
                return Result("prescale", "learn", dry_run, True,
                              "new day, but no finished earlier run in Prometheus to learn from")
            shape = ", ".join("-" if v is None else f"{v:g}" for v in self.profile)
            return Result("prescale", "learn", dry_run, True,
                          f"new day: learned req/s per bucket from {len(self.learned_from)} run(s): [{shape}]",
                          floor=self.floor_before)
        if self.profile is None or self.floor_before is None:
            return None

        bucket = day.bucket(now)
        if bucket is None:  # the day is over: back to the floor from before it, once
            if self.closed:
                return None
            self.closed = True
            wanted, changed, where = self.floor_before, True, "day over"
        else:
            h_max = self.actions.hpa().max
            wanted = self.plan(bucket, h_max)
            changed, where = wanted != self.wanted, f"bucket {bucket}/{BUCKETS}"
        self.wanted = wanted

        h = self.actions.hpa()
        if dry_run:  # the live floor does not move, so report plan changes only
            if not changed or wanted == h.floor:
                return None
            return Result("prescale", "prescale_floor", True, True,
                          f"{where}: would set HPA floor {h.floor} -> {wanted}", floor=wanted)
        # Raise whenever below the plan; lower only at a plan change or the day's end.
        if not (wanted > h.floor or (wanted < h.floor and changed)):
            return None
        r = self.actions.set_floor(wanted, dry_run=False, label="prescale")
        r.label, r.action = "prescale", "prescale_floor"
        r.detail = f"{where}: {r.detail}"
        return r

    def show(self) -> dict[str, Any]:
        """Learned profile and the plan for the current run (CLI)."""
        day = parse_day(self.read_profile())
        if day is None:
            return {"day": None, "note": "no guardian-loadprofile: run `make load-rush` first"}
        profile, used = self.learn_runs(day.runs, self.clock())  # every finished run
        h = self.actions.hpa()
        self.profile, self.floor_before = profile, h.floor
        plan = [self.plan(b, h.max) for b in range(BUCKETS)] if any(v is not None for v in profile) else None
        return {"day_start": day.start, "day_seconds": day.seconds, "bucket_now": day.bucket(self.clock()),
                "learned_from": used, "rps_by_bucket": profile, "floor_by_bucket": plan,
                "rps_per_pod": self.cfg.rps_per_pod, "lead_buckets": self.cfg.lead_buckets}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seasonal pre-scaling: show the learned profile and plan.")
    parser.add_argument("command", choices=["show"])
    parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    from guardian.actions import Actions

    print(json.dumps(LoadManager(Actions()).show(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

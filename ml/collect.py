"""Scenario runner that collects labelled feature windows (commit 45).

    python -m ml.collect --part 1 --leak-tag <sha> --bad-tag <sha>   # one laptop
    python -m ml.collect --part 2 --leak-tag <sha> --bad-tag <sha>   # the other
    python -m ml.collect --part 1 --plan                             # show the plan, no cluster

The plan (guide v2, Phase 6): 54 runs, half per part. Each part runs 3
`load/rush-short.js` runs (normal + overload) and 6 runs of each fault:

    CPU hog          switch on            2 low, 2 steady, 2 peak
    memory leak      switch on (4),       2 low, 2 steady, 2 peak
                     demo/leak image (2)
    slow dependency  switch on            2 low, 2 steady, 2 peak
    bad release      demo/bad-release     2 low, 2 steady, 2 peak
                     image

A fault run, about 2 minutes:
  10 s reset -> inject -> 45 s warm-up (discarded) -> 65 s labelled,
  one window every 5 s = 13 rows.
Deploy runs (`helm upgrade` with deploy.by=collector) start the warm-up once
the rollout is done and end with `helm rollback`.

A rush run: rush-short.js logs its stages. Windows in the holds at or below the
steady rate are `normal`, windows in the peak hold `overload`; ramps and the
first 20 s of each hold (Prometheus' 1m rates still catching up) are discarded.

Rows are built with guardian/features.py, so training and live features come
from the same code. Each run's rows are appended to the CSV when the run
finishes (`run_id` = <machine>-p<part>-<nn>-<label>-<load>), so a crash loses
at most one run, and running the same command again resumes where it stopped.

Before collecting: the guardian must be in dry-run (this script sets it), or it
fixes the faults being recorded. If the host's free memory drops below
--min-mem-mb, the run stops cleanly (faults off, release rolled back, load
stopped); run the command again to resume.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import os
import random
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from guardian.features import FEATURES, FeatureBuilder

REPO = Path(__file__).resolve().parent.parent
LOADS = ("low", "steady", "peak")
FAULTS = {  # label -> how it is caused
    "cpu_hog": "cpu_hog",
    "memory_leak": "memory_leak",
    "slow_dependency": "slow_db",
    "bad_release": None,  # only by deploying the demo/bad-release image
}
LOAD_SLACK_S = 300.0  # k6 outlives a slow reset/inject; stop_load() ends it at the end of the run
# helm --wait timeout. 5m was too short on a slow VM: at peak load the HPA is at 6
# pods, and rolling all 6 (Vault Agent init first) took longer.
HELM_TIMEOUT, HELM_TIMEOUT_S = "10m", 600.0
DEPLOY_BUDGET_S = HELM_TIMEOUT_S + 60  # how much longer k6 runs in a deploy run
COLUMNS = ["machine", "part", "run_id", "label", "load", "method", "t_s", "time", *FEATURES,
           "cpu_max", "youngest_pod_age_s", "pods"]


@dataclass(frozen=True)
class Timing:
    reset_s: float = 10.0
    warmup_s: float = 45.0
    windows: int = 13
    window_s: float = 5.0
    settle_s: float = 20.0  # rush runs: skip the start of each hold

    @property
    def fault_run_s(self) -> float:
        return self.reset_s + self.warmup_s + self.windows * self.window_s


@dataclass(frozen=True)
class RunSpec:
    run_id: str
    label: str  # the fault label; "rush" for rush-short runs (normal + overload)
    load: str  # low | steady | peak | rush
    method: str  # switch | deploy | rush


class StopCollecting(Exception):
    """Low memory or Ctrl-C: clean up, keep what is written, resume later."""


# --- the plan ---------------------------------------------------------------------------


def plan(part: int, machine: str, runs_per_fault: int = 12, rush_runs: int = 6) -> list[RunSpec]:
    """This part's runs, in a fixed shuffled order (same order on every resume)."""
    if part not in (1, 2):
        raise ValueError("part is 1 or 2")
    n = runs_per_fault // 2  # per part
    k = rush_runs // 2
    specs: list[tuple[str, str, str]] = [("rush", "rush", "rush")] * k
    # Load levels rotate by part, so an odd count still covers each level evenly overall.
    levels = [LOADS[(i + part - 1) % 3] for i in range(n)]
    levels.sort(key=LOADS.index)
    # memory leak: about a third arrive as a release (the demo's leaky release), so the
    # model sees a leak right after a deploy and does not call it a bad release.
    n_deploy = round(n / 3)
    second_of_level = [i for i in range(n) if i > 0 and levels[i] == levels[i - 1]] or list(range(n))
    rot = (part - 1) % len(second_of_level)
    leak_deploys = set((second_of_level[rot:] + second_of_level[:rot])[:n_deploy])
    for label, switch in FAULTS.items():
        for i, level in enumerate(levels):
            deploy = switch is None or (label == "memory_leak" and i in leak_deploys)
            specs.append((label, level, "deploy" if deploy else "switch"))
    random.Random(part).shuffle(specs)
    return [RunSpec(f"{machine}-p{part}-{i:02d}-{label}-{load}", label, load, method)
            for i, (label, load, method) in enumerate(specs, 1)]


def only(specs: list[RunSpec], numbers: set[int] | None) -> list[RunSpec]:
    """Keep the runs with these plan numbers (1-based); the run_ids do not change."""
    if not numbers:
        return specs
    if bad := sorted(n for n in numbers if not 1 <= n <= len(specs)):
        raise ValueError(f"no run number {bad} in a plan of {len(specs)}")
    return [s for i, s in enumerate(specs, 1) if i in numbers]


def estimate_s(specs: Iterable[RunSpec], t: Timing, rush_s: float = 300.0, deploy_extra_s: float = 90.0) -> float:
    total = 0.0
    for s in specs:
        if s.method == "rush":
            total += t.reset_s + rush_s
        else:
            total += t.fault_run_s + (deploy_extra_s if s.method == "deploy" else 0)
    return total


# --- labelling ------------------------------------------------------------------------------


def rush_label(t: float, stages: list[dict], settle_s: float) -> str | None:
    """Label of a rush-short window `t` seconds after the run started, or None
    (ramp, settling, or outside the run)."""
    for st in stages:
        if st["start_s"] <= t < st["end_s"]:
            if st["label"] not in ("normal", "overload"):
                return None
            return st["label"] if t >= st["start_s"] + settle_s else None
    return None


_K6_MSG = re.compile(r'msg="((?:[^"\\]|\\.)*)"')


def parse_rush_start(line: str) -> dict | None:
    """The `rush-short-start` JSON from a k6 console line (logfmt with an escaped
    msg="...", or the plain JSON k6 prints on a terminal)."""
    if "rush-short-start" not in line:
        return None
    m = _K6_MSG.search(line)
    text = m.group(1).encode().decode("unicode_escape") if m else line[line.find("{"): line.rfind("}") + 1]
    try:
        info = json.loads(text)
    except ValueError:
        return None
    return info if info.get("event") == "rush-short-start" else None


# --- rows -----------------------------------------------------------------------------------


class Rows:
    """The CSV: one finished run appended at a time; done runs are skipped on resume."""

    def __init__(self, path: Path):
        self.path = path

    def done(self) -> set[str]:
        if not self.path.exists():
            return set()
        with open(self.path, newline="") as f:
            return {r["run_id"] for r in csv.DictReader(f)}

    def append(self, rows: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists() or self.path.stat().st_size == 0
        with open(self.path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS)
            if new:
                w.writeheader()
            w.writerows(rows)
            f.flush()
            os.fsync(f.fileno())


def row(spec: RunSpec, machine: str, part: int, label: str, t_s: float, f: Any) -> dict:
    out = {"machine": machine, "part": part, "run_id": spec.run_id, "label": label, "load": spec.load,
           "method": spec.method, "t_s": round(t_s, 1),
           "time": datetime.fromtimestamp(f.ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "cpu_max": f.cpu_max, "youngest_pod_age_s": f.youngest_pod_age_s, "pods": f.pods}
    out.update(dict(zip(FEATURES, f.vector(), strict=True)))
    return out


# --- the runner -------------------------------------------------------------------------------


class Runner:
    def __init__(self, ops: Any, rows: Rows, machine: str, part: int, timing: Timing | None = None,
                 rps: dict[str, float] | None = None, tags: dict[str, str] | None = None,
                 log: Callable[[str], None] = print):
        self.ops, self.rows, self.machine, self.part = ops, rows, machine, part
        self.t = timing or Timing()
        self.rps = rps or {"low": 4, "steady": 8, "peak": 120}
        self.tags = tags or {}
        self.log = log
        self.skipped_windows = 0

    def run_all(self, specs: list[RunSpec]) -> int:
        done = self.rows.done()
        todo = [s for s in specs if s.run_id not in done]
        self.log(f"{len(specs) - len(todo)} of {len(specs)} runs already in {self.rows.path}; {len(todo)} to go")
        self.ops.prepare()
        for n, spec in enumerate(todo, 1):
            self.ops.check()
            self.log(f"[{n}/{len(todo)}] {spec.run_id}")
            rows = self.run_rush(spec) if spec.method == "rush" else self.run_fault(spec)
            self.rows.append(rows)
            labels = sorted({r["label"] for r in rows})
            self.log(f"    {len(rows)} rows ({', '.join(labels) or 'none'})")
        return len(todo)

    def _window(self, builder: FeatureBuilder, keep: bool) -> Any | None:
        f = builder.build(self.ops.sample())
        if keep and f.missing:
            self.skipped_windows += 1
            self.log(f"    window skipped, missing: {', '.join(f.missing)}")
            return None
        return f

    def run_fault(self, spec: RunSpec) -> list[dict]:
        t, ops = self.t, self.ops
        switch = FAULTS[spec.label]
        builder = FeatureBuilder()
        rows: list[dict] = []
        start = ops.now()
        # The load runs through the reset too. Its duration is only an upper bound:
        # stop_load() ends it when the run ends. On a slow VM the reset and the fault
        # switch alone took 76 s (kubectl exec into 6 pods), so a tight duration
        # ended k6 mid-run and the last windows were labelled with a dying load.
        load = ops.start_load(self.rps[spec.load], t.fault_run_s + LOAD_SLACK_S
                              + (DEPLOY_BUDGET_S if spec.method == "deploy" else 0))
        prev_revision = None
        try:
            ops.reset()
            ops.sleep_until(start + t.reset_s)
            if spec.method == "deploy":
                prev_revision = ops.deploy(self.tags[spec.label])  # waits for the rollout
            else:
                ops.fault(switch, True)
            inject = ops.now()
            # Sample through the warm-up too, so restart history matches the live guardian.
            n_warmup = int(t.warmup_s // t.window_s)
            for i in range(n_warmup + t.windows):
                ops.sleep_until(inject + i * t.window_s)
                keep = i >= n_warmup
                f = self._window(builder, keep)
                if keep and f is not None:
                    rows.append(row(spec, self.machine, self.part, spec.label, f.ts - inject, f))
        finally:
            if prev_revision is not None:
                ops.rollback(prev_revision)
            elif switch is not None:
                ops.fault(switch, False)
            ops.stop_load(load)
        return rows

    def run_rush(self, spec: RunSpec) -> list[dict]:
        ops = self.ops
        builder = FeatureBuilder()
        rows: list[dict] = []
        ops.reset()
        ops.sleep(self.t.reset_s)
        handle, info = ops.start_rush(self.rps["steady"], self.rps["peak"])
        try:
            epoch, stages = float(info["epoch"]), info["stages"]
            end = epoch + max(s["end_s"] for s in stages)
            i = 0
            while (target := epoch + i * self.t.window_s) < end:
                ops.sleep_until(target)
                t_s = target - epoch
                label = rush_label(t_s, stages, self.t.settle_s)
                f = self._window(builder, label is not None)
                if label is not None and f is not None:
                    rows.append(row(spec, self.machine, self.part, label, f.ts - epoch, f))
                i += 1
        finally:
            ops.stop_load(handle)
        return rows


# --- the cluster ------------------------------------------------------------------------------


class LiveOps:
    """kubectl, helm, make and the guardian's collector against the real cluster."""

    def __init__(self, prom_url: str, min_mem_mb: int, log_dir: Path, log: Callable[[str], None] = print):
        from guardian.collector import Collector, Config

        self.collector = Collector(dataclasses.replace(Config.from_env(), prom_url=prom_url))
        self.min_mem_mb = min_mem_mb
        self.log_dir = log_dir
        self.log = log
        self.stop_requested = threading.Event()

    # time
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        self.sleep_until(time.time() + seconds)

    def sleep_until(self, t: float) -> None:
        while (left := t - time.time()) > 0:
            self.check()
            time.sleep(min(1.0, left))

    def check(self) -> None:
        if self.stop_requested.is_set():
            raise StopCollecting("stopped (Ctrl-C)")
        avail = mem_available_mb()
        if avail is not None and avail < self.min_mem_mb:
            raise StopCollecting(f"only {avail} MB of memory free (< {self.min_mem_mb})")

    # commands
    def _run(self, argv: list[str], timeout: float = 120) -> str:
        r = subprocess.run(argv, capture_output=True, text=True, cwd=REPO, timeout=timeout)
        if r.returncode:
            raise RuntimeError(f"{' '.join(argv[:4])}: {(r.stderr or r.stdout).strip()[-300:]}")
        return r.stdout

    def prepare(self) -> None:
        """The guardian in dry-run, or it would fix the faults being recorded."""
        self._run(["kubectl", "-n", "guardian", "patch", "configmap", "guardian-control", "--type", "merge",
                   "-p", '{"data":{"dry_run":"true"}}'])
        self.log("guardian: dry-run on (it stays on after collecting)")

    def reset(self) -> None:
        fault = str(REPO / "demo" / "fault.sh")
        self._run([fault, "all", "off"])
        self._run([fault, "cache", "off"])
        self._run([fault, "slots", "5"])
        self._run(["kubectl", "-n", "booking", "patch", "hpa", "booking-api", "--type", "merge",
                   "-p", '{"spec":{"minReplicas":2}}'])

    def fault(self, switch: str, on: bool) -> None:
        self._run([str(REPO / "demo" / "fault.sh"), switch, "on" if on else "off", "all"])

    def deploy(self, tag: str) -> int:
        hist = json.loads(self._run(["helm", "history", "booking", "-n", "booking", "--max", "20", "-o", "json"]))
        current = max(r["revision"] for r in hist if r["status"] == "deployed")
        try:
            self._run(["helm", "upgrade", "booking", str(REPO / "helm" / "booking"), "-n", "booking",
                       "--reuse-values", "--set-string", f"image.tag={tag}",
                       "--set-string", f"deploy.at={int(time.time())}", "--set-string", "deploy.by=collector",
                       "--wait", "--timeout", HELM_TIMEOUT], timeout=HELM_TIMEOUT_S + 60)
        except (RuntimeError, subprocess.TimeoutExpired):
            # A failed or timed-out upgrade can still have replaced the pods: never
            # leave the demo image deployed (run_fault's cleanup has no revision yet).
            self.log(f"    helm upgrade to {tag} failed: rolling back to revision {current}")
            self.rollback(current)
            raise
        return current

    def rollback(self, revision: int) -> None:
        self._run(["helm", "rollback", "booking", str(revision), "-n", "booking", "--wait",
                   "--timeout", HELM_TIMEOUT], timeout=HELM_TIMEOUT_S + 60)

    def sample(self) -> Any:
        return self.collector.sample()

    # load
    def _make(self, target: str, env: dict[str, object], name: str) -> subprocess.Popen:
        log = open(self.log_dir / f"k6-{name}.log", "a")
        argv = ["make", "-C", str(REPO), "--no-print-directory", target, *(f"{k}={v}" for k, v in env.items())]
        return subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

    def start_load(self, rps: float, seconds: float) -> subprocess.Popen:
        return self._make("load-steady", {"STEADY_RPS": rps, "STEADY_DURATION": f"{int(seconds)}s"}, "steady")

    def start_rush(self, steady_rps: float, peak_rps: float) -> tuple[subprocess.Popen, dict]:
        log_path = self.log_dir / "k6-rush-short.log"
        start = log_path.stat().st_size if log_path.exists() else 0
        p = self._make("load-rush-short", {"STEADY_RPS": steady_rps, "RUSH_PEAK_RPS": peak_rps}, "rush-short")
        deadline = time.time() + 120  # k6 image start + requireUp
        while time.time() < deadline:
            self.check()
            with open(log_path) as f:
                f.seek(start)
                for line in f:
                    if (info := parse_rush_start(line)) is not None:
                        return p, info
            if p.poll() is not None:
                break
            time.sleep(1)
        self.stop_load(p)
        raise RuntimeError(f"rush-short.js did not start (see {log_path})")

    def stop_load(self, p: subprocess.Popen) -> None:
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)  # make, sh and the k6 container
                p.wait(timeout=20)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def mem_available_mb() -> int | None:
    try:
        with open("/proc/meminfo") as f:
            return next(int(line.split()[1]) // 1024 for line in f if line.startswith("MemAvailable:"))
    except (OSError, StopIteration):
        return None


def default_prom_url() -> str:
    if url := os.environ.get("GUARDIAN_PROM_URL"):
        return url
    ip = subprocess.run(["kubectl", "get", "nodes", "-o",
                         'jsonpath={.items[0].status.addresses[?(@.type=="InternalIP")].address}'],
                        capture_output=True, text=True).stdout.strip()
    return f"http://{ip}:30090"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Collect labelled feature windows for the ML classifier.")
    p.add_argument("--part", type=int, choices=(1, 2), required=True, help="which half of the plan (one per laptop)")
    p.add_argument("--machine", default=socket.gethostname().split(".")[0], help="prefix of every run_id")
    p.add_argument("--out", type=Path, help="CSV (default ml/data/<machine>-part<N>.csv)")
    p.add_argument("--leak-tag", help="image tag built from the demo/leak branch")
    p.add_argument("--bad-tag", help="image tag built from the demo/bad-release branch")
    p.add_argument("--runs-per-fault", type=int, default=12, help="over both parts; the guide's fallback is 8")
    p.add_argument("--steady-rps", type=float, default=8)
    p.add_argument("--peak-rps", type=float, default=120)
    p.add_argument("--prom-url", help="default: $GUARDIAN_PROM_URL or the node's NodePort 30090")
    p.add_argument("--min-mem-mb", type=int, default=400)
    p.add_argument("--plan", action="store_true", help="print the plan and its duration, then exit")
    p.add_argument("--only", type=lambda v: {int(n) for n in v.split(",")},
                   help="run numbers to keep, e.g. 1,2,5 (the rest of the plan is skipped)")
    a = p.parse_args(argv)

    specs = only(plan(a.part, a.machine, a.runs_per_fault), a.only)
    out = a.out or REPO / "ml" / "data" / f"{a.machine}-part{a.part}.csv"
    if a.plan:
        for s in specs:
            print(f"{s.run_id:45} {s.method}")
        print(f"{len(specs)} runs, about {estimate_s(specs, Timing()) / 60:.0f} min")
        return 0
    if not (a.leak_tag and a.bad_tag):
        p.error("--leak-tag and --bad-tag are needed (images from the demo/leak and demo/bad-release branches)")

    log_dir = Path.home() / "aiops-collect-logs"
    log_dir.mkdir(exist_ok=True)

    def log(msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        print(line, flush=True)
        with open(log_dir / "collect.log", "a") as f:
            f.write(line + "\n")

    ops = LiveOps(a.prom_url or default_prom_url(), a.min_mem_mb, log_dir, log)
    signal.signal(signal.SIGINT, lambda *_: ops.stop_requested.set())
    runner = Runner(ops, Rows(out), a.machine, a.part,
                    rps={"low": max(1, a.steady_rps / 2), "steady": a.steady_rps, "peak": a.peak_rps},
                    tags={"memory_leak": a.leak_tag, "bad_release": a.bad_tag}, log=log)
    log(f"part {a.part}: {len(specs)} runs, about {estimate_s(specs, Timing()) / 60:.0f} min -> {out}")
    try:
        runner.run_all(specs)
    except StopCollecting as e:
        log(f"STOPPED: {e}. Finished runs are saved; run the same command again to resume.")
        return 1
    log(f"done: {out} ({runner.skipped_windows} windows skipped for missing features)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

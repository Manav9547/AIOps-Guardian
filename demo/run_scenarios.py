"""Run the guardian's demo scenarios end to end (commit 43).

    python3 demo/run_scenarios.py slow_db cpu_hog          # some
    python3 demo/run_scenarios.py                          # all six, ~60 min

Each scenario: reset the booking pods (faults off, cache off, 5 search slots,
HPA floor 2), put the guardian live, start k6, inject the fault, then wait for
the guardian's action in its decision log. At the end the guardian goes back
to dry-run. The expected result of each one is in docs/scenarios.md.

Needs: Minikube with booking, Prometheus and the guardian deployed; kubectl,
helm, make, docker (k6 image). Release scenarios deploy the images
<DOCKER_USER>/booking-api:<tag> given by --bad-tag / --leak-tag (built from
the demo/bad-release and demo/leak branches, see demo/README.md).

Logs go to ~/aiops-scenario-runs/<time>/: guardian.log (the full decision
log), timeline.txt (what was done when, and the guardian's actions), k6 output.

Memory guard: a scenario needs Minikube plus k6 on the host. If the host's
available memory falls below --min-mem-mb, the run stops the load, switches
the faults off, pauses the guardian and exits, instead of freezing the VM.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FAULT = str(REPO / "demo" / "fault.sh")


class Run:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.dir = Path.home() / "aiops-scenario-runs" / time.strftime("%Y%m%d-%H%M%S")
        self.dir.mkdir(parents=True)
        self.timeline = open(self.dir / "timeline.txt", "a", buffering=1)
        self.make = ["make", "-C", str(REPO), "--no-print-directory", f"DOCKER_USER={args.docker_user}"]
        self.loads: list[subprocess.Popen] = []
        self.low_memory = threading.Event()

    # --- plumbing --------------------------------------------------------------------

    def mark(self, *parts: object) -> None:
        line = f"{time.strftime('%H:%M:%S')} {' '.join(str(p) for p in parts)}"
        print(line, flush=True)
        self.timeline.write(line + "\n")

    def sh(self, cmd: list[str] | str, check: bool = True) -> str:
        r = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True, cwd=REPO)
        if check and r.returncode:
            raise RuntimeError(f"{cmd}: {(r.stderr or r.stdout).strip()[-300:]}")
        return r.stdout

    def kubectl(self, *args: str, check: bool = True) -> str:
        return self.sh(["kubectl", *args], check=check)

    def control(self, *, dry_run: bool, paused: bool = False) -> None:
        body = json.dumps({"data": {"paused": str(paused).lower(), "dry_run": str(dry_run).lower()}})
        self.kubectl("-n", "guardian", "patch", "configmap", "guardian-control", "--type", "merge", "-p", body)
        self.mark(f"guardian: paused={paused} dry_run={dry_run}")

    def reset(self) -> None:
        self.sh([FAULT, "all", "off"])
        self.sh([FAULT, "cache", "off"])
        self.sh([FAULT, "slots", "5"])
        self.kubectl("-n", "booking", "patch", "hpa", "booking-api", "--type", "merge",
                     "-p", '{"spec":{"minReplicas":2}}')
        self.mark("reset: faults off, cache off, 5 search slots, HPA floor 2")

    def load(self, target: str, **env: object) -> subprocess.Popen:
        self.mark("load:", target, " ".join(f"{k}={v}" for k, v in env.items()))
        p = subprocess.Popen([*self.make, target, *(f"{k}={v}" for k, v in env.items())],
                             stdout=open(self.dir / f"k6-{target}.log", "a"), stderr=subprocess.STDOUT)
        self.loads.append(p)
        return p

    def wait_load(self, p: subprocess.Popen) -> None:
        while p.poll() is None:
            self.check_memory()
            time.sleep(5)
        self.mark("load finished")

    def sleep(self, seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            self.check_memory()
            time.sleep(min(5, max(0, end - time.time())))

    def check_memory(self) -> None:
        if self.low_memory.is_set():
            raise MemoryError(f"host memory below {self.args.min_mem_mb} MB")

    def watch_memory(self) -> None:
        while True:
            with open("/proc/meminfo") as f:
                avail = next(int(line.split()[1]) // 1024 for line in f if line.startswith("MemAvailable:"))
            if avail < self.args.min_mem_mb:
                self.low_memory.set()
                return
            time.sleep(2)

    def events(self, since: str) -> list[dict]:
        out = []
        for line in open(self.dir / "guardian.log"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("time", "") >= since:
                out.append(e)
        return out

    def wait_action(self, label: str, timeout: float, since: str) -> dict | None:
        t0 = time.time()
        while time.time() - t0 < timeout:
            for e in self.events(since):
                if e.get("event") == "action" and e.get("diagnosis") == label:
                    self.mark(f"ACTION {time.time() - t0:.0f} s after the fault:", e["message"][:220])
                    return e
            self.sleep(5)
        self.mark(f"NO {label} action within {timeout:.0f} s")
        return None

    def since_deploy(self) -> float:
        at = self.kubectl("-n", "booking", "get", "deploy", "booking-api", "-o",
                          "jsonpath={.spec.template.metadata.annotations.aiops/deployed-at}")
        return time.time() - int(at)

    # --- scenarios --------------------------------------------------------------------

    def slow_db(self) -> None:
        self.reset()
        k6 = self.load("load-steady", STEADY_RPS=8, STEADY_DURATION="5m")
        self.sleep(70)
        since = utc()
        self.sh([FAULT, "slow_db", "on", "all"])
        self.mark("fault: slow_db on, every pod")
        self.wait_action("slow_dependency", 180, since)
        self.sleep(90)  # cache mode should bring p95 back while the fault is still on
        self.sh([FAULT, "slow_db", "off", "all"])
        self.wait_load(k6)

    def leak_under_load(self) -> None:
        self.wait_deploy_age(660)  # an older deploy: the action is a restart, not a rollback
        self.reset()
        k6 = self.load("load-steady", STEADY_RPS=13, STEADY_DURATION="7m")  # 1.6 x baseline
        self.sleep(60)
        since = utc()
        self.sh([FAULT, "memory_leak", "on", "all"])
        self.mark("fault: memory_leak on, every pod, 13 req/s")
        self.wait_action("memory_leak", 300, since)
        self.sleep(90)  # the restarted pods do not leak
        self.wait_load(k6)

    def cpu_hog(self) -> None:
        self.wait_deploy_age(660)
        self.reset()
        k6 = self.load("load-steady", STEADY_RPS=8, STEADY_DURATION="5m")
        self.sleep(60)
        since = utc()
        self.sh([FAULT, "cpu_hog", "on", "one"])
        self.mark("fault: cpu_hog on, one pod")
        self.wait_action("cpu_hog", 180, since)
        self.sleep(60)
        self.sh([FAULT, "cpu_hog", "off", "all"], check=False)
        self.wait_load(k6)

    def release(self, tag: str, label: str, timeout: float) -> None:
        self.reset()
        k6 = self.load("load-steady", STEADY_RPS=8, STEADY_DURATION=f"{int(timeout // 60) + 4}m")
        self.sleep(45)
        since = utc()
        self.mark(f"deploy {tag} (deploy.by=jenkins, as the pipeline would)")
        self.sh([*self.make, "deploy-booking", f"TAG={tag}", "DEPLOY_BY=jenkins"])
        self.mark(f"deployed {tag}")
        if self.wait_action(label, timeout, since):
            self.sleep(30)
            self.mark("booking image now:", self.kubectl("-n", "booking", "get", "deploy", "booking-api", "-o",
                                                          "jsonpath={.spec.template.spec.containers[0].image}"))
            self.mark("HPA floor now:", self.kubectl("-n", "booking", "get", "hpa", "booking-api", "-o",
                                                     "jsonpath={.spec.minReplicas}"))
            blocked = self.kubectl("-n", "booking", "get", "configmap", "blocked-versions", "-o",
                                   "jsonpath={.data}", check=False)
            self.mark("blocked-versions:", blocked[:300] or "(none)")
        self.wait_load(k6)

    def leaky_release(self) -> None:
        # New pods warm up for ~2 min, so the leak rule waits until they are 5 min
        # old: expect the rollback ~5.5 min after the deploy.
        self.wait_lockout()  # inside a rollback lockout the guardian restarts instead
        self.release(self.args.leak_tag, "memory_leak", 540)

    def bad_release(self) -> None:
        self.wait_lockout()
        self.release(self.args.bad_tag, "bad_release", 240)

    def overload(self) -> None:
        self.reset()
        since = utc()
        self.wait_load(self.load("load-rush"))
        for e in self.events(since):
            if e.get("event") in ("action", "skipped"):
                self.mark(f"{e['event']}: {e['message'][:200]}")

    def wait_deploy_age(self, seconds: float) -> None:
        while (age := self.since_deploy()) < seconds:
            self.mark(f"waiting: last deploy {age:.0f} s ago, the scenario needs > {seconds:.0f} s")
            self.sleep(min(60, seconds - age + 1))

    def wait_lockout(self) -> None:
        # The guardian's 10 min rollback lockout is in its memory: read it from its log.
        for e in reversed(self.events("")):
            if e.get("event") == "action" and e.get("rolled_back"):
                done = iso_to_epoch(e["time"]) + 600 + 20
                while (left := done - time.time()) > 0:
                    self.mark(f"waiting: rollback lockout, {left:.0f} s left")
                    self.sleep(min(60, left))
                return

    # --- main -----------------------------------------------------------------------------

    def run(self, names: list[str]) -> int:
        log = subprocess.Popen(["kubectl", "-n", "guardian", "logs", "-f", "deploy/guardian", "--since=1s"],
                               stdout=open(self.dir / "guardian.log", "a"), stderr=subprocess.DEVNULL)
        threading.Thread(target=self.watch_memory, daemon=True).start()
        self.mark("logs:", self.dir)
        rc = 0
        try:
            self.control(dry_run=False)
            for name in names:
                self.mark(f"### {name}")
                getattr(self, name)()
                self.mark(f"### end {name}")
        except MemoryError as e:
            self.mark(f"STOPPED: {e}")
            rc = 1
        except Exception as e:  # leave the cluster safe whatever happened
            self.mark(f"FAILED: {e}")
            rc = 1
        finally:
            for p in self.loads:
                if p.poll() is None:
                    p.terminate()
            self.sh("docker ps -q --filter ancestor=grafana/k6:0.54.0 | xargs -r docker stop", check=False)
            try:
                self.reset()
            except Exception as e:
                self.mark(f"reset failed: {e}")
            self.control(dry_run=True, paused=rc != 0)
            log.terminate()
            self.mark("done; guardian back in dry-run" + (" and paused" if rc else ""))
        return rc


def utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())


def iso_to_epoch(ts: str) -> float:
    return calendar.timegm(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S"))


SCENARIOS = ["slow_db", "leak_under_load", "cpu_hog", "leaky_release", "overload", "bad_release"]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("scenarios", nargs="*", choices=SCENARIOS, default=SCENARIOS)
    p.add_argument("--docker-user", default=os.environ.get("DOCKER_USER", "changeme"))
    p.add_argument("--bad-tag", default="demo-bad-release")
    p.add_argument("--leak-tag", default="demo-leak")
    p.add_argument("--min-mem-mb", type=int, default=400)
    args = p.parse_args()
    return Run(args).run(args.scenarios or SCENARIOS)


if __name__ == "__main__":
    sys.exit(main())

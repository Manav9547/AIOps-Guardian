"""Remediation actions (commit 36): what the guardian does about a diagnosis.

    label             action (guide, "Starting thresholds")
    bad_release       helm rollback booking to the last good revision
    memory_leak       rolling restart; roll back instead if deployed < 600 s ago
    cpu_hog           roll back if deployed < 600 s ago, else rolling restart
    slow_dependency   cache mode on for /search (no scaling)
    overload          raise the HPA floor; shrink search slots if the HPA is at max
    normal            nothing

`apply(label, dry_run=...)` never raises: the result says what was done (or,
in dry-run, what would have been done), so a failed action cannot stop the
control loop (commit 38). Dry-run only reads: it lists the pods, reads the HPA
and the Helm history, and runs `helm rollback --dry-run`, but changes nothing.

Search slots and cache mode live in each pod's memory, so they are set on every
booking-api pod through its /admin API (pod IP, port 8000), with the admin
token Vault Agent writes to /vault/secrets/admin (commit 37). A pod that starts
later begins with the chart's defaults.

A rollback restores the old revision's HPA floor (and its aiops/deployed-at
stamp), so `rollback()` re-applies the floor that was live before it.

After a real rollback the image tag it rolled back from is added to the
booking/blocked-versions ConfigMap (commit 40), one key per tag, so the
pipeline can refuse to deploy it again (commit 41). The guardian creates that
ConfigMap itself: it is not part of the booking release, so a `helm rollback`
can never roll the list back.

Try it against the cluster (dry-run unless --apply):

    python -m guardian.actions state
    python -m guardian.actions overload            # what would be done
    python -m guardian.actions cache-on --apply
    python -m guardian.actions blocked             # tags the pipeline must not deploy
    python -m guardian.actions unblock <tag> --apply
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

LABELS = ("bad_release", "memory_leak", "cpu_hog", "slow_dependency", "overload", "normal")
RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"  # what `kubectl rollout restart` sets
GOOD_STATUSES = ("deployed", "superseded")  # Helm revisions that ran successfully
# Tags that name no single build: blocking one would stop every later deploy.
NEVER_BLOCK = frozenset({"latest", "dev", ""})


@dataclass(frozen=True)
class Config:
    namespace: str = "booking"
    release: str = "booking"
    deployment: str = "booking-api"
    hpa: str = "booking-api"
    pod_selector: str = "app.kubernetes.io/name=booking-api"
    admin_port: int = 8000
    admin_timeout_s: float = 3.0
    secrets_dir: str = "/vault/secrets"  # Vault Agent writes admin = {"token": "..."}
    floor_step: int = 2  # overload: floor = max(floor, running pods) + step, capped at max
    min_search_slots: int = 2  # shrinking halves the slots, never below this
    rollback_window_s: float = 600.0  # leak / CPU hog this soon after a deploy: roll back
    helm: str = "helm"
    helm_timeout: str = "3m"  # also the restart's wait for the rollout
    rollout_poll_s: float = 5.0
    blocked_configmap: str = "blocked-versions"  # in `namespace` (commit 40)

    @classmethod
    def from_env(cls) -> Config:
        env = os.environ.get
        d = cls()
        return cls(
            namespace=env("GUARDIAN_NAMESPACE", d.namespace),
            release=env("GUARDIAN_RELEASE", d.release),
            deployment=env("GUARDIAN_DEPLOYMENT", d.deployment),
            hpa=env("GUARDIAN_HPA", d.hpa),
            pod_selector=env("GUARDIAN_POD_SELECTOR", d.pod_selector),
            admin_port=int(env("GUARDIAN_ADMIN_PORT", str(d.admin_port))),
            admin_timeout_s=float(env("GUARDIAN_ADMIN_TIMEOUT", str(d.admin_timeout_s))),
            secrets_dir=env("VAULT_SECRETS_DIR", d.secrets_dir),
            floor_step=int(env("GUARDIAN_FLOOR_STEP", str(d.floor_step))),
            min_search_slots=int(env("GUARDIAN_MIN_SEARCH_SLOTS", str(d.min_search_slots))),
            rollback_window_s=float(env("GUARDIAN_ROLLBACK_WINDOW", str(d.rollback_window_s))),
            helm=env("GUARDIAN_HELM", d.helm),
            helm_timeout=env("GUARDIAN_HELM_TIMEOUT", d.helm_timeout),
            blocked_configmap=env("GUARDIAN_BLOCKED_CONFIGMAP", d.blocked_configmap),
        )


@dataclass
class Result:
    """One action, for the decision log (commit 38) and the loop's cooldowns."""

    label: str
    action: str  # rollback | restart | raise_floor | shrink_slots | cache_on | ... | none
    dry_run: bool
    ok: bool
    detail: str
    rolled_back: bool = False  # a real rollback was attempted: start the 10 min lockout (even if helm failed)
    bad_tag: str | None = None  # image tag rolled back from (blocked-versions, commit 40)
    blocked: bool = False  # bad_tag was added to the blocked-versions ConfigMap
    good_tag: str | None = None
    revision_from: int | None = None
    revision_to: int | None = None
    floor: int | None = None  # HPA floor after the action
    pods: dict[str, str] = field(default_factory=dict)  # per-pod outcome of /admin calls
    steps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ActionError(RuntimeError):
    pass


@dataclass(frozen=True)
class Hpa:
    floor: int
    max: int
    current: int


# --- the pods' /admin API ---------------------------------------------------------


def _read_token(secrets_dir: str) -> str:
    """Admin token: Vault Agent file first, then GUARDIAN_ADMIN_TOKEN (local runs)."""
    path = Path(secrets_dir) / "admin"
    try:
        return str(json.loads(path.read_text()).get("token") or "")
    except FileNotFoundError:
        return os.environ.get("GUARDIAN_ADMIN_TOKEN", "")
    except (ValueError, AttributeError) as e:
        raise ActionError(f"{path} is not a JSON object with a token") from e


class Admin:
    """JSON calls to one pod's /admin API (standard library only)."""

    def __init__(self, token: Callable[[], str], timeout_s: float = 3.0):
        self.token = token
        self.timeout_s = timeout_s

    def call(self, base_url: str, method: str, path: str, body: dict | None = None) -> dict:
        token = self.token()
        if not token:
            raise ActionError("no admin token (/vault/secrets/admin or GUARDIAN_ADMIN_TOKEN)")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"{base_url}{path}",
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            raise ActionError(f"HTTP {e.code} from {path}") from e
        except (OSError, ValueError) as e:
            raise ActionError(f"{path}: {e}") from e


# --- Kubernetes and Helm ----------------------------------------------------------


def _kube_clients() -> tuple[Any, Any, Any]:
    # Imported here so the tests need no kubernetes package (as in collector.py).
    from kubernetes import client, config

    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return client.CoreV1Api(), client.AppsV1Api(), client.AutoscalingV2Api()


def _run(argv: Sequence[str], timeout_s: float) -> tuple[int, str, str]:
    try:
        p = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout_s:.0f}s"
    except OSError as e:  # helm missing
        return 127, "", str(e)
    return p.returncode, p.stdout, p.stderr


def _duration_s(value: str) -> float:
    """'3m' / '90s' / '1h' -> seconds (Helm's --timeout format, simple cases)."""
    units = {"s": 1, "m": 60, "h": 3600}
    if value and value[-1] in units:
        return float(value[:-1]) * units[value[-1]]
    return float(value)


def _rollout_status(d: Any) -> str | None:
    """None once a Deployment's rollout is done, the way `kubectl rollout status`
    decides it; otherwise what it is waiting for."""
    want = d.spec.replicas if d.spec.replicas is not None else 1
    s = d.status
    if (s.observed_generation or 0) < (d.metadata.generation or 0):
        return "waiting for the controller to see the restart"
    updated, total, available = s.updated_replicas or 0, s.replicas or 0, s.available_replicas or 0
    if updated < want:
        return f"{updated} of {want} pods updated"
    if total > updated:
        return f"{total - updated} old pods still terminating"
    if available < updated:
        return f"{available} of {updated} updated pods available"
    return None


class Actions:
    def __init__(
        self,
        cfg: Config | None = None,
        core: Any = None,
        apps: Any = None,
        autoscaling: Any = None,
        admin: Admin | None = None,
        targets: Callable[[], dict[str, str]] | None = None,
        run: Callable[[Sequence[str], float], tuple[int, str, str]] = _run,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.cfg = cfg or Config.from_env()
        self.sleep = sleep
        self._clients = (core, apps, autoscaling) if core is not None else None
        self.admin = admin or Admin(lambda: _read_token(self.cfg.secrets_dir), self.cfg.admin_timeout_s)
        self._targets = targets
        self.run = run
        self.clock = clock

    # Created on first use, like the collector: a missing kubeconfig becomes a
    # failed action, not a crash at start-up.
    def _k(self) -> tuple[Any, Any, Any]:
        if self._clients is None:
            self._clients = _kube_clients()
        return self._clients

    # --- reads ---------------------------------------------------------------

    def hpa(self) -> Hpa:
        h = self._k()[2].read_namespaced_horizontal_pod_autoscaler(self.cfg.hpa, self.cfg.namespace)
        floor = h.spec.min_replicas or 1
        return Hpa(floor=floor, max=h.spec.max_replicas, current=(h.status.current_replicas or 0) if h.status else 0)

    def targets(self) -> dict[str, str]:
        """{pod name: base URL of its /admin API} for running booking-api pods."""
        if self._targets is not None:
            return self._targets()
        pods = self._k()[0].list_namespaced_pod(self.cfg.namespace, label_selector=self.cfg.pod_selector)
        out = {}
        for p in pods.items:
            if p.metadata.deletion_timestamp is None and p.status and p.status.phase == "Running" and p.status.pod_ip:
                out[p.metadata.name] = f"http://{p.status.pod_ip}:{self.cfg.admin_port}"
        return out

    def search_state(self) -> dict[str, dict]:
        """GET /admin/state of every pod: {pod: state["search"]}. Unreadable pods are left out."""
        out = {}
        for pod, url in self.targets().items():
            try:
                out[pod] = self.admin.call(url, "GET", "/admin/state")["search"]
            except ActionError as e:
                log.warning("state of %s: %s", pod, e)
        return out

    def history(self) -> list[dict]:
        rc, out, err = self.run(
            [self.cfg.helm, "history", self.cfg.release, "-n", self.cfg.namespace, "--max", "20", "-o", "json"], 30
        )
        if rc != 0:
            raise ActionError(f"helm history: {err.strip() or rc}")
        return json.loads(out)

    def image_tag(self, revision: int) -> str | None:
        rc, out, err = self.run(
            [self.cfg.helm, "get", "values", self.cfg.release, "-n", self.cfg.namespace,
             "--revision", str(revision), "--all", "-o", "json"],
            30,
        )
        if rc != 0:
            raise ActionError(f"helm get values --revision {revision}: {err.strip() or rc}")
        return ((json.loads(out) or {}).get("image") or {}).get("tag")

    def rollback_target(self) -> tuple[int, str | None, int, str | None]:
        """(current revision, its tag, target revision, its tag).

        The target is the newest earlier revision that ran successfully with a
        different image: rolling back to the same image would not fix a bad
        release, and a failed revision may never have run.
        """
        revs = sorted(self.history(), key=lambda r: r["revision"])
        if not revs:
            raise ActionError(f"no revisions of release {self.cfg.release}")
        # A failed rollback leaves no "deployed" revision (Helm marks the previous
        # one superseded first): then the newest record is what is running.
        current = next((r for r in reversed(revs) if r["status"] == "deployed"), revs[-1])
        cur_tag = self.image_tag(current["revision"])
        for r in reversed(revs):
            if r["revision"] < current["revision"] and r["status"] in GOOD_STATUSES:
                tag = self.image_tag(r["revision"])
                if tag != cur_tag:
                    return current["revision"], cur_tag, r["revision"], tag
        raise ActionError(f"no earlier good revision with an image other than {cur_tag}")

    # --- actions -------------------------------------------------------------

    def set_floor(self, floor: int, *, dry_run: bool, label: str = "manual") -> Result:
        h = self.hpa()
        floor = max(1, min(floor, h.max))
        if floor == h.floor:
            return Result(label, "set_floor", dry_run, True, f"floor already {floor}", floor=floor)
        if not dry_run:
            self._k()[2].patch_namespaced_horizontal_pod_autoscaler(
                self.cfg.hpa, self.cfg.namespace, {"spec": {"minReplicas": floor}}
            )
        verb = "would set" if dry_run else "set"
        return Result(label, "set_floor", dry_run, True, f"{verb} HPA floor {h.floor} -> {floor}", floor=floor)

    def raise_floor(self, *, dry_run: bool, label: str = "manual") -> Result:
        h = self.hpa()
        new = min(h.max, max(h.floor, h.current) + self.cfg.floor_step)
        if new <= h.floor:
            return Result(label, "raise_floor", dry_run, True, f"floor already at max {h.max}", floor=h.floor)
        r = self.set_floor(new, dry_run=dry_run, label=label)
        r.action = "raise_floor"
        return r

    def _each_pod(self, label: str, action: str, dry_run: bool, method: str, path: str, body: dict) -> Result:
        targets = self.targets()
        if not targets:
            return Result(label, action, dry_run, False, "no running booking-api pods")
        pods: dict[str, str] = {}
        for pod, url in sorted(targets.items()):
            if dry_run:
                pods[pod] = "would " + json.dumps(body)
                continue
            try:
                self.admin.call(url, method, path, body)
                pods[pod] = "ok"
            except ActionError as e:
                pods[pod] = f"failed: {e}"
        failed = [p for p, s in pods.items() if s.startswith("failed")]
        verb = "would call" if dry_run else "called"
        detail = f"{verb} {method} {path} {json.dumps(body)} on {len(pods)} pods"
        if failed:
            detail += f"; failed on {', '.join(failed)}"
        return Result(label, action, dry_run, not failed, detail, pods=pods)

    def cache_mode(self, enabled: bool, *, dry_run: bool, label: str = "manual") -> Result:
        action = "cache_on" if enabled else "cache_off"
        return self._each_pod(label, action, dry_run, "PUT", "/admin/cache-mode", {"enabled": enabled})

    def set_search_slots(self, slots: int, *, dry_run: bool, label: str = "manual") -> Result:
        return self._each_pod(label, "set_slots", dry_run, "PUT", "/admin/search-slots", {"slots": max(1, slots)})

    def shrink_slots(self, *, dry_run: bool, label: str = "manual") -> Result:
        """Halve every pod's search slots (never below min_search_slots): with the
        HPA at max, shedding searches with 429 keeps bookings fast."""
        state = self.search_state()
        if not state:
            return Result(label, "shrink_slots", dry_run, False, "could not read any pod's search slots")
        current = max(s["slots"] for s in state.values())
        new = max(self.cfg.min_search_slots, current // 2)
        if new >= current:
            return Result(label, "shrink_slots", dry_run, True, f"search slots already at minimum ({current})")
        r = self.set_search_slots(new, dry_run=dry_run, label=label)
        r.action = "shrink_slots"
        r.detail = f"search slots {current} -> {new}: {r.detail}"
        return r

    def restart(self, *, dry_run: bool, label: str = "manual") -> Result:
        """Rolling restart (what `kubectl rollout restart` does), then wait for it
        like `kubectl rollout status`, up to helm_timeout. It does not touch
        aiops/deployed-at: a restart is not a deploy.

        The wait matters (commit 43): on a busy node one pod takes ~40 s to come
        up (Vault init), so a rollout outlasts the 90 s cooldown. Without it the
        loop saw the faulty pod still running and restarted again, and again;
        each restart began a new rollout before the old one replaced that pod."""
        name = f"deployment/{self.cfg.deployment}"
        if dry_run:
            return Result(label, "restart", True, True, f"would restart {name} (rolling)")
        now = datetime.fromtimestamp(self.clock(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {"spec": {"template": {"metadata": {"annotations": {RESTARTED_AT: now}}}}}
        apps = self._k()[1]
        apps.patch_namespaced_deployment(self.cfg.deployment, self.cfg.namespace, body)
        timeout = _duration_s(self.cfg.helm_timeout)
        start = self.clock()
        while True:
            status = _rollout_status(apps.read_namespaced_deployment(self.cfg.deployment, self.cfg.namespace))
            waited = self.clock() - start
            if status is None:
                return Result(label, "restart", False, True, f"restarted {name} (rolling, done in {waited:.0f} s)")
            if waited >= timeout:
                return Result(label, "restart", False, False,
                              f"restarted {name} but the rollout is not done after {waited:.0f} s: {status}")
            self.sleep(self.cfg.rollout_poll_s)

    def rollback(self, *, dry_run: bool, label: str = "manual") -> Result:
        cur, cur_tag, target, tag = self.rollback_target()
        floor = self.hpa().floor
        res = Result(label, "rollback", dry_run, False, "", bad_tag=cur_tag, good_tag=tag,
                     revision_from=cur, revision_to=target, floor=floor)
        # --history-max 0: never prune old release records. Pruning deletes Helm's
        # release Secrets, and the guardian has no delete on secrets (commit 37);
        # the pipeline's next `helm upgrade` prunes to its default of 10.
        argv = [self.cfg.helm, "rollback", self.cfg.release, str(target), "-n", self.cfg.namespace,
                "--history-max", "0"]
        if dry_run:
            argv.append("--dry-run")
        else:
            argv += ["--wait", "--timeout", self.cfg.helm_timeout]
        rc, _, err = self.run(argv, _duration_s(self.cfg.helm_timeout) + 30)
        res.steps.append(f"helm rollback {target}: {'ok' if rc == 0 else err.strip() or rc}")
        what = f"revision {cur} ({cur_tag}) -> {target} ({tag})"
        if dry_run:
            if rc != 0:
                res.detail = f"helm rollback --dry-run {target} failed: {err.strip() or rc}"
            else:
                res.ok, res.detail = True, f"would roll back {what}, then re-apply floor {floor} and block {cur_tag}"
            return res

        # A real attempt counts as a rollback even when helm reports an error:
        # helm may fail after applying (e.g. while waiting for pods), so the loop
        # must start its 10 min lockout instead of trying again in 90 s.
        res.rolled_back = True
        # The old revision brings back its own minReplicas: keep the floor that was live.
        try:
            f = self.set_floor(floor, dry_run=False, label=label).detail
        except Exception as e:
            f = f"could not re-apply floor {floor}: {_short(e)}"
        res.steps.append(f)
        # Block the tag even when helm failed: the diagnosis says it is bad.
        try:
            b = self.block_tag(cur_tag, label=label, revision=cur, good_tag=tag)
            res.blocked = True
        except Exception as e:
            b = f"could not block {cur_tag}: {_short(e)}"
        res.steps.append(b)
        if rc != 0:
            res.detail = f"helm rollback {what} failed: {err.strip() or rc}; {f}; {b}"
            return res
        res.ok, res.detail = True, f"rolled back {what}; {f}; {b}"
        return res

    # --- blocked versions (commit 40) ------------------------------------------

    def block_tag(self, tag: str | None, *, label: str, revision: int | None = None,
                  good_tag: str | None = None) -> str:
        """Add `tag` to the blocked-versions ConfigMap (created on first use).
        One key per tag, so adding is a single patch and checking is one lookup."""
        if tag is None or tag in NEVER_BLOCK:
            raise ActionError(f"not blocking image tag {tag!r}: it names no single build")
        when = datetime.fromtimestamp(self.clock(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        entry = json.dumps({"blocked_at": when, "by": "guardian", "diagnosis": label,
                            "revision": revision, "rolled_back_to": good_tag}, sort_keys=True)
        core, name, ns = self._k()[0], self.cfg.blocked_configmap, self.cfg.namespace
        try:
            core.patch_namespaced_config_map(name, ns, {"data": {tag: entry}})
        except Exception as e:
            if getattr(e, "status", None) != 404:
                raise
            core.create_namespaced_config_map(ns, {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {
                    "name": name,
                    "labels": {"app.kubernetes.io/part-of": "aiops-guardian",
                               "app.kubernetes.io/managed-by": "guardian"},
                    "annotations": {"aiops/description": "Image tags the guardian rolled back. The pipeline "
                                    "refuses to deploy them (commit 41). Unblock: python -m guardian.actions "
                                    "unblock <tag> --apply"},
                },
                "data": {tag: entry},
            })
        return f"blocked {tag} in {ns}/{name}"

    def blocked_tags(self) -> dict[str, dict]:
        """{tag: entry} from the blocked-versions ConfigMap ({} if it does not exist)."""
        try:
            cm = self._k()[0].read_namespaced_config_map(self.cfg.blocked_configmap, self.cfg.namespace)
        except Exception as e:
            if getattr(e, "status", None) == 404:
                return {}
            raise
        out = {}
        for tag, raw in (cm.data or {}).items():
            try:
                out[tag] = json.loads(raw)
            except ValueError:
                out[tag] = {"raw": raw}  # added by hand
        return out

    def unblock(self, tag: str, *, dry_run: bool) -> Result:
        """Remove a tag (e.g. after a wrong diagnosis), so it can be deployed again."""
        if tag not in self.blocked_tags():
            return Result("manual", "unblock", dry_run, False, f"{tag} is not blocked")
        if not dry_run:
            # Strategic merge patch: a null value deletes the key.
            self._k()[0].patch_namespaced_config_map(
                self.cfg.blocked_configmap, self.cfg.namespace, {"data": {tag: None}})
        verb = "would unblock" if dry_run else "unblocked"
        return Result("manual", "unblock", dry_run, True, f"{verb} {tag}")

    # --- diagnosis -> action -------------------------------------------------

    def apply(self, label: str, *, dry_run: bool, since_deploy_s: float | None = None) -> Result:
        """The action for a diagnosis (table at the top). Never raises."""
        try:
            return self._apply(label, dry_run, since_deploy_s)
        except Exception as e:  # any failure is a failed action, not a crashed loop
            log.exception("action for %s failed", label)
            return Result(label, "error", dry_run, False, _short(e))

    def _apply(self, label: str, dry_run: bool, since_deploy_s: float | None) -> Result:
        recent = since_deploy_s is not None and since_deploy_s < self.cfg.rollback_window_s
        if label == "normal":
            return Result(label, "none", dry_run, True, "nothing to do")
        if label == "bad_release":
            return self.rollback(dry_run=dry_run, label=label)
        if label in ("memory_leak", "cpu_hog"):
            if recent:
                return self.rollback(dry_run=dry_run, label=label)
            return self.restart(dry_run=dry_run, label=label)
        if label == "slow_dependency":
            return self.cache_mode(True, dry_run=dry_run, label=label)
        if label == "overload":
            h = self.hpa()
            if h.floor < h.max:
                r = self.raise_floor(dry_run=dry_run, label=label)
                if h.current < h.max:
                    return r
                s = self.shrink_slots(dry_run=dry_run, label=label)
                return _combine(label, "raise_floor+shrink_slots", dry_run, r, s)
            return self.shrink_slots(dry_run=dry_run, label=label)
        return Result(label, "none", dry_run, False, f"unknown diagnosis {label!r}, use one of {LABELS}")


def _combine(label: str, action: str, dry_run: bool, *parts: Result) -> Result:
    return Result(
        label, action, dry_run, all(p.ok for p in parts), "; ".join(p.detail for p in parts),
        floor=next((p.floor for p in parts if p.floor is not None), None),
        pods={k: v for p in parts for k, v in p.pods.items()},
    )


def _short(e: Exception) -> str:
    # kubernetes ApiException messages include all response headers.
    status, reason = getattr(e, "status", None), getattr(e, "reason", None)
    return f"{status} {reason}" if status else str(e).splitlines()[0][:200]


def main(argv: Sequence[str] | None = None) -> int:
    commands = {
        "state": None,
        "rollback": lambda a, d: a.rollback(dry_run=d),
        "restart": lambda a, d: a.restart(dry_run=d),
        "raise-floor": lambda a, d: a.raise_floor(dry_run=d),
        "shrink-slots": lambda a, d: a.shrink_slots(dry_run=d),
        "cache-on": lambda a, d: a.cache_mode(True, dry_run=d),
        "cache-off": lambda a, d: a.cache_mode(False, dry_run=d),
    }
    parser = argparse.ArgumentParser(description="Run one guardian action (dry-run unless --apply).")
    parser.add_argument("command", choices=[*commands, "floor", "slots", "blocked", "unblock", *LABELS])
    parser.add_argument("value", nargs="?", help="a number for floor / slots, an image tag for unblock")
    parser.add_argument("--apply", action="store_true", help="really do it (default: dry-run)")
    parser.add_argument("--since-deploy", type=float, help="seconds since the last deploy, for leak / CPU hog")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)

    a, dry = Actions(), not args.apply
    if args.command == "state":
        h = a.hpa()
        print(json.dumps({"hpa": asdict(h), "search": a.search_state()}, indent=2))
        return 0
    if args.command == "blocked":
        print(json.dumps(a.blocked_tags(), indent=2, sort_keys=True))
        return 0
    if args.command == "unblock":
        if not args.value:
            parser.error("unblock needs an image tag")
        res = a.unblock(args.value, dry_run=dry)
    elif args.command in ("floor", "slots"):
        if args.value is None or not args.value.isdigit():
            parser.error(f"{args.command} needs a number")
        fn = a.set_floor if args.command == "floor" else a.set_search_slots
        res = fn(int(args.value), dry_run=dry)
    elif args.command in LABELS:
        res = a.apply(args.command, dry_run=dry, since_deploy_s=args.since_deploy)
    else:
        res = commands[args.command](a, dry)
    print(json.dumps(res.to_dict(), indent=2))
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

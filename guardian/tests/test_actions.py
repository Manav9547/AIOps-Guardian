"""Actions tests (commit 36). No cluster: the Kubernetes API, the pods' /admin
API and helm are fakes that record what the guardian asked for."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace as NS

import pytest

from guardian.actions import RESTARTED_AT, ActionError, Actions, Admin, Config

NOW = 1_765_000_000.0


# --- fakes ---------------------------------------------------------------------


class FakeKube:
    """CoreV1 + AppsV1 + AutoscalingV2, just the calls actions.py makes."""

    def __init__(self, floor=2, max_=6, current=2, pods=("booking-api-a", "booking-api-b")):
        self.hpa = NS(spec=NS(min_replicas=floor, max_replicas=max_), status=NS(current_replicas=current))
        self.pods = [
            NS(metadata=NS(name=n, deletion_timestamp=None), status=NS(phase="Running", pod_ip=f"10.0.0.{i}"))
            for i, n in enumerate(pods, 1)
        ]
        self.patches: list[tuple[str, dict]] = []
        self.configmaps = {}
        self.created: list[dict] = []

    # AutoscalingV2Api
    def read_namespaced_horizontal_pod_autoscaler(self, name, ns):
        return self.hpa

    def patch_namespaced_horizontal_pod_autoscaler(self, name, ns, body):
        self.patches.append(("hpa", body))
        self.hpa.spec.min_replicas = body["spec"]["minReplicas"]

    # AppsV1Api. A patch starts a rollout: generation + 1; each read then
    # returns the next (updated, total, available) of `rollout`, the last repeating.
    rollout = [(2, 2, 2)]
    generation = 1

    def patch_namespaced_deployment(self, name, ns, body):
        self.patches.append(("deployment", body))
        self.generation += 1

    def read_namespaced_deployment(self, name, ns):
        updated, total, available = self.rollout.pop(0) if len(self.rollout) > 1 else self.rollout[0]
        return NS(spec=NS(replicas=2), metadata=NS(generation=self.generation),
                  status=NS(observed_generation=self.generation, updated_replicas=updated,
                            replicas=total, available_replicas=available))

    # CoreV1Api: ConfigMaps (blocked-versions, commit 40), like the API server:
    # patch on a missing one is a 404, a null value deletes the key.
    configmaps: dict[tuple[str, str], dict[str, str]]
    cm_error: Exception | None = None

    def read_namespaced_config_map(self, name, ns):
        if (ns, name) not in self.configmaps:
            raise NotFound()
        return NS(data=dict(self.configmaps[(ns, name)]))

    def patch_namespaced_config_map(self, name, ns, body):
        if self.cm_error:
            raise self.cm_error
        if (ns, name) not in self.configmaps:
            raise NotFound()
        data = self.configmaps[(ns, name)]
        for k, v in body["data"].items():
            if v is None:
                data.pop(k, None)
            else:
                data[k] = v

    def create_namespaced_config_map(self, ns, body):
        self.created.append(body)
        self.configmaps[(ns, body["metadata"]["name"])] = dict(body["data"])

    # CoreV1Api
    def list_namespaced_pod(self, ns, label_selector):
        assert label_selector == "app.kubernetes.io/name=booking-api"
        return NS(items=self.pods)


class NotFound(Exception):
    status, reason = 404, "Not Found"


class FakeAdmin:
    def __init__(self, slots=8, fail=()):
        self.calls: list[tuple[str, str, str, dict | None]] = []
        self.slots = slots
        self.fail = set(fail)

    def call(self, base_url, method, path, body=None):
        self.calls.append((base_url, method, path, body))
        if base_url in self.fail:
            raise ActionError("HTTP 500 from " + path)
        return {"search": {"slots": self.slots, "cache": {"enabled": False}}}

    def writes(self):
        return [c for c in self.calls if c[1] != "GET"]


class FakeHelm:
    """`helm history` and `helm get values` from a list of (revision, status, tag)."""

    def __init__(self, revisions, rollback_rc=0, on_rollback=None):
        self.revisions = revisions
        self.rollback_rc = rollback_rc
        self.on_rollback = on_rollback
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout_s):
        self.calls.append(list(argv))
        cmd = argv[1]
        if cmd == "history":
            return 0, json.dumps([{"revision": r, "status": s} for r, s, _ in self.revisions]), ""
        if cmd == "get":
            rev = int(argv[argv.index("--revision") + 1])
            tag = next(t for r, _, t in self.revisions if r == rev)
            return 0, json.dumps({"image": {"tag": tag}}), ""
        if cmd == "rollback":
            if self.on_rollback and "--dry-run" not in argv:  # also when helm then fails
                self.on_rollback()
            return self.rollback_rc, "", "Error: forbidden" if self.rollback_rc else ""
        raise AssertionError(argv)

    def rollbacks(self):
        return [c for c in self.calls if c[1] == "rollback"]


def make(kube=None, admin=None, helm=None, **cfg):
    kube = kube or FakeKube()
    admin = admin or FakeAdmin()
    helm = helm or FakeHelm([(1, "superseded", "aaa"), (2, "deployed", "bbb")])
    a = Actions(Config(**cfg), core=kube, apps=kube, autoscaling=kube, admin=admin, run=helm, clock=lambda: NOW)
    return a, kube, admin, helm


# --- diagnosis -> action ---------------------------------------------------------


def test_normal_does_nothing():
    a, kube, admin, helm = make()
    r = a.apply("normal", dry_run=False)
    assert (r.ok, r.action) == (True, "none")
    assert kube.patches == [] and admin.calls == [] and helm.calls == []


def test_unknown_label_is_a_failed_result_not_an_exception():
    a, *_ = make()
    r = a.apply("gremlins", dry_run=False)
    assert not r.ok and "unknown diagnosis" in r.detail


def test_bad_release_rolls_back_to_last_good_tag_and_keeps_the_floor():
    kube = FakeKube(floor=4)
    # The rollback restores revision 1's floor (2); the guardian puts 4 back.
    helm = FakeHelm(
        [(1, "superseded", "good"), (2, "failed", "x"), (3, "deployed", "bad")],
        on_rollback=lambda: setattr(kube.hpa.spec, "min_replicas", 2),
    )
    a, kube, _, helm = make(kube=kube, helm=helm)
    r = a.apply("bad_release", dry_run=False)
    assert r.ok and r.rolled_back
    assert (r.revision_from, r.revision_to, r.bad_tag, r.good_tag) == (3, 1, "bad", "good")
    assert helm.rollbacks() == [
        ["helm", "rollback", "booking", "1", "-n", "booking", "--history-max", "0", "--wait", "--timeout", "3m"]
    ]
    assert kube.hpa.spec.min_replicas == 4 and r.floor == 4


def test_rollback_skips_earlier_revisions_with_the_same_image():
    helm = FakeHelm([(1, "superseded", "good"), (2, "superseded", "bad"), (3, "deployed", "bad")])
    a, *_ = make(helm=helm)
    r = a.rollback(dry_run=False)
    assert r.revision_to == 1


def test_rollback_without_a_good_revision_fails_cleanly():
    helm = FakeHelm([(1, "deployed", "only")])
    a, *_ = make(helm=helm)
    r = a.apply("bad_release", dry_run=False)
    assert not r.ok and not r.rolled_back and "no earlier good revision" in r.detail


def test_failed_helm_rollback_still_locks_out_and_restores_the_floor():
    # helm can fail after applying (e.g. while waiting): the loop must not
    # retry in 90 s, and the old revision's floor must not stay.
    kube = FakeKube(floor=4)
    helm = FakeHelm(
        [(1, "superseded", "a"), (2, "deployed", "b")],
        rollback_rc=1,
        on_rollback=lambda: setattr(kube.hpa.spec, "min_replicas", 2),
    )
    a, kube, _, helm = make(kube=kube, helm=helm)
    r = a.apply("bad_release", dry_run=False)
    assert not r.ok and r.rolled_back and "forbidden" in r.detail
    assert kube.hpa.spec.min_replicas == 4


def test_failed_dry_run_rollback_is_reported_and_changes_nothing():
    a, kube, _, helm = make(helm=FakeHelm([(1, "superseded", "a"), (2, "deployed", "b")], rollback_rc=1))
    r = a.apply("bad_release", dry_run=True)
    assert not r.ok and not r.rolled_back and kube.patches == []


@pytest.mark.parametrize("label", ["memory_leak", "cpu_hog"])
def test_leak_or_hog_soon_after_a_deploy_rolls_back(label):
    a, kube, _, helm = make()
    r = a.apply(label, dry_run=False, since_deploy_s=120)
    assert r.action == "rollback" and r.rolled_back
    assert not any(k == "deployment" for k, _ in kube.patches)


@pytest.mark.parametrize("since", [600, 5000, None])
@pytest.mark.parametrize("label", ["memory_leak", "cpu_hog"])
def test_leak_or_hog_long_after_a_deploy_restarts(label, since):
    a, kube, _, helm = make()
    r = a.apply(label, dry_run=False, since_deploy_s=since)
    assert r.action == "restart" and r.ok and not r.rolled_back
    assert kube.patches == [
        ("deployment", {"spec": {"template": {"metadata": {"annotations": {RESTARTED_AT: "2025-12-06T05:46:40Z"}}}}})
    ]
    assert helm.rollbacks() == []


class Ticker:
    """Fake clock + sleep: sleeping moves the clock."""

    def __init__(self):
        self.t, self.sleeps = NOW, []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def test_restart_waits_for_the_rollout_to_finish():
    # commit 43: without the wait the loop restarted again before the faulty pod was gone
    kube = FakeKube()
    kube.rollout = [(0, 2, 2), (1, 3, 2), (2, 3, 1), (2, 2, 2)]  # surge, old pod terminating, done
    t = Ticker()
    a = Actions(Config(), core=kube, apps=kube, autoscaling=kube, admin=FakeAdmin(), run=FakeHelm([]),
                clock=t, sleep=t.sleep)
    r = a.restart(dry_run=False)
    assert r.ok and "done in 15 s" in r.detail and t.sleeps == [5.0, 5.0, 5.0]


def test_restart_whose_rollout_never_finishes_fails_after_the_helm_timeout():
    kube = FakeKube()
    kube.rollout = [(1, 3, 2)]
    t = Ticker()
    a = Actions(Config(helm_timeout="30s"), core=kube, apps=kube, autoscaling=kube, admin=FakeAdmin(),
                run=FakeHelm([]), clock=t, sleep=t.sleep)
    r = a.restart(dry_run=False)
    assert not r.ok and not r.rolled_back
    assert "not done after 30 s" in r.detail and "1 of 2 pods updated" in r.detail


def test_restart_waits_for_the_controller_to_see_it():
    kube = FakeKube()
    seen = []

    def read(name, ns):
        d = FakeKube.read_namespaced_deployment(kube, name, ns)
        if not seen:  # first read: the controller has not observed the new generation yet
            d.status.observed_generation -= 1
        seen.append(1)
        return d

    kube.read_namespaced_deployment = read
    t = Ticker()
    a = Actions(Config(), core=kube, apps=kube, autoscaling=kube, admin=FakeAdmin(), run=FakeHelm([]),
                clock=t, sleep=t.sleep)
    assert a.restart(dry_run=False).ok and len(seen) == 2


def test_dry_run_restart_neither_patches_nor_waits():
    a, kube, _, _ = make()
    r = a.restart(dry_run=True)
    assert r.ok and r.dry_run and kube.patches == [] and "would restart" in r.detail


def test_slow_dependency_turns_cache_on_in_every_pod():
    a, kube, admin, _ = make()
    r = a.apply("slow_dependency", dry_run=False)
    assert r.ok and r.action == "cache_on"
    assert admin.writes() == [
        ("http://10.0.0.1:8000", "PUT", "/admin/cache-mode", {"enabled": True}),
        ("http://10.0.0.2:8000", "PUT", "/admin/cache-mode", {"enabled": True}),
    ]
    assert kube.patches == []  # no scaling


def test_a_pod_that_refuses_makes_the_action_fail_but_the_others_are_done():
    admin = FakeAdmin(fail={"http://10.0.0.2:8000"})
    a, *_ = make(admin=admin)
    r = a.cache_mode(True, dry_run=False)
    assert not r.ok
    assert r.pods == {"booking-api-a": "ok", "booking-api-b": "failed: HTTP 500 from /admin/cache-mode"}


def test_pods_not_running_or_terminating_are_skipped():
    kube = FakeKube(pods=("a", "b", "c"))
    kube.pods[1].status.phase = "Pending"
    kube.pods[2].metadata.deletion_timestamp = "2025-12-06T05:00:00Z"
    a, _, admin, _ = make(kube=kube)
    a.cache_mode(True, dry_run=False)
    assert [c[0] for c in admin.writes()] == ["http://10.0.0.1:8000"]


def test_overload_raises_the_floor_above_running_pods():
    a, kube, admin, _ = make(kube=FakeKube(floor=2, max_=6, current=3))
    r = a.apply("overload", dry_run=False)
    assert r.ok and r.action == "raise_floor" and r.floor == 5
    assert kube.patches == [("hpa", {"spec": {"minReplicas": 5}})]
    assert admin.writes() == []


def test_overload_floor_is_capped_at_max():
    a, kube, *_ = make(kube=FakeKube(floor=4, max_=6, current=5))
    a.apply("overload", dry_run=False)
    assert kube.hpa.spec.min_replicas == 6


def test_overload_with_hpa_at_max_raises_floor_and_shrinks_slots():
    a, kube, admin, _ = make(kube=FakeKube(floor=2, max_=6, current=6), admin=FakeAdmin(slots=8))
    r = a.apply("overload", dry_run=False)
    assert r.ok and r.action == "raise_floor+shrink_slots"
    assert kube.hpa.spec.min_replicas == 6
    assert {c[3]["slots"] for c in admin.writes()} == {4}


def test_overload_with_floor_at_max_only_shrinks_slots():
    a, kube, admin, _ = make(kube=FakeKube(floor=6, max_=6, current=6), admin=FakeAdmin(slots=5))
    r = a.apply("overload", dry_run=False)
    assert r.action == "shrink_slots" and kube.patches == []
    assert {c[3]["slots"] for c in admin.writes()} == {2}


def test_slots_never_shrink_below_the_minimum():
    a, _, admin, _ = make(admin=FakeAdmin(slots=2))
    r = a.shrink_slots(dry_run=False)
    assert r.ok and "already at minimum" in r.detail and admin.writes() == []


# --- dry-run ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "since", "action"),
    [
        ("bad_release", None, "rollback"),
        ("memory_leak", 60, "rollback"),
        ("memory_leak", 9999, "restart"),
        ("cpu_hog", 9999, "restart"),
        ("slow_dependency", None, "cache_on"),
        ("overload", None, "raise_floor+shrink_slots"),
    ],
)
def test_dry_run_changes_nothing_and_says_what_it_would_do(label, since, action):
    a, kube, admin, helm = make(kube=FakeKube(floor=2, max_=6, current=6))
    r = a.apply(label, dry_run=True, since_deploy_s=since)
    assert r.ok and r.dry_run and r.action == action
    assert "would" in r.detail
    assert not r.rolled_back
    assert kube.patches == [] and admin.writes() == []
    for call in helm.rollbacks():
        assert "--dry-run" in call and "--wait" not in call


# --- the real /admin client --------------------------------------------------------


@pytest.fixture
def admin_server():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.headers["Authorization"], body))
            ok = self.headers["Authorization"] == "Bearer s3cret"
            data = json.dumps({"search": {"slots": 3}} if ok else {"detail": "admin token required"}).encode()
            self.send_response(200 if ok else 401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield NS(url=f"http://127.0.0.1:{server.server_port}", seen=seen)
    server.shutdown()


def test_admin_client_sends_the_bearer_token(admin_server):
    out = Admin(lambda: "s3cret").call(admin_server.url, "PUT", "/admin/search-slots", {"slots": 3})
    assert out == {"search": {"slots": 3}}
    assert admin_server.seen == [("/admin/search-slots", "Bearer s3cret", {"slots": 3})]


def test_admin_client_reports_a_wrong_token(admin_server):
    with pytest.raises(ActionError, match="HTTP 401"):
        Admin(lambda: "wrong").call(admin_server.url, "PUT", "/admin/cache-mode", {"enabled": True})


def test_no_token_means_no_call():
    with pytest.raises(ActionError, match="no admin token"):
        Admin(lambda: "").call("http://127.0.0.1:9", "PUT", "/admin/cache-mode", {"enabled": True})


def test_token_comes_from_the_vault_agent_file(tmp_path, monkeypatch):
    from guardian.actions import _read_token

    monkeypatch.setenv("GUARDIAN_ADMIN_TOKEN", "from-env")
    assert _read_token(str(tmp_path)) == "from-env"  # no file: local fallback
    (tmp_path / "admin").write_text('{"token": "from-vault"}')
    assert _read_token(str(tmp_path)) == "from-vault"


def test_after_a_failed_rollback_the_newest_revision_counts_as_current():
    # Helm marks 2 superseded before a rollback; if that rollback fails, 3 is
    # "failed" and no revision is "deployed".
    helm = FakeHelm([(1, "superseded", "good"), (2, "superseded", "bad"), (3, "failed", "bad")])
    a, *_ = make(helm=helm)
    r = a.rollback(dry_run=False)
    assert r.ok and (r.revision_from, r.revision_to, r.bad_tag) == (3, 1, "bad")


# --- blocked versions (commit 40) -------------------------------------------------------


def blocked(kube):
    return {tag: json.loads(v) for tag, v in kube.configmaps.get(("booking", "blocked-versions"), {}).items()}


def test_rollback_lists_the_bad_tag_in_blocked_versions():
    helm = FakeHelm([(1, "superseded", "a1b2c3d4e5f6"), (2, "deployed", "0badc0ffee00")])
    a, kube, _, _ = make(helm=helm)
    r = a.apply("bad_release", dry_run=False)
    assert r.ok and r.blocked and r.bad_tag == "0badc0ffee00"
    entry = blocked(kube)["0badc0ffee00"]
    assert entry == {"blocked_at": "2025-12-06T05:46:40Z", "by": "guardian", "diagnosis": "bad_release",
                     "revision": 2, "rolled_back_to": "a1b2c3d4e5f6"}
    assert "blocked 0badc0ffee00 in booking/blocked-versions" in r.detail


def test_the_configmap_is_created_once_then_patched():
    a, kube, _, _ = make()
    a.block_tag("bbb", label="bad_release")
    a.block_tag("ccc", label="memory_leak")
    assert len(kube.created) == 1
    meta = kube.created[0]["metadata"]
    assert meta["name"] == "blocked-versions" and meta["labels"]["app.kubernetes.io/managed-by"] == "guardian"
    assert "helm.sh/chart" not in meta["labels"]  # not in the booking release: a rollback cannot undo it
    assert set(blocked(kube)) == {"bbb", "ccc"}


def test_leak_soon_after_a_deploy_rolls_back_and_blocks():
    a, kube, _, _ = make()
    r = a.apply("memory_leak", dry_run=False, since_deploy_s=120)
    assert r.action == "rollback" and r.blocked
    assert blocked(kube)["bbb"]["diagnosis"] == "memory_leak"


def test_failed_helm_rollback_still_blocks_the_tag():
    a, kube, _, _ = make(helm=FakeHelm([(1, "superseded", "aaa"), (2, "deployed", "bbb")], rollback_rc=1))
    r = a.apply("bad_release", dry_run=False)
    assert not r.ok and r.rolled_back and r.blocked
    assert "bbb" in blocked(kube)


def test_dry_run_rollback_blocks_nothing():
    a, kube, _, _ = make()
    r = a.apply("bad_release", dry_run=True)
    assert r.ok and not r.blocked and kube.configmaps == {}
    assert r.detail.endswith("and block bbb")


def test_a_failure_to_block_does_not_fail_the_rollback():
    a, kube, _, _ = make()
    kube.configmaps[("booking", "blocked-versions")] = {}
    kube.cm_error = RuntimeError("connection reset")
    r = a.apply("bad_release", dry_run=False)
    assert r.ok and r.rolled_back and not r.blocked
    assert r.steps[-1] == "could not block bbb: connection reset"


@pytest.mark.parametrize("tag", ["latest", "dev", None])
def test_tags_that_name_no_single_build_are_never_blocked(tag):
    a, kube, _, _ = make()
    with pytest.raises(ActionError, match="names no single build"):
        a.block_tag(tag, label="bad_release")
    assert kube.configmaps == {}


def test_blocked_tags_and_unblock():
    a, kube, _, _ = make()
    assert a.blocked_tags() == {}  # no ConfigMap yet
    a.block_tag("bbb", label="bad_release", revision=2, good_tag="aaa")
    kube.configmaps[("booking", "blocked-versions")]["by-hand"] = "added with kubectl"
    assert a.blocked_tags()["bbb"]["rolled_back_to"] == "aaa"
    assert a.blocked_tags()["by-hand"] == {"raw": "added with kubectl"}

    assert a.unblock("bbb", dry_run=True).detail == "would unblock bbb" and "bbb" in a.blocked_tags()
    assert a.unblock("bbb", dry_run=False).ok and "bbb" not in a.blocked_tags()
    assert not a.unblock("bbb", dry_run=False).ok  # not blocked any more


def test_cli_lists_blocked_tags(monkeypatch, capsys):
    from guardian import actions as mod

    a, kube, _, _ = make()
    a.block_tag("bbb", label="bad_release")
    monkeypatch.setattr(mod, "Actions", lambda: a)
    assert mod.main(["blocked"]) == 0
    assert "bbb" in json.loads(capsys.readouterr().out)
    assert mod.main(["unblock", "bbb", "--apply"]) == 0
    assert a.blocked_tags() == {}

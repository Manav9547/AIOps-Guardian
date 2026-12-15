# Guardian chart, permissions and actions (commits 36, 37)

The guardian is its own Helm release, `guardian` in namespace `guardian`
(`helm/guardian`), so `helm rollback booking` never rolls the guardian back.
Seasonal pre-scaling (commit 42): [setup-prescale.md](setup-prescale.md).

## Build and deploy (commit 39)

`guardian/Dockerfile` builds `<user>/aiops-guardian:<sha>`: Python 3.11, the
kubernetes client, helm v3.16.4 and kubectl v1.31.0 (checksums pinned), non-root.
`make images` / `make push` handle it next to booking-api.

```bash
make deploy-guardian TAG=<sha>      # what Jenkins runs; DOCKER_USER from Vault/env
```

It runs `helm upgrade --install guardian` and then waits (60 s at most) until
the new pod logs its first `decision`: one full sense-and-diagnose cycle
worked. It never touches the booking release.

**Which release Jenkins deploys.** `ci/changed.sh` compares the commit with
the last successful build's:

| Changed files | Deploy booking | Deploy guardian |
|---|---|---|
| only `guardian/**`, `helm/guardian/**` (and docs) | no: booking's `aiops/deployed-at` stays put | yes |
| `app/**`, `helm/booking/**`, anything else | yes | only if guardian files changed too |
| only docs (`docs/**`, `*.md`) | no | no |
| first build, unknown base, same commit rebuilt | yes | yes |

The smoke test runs either way.

Measured: `make deploy-guardian` 13 s to the first decision; booking's
revision and stamp unchanged. A redeploy kept `paused=true` set beforehand.
With the `slow_db` fault on under steady load, the deployed guardian logged
`slow_dependency` ("p95 731 ms with CPU 0.01 cores") about 40 s later, then
the dry-run action (cache on, 2 pods), repeated only after the 90 s cooldown.

Watch the decision log:

```bash
kubectl -n guardian logs deploy/guardian -f | grep -E '"event": "(decision|action|skipped|error)"'
```

| Object | Namespace | What |
|---|---|---|
| Deployment `guardian` | guardian | 1 replica, `Recreate` (two control loops never run at once); non-root, read-only root filesystem |
| ServiceAccount `guardian` | guardian | bound to the Roles below and to Vault's role `guardian` |
| ConfigMap `guardian-control` | guardian | `paused`, `dry_run`; first install: not paused, **dry-run on** |
| Role + RoleBinding `guardian` | **booking** | what the actions need (table below) |
| Role + RoleBinding `guardian-control-reader` | guardian | `get` on `guardian-control` only |

`guardian-control` keeps its live values on every `helm upgrade`, so a deploy
never un-pauses the guardian or takes it out of dry-run. Change them with
`make guardian-pause|resume|dry-run|live` (commit 44).

## Pause and dry-run (commit 44)

| Target | Sets | Then the guardian |
|---|---|---|
| `make guardian-pause` | `paused=true` | takes no action at all (also no pre-scaling); still logs decisions and `skipped` |
| `make guardian-resume` | `paused=false` | acts again |
| `make guardian-dry-run` | `dry_run=true` | only logs what it would do |
| `make guardian-live` | `dry_run=false` | really rolls back, restarts, sets floor, slots, cache |
| `make guardian-status` | (reads) | prints both settings and the latest decisions and actions |

Each target edits `guardian-control` and returns only when the guardian has
logged the change (its `control` event), so "paused" means it has obeyed. The
guardian reads the ConfigMap at the start of every 10 s cycle; an action
already running (e.g. a 30 s rollback) finishes first. Setting a value it
already has returns at once.

Measured: each target was confirmed in 7–11 s (one cycle). With the guardian
live, the `slow_db` fault on and steady load: it turned cache mode on; then
`make guardian-pause` and cache mode turned off by hand. The guardian kept
diagnosing `slow_dependency` (p95 2.6 s) and logged `skipped: guardian paused`,
with no action for 150 s, well past the 90 s cooldown. After
`make guardian-resume` it acted again in the same cycle.

## Permissions

Namespace `booking` only. The guide's list, plus two kinds it misses; each
was found by a real `helm rollback booking` run from the guardian pod:

| Resource | Verbs | Why |
|---|---|---|
| pods | get, list | restart counts, pod status, pod IPs for `/admin` |
| deployments | get, list, patch | rolling restart, rollback |
| horizontalpodautoscalers | get, patch | HPA floor |
| secrets | get, list, create, update | Helm release storage |
| services, configmaps, statefulsets, persistentvolumeclaims | get, list, patch, create | re-applied by rollback; blocked-versions (commit 40) |
| **serviceaccounts** | get, list, patch, create | added: helm/booking has one (`booking-api`); rollback failed with `cannot get resource "serviceaccounts"` |
| **replicasets** | get, list | added: `helm rollback --wait` finds the new pods through them; failed with `cannot list resource "replicasets"` |

Not granted: `delete` on anything. Helm prunes old release records (Secrets)
on a rollback, so the guardian runs `helm rollback --history-max 0`, and the
pipeline's next `helm upgrade` prunes to 10 as usual.

Checked with `kubectl auth can-i --as=system:serviceaccount:guardian:guardian`:
allowed: the table above. Denied: deleting secrets, pods or deployments,
creating pods or `pods/exec`, secrets in `vault` or `guardian`, any other
ConfigMap in `guardian`, writing `guardian-control`, other namespaces, nodes,
cluster roles.

Known limit: Helm keeps its release records in Secrets of namespace booking,
so `get secrets` there also covers `booking-secrets`. Kubernetes cannot limit
`list`/`create` to some Secret names.

## Admin token from Vault

Search slots and cache mode are per pod, set through each booking-api pod's
`/admin` API, which needs the admin token. Vault Agent writes it to
`/vault/secrets/admin` in the guardian pod. The ansible vault role creates:

- policy `guardian`: read `secret/data/booking/admin` only
- Kubernetes auth role `guardian`: service account `guardian` in namespace `guardian`

Checked from the pod: `booking/admin` readable; `booking/db` and
`jenkins/dockerhub` 403; logging in as role `booking` 403.

## Actions (guardian/actions.py)

| Diagnosis (rules.py) | Action |
|---|---|
| `bad_release` | `helm rollback booking` to the newest earlier revision that ran with a **different** image; then re-apply the floor that was live |
| `memory_leak`, `cpu_hog` | roll back if the last deploy was < 600 s ago, else rolling restart (`kubectl.kubernetes.io/restartedAt`; the deploy stamp stays) |
| `slow_dependency` | cache mode on in every pod |
| `overload` | raise the HPA floor to max(floor, running pods) + 2, capped at max; if the HPA is at max, also halve search slots (never below 2) |
| `normal` | nothing |

Dry-run only reads: it lists pods, reads the HPA and the Helm history and runs
`helm rollback --dry-run`. A real rollback attempt sets `rolled_back` (the
loop's 10 min lockout) even if helm then fails, since helm can fail after
applying, e.g. while waiting for pods.

Run one action by hand, from the guardian pod (dry-run unless `--apply`):

```bash
kubectl -n guardian exec deploy/guardian -- python -m guardian.actions state
kubectl -n guardian exec deploy/guardian -- python -m guardian.actions overload
kubectl -n guardian exec deploy/guardian -- python -m guardian.actions cache-off --apply
kubectl -n guardian exec deploy/guardian -- python -m guardian.actions slots 5 --apply
```

Measured on Minikube: a rollback from the guardian pod took 33 s (pods
replaced, floor 3 re-applied, `/health` ok); cache mode, slots and floor take
effect on every pod within a second.

## Baseline for the rules

`helm/guardian/values.yaml` sets the Checkpoint 4 baseline (`make load-steady`,
5 min, read from Prometheus): `GUARDIAN_BASE_RPS=8.2`, `GUARDIAN_BASE_P95_S=0.005`.
CPU per pod was 0.012 cores at that rate. During a `make load-rush` peak
(~106 req/s, 2 pods) it was ~0.25 cores, so the overload rule's 0.12 cores
separates the two.

## Blocked image tags in the pipeline (commit 41)

After a real rollback the guardian adds the tag it rolled back from to
`booking/blocked-versions` (commit 40). The Jenkins stage **Blocked tag?**
(`make check-blocked TAG=<sha>`) runs right after the tests, before the images
are built and pushed (so a blocked build never overwrites `latest` either):

```
check-blocked: REFUSING TO DEPLOY c8a8475092e2: the guardian rolled this release back.
  {"blocked_at": "2026-12-14T18:27:43Z", "by": "guardian", "diagnosis": "bad_release", "revision": 23, "rolled_back_to": "f9e411f828aa"}
  Fix the bug and push a new commit (new tag). To deploy this exact build anyway:
    kubectl -n guardian exec deploy/guardian -- python -m guardian.actions unblock c8a8475092e2 --apply
```

| Case | Result |
|---|---|
| tag not in the ConfigMap, or no ConfigMap yet | passes |
| tag blocked | fails with the message above |
| cluster or ConfigMap unreadable | fails ("cannot read blocked-versions, not deploying") |

Measured: a real rollback from the guardian pod blocked `c8a8475092e2`;
`check-blocked` refused it and passed `f9e411f828aa`; after `unblock` it
passed again.

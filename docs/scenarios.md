# Demo scenarios and expected actions (commit 43)

Six scenarios cover each diagnosis the guardian can make. They are run end to
end on Minikube with the guardian **live** (not dry-run) by
`demo/run_scenarios.py`. Each scenario:

1. Resets the booking pods: faults off, cache off, 5 search slots, HPA floor 2.
2. Starts k6.
3. Injects the fault or deploys a demo release.
4. Waits for the guardian's action in its decision log.

When it finishes, the guardian goes back to dry-run. The tools and the demo
branches are described in `demo/README.md`.

```bash
python3 demo/run_scenarios.py --docker-user $DOCKER_USER --bad-tag <sha> --leak-tag <sha>
python3 demo/run_scenarios.py bad_release leaky_release        # some of them
```

Baseline B (Checkpoint 4): 8.2 req/s, p95 5 ms, CPU 0.012 cores per pod.

## Summary

| # | Scenario | How it is caused | Expected diagnosis | Expected action | Result |
|---|---|---|---|---|---|
| 1 | Slow DB | `slow_db` on in every pod, 8 req/s | `slow_dependency` | cache mode on for `/search` | ✅ 20 s after the fault; p95 683 ms → 6 ms with the fault still on |
| 2 | Leak under load | `memory_leak` on in every pod, 13 req/s (1.6 × B) | `memory_leak`, **not** overload | rolling restart (deploy > 10 min old) | ✅ 110 s after the fault; never called overload |
| 3 | CPU hog | `cpu_hog` on in **one** pod, 8 req/s | `cpu_hog` | rolling restart (deploy > 10 min old) | ✅ 40 s after the fault |
| 4 | Overload | `make load-rush` (peak 120 req/s) | `overload` | raise the HPA floor; shrink search slots if the HPA is at max | ✅ at ~107 req/s; floor 2 → 4 |
| 5 | Bad release | deploy the `demo/bad-release` image | `bad_release` within ~1 min | **rollback** to the last good image, block the tag | ✅ 43 s after the deploy finished; rollback 38 → 37, tag blocked |
| 6 | Leaky release | deploy the `demo/leak` image | `memory_leak` once the new pods are 5 min old (~5.5 min) | **rollback** (deploy < 10 min old), block the tag | ✅ 403 s after the deploy; rollback 40 → 39, tag blocked |

Scenarios 1–4 were measured on 14–15 Dec on Minikube 1.34 / Kubernetes 1.31
(Docker driver, 3 CPUs, 3 GB), with the guardian at `main` 51bd325 (1–3) and
9f564f0 (4, with commit 42's pre-scaling on). Scenarios 5 and 6 were measured
on 15 Dec on B's VM (8 GB, 15 vCPUs; Minikube 4 GB), guardian image 9f564f0,
with `python3 demo/run_scenarios.py ... bad_release leaky_release`.

## 1. Slow DB

```
18:42:30  heartbeat  normal            p95   5 ms   8.2 req/s
18:42:54  slow_db on in every pod
18:43:10  decision   slow_dependency   p95 683 ms   CPU 0.02 cores
18:43:10  action     cache_on (ok)     PUT /admin/cache-mode on 2 pods
18:44:10  decision   normal            p95   6 ms   (slow_db still on)
```

Cache mode serves `/search` from memory and skips the slow query, so the
diagnosis clears with the fault still on. It stays `normal` after the fault is
switched off.

## 2. Leak under load

`memory_leak` on in every pod while k6 sends 13 req/s, 1.6 × the baseline and
above overload's 1.5 × rate condition. The guardian diagnosed `memory_leak`
110 s after the fault started. The 3-minute memory slope needs about that long
to pass 200 KB/s for 3 cycles. It then did a **rolling restart**, because the
last deploy was more than 10 minutes old. The new pods do not leak. It never
diagnosed overload: rule 2 (leak) comes before rule 5 (overload), and CPU
stayed at ~0.02 cores.

## 3. CPU hog

`cpu_hog` on in one pod. 40 s later the guardian diagnosed `cpu_hog` and did a
**rolling restart**, which ends the hog's child process. The rule uses the
busiest pod's CPU (`cpu_max`). The average over all pods stays below the guide's
0.8 cores (commit 35).

**Restart loop, fixed in this PR.** On B's VM a rollout takes longer than the
90 s cooldown (each pod ~40 s, Vault Agent init first). The restart used to
return as soon as it patched the Deployment, so after the cooldown the guardian
still saw the hogged pod and restarted again: 3 restarts in 3.5 min, each new
rollout starting before the old one had replaced that pod. Now `restart` waits
for the rollout like `kubectl rollout status` (up to `GUARDIAN_HELM_TIMEOUT`,
3 min; a timeout is reported as a failed action), and the loop starts the
cooldown when an action ends, not when its cycle began. With the fix: one
restart, done in 173 s, then `normal`.

## 4. Overload

`make load-rush`: a compressed day, peaking at about 120 req/s, run while
commit 42's pre-scaling was on. Pre-scaling had no earlier rush in Prometheus
to learn from, so it did nothing, and this run shows the guardian on its own.

```
04:58:57  decision  overload   106.7 req/s (13 × B), CPU 0.13 cores per pod, p95 8 ms
04:58:57  action    raise_floor (ok): HPA floor 2 -> 4
04:59:07  decision  normal     110.5 req/s, CPU 0.10
04:59:17  decision  overload   108.0 req/s, CPU 0.13   (in cooldown: no second action)
04:59:37  decision  normal      83.6 req/s, CPU 0.10   (ramp down)
```

There were no errors and p95 stayed under 35 ms. The HPA kept up, and the
raised floor added two pods early.

**Tuning note.** At the peak, CPU per pod sat right at the overload threshold
(0.12, the HPA target), so the label flickered between `overload` and
`normal`. The action is not repeated (90 s cooldown), but the decision log
shows the changes. More pods mean less CPU per pod. A threshold of 0.10, or
also counting `rps > 3 × B` as overload, would hold the label steady. B
measured 0.25 cores at the peak with fewer pods.

## 5. Bad release

Image `dec6b3742916`, built from `demo/bad-release`. Times are UTC, from the
guardian's decision log.

```
06:29:51  deploy dec6b3742916 (DEPLOY_BY=jenkins), k6 at 8 req/s
06:32:29  deploy finished (rolling update, 2 pods)
06:33:12  decision  bad_release   error rate 9.1 %, 199 s after a deploy, p95 53 ms
06:35:45  action    rollback (ok): revision 38 (dec6b3742916) -> 37 (9f564f03832f);
                    floor already 2; blocked dec6b3742916 in booking/blocked-versions
06:35:46  decision  normal        since_deploy_s 3600 (the old stamp is back)
```

The diagnosis came 43 s after the rollout finished. `helm rollback --wait`
took 153 s. Afterwards the image was 9f564f03832f, the HPA floor 2, and
`blocked-versions` listed the tag with `"diagnosis": "bad_release"`. With the
old deploy stamp back, the rule could not fire again, and it did not.

In this run the rolling update did **not** trigger `slow_dependency` first
(see the earlier attempt below): p95 stayed at ~50 ms, so the first decision
was `bad_release`.

**Seen in the earlier attempt on A's VM.** During the rolling update to the bad
image, p95 briefly reached 309 ms while the new pod started. The guardian
diagnosed `slow_dependency` and turned cache mode on before any error appeared.
The 90 s cooldown then delays the rollback. A rollout can look like a slow
dependency for a few seconds. Fix in the rules: skip `slow_dependency` while
`youngest_pod_age_s` < 60 s, or while a rollout is in progress.

## 6. Leaky release

Image `b63c8e6f616a`, built from `demo/leak`. The run first waited out the 10 min
lockout from scenario 5's rollback.

```
06:47:51  deploy b63c8e6f616a (DEPLOY_BY=jenkins), k6 at 8 req/s
06:49:47  heartbeat normal  mem_slope 404 KB/s, since_deploy_s 113   (pods < 5 min old: ignored)
06:50:14  deploy finished
06:52:46  heartbeat normal  mem_slope 463 KB/s, since_deploy_s 293
06:53:46  heartbeat normal  mem_slope 417 KB/s, since_deploy_s 353
06:54:36  decision  memory_leak   memory +423 KB/s for 3 cycles, since_deploy_s 403
06:57:06  action    rollback (ok): revision 40 (b63c8e6f616a) -> 39 (9f564f03832f);
                    floor already 2; blocked b63c8e6f616a in booking/blocked-versions
06:57:07  decision  normal        since_deploy_s 3600
```

The leak shows in the memory slope from the first minute, but the rule waits
until every pod is 5 min old, so `memory_leak` fired at 403 s, inside the
600 s window: a **rollback**, not a restart. That leaves ~3 min of margin. A
slower rollout (more pods, a busy node) eats into it, so keep the floor at 2 for
this scenario. After the rollback the slope stayed high for ~2 min (the old pods
terminating, and the 3 min window), but no second action followed: the
deploy stamp was old again and the new pods were in their warm-up.

## Running 5 and 6

A's VM (5.4 GB, 3 CPUs for Minikube) could not run the release scenarios: it
rebooted twice during the leaky release, and on the last attempt Vault's
readiness checks and `helm upgrade` timed out (`etcdserver: request timed
out`).

B's VM ran them, but Minikube already uses about 4 cores at idle there (control
plane, Prometheus, Vault exec probes), and on its default 4-CPU limit the node
went `NotReady` under extra load. For these runs the limit was raised live,
then put back:

```bash
docker update --cpus 6 minikube     # before
docker update --cpus 4 minikube     # after
```

The same applies to the CPU hog (scenario 3), whose child process spins a
whole core.

The release scenarios leave their tags in `booking/blocked-versions`. To
repeat them, unblock first:
`kubectl -n guardian exec deploy/guardian -c guardian -- python -m guardian.actions unblock <tag> --apply`.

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
| 5 | Bad release | deploy the `demo/bad-release` image | `bad_release` within ~1 min | **rollback** to the last good image, block the tag | ⏳ to run on B's machine (see below) |
| 6 | Leaky release | deploy the `demo/leak` image | `memory_leak` once the new pods are 5 min old (~5.5 min) | **rollback** (deploy < 10 min old), block the tag | ⏳ to run on B's machine (see below) |

Scenarios 1–4 were measured on 14–15 Dec on Minikube 1.34 / Kubernetes 1.31
(Docker driver, 3 CPUs, 3 GB), with the guardian at `main` 51bd325 (1–3) and
9f564f0 (4, with commit 42's pre-scaling on).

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

## 5. Bad release (to run)

Expected sequence, with commits 38, 40 and 41:

1. `make deploy-booking TAG=<bad sha> DEPLOY_BY=jenkins`. `POST /book` answers
   500, which is ~10 % of the k6 mix.
2. Within ~1 min: error rate > 5 % and deploy < 600 s, so the diagnosis is
   `bad_release` and the guardian runs `helm rollback booking` to the newest
   earlier revision with a different image. It re-applies the floor, adds the
   bad tag to `booking/blocked-versions`, and starts a 10-minute lockout.
3. The deploy stamp is back to the old one, so the rule cannot fire again.
4. Re-running the pipeline on that commit stops at `make check-blocked`
   (commit 41).

**Seen in the attempt on this VM.** During the rolling update to the bad image,
p95 briefly reached 309 ms while the new pod started. The guardian diagnosed
`slow_dependency` and turned cache mode on before any error appeared. The
90 s cooldown then delays the rollback. A rollout can look like a slow
dependency for a few seconds. Fix in the rules: skip `slow_dependency` while
`youngest_pod_age_s` < 60 s, or while a rollout is in progress.

## 6. Leaky release (to run)

Expected: `make deploy-booking TAG=<leak sha> DEPLOY_BY=jenkins`. The new pods
leak ~400 KB/s each from startup. The leak rule ignores pods younger than
5 min (normal warm-up growth), so it fires at ~5.5 min, while the deploy is
still < 10 min old. The action is a **rollback** (not a restart), and the tag
is blocked. Run it more than 10 minutes after any other rollback:
`run_scenarios.py` waits out the guardian's lockout by itself.

## Why 5 and 6 are not measured yet

The VM used for scenarios 1–4 (5.4 GB, 3 CPUs for Minikube) could not run the
release scenarios:

- The VM rebooted twice during the leaky release, and once more while idle
  afterwards.
- On the last attempt, Vault's readiness checks timed out and `helm upgrade`
  failed with `etcdserver: request timed out`. The host CPU was saturated
  (Minikube at 265 % of its 3 CPUs, the desktop at over 100 %).

These are limits of the machine, not guardian failures. Scenarios 5 and 6
should run on the second laptop with the same command. Add their decision-log
lines here.

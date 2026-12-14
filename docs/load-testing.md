# Load tests with k6 (commit 32)

Three k6 scripts in `load/` drive the booking app in the cluster:

| Script | Make target | Shape | Used for |
|---|---|---|---|
| `smoke.js` | `make smoke` | 2 users, 30 s; every endpoint (`/health`, `/`, `/search`, `/book`) | Jenkins stage "Smoke test" after every deploy; checkpoint 3 |
| `steady.js` | `make load-steady` | constant 8 req/s for 5 min | checkpoint 4 baseline; "low/steady" training runs |
| `rush.js` | `make load-rush` | one day in 10 min, peak 120 req/s at 10:00 | checkpoint 4 spike; overload scenario (with a higher peak); seasonal pre-scaling (commit 42) |

`steady.js` and `rush.js` send the same mix as a ticket site: 60 % route
search, 15 % search of all trains, 15 % home page, 10 % bookings
(`load/lib/booking.js`).

## Running

No install needed: the targets use `k6` from `PATH` if there is one, otherwise
the pinned `grafana/k6:0.54.0` image with host networking. They aim at the
booking-api NodePort (`http://<minikube ip>:30080`), found from the kubeconfig.

```bash
make smoke                                     # ~35 s, exit 0 only if nothing failed
make smoke SMOKE_DURATION=3m                   # checkpoint 3: run it across a rollout
make load-steady STEADY_RPS=15 STEADY_DURATION=10m
make load-rush RUSH_PEAK_RPS=150 RUSH_MINUTES=20
```

macOS/Windows (Minikube IP not reachable from the host):
`make smoke BOOKING_URL=$(minikube service -n booking booking-api --url)`

Every script first checks `/health` and stops at once with a clear message if
the app is not reachable, instead of printing thousands of connection errors.

## What counts as a failure

| Answer | Counted as |
|---|---|
| 2xx | ok |
| 409 sold out | ok. Every run books seats and the seed has ~1,900 in total, so long runs sell trains out |
| 429 search queue full, 5xx, timeouts | failed. This is what overload looks like |

| Script | Thresholds (exit code 99 when crossed) |
|---|---|
| smoke | no failed request, every check passes, search p95 < 500 ms |
| steady | < 1 % failed, p95 < 500 ms, under 0.1 dropped iterations per second (k6 kept up with the rate) |
| rush | none: failing at the peak is the point. Read the summary |

## The rush day

Each simulated hour lasts 25 s (10 min / 24): a 5 s ramp, then a 20 s hold, so
every hour is a clean bucket in Prometheus.

| Hours | Share of peak | At the default 120 req/s peak |
|---|---|---|
| 00–05 night | 3–8 % | 4–10 req/s |
| 06–09 morning climb | 15–75 % | 18–90 req/s |
| **10 booking window opens** | **100 %** | **120 req/s** |
| 11–17 | 40–85 % | 48–102 req/s |
| 18–19 evening bump | 50–60 % | 60–72 req/s |
| 20–23 | 10–35 % | 12–42 req/s |

Before k6 starts, `make load-rush` records the run for the pre-scaler
(guardian/guardian-loadprofile, docs/setup-guardian.md). The run also prints one
JSON line that maps Prometheus time back to the simulated hour:

```json
{"event":"rush-start","epoch":1797260000,"seconds_per_hour":25,"peak_rps":120,"rps_by_hour":[7,5,4,...]}
```

## Capacity measured on Minikube (4 CPUs, 2 pods at the HPA floor)

| Rate | Failed | p95 | HPA |
|---|---|---|---|
| 40 req/s | 0 % | 0.17 s | stays at 2 pods (CPU 5 %) |
| 100 req/s | 1.9 % (search 429s) | 1.3 s | 2 pods, CPU 49 % |
| 200 req/s | 49 % | 4.5 s | scales to 4, then 6 |

Those are sudden jumps from idle. The rush climbs over ~2 minutes instead, so
the HPA has time to react. A default run (`make load-rush`, 10 min) measured:

| | Night (00–05) | Peak (10–11) | Evening (19) |
|---|---|---|---|
| Request rate (Prometheus, 30 s window) | 4–7 req/s | **~106 req/s** | ~72 req/s |
| p95 | ~0.02 s | **0.20–0.22 s** | ~0.08 s |
| Pods | 2 | 2 → 5 (HPA, during the climb) | 5 |

25,763 requests, 0 failed. The peak is 10× the p95 of the night and needs the
HPA to more than double the pods: that is the "rush" level. For the overload
scenario, where requests must fail before help arrives, push the peak past
what 6 pods can carry or start it from a cold floor:
`make load-rush RUSH_PEAK_RPS=200`. If your machine is faster or slower,
measure with `make load-steady STEADY_RPS=<n> STEADY_DURATION=45s` and set
`RUSH_PEAK_RPS`.

The HPA scales down only after 5 minutes of low CPU. Wait for
`kubectl -n booking get hpa` to show 2 replicas again before a measured run.

## Checkpoint 4

1. `make load-steady` and note the baseline from Prometheus (queries in
   [setup-monitoring.md](setup-monitoring.md)): request rate, p95, CPU per pod.
2. `make load-rush`. The request rate and p95 rise to a clear peak about 4–5
   minutes in (simulated 10:00), and the Kibana dashboard shows the same spike
   in log volume and errors.

# Guardian

The guardian watches the `booking` release every 10 s, diagnoses what is wrong
and fixes it. This page grows with commits 33–38.

## Collector (commit 33)

`guardian/collector.py` reads seven raw signals: five from Prometheus, two from
the Kubernetes API.

| Signal | Unit | Source |
|---|---|---|
| `rps` | req/s | `sum(rate(http_requests_total{namespace="booking"}[1m]))` |
| `p95_s` | s | `histogram_quantile(0.95, …http_request_duration_seconds_bucket…[1m])` |
| `err` | ratio | 5xx share of requests over 1m, `or vector(0)` |
| `cpu` | cores | `avg(rate(container_cpu_usage_seconds_total{…}[1m]))` per booking-api pod |
| `mem_slope` | bytes/s | `max(deriv(container_memory_working_set_bytes{…}[3m]))` |
| `restart_count` | count | sum of container `restartCount` over the booking-api pods |
| `since_deploy_s` | s | now minus the `aiops/deployed-at` stamp on the Deployment's pod template |

The full queries are in `queries()`. They are the ones tested on Minikube in
commit 30. CPU and memory use the pod-level cAdvisor series, because the Docker
runtime has no per-container series. See `docs/setup-monitoring.md`.

Each sample also carries the context that features and rules need:

| Field | Why |
|---|---|
| `cpu_max` | the busiest pod's CPU. The CPU hog runs in **one** pod, so `cpu` (the average) shows only a part of it. Measured with the hog in 1 of 3 pods: the hog pod was at about 0.6–0.8 cores, `cpu` was 0.39. With `cpu > 0.8` the CPU-hog rule would never fire, so commit 35 should use `cpu_max` or a lower threshold. |
| `pod_restarts` | restarts per pod, so features.py can compute the *rise* over 5 min even when pods are replaced |
| `pods` | booking-api pods that are not terminating |
| `youngest_pod_age_s` | a new pod's memory grows for its first ~3 min, so the leak rule must ignore young pods |
| `deployed_by` | `jenkins`, `manual`, `ansible` or `collector` (the ML runs in commit 47) |
| `errors` | why a signal is `None` |

A signal that cannot be read is `None`, with the reason in `errors`.
`sample()` never raises, so the control loop keeps going. The rules must not
act on a `None`.

Edge cases:

| Case | Value |
|---|---|
| No traffic | `p95_s` is `None` (the quantile is NaN). `err` is `None` while there are request series but no requests in the last minute. |
| Chart default `deploy.at: "0"` | `since_deploy_s` is the time since 1970, so the bad-release rule cannot fire on it |
| After `helm rollback` | the old revision's stamp comes back, so `since_deploy_s` jumps up (by design, commit 19) |

### Run it

Outside the cluster, it uses `~/.kube/config` and Prometheus's NodePort:

```bash
python3.11 -m venv .venv && .venv/bin/pip install -r guardian/requirements.txt
GUARDIAN_PROM_URL=http://$(minikube ip):30090 .venv/bin/python -m guardian.collector            # one sample
GUARDIAN_PROM_URL=http://$(minikube ip):30090 .venv/bin/python -m guardian.collector --watch 10 # every 10 s
```

Inside the cluster, it uses its ServiceAccount and
`http://prometheus-server.monitoring.svc`. It needs `get` on deployments and
`list` on pods in `booking`. The guardian chart's RBAC (commit 37) covers both.

| Variable | Default |
|---|---|
| `GUARDIAN_PROM_URL` | `http://prometheus-server.monitoring.svc` |
| `GUARDIAN_NAMESPACE` / `GUARDIAN_DEPLOYMENT` | `booking` / `booking-api` |
| `GUARDIAN_POD_SELECTOR` | `app.kubernetes.io/name=booking-api` |
| `GUARDIAN_CADVISOR_SELECTOR` | `pod=~"booking-api-.+",container=""` (on a runtime with per-container series: `container="booking-api"`) |
| `GUARDIAN_PROM_TIMEOUT` | `3` seconds per query. The five queries run in parallel. |

### Tests

`guardian/tests/test_collector.py` runs in `make test` without a cluster.
Prometheus is a local HTTP server with canned answers, and the Kubernetes API
is faked.

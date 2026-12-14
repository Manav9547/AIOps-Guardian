# Prometheus (commit 29)

The Ansible `monitoring` role installs Prometheus in the cluster:

```bash
ansible-playbook ansible/site.yml --tags monitoring    # only this role
```

| Setting | Value | Where |
|---|---|---|
| Chart | `prometheus-community/prometheus` 25.30.2 (Prometheus v2.55.1) | `ansible/roles/monitoring/defaults/main.yml` |
| Namespace / release | `monitoring` / `prometheus` | " |
| Retention | `6h` (`-e monitoring_retention=12h` to change) | " |
| Scrape interval | `15s` (the chart default of 1m is too slow for `rate(...[1m])`) | " |
| Storage | 2 Gi PVC | " |
| Memory | request 256 Mi, limit 768 Mi | `tasks/main.yml` |
| UI | NodePort **30090** on Linux: `http://$(minikube ip):30090` | " |

Alertmanager, kube-state-metrics, node-exporter and pushgateway are turned
off; the guardian only needs cAdvisor and the app's own `/metrics`.

Running the role again changes nothing (`changed=0`). It upgrades the release
only when the chart version or the values differ.

## What it scrapes

| Job | Source |
|---|---|
| `kubernetes-nodes-cadvisor` | container CPU and memory for every pod (via the kubelet) |
| `kubernetes-pods` | any pod with the annotations `prometheus.io/scrape: "true"`, `prometheus.io/port`, `prometheus.io/path` |
| `kubernetes-apiservers`, `kubernetes-nodes`, `kubernetes-service-endpoints`, `prometheus` | chart defaults |

The booking pods are picked up once their chart has the scrape annotations
(commit 30). `helm/booking` sets them on the pod template (`metrics.scrape`,
on by default):

```yaml
prometheus.io/scrape: "true"
prometheus.io/port: "8000"
prometheus.io/path: /metrics
```

Check that every booking-api pod is a target and UP (one line per pod; the HPA
adds and removes pods, and Prometheus follows within a scrape interval):

```bash
kubectl get --raw '/api/v1/namespaces/monitoring/services/prometheus-server:http/proxy/api/v1/targets?state=active' \
  | python3 -c 'import json,sys; [print(t["labels"]["pod"], t["health"], t["lastError"]) for t in json.load(sys.stdin)["data"]["activeTargets"] if t["labels"]["job"]=="kubernetes-pods"]'
```

Measured with ~8 req/s of steady traffic: all five queries below return data,
and so do the two signals that come from the Kubernetes API (pod restarts, and
seconds since the `aiops/deployed-at` stamp).

**Memory slope right after a deploy.** New pods grow while they warm up: about
200 KB/s for the first ~3 minutes, then about 0. That is the same as the
starting leak threshold (200 KB/s), so the leak rule must not act on pods younger
than ~5 minutes, or a normal deploy can look like a leak.

## Check

```bash
# All targets and their health
kubectl get --raw '/api/v1/namespaces/monitoring/services/prometheus-server:http/proxy/api/v1/targets?state=active' \
  | python3 -c 'import json,sys; [print(t["labels"]["job"], t["health"]) for t in json.load(sys.stdin)["data"]["activeTargets"]]'

# Retention actually in use
kubectl get --raw '/api/v1/namespaces/monitoring/services/prometheus-server:http/proxy/api/v1/status/flags' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["storage.tsdb.retention.time"])'
```

Without the NodePort (macOS/Windows): `kubectl -n monitoring port-forward svc/prometheus-server 9090:80`.

## Queries on Minikube (important for the collector)

Minikube with the **Docker** container runtime has cAdvisor report CPU and
memory **per pod only**: there are no series with `container="booking-api"`.
Queries that filter on `container` return no data. Use the pod-level series
(`container=""`) and match the pod name instead:

| Signal | Query that works here |
|---|---|
| Request rate | `sum(rate(http_requests_total{namespace="booking"}[1m]))` |
| Error rate | `sum(rate(http_requests_total{namespace="booking",status=~"5.."}[1m])) / sum(rate(http_requests_total{namespace="booking"}[1m])) or vector(0)` |
| p95 latency | `histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{namespace="booking"}[1m])))` |
| CPU per pod | `avg(rate(container_cpu_usage_seconds_total{namespace="booking",pod=~"booking-api-.+",container=""}[1m]))` |
| Memory growth | `max(deriv(container_memory_working_set_bytes{namespace="booking",pod=~"booking-api-.+",container=""}[3m]))` |

`or vector(0)` matters: with no 5xx responses the error-rate query otherwise
returns nothing instead of 0.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Role stops at "Wait for the cAdvisor target" | `kubectl -n monitoring logs deploy/prometheus-server -c prometheus-server`; usually the pod is still starting on a busy VM. Run the role again |
| Pod `Pending` | Not enough memory on the node; stop ELK (`docker compose -f elk/docker-compose.yml stop`) or give Minikube more |
| A query returns no data | Check the label exists: `.../api/v1/label/container/values`; on Docker runtime use the pod-level queries above |
| Remove it | `helm -n monitoring uninstall prometheus` (the PVC goes with it) |

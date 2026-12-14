# Recorded metric fixtures (commit 34)

Real collector output from Minikube: one `Sample` as JSON per line, every 10 s.
The output of
`GUARDIAN_PROM_URL=http://$(minikube ip):30090 python -m guardian.collector --watch 10`.
They are recorded with traffic through the booking-api NodePort, with
faults switched on in the pods through `POST /admin/fault/{name}`.

`test_features.py` checks what each scenario looks like as features. The rules
(commit 35) are tested on the same files.

| File | Scenario | Traffic |
|---|---|---|
| `steady.jsonl` | no fault; the baseline | 8 req/s |
| `leak_under_load.jsonl` | `memory_leak` on in every pod | 13 req/s (1.6 × baseline) |
| `cpu_hog.jsonl` | `cpu_hog` on in **one** pod | 8 req/s |
| `slow_db.jsonl` | `slow_db` on in every pod (`pg_sleep(0.5)` per query) | 8 req/s |
| `restarts.jsonl` | uvicorn stopped (SIGTERM to PID 1) in one pod at about 30 s and 120 s; the container restarts each time. (SIGKILL does not work: Linux ignores it for PID 1 inside the container.) | 8 req/s, starting with the recording |
| `deploy.jsonl` | `helm upgrade` with a Jenkins deploy stamp at about 30 s; new pods warm up | 8 req/s |

There is no bad-release fixture. The app only answers 5xx on an unhandled
error, and the demo bad-release image is commit 43. Rule tests for it use a
steady sample with the error rate and deploy age changed.

Recorded on Minikube 1.34 (Kubernetes 1.31, Docker runtime, 3 CPUs) with
Prometheus scraping every 15 s, so neighbouring samples often repeat a value.
To record again, run the collector command above during the scenario and
replace the file. The tests check shapes and thresholds, not exact numbers.

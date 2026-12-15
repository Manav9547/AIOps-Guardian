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
| `mem_slope` | bytes/s | `max(deriv(container_memory_working_set_bytes{…}[1m]))` (was `[3m]` until commit 45) |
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

## Features (commit 34)

`guardian/features.py` turns each sample into the 7-feature vector that the
rules (commit 35) and the model (commit 49) use. The control loop calls
`features.build(collector.sample())`. `ml/collect.py` passes recorded samples
through `features.replay()`, so training and live use the same code.

| Feature | From the sample |
|---|---|
| `rps`, `cpu`, `mem_slope` | as collected |
| `p95_s`, `err` | as collected, or 0 when there is no traffic (< 0.05 req/s) |
| `restarts` | rise in restarts per pod over the last 5 min. Pods that appear after the guardian starts count from 0. Restarts from before it started do not count. Replaced pods are not a drop. |
| `since_deploy_s` | as collected, capped at 3600 s, so the chart's `"0"` stamp is "long ago" |

A feature the collector could not read stays `None` and is listed in
`missing`. `vector()` refuses an incomplete sample.

### What the recorded scenarios look like

These come from `guardian/tests/fixtures/`, real samples from Minikube with
steady traffic of 8 req/s:

| Scenario | What changes |
|---|---|
| steady | 8 req/s, p95 ≈ 20 ms, err 0, cpu ≈ 0.01, mem slope ≈ a few KB/s |
| leak under load | mem slope ≈ 420 KB/s, rps 1.6 × baseline, err 0, cpu low |
| CPU hog (one pod) | busiest pod 0.5–0.65 cores, average 0.1–0.2 (the HPA scales out) |
| slow DB | p95 ≈ 735 ms (about 37 × baseline), cpu ≈ 0.01 |
| restarts | 0 → 1 → 2, back to 1 five minutes after the first crash |
| deploy | `since_deploy_s` resets; new pods grow > 200 KB/s until about 2 min old |

For commit 35:
- New pods (after a deploy, or an HPA scale-out) look like a leak for about
  2–3 min. The leak rule must ignore samples where `youngest_pod_age_s < 300`.
- The CPU hog never reaches 0.8 cores, even in its own pod. Use `cpu_max`
  with a threshold of about 0.5.

## Rules (commit 35)

`guardian/rules.py` runs ordered rules, and the first match wins. The control
loop calls `label, confidence, source, reason = rules.diagnose(f)`.

| # | Label | Fires when (defaults) | Guide's starting value |
|---|---|---|---|
| 1 | `bad_release` | err > 5 % and deploy < 600 s ago | same |
| 2 | `memory_leak` | mem slope > 200 KB/s for 3 cycles in a row, err < 2 %, **youngest pod ≥ 300 s** | no pod-age guard |
| 3 | `cpu_hog` | **busiest pod > 0.4 cores** and rps < 1.3 × B | average > 0.8 |
| 4 | `slow_dependency` | p95 > 3 × B **and > 0.25 s**, CPU < 0.5 | no 0.25 s floor |
| 5 | `overload` | rps > 1.5 × B, **CPU > 0.12**, err < 2 % | CPU > 0.6 |
| 6 | `normal` | none of the above | |

B is the baseline: 8 req/s and p95 20 ms, taken from `steady.jsonl`. Replace
these with the Checkpoint 4 numbers. Every threshold can be set without a code
change, through `GUARDIAN_<FIELD>` (for example `GUARDIAN_BASE_RPS=12` or
`GUARDIAN_HOG_CPU_MAX=0.5`). The fields are in `Thresholds`.

A missing feature never fires a rule. If nothing fires and a feature is
missing, the label is `normal` with confidence 0.5.

Labels per cycle on the recordings (`.` = normal, L = leak, H = CPU hog, S = slow dependency):

```
steady           ........................
leak_under_load  ..........LLLLLLLLLLLLLLLLLLLL   (never overload)
cpu_hog          ...HHHHHHHHHHHHHHHHHH
slow_db          .SSSSSSSSSSSSSSSSSSSS
restarts         ..........................................
deploy           ..........................................   (warm-up is not a leak)
```

**Still to tune.** There is no recording of overload or of a bad release yet.
The tests change steady samples for both.
- `overload_cpu = 0.12` is the HPA target (60 % of the 200m request). The
  guide's 0.6 cores is never reached, because steady traffic uses about 0.02
  cores per pod. Check it against a `make load-rush` run (Checkpoint 4).
- At the rush peak, p95 rises about 10 × (B's note in `load/rush.js`). If that
  goes above 0.25 s while CPU stays under 0.5, rule 4 fires before rule 5.
  Record a rush and check.
- The bad-release fixture comes with the demo image (commit 43).

## Control loop (commit 38)

`python -m guardian.main` is the guardian chart's command. It runs a cycle
every 10 s.

1. Read `guardian-control` (`guardian/control.py`) to get `paused` and `dry_run`.
2. Take a sample, then build the features and the diagnosis.
3. Log the decision.
4. Unless paused, in cooldown or in lockout, run `actions.apply(label, dry_run=..., since_deploy_s=...)`.

| Rule | How |
|---|---|
| One action at a time | Actions run in the loop's own thread, at most one per cycle. |
| 90 s cooldown | After any action: also a failed one, and also in dry-run, so dry-run logs what live would do. |
| No second rollback within 10 min | The lockout starts when `result.rolled_back` is true, which includes a rollback where helm failed half-way. During the lockout, a `bad_release` is skipped. A leak or CPU hog gets a rolling restart instead of a rollback: `apply()` is called without the deploy age. |
| HPA floor after a rollback | `actions.rollback()` re-applies the floor that was live before it (commit 36). |
| Pause | Decisions are logged, and nothing is done. The guardian acts within one cycle of `paused: "false"`. |
| Dry-run | Actions only report what they would do. A dry-run rollback starts no lockout. |
| Control unreadable or malformed | The guardian keeps the last `paused` value and switches to dry-run. Before the first good read, it is not paused and in dry-run. A `control` WARNING line gives the reason. |
| SIGTERM | The current cycle and its action finish, then the guardian exits. |

Settings: `GUARDIAN_INTERVAL_S` (10), `GUARDIAN_COOLDOWN_S` (90),
`GUARDIAN_LOCKOUT_S` (600), `GUARDIAN_HEARTBEAT_S` (60). From the chart:
`GUARDIAN_CONTROL_NAMESPACE` and `GUARDIAN_CONTROL_CONFIGMAP`.

### Decision log

One JSON line per event on stdout, in the same shape as the app's logs. That
means Logstash takes the event's time from `time` (the guide's example says `ts`).

| `event` | When |
|---|---|
| `start`, `stop` | the loop starts or exits; `start` lists the thresholds |
| `control` | `paused` or `dry_run` changed, or the ConfigMap could not be read (WARNING) |
| `decision` | the diagnosis changed |
| `heartbeat` | every 60 s while the diagnosis stays the same |
| `action` | an action ran, or would have run in dry-run: `action`, `result` (`ok`/`failed`), `detail`, `rolled_back`, `bad_tag`, ... |
| `skipped` | an action was held back because the guardian is paused or in lockout; logged once per reason, not every cycle |
| `error` | a cycle failed; the loop continues |

Every line also has `diagnosis`, `confidence`, `source`, `reason` and
`features`. While a cooldown or lockout runs, it also has `cooldown_left_s` or
`lockout_left_s`.

```json
{"time": "2026-12-11T10:42:07.512Z", "level": "INFO", "component": "guardian", "event": "action",
 "message": "memory_leak -> restart (ok): restarted deployment/booking-api (rolling)",
 "diagnosis": "memory_leak", "confidence": 1.0, "source": "rules", "reason": "memory +421 KB/s for 3 cycles",
 "features": {"rps": 12.6, "p95_s": 0.017, "err": 0.0, "cpu": 0.02, "mem_slope": 420815, "restarts": 0,
              "since_deploy_s": 908},
 "action": "restart", "dry_run": false, "result": "ok", "rolled_back": false, "cooldown_s": 90}
```

Run it locally against Minikube, using `~/.kube/config`, Prometheus's NodePort
and the guardian chart's ConfigMap:

```bash
GUARDIAN_PROM_URL=http://$(minikube ip):30090 GUARDIAN_ADMIN_TOKEN=... .venv/bin/python -m guardian.main
```

## Blocked versions (commit 40)

After a real rollback, the guardian adds the image tag it rolled back from
(`result.bad_tag`) to the ConfigMap **`booking/blocked-versions`**. The pipeline
refuses to deploy those tags (commit 41). This also happens when helm failed
half-way, because the diagnosis says the tag is bad. A dry-run blocks nothing.

The ConfigMap has one key per blocked tag. Its value is a JSON record:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: blocked-versions
  namespace: booking
  labels: {app.kubernetes.io/managed-by: guardian, app.kubernetes.io/part-of: aiops-guardian}
data:
  0badc0ffee00: '{"blocked_at": "2026-12-11T10:42:07Z", "by": "guardian", "diagnosis": "bad_release", "revision": 7, "rolled_back_to": "a1b2c3d4e5f6"}'
```

- **Created by the guardian on the first block.** It is not part of the booking
  Helm release, so a `helm rollback` can never roll the list back.
- **Adding a tag is one patch.** There is no read-modify-write, and the
  guardian's Role allows `get`, `patch` and `create` on ConfigMaps in `booking`.
- **`latest` and `dev` are never blocked.** They name no single build, and
  blocking one would stop every later deploy.
- **A failure to block does not fail the rollback.** The reason is in the
  action's `steps`, and the decision-log line has `"blocked": true` only when
  the tag was blocked.

To check a tag (for commit 41), look up its key. It is empty when the tag is not blocked:

```bash
kubectl -n booking get configmap blocked-versions -o "jsonpath={.data['$TAG']}" 2>/dev/null
```

List or unblock tags, for example after a wrong diagnosis:

```bash
python -m guardian.actions blocked
python -m guardian.actions unblock 0badc0ffee00 --apply      # without --apply: dry-run
```

## ML data collection (commit 45)

`ml/collect.py` runs the guide's short collection plan: **54 runs**, split by
`--part 1` / `--part 2`, about 75 min per part. Each part runs 3
`load/rush-short.js` runs (normal + overload) and 6 runs of each fault, at low
(4 req/s), steady (8) and peak (120) load. The memory leak runs 4 times by
switch and 2 times by deploying the `demo/leak` image. Bad release always
deploys the `demo/bad-release` image. The `memory_leak` deploy runs are spread
so that both parts together have 4 at each load.

```bash
.venv/bin/python -m ml.collect --part 1 --plan              # the runs and the time, no cluster
make collect PART=1 LEAK_TAG=<sha> BAD_TAG=<sha> PYTHON=.venv/bin/python
```

- **A fault run** (~2 min): 10 s reset → inject → 45 s warm-up (discarded) →
  13 windows, one every 5 s. Deploy runs use `helm upgrade --reuse-values` with
  `deploy.by=collector`, start the warm-up once the rollout is done, and end with
  `helm rollback` to the revision before.
- **A rush run** (~5 min): `rush-short.js` logs its stage table at start. Hold
  windows at or below the steady rate are labelled `normal`, and the peak hold
  `overload`. Ramps and the first 20 s of each hold are discarded, because the
  1m rates are still catching up then. `make load-rush-short` does **not**
  record the run for the pre-scaler (commit 42).
- **Rows** come from `guardian/features.py`, the same code the guardian uses.
  The CSV columns are `machine, part, run_id, label, load, method, t_s, time`,
  the 7 features, then `cpu_max, youngest_pod_age_s, pods`. Each `run_id` starts
  with the machine name. The default file is `ml/data/<machine>-part<N>.csv`.
- **Resume:** each run's rows are written when the run finishes. If the run
  stops (Ctrl-C, or free memory below `--min-mem-mb`), it cleans up first:
  faults off, release rolled back, load stopped. The same command then skips the
  finished runs.
- The guardian is put in **dry-run** at the start and stays in it.
- Guide fallback: `ARGS="--runs-per-fault 8"` (~1 h 30 in total).

Before collecting (guide):
1. Stop Jenkins and Kibana. Keep Elasticsearch, Logstash and Filebeat running.
2. Both laptops must be on the same commit, with the same images and tags.
3. Do one run of each kind by hand and check the CSV.
4. Watch that the laptop does not swap during a leak run.

**Memory slope is now `[1m]`** (it was `[3m]`), in the guardian and the runner
alike. A leak shows within a minute, but the slope is noisier, and a new pod's
warm-up growth shows more sharply. The rule thresholds (commit 35) were tuned
on `[3m]`. Check the leak rule (200 KB/s, 3 cycles, pods ≥ 5 min) against the
first collected runs. The recorded test fixtures in `guardian/tests/fixtures`
are still from `[3m]`.

## Training (commit 47)

```bash
uv pip install --python .venv/bin/python -r ml/requirements.txt   # scikit-learn 1.9
.venv/bin/python -m ml.train        # ml/data/training.csv, or the *-part*.csv files merged
```

- **Model:** a random forest (200 trees, balanced class weights) on the 7
  features, as in the guide.
- **Evaluation:** 4-fold `GroupKFold` by `run_id`. All windows of a run, and
  both labels of a rush run, land in the same fold, so the score measures
  runs the model has never seen.
- **Prints:** the accuracy of each fold, `accuracy <mean> ± <spread> over 4
  folds`, a confusion matrix of the cross-validated predictions, and the
  accuracy per load level (the peak-load runs included).
- **Final model:** fitted on all runs and saved to `guardian/model.joblib` as
  `{model, features, labels, cv, trained_on, sklearn}`. It is not committed
  (`*.joblib` is gitignored); CI builds it with `make train` (commit 48), and
  commit 48 gates on `cv["mean"]`.

### Result

`ml/data/training.csv` (commit 46): 41 runs, 652 windows, one machine; 9 runs
per fault (3 at each load level) and 5 rush runs. Part 1 was cut to 14 of its
27 runs (`ml/DATA.md`); that is still above the guide's fallback of 8 runs per
fault.

| | Both parts (41 runs) | Part 2 only (27 runs) |
|---|---|---|
| Folds | 0.91, 1.00, 0.97, 0.99 | 1.00, 0.87, 0.70, 0.71 |
| Accuracy | **0.97 ± 0.04** | 0.82 ± 0.12 |
| By load | low 0.99, steady 1.00, rush 0.99, **peak 0.88** | low 1.00, steady 0.96, rush 0.84, peak 0.50 |

Confusion matrix (rows: true label, columns: predicted), cross-validated:

| | normal | overload | cpu_hog | memory_leak | slow_dep. | bad_release |
|---|---|---|---|---|---|---|
| **normal** | 100 | 0 | 0 | 0 | 0 | 0 |
| **overload** | 0 | 88 | 1 | 1 | 0 | 0 |
| **cpu_hog** | 0 | 0 | 110 | 0 | 1 | 0 |
| **memory_leak** | 0 | 11 | 6 | 100 | 0 | 0 |
| **slow_dependency** | 0 | 0 | 0 | 0 | 117 | 0 |
| **bad_release** | 1 | 0 | 0 | 0 | 0 | 116 |

Where it goes wrong: a **memory leak at peak load**. 17 of the 20 wrong
windows are in two of the three peak-load leak runs: `p2-16` entirely (13
windows, called overload or cpu_hog) and 4 windows of `p1-10`. At 120 req/s
the extra CPU and memory churn of the traffic hide the leak's slope. The rest
are single windows. Part 1 roughly doubled the accuracy at peak (0.50 → 0.88)
and fixed the leak-by-deploy runs that part 2 alone called `bad_release`.

What to claim (guide): 0.97 ± 0.04 over 4 folds, from 41 runs on one machine,
for the six classes injected on this setup, not faults in general.

## CI gate (commit 48)

The Jenkins stage **Train model** runs after Test and before Build images:

```bash
make train                     # MIN_ACCURACY=0.90 by default
make train MIN_ACCURACY=0.99   # e.g. to see the gate fail
```

- **Where it runs:** in the test image (`app/Dockerfile`, target `test`), which
  now has scikit-learn and the kubernetes client from `ml/requirements.txt`.
  The test image also runs the `ml/tests` training tests in `make test`.
- **The gate:** `ml/train.py --min-accuracy`. A cross-validated mean below the
  target prints `gate: FAIL`, exits 2 and fails the build; no model is
  written, and a stale one is removed.
- **The model:** on a pass, `guardian/model.joblib` is written and archived
  on the build. `make images` bakes it into the guardian image at
  `/srv/guardian/model.joblib`. An image built without `make train` has no
  model and warns; the guardian then uses its rules only (commit 49).
- **The target, 0.90:** set from the first real result on the full data,
  0.97 ± 0.04 (folds 0.91–1.00): just below the worst fold, so normal
  fold-to-fold variation passes, while a real regression fails; the part-2-only
  model (0.82) would have failed it. Training is seeded, so the same data and
  code always score the same; the gate trips only when a change to the data,
  the features or `ml/` makes the model worse.
- **Deploys:** a change under `ml/` now counts as a guardian change in
  `ci/changed.sh`, because new data or training code means a new model in
  the guardian image.
- **Version pin:** scikit-learn is pinned once, in
  `guardian/requirements.txt` (`ml/requirements.txt` includes it), so the
  image loads the model with the version that trained it.

## ML diagnosis (commit 49)

`guardian/classifier.py` puts the model in front of the rules. Every cycle the
rules run (so the leak rule's 3-cycle streak stays current), and the model's
answer is used only when all of these hold; otherwise the rules decide:

| Check | Otherwise |
|---|---|
| a model is loaded (`/srv/guardian/model.joblib`, features match `FEATURES`) | rules only, one warning at start |
| no feature is `None` | `model skipped, missing …` |
| best class probability ≥ 0.6 | `model unsure: <label> <p> < 0.60` |
| `cpu_hog`: busiest pod > 0.4 cores, and above 1.5 × base rps also p95 > 0.25 s | `model overruled: …` |
| `bad_release`: error rate > 2 % | `model overruled: …` |

The two evidence checks use the rules' own thresholds and cover where the model
is weak (commit 47): at high load every class has high CPU and the model calls
other faults `cpu_hog`; a leak right after a deploy can look like a bad
release. A hog under load shows in latency (part 2: p95 ≥ 0.64 s at peak),
plain overload does not (rush: ≤ 0.23 s), so overload in the rush keeps its
floor raise instead of getting a restart.

Cross-validated on `training.csv` (41 runs; 4-fold by run, a fresh rule state
per run), share of windows that get the right action:

| Load | Rules only | Model + rules |
|---|---|---|
| low | 0.86 | **0.99** |
| steady | 0.87 | **1.00** |
| peak | 0.57 | **0.81** |
| rush | 0.96 | **0.99** |

- **The latency check** matters in the rush: on part 2 alone the model called
  a third of the overload windows `cpu_hog` with confidence ≥ 0.6, and the
  rush score was 0.86 without the check, 1.00 with it.
- **What the 0.6 threshold costs:** at peak the model alone is right on 0.88 of
  the windows. All the peak windows lost on the way are ones where the model was
  right but unsure (0.30–0.54) and the rules were wrong (a CPU hog at peak looks
  like overload to them). None comes from the evidence checks. Lowering
  `GUARDIAN_ML_MIN_CONFIDENCE` would win them back, at the price of trusting
  the model where it has the least data.

A slow dependency at peak load that the model has never seen ends up as
`slow_dependency` in every window (the model is unsure, the rules decide), so
the cache goes on (`test_a_real_model_on_unseen_slow_dependency_at_peak_still_gets_the_cache`).

**Decision log.** Every `decision`, `heartbeat`, `skipped` and `action` line
has `diagnosis`, `confidence` (0–1), `source` (`"ml"` or `"rules"`) and
`reason`; when the rules decided over the model, the reason says why. The
`start` line adds `model` (path, `trained_on`, `cv`, `sklearn`, classes, or
`null`) and `min_confidence`.

**Settings** (environment): `GUARDIAN_ML=off` (rules only),
`GUARDIAN_MODEL` (path), `GUARDIAN_ML_MIN_CONFIDENCE` (default 0.6).

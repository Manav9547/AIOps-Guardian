# AIOps Guardian

A train-booking API on Kubernetes, watched by a **guardian** that tells normal
overload apart from real faults and fixes each one the right way:

| Diagnosis        | Guardian action                                   |
|------------------|---------------------------------------------------|
| Overload         | Raise the HPA floor; shrink search slots at max   |
| CPU hog          | Roll back if recently deployed, else restart      |
| Memory leak      | Rolling restart; roll back if recently deployed   |
| Bad release      | `helm rollback booking` and block the image tag   |
| Slow dependency  | Cache mode for `/search`; no scaling              |

A random-forest classifier makes the diagnosis, with ordered rules as the
fallback when it is unsure. Every change ships through Jenkins → Docker Hub →
Helm; the pipeline also retrains the model and fails if its cross-validated
accuracy drops. Secrets live in Vault, metrics in Prometheus, logs and the
guardian's decisions in ELK.

```
 push ─► GitHub ─► Jenkins: lint, test, train + gate, build, push, deploy, smoke
                                                     │
                     Docker Hub ◄────────────────────┘
                         │ helm upgrade
 ┌───────────── Minikube ▼ ─────────────────────────────────────────────┐
 │  booking:    booking-api pods (HPA 2..6) + Postgres   ◄── chaos panel │
 │  vault:      secrets ──► Vault Agent in the pods                      │
 │  monitoring: Prometheus (cAdvisor + /metrics), Filebeat               │
 │  guardian:   collect → features → ML or rules → act (every 10 s)      │
 └────────────────────────────┬─────────────────────────────────────────┘
                              │ logs (Filebeat → Logstash)
                ELK on the host: Elasticsearch, Logstash, Kibana dashboards
```

---

## Contents

1. [What you need](#1-what-you-need)
2. [Quick look without a cluster](#2-quick-look-without-a-cluster-5-minutes)
3. [Full setup from a fresh clone](#3-full-setup-from-a-fresh-clone)
4. [Using it](#4-using-it)
5. [The demo](#5-the-demo)
6. [Results](#6-results)
7. [macOS and Windows](#7-macos-and-windows)
8. [Troubleshooting](#8-troubleshooting)
9. [Reference](#9-reference)

---

## 1. What you need

**Machine.** Everything together (Minikube, ELK, Jenkins, a browser) needs
about **12 GB RAM and 6 CPUs**. On a VM, set that in VirtualBox: power off →
Settings → System.

| Tested on | Result |
|---|---|
| VM, 8 GB RAM, 15 vCPUs, Minikube 4 GB | Everything, including the release scenarios and ML data collection |
| VM, 5.4 GB RAM, 3–4 vCPUs, Minikube 3 GB | App, guardian, scenarios 1–4 and the pipeline, **one part at a time** (stop ELK or Jenkins). Under full load it ran out of memory and rebooted. |

**Software.**

| Tool | Needed for | Install |
|---|---|---|
| Docker (usable without sudo), Docker Compose v2 | everything | [docs.docker.com](https://docs.docker.com/engine/install/); then `sudo usermod -aG docker $USER` and log in again |
| git, make, curl | everything | `sudo apt install -y git make curl` |
| Ansible core 2.17 (Python 3.10+) | building the platform | [docs/setup-ansible.md §2](docs/setup-ansible.md#2-install-ansible) |
| Jenkins LTS on Java 21 | the pipeline | [docs/setup-jenkins.md](docs/setup-jenkins.md) |
| A Docker Hub account and access token | pushing images | hub.docker.com → Account settings → Personal access tokens |

Minikube, kubectl and Helm are installed by the playbook, into `~/.local/bin`.
k6 runs from its Docker image if it is not installed.

Check what you have:

```bash
make versions
```

---

## 2. Quick look without a cluster (5 minutes)

The booking API and its chaos panel run with Docker Compose alone:

```bash
git clone https://github.com/Manav9547/AIOps-Guardian.git
cd AIOps-Guardian
make dev-up          # creates .env from .env.example, starts the app and Postgres
```

| Open | What |
|---|---|
| <http://localhost:8000/chaos> | Chaos panel: switch the faults on and off. Admin token: `dev-admin-token-change-me` (`ADMIN_TOKEN` in `.env`) |
| <http://localhost:8000/docs> | API (Swagger): try `/search` and `/book` |
| <http://localhost:8000/metrics> | Prometheus metrics |

```bash
make test            # all tests, in a container with Postgres
make lint            # ruff
make dev-down        # stop (keeps the database)
```

Nothing reacts to a fault here: the guardian, Prometheus and ELK need the
cluster (section 3).

---

## 3. Full setup from a fresh clone

About **1 hour** the first time, mostly downloads. Each step links to the
detailed guide.

### 3.1 Clone

```bash
git clone https://github.com/Manav9547/AIOps-Guardian.git
cd AIOps-Guardian
export DOCKER_USER=<your-dockerhub-user>       # add to ~/.bashrc
```

### 3.2 Platform: Minikube, Vault, Prometheus, ELK (one command, ~10 min)

```bash
read -rs DOCKERHUB_TOKEN && export DOCKERHUB_TOKEN     # paste the token; not saved in history
ansible-playbook ansible/site.yml
```

| Role | Does | Guide |
|---|---|---|
| `minikube` | Minikube (Docker driver, 4 CPUs, 8 GB, Kubernetes 1.31) + metrics-server | [setup-ansible.md](docs/setup-ansible.md) |
| `vault` | Vault (dev mode), seeded with the DB password, the admin token and your Docker Hub token | [setup-vault.md](docs/setup-vault.md) |
| `app` | Namespaces; first install of the booking release (needs an image, see 3.4) | [setup-ansible.md §5](docs/setup-ansible.md#5-the-app-role-commit-22) |
| `monitoring` | Prometheus, scraping cAdvisor and the pods | [setup-monitoring.md](docs/setup-monitoring.md) |
| `elk` | Elasticsearch, Logstash and Kibana on this machine, data view and dashboards | [setup-elk.md](docs/setup-elk.md) |

Smaller machine: `-e minikube_memory_mb=4096`. Without ELK: `--skip-tags elk`.
Running it again is safe. **Vault is in dev mode and forgets everything when
it restarts**; run the playbook again after a restart (`--tags vault`; the
token is only needed the first time).

### 3.3 Jenkins (~20 min)

Follow [docs/setup-jenkins.md](docs/setup-jenkins.md):

1. Install Jenkins LTS natively (§3) and give it Docker (§4).
2. Plugins and a pipeline job on this repository's `main` (§5–6).
3. Docker Hub credentials from Vault: add the AppRole as the Jenkins
   credential `vault-approle` (§10).
4. Cluster access for deploys: `make jenkins-kube-access` (sudo, §11).
5. Optional, builds on every push: the GitHub webhook through smee.io
   ([setup-webhook.md](docs/setup-webhook.md)), or poll SCM every minute.

### 3.4 First build: images, model, deploy (~10 min)

Click **Build Now**. The first build deploys everything:

```
Checkout → Lint → Test → Train model → Blocked tag? → Build images → Push images
         → Deploy booking → Deploy guardian → Smoke test
```

- **Train model** trains the classifier on `ml/data/training.csv` with 4-fold
  cross-validation and fails the build below `MIN_ACCURACY` (0.90). The model
  is baked into the guardian image.
- The guardian starts **in dry-run**: it diagnoses and logs, and only says
  what it would do. Turn on real actions with `make guardian-live` (4.3).

If the `app` role in 3.2 stopped with "None of the last 30 commits ... has an
image", that is expected before the first build: run it again afterwards
(`ansible-playbook ansible/site.yml --tags app`).

**Without Jenkins**, the same steps by hand:

```bash
make lint test train
make images push TAG=$(git rev-parse --short=12 HEAD)
make deploy-booking deploy-guardian TAG=$(git rev-parse --short=12 HEAD)
make smoke
```

### 3.5 Logs to Kibana

```bash
make filebeat        # Filebeat DaemonSet → Logstash on this machine
```

### 3.6 Check

```bash
kubectl -n booking get pods,hpa              # 2 booking-api pods, Postgres, HPA 2..6
curl http://$(minikube ip):30080/health      # {"status":"ok","db":"ok"}
make guardian-status                         # paused=false dry_run=true, latest decisions
```

---

## 4. Using it

### 4.1 Where things are (Linux)

| What | URL |
|---|---|
| Booking API | `http://$(minikube ip):30080` |
| Chaos panel | `http://$(minikube ip):30080/chaos` |
| Prometheus | `http://$(minikube ip):30090` |
| Kibana | <http://localhost:5601> |
| Kibana: Booking API activity | <http://localhost:5601/app/dashboards#/view/aiops-booking-activity> |
| Kibana: Guardian decisions | <http://localhost:5601/app/dashboards#/view/aiops-guardian-decisions> |
| Jenkins | <http://localhost:8080> |

The chaos panel's admin token comes from Vault:

```bash
kubectl -n vault exec vault-0 -c vault -- sh -c \
  'VAULT_TOKEN=$VAULT_DEV_ROOT_TOKEN_ID vault kv get -mount=secret -field=token booking/admin'
```

### 4.2 Causing faults

| How | Command |
|---|---|
| Chaos panel | click a fault on or off |
| Script, all pods | `demo/fault.sh slow_db on all` / `demo/fault.sh cpu_hog on one` |
| Everything off | `demo/fault.sh all off` |
| Show faults, cache and slots per pod | `demo/fault.sh state` |
| Load | `make load-steady` (8 req/s), `make load-rush` (a day in 10 min, peak 120 req/s) |
| Bad or leaky release | deploy the `demo/bad-release` or `demo/leak` branch's image ([demo/README.md](demo/README.md)) |

### 4.3 Controlling the guardian

| Command | Effect |
|---|---|
| `make guardian-status` | pause and dry-run state, latest decisions and actions |
| `make guardian-dry-run` / `make guardian-live` | only log what it would do / take real actions |
| `make guardian-pause` / `make guardian-resume` | stop / resume all actions (decisions are still logged) |
| `kubectl -n guardian logs deploy/guardian -f` | the decision log, one JSON line per event |

The ML part: `GUARDIAN_ML=off` runs on the rules only;
`GUARDIAN_ML_MIN_CONFIDENCE` (default 0.6) sets when the rules take over
([docs/guardian.md](docs/guardian.md)).

---

## 5. The demo

```bash
make demo-reset      # clean state in under 2 minutes: faults off, cache off, slots 5,
                     # HPA floor 2, blocked list empty, guardian resumed and live
```

The six scenarios, what to cause and what the guardian should do, are in
[docs/scenarios.md](docs/scenarios.md). Run `make demo-reset` before each one
that deploys a release: a rollback starts a 10-minute lockout. All six end
to end, with logs: `python3 demo/run_scenarios.py --help`.

Watch it in three places: the chaos panel (the cause), `make
guardian-status` or the **Guardian decisions** dashboard (diagnosis,
confidence, ML or rules, action), and the API's own dashboard (the effect).

---

## 6. Results

**The guardian (commit 43, [docs/scenarios.md](docs/scenarios.md)).** All six
scenarios diagnosed and fixed:

| Scenario | Detected after | Action |
|---|---|---|
| Slow DB | 20 s | cache on; p95 683 ms → 6 ms with the fault still on |
| Memory leak under load | 110 s, never called overload | rolling restart |
| CPU hog in one pod | 40 s | rolling restart |
| Overload (rush, ~107 req/s) | at the peak | HPA floor 2 → 4 |
| Bad release | 43 s after the deploy | rollback, tag blocked |
| Leaky release | 403 s after the deploy | rollback, tag blocked |

**The classifier (commits 45–49, [docs/guardian.md](docs/guardian.md)).**
41 labelled runs (652 five-second windows) of the six classes at three load
levels. 4-fold cross-validation, grouped by run so the model is always tested
on runs it has not seen: **accuracy 0.97 ± 0.04**; 0.88 at peak load, where
a memory leak can look like overload. There the guardian checks the evidence
and falls back to the rules.

**Limits.** The data comes from one machine and covers the six faults
injected on this setup, not faults in general. Vault runs in dev mode. The
whole stack needs more memory than a small laptop VM has.

---

## 7. macOS and Windows

The project was built and tested on Ubuntu. On Docker Desktop the Minikube IP
is not reachable from the host, so a few things change:

| | macOS | Windows |
|---|---|---|
| Where to run | natively, with Docker Desktop | **WSL2 with Ubuntu**; follow the Linux steps inside it, with Docker Desktop's WSL integration on |
| Ansible | `brew install pipx && pipx install 'ansible-core==2.17.*'` | as on Linux, inside WSL |
| Jenkins | Homebrew ([setup-jenkins.md §3](docs/setup-jenkins.md#macos)) | inside WSL, with systemd on ([§3](docs/setup-jenkins.md#windows)) |
| Booking API, chaos panel | `minikube service -n booking booking-api --url`; then `BOOKING_URL=<that url>` for `make smoke` and the load tests | same |
| Vault from the host | keep `make vault-forward` running; Jenkins: global environment variable `VAULT_ADDR=http://127.0.0.1:8200` | same |
| Prometheus | `kubectl -n monitoring port-forward svc/prometheus-server 9090:80` → <http://localhost:9090> | same |
| Webhook relay | drop `--network host` ([setup-webhook.md](docs/setup-webhook.md)) | as on Linux |

---

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| `permission denied` from Docker | `sudo usermod -aG docker $USER`, log out and in |
| Machine freezes or reboots under load | Too little memory: stop what you are not using (`docker compose -f elk/docker-compose.yml stop`, `sudo systemctl stop jenkins`), or give the VM more |
| Pods fail with `password authentication failed`, or `/vault/secrets` is empty | Vault restarted and forgot its secrets: `ansible-playbook ansible/site.yml --tags vault`, then delete the booking pods |
| `make train` fails with `gate: FAIL` | The model got worse than `MIN_ACCURACY`: check what changed in `ml/` or the features |
| `check-blocked` fails the build | The guardian rolled this image back. Fix the code, or unblock: `python -m guardian.actions unblock <tag> --apply` |
| The guardian does nothing | `make guardian-status`: it may be paused, in dry-run, in a cooldown (90 s) or a rollback lockout (10 min) |
| Kibana shows no guardian lines | `make filebeat`, and check that Logstash is up: `docker compose -f elk/docker-compose.yml ps` |

Each setup guide has its own troubleshooting table.

---

## 9. Reference

### Documentation

| Guide | Covers |
|---|---|
| [setup-ansible.md](docs/setup-ansible.md) | the playbook, Minikube, the first app install |
| [setup-vault.md](docs/setup-vault.md) | secrets, Vault Agent, the Jenkins AppRole |
| [setup-jenkins.md](docs/setup-jenkins.md) | Jenkins install, job, credentials, cluster access |
| [setup-webhook.md](docs/setup-webhook.md) | GitHub → smee.io → Jenkins |
| [setup-monitoring.md](docs/setup-monitoring.md) | Prometheus and the queries the guardian uses |
| [setup-elk.md](docs/setup-elk.md) | ELK, Filebeat, the Kibana dashboards |
| [setup-guardian.md](docs/setup-guardian.md) | guardian chart, permissions, actions, pause and dry-run |
| [setup-prescale.md](docs/setup-prescale.md) | seasonal pre-scaling |
| [guardian.md](docs/guardian.md) | collector, features, rules, control loop, ML data, training, gate |
| [load-testing.md](docs/load-testing.md) | k6 tests and measured capacity |
| [scenarios.md](docs/scenarios.md) | the six demo scenarios and their results |
| [ml/DATA.md](ml/DATA.md) | the training data card |

### Make targets

`make help` lists them all. The main ones:

| Target | Does |
|---|---|
| `dev-up`, `dev-down` | app + Postgres with Docker Compose |
| `lint`, `test` | ruff; the tests in a container with Postgres |
| `train` | train the classifier, gate on accuracy, write `guardian/model.joblib` |
| `images`, `push` | build and push `booking-api` and `aiops-guardian` tagged `$(TAG)` |
| `deploy-booking`, `deploy-guardian` | `helm upgrade` either release to `$(TAG)` |
| `smoke`, `load-steady`, `load-rush` | k6 tests |
| `guardian-status`, `-pause`, `-resume`, `-dry-run`, `-live` | control the guardian |
| `demo-reset` | clean demo state |
| `collect` | collect labelled ML data (≈70 min per part) |

### Pinned versions

| Tool | Version |
|---|---|
| Python / FastAPI | 3.11 / 0.115 (one uvicorn worker per pod) |
| Postgres | 16 |
| Minikube / Kubernetes | 1.34 (Docker driver) / 1.31 |
| Helm / kubectl / Ansible core | 3.16.4 / 1.31.0 / 2.17 |
| Jenkins | LTS 2.580.2 on Java 21 |
| Elastic stack | 8.15.3 |
| Prometheus chart | `prometheus-community/prometheus` 25.x |
| Vault chart / Vault | `hashicorp/vault` 0.28.1 / 1.17.2, dev mode |
| k6 / scikit-learn | 0.54 / 1.9 |

Infrastructure images are never `latest`. The app image is also pushed as
`latest`, but deploys always use the commit SHA.

### Repository layout

```
├── app/            Booking API (FastAPI): search, book, payment, /health, /metrics, /chaos
├── guardian/       collector, features, rules, ML classifier, actions, control loop, pre-scaler
├── ml/             data collection, merge, training; data/ and the data card
├── helm/booking/   app, Postgres, HPA
├── helm/guardian/  guardian, ServiceAccount, RBAC, guardian-control ConfigMap
├── ansible/        site.yml; roles minikube, vault, app, monitoring, elk
├── elk/            Docker Compose ELK, Logstash pipeline, Kibana dashboards
├── k8s/            Filebeat DaemonSet
├── load/           k6: smoke, steady, rush, rush-short
├── demo/           fault switch, scenario runner, notes on the demo branches
├── ci/             helper scripts for the pipeline
├── docs/           setup guides, guardian design, scenarios
├── Jenkinsfile
├── docker-compose.dev.yml
└── Makefile
```

Namespaces: `booking` (app and Postgres), `guardian`, `monitoring`
(Prometheus, Filebeat), `vault`.

### Team

| Member | Led |
|---|---|
| A | booking app and fault switches, guardian logic (collector, features, rules, control loop), ML collection and training, Jenkins pipeline, Kibana dashboards |
| B | Ansible, Minikube, Vault, ELK, Prometheus, guardian chart and actions, load tests, ML diagnosis in the guardian, demo |

Branches `<member>/<phase>-<topic>`, merged to `main` by pull request;
[Conventional Commits](https://www.conventionalcommits.org/) messages.

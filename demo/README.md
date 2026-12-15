# Demo releases and scenario tools (commit 43)

Two branches hold deliberately broken releases of the booking API. They are
never merged into `main`. The guardian must catch each one after a deploy,
roll it back and block its image tag.

| Branch | Change in `app/main.py` | What the guardian should do |
|---|---|---|
| `demo/bad-release` | `POST /book` raises an error, so every booking answers 500 (~10 % of the traffic mix) | `bad_release` within ~1 min → `helm rollback booking` → tag added to `booking/blocked-versions` |
| `demo/leak` | the `memory_leak` fault is on from startup (~400 KB/s per pod) | `memory_leak` ~5.5 min after the deploy (the rule ignores pods younger than 5 min) → rollback, because the deploy is < 10 min old → tag blocked |

`make test` fails on `demo/bad-release`: a test caught the bug. The demo
stands for a bug the tests missed, so both branches are deployed with `make`,
not through Jenkins, which builds `main` only.

## Build and deploy a demo release

From a checkout of the branch, with the usual Docker Hub user:

```bash
git switch demo/bad-release            # or demo/leak
TAG=$(git rev-parse --short=12 HEAD)
make images push TAG=$TAG
make deploy-booking TAG=$TAG DEPLOY_BY=jenkins   # the stamp says "Jenkins deployed it a moment ago"
git switch main
```

The image tag is the branch's commit, so after the rollback that commit is
what `blocked-versions` lists. Without Docker Hub (Minikube only), build into
Minikube's Docker and skip `push`:

```bash
eval $(minikube docker-env)
docker build -f app/Dockerfile -t $DOCKER_USER/booking-api:$TAG .
```

To deploy the same demo release again, unblock it first:
`python -m guardian.actions unblock $TAG --apply`.

## Tools

| File | What |
|---|---|
| `fault.sh` | switch faults, cache mode and search slots in the booking pods: `demo/fault.sh cpu_hog on one`, `demo/fault.sh all off`, `demo/fault.sh state` |
| `run_scenarios.py` | runs the six scenarios of `docs/scenarios.md` end to end with the guardian live and writes the logs to `~/aiops-scenario-runs/` |

```bash
python3 demo/run_scenarios.py --docker-user $DOCKER_USER --bad-tag <tag> --leak-tag <tag>
python3 demo/run_scenarios.py slow_db cpu_hog          # some of them
```

`run_scenarios.py` stops the load, switches the faults off and pauses the
guardian if the host's free memory falls below 400 MB (`--min-mem-mb`). On a
5.4 GB, 3-CPU VM, the release scenarios rebooted the VM or timed out the
Kubernetes API. Run them on a machine with room to spare (see
`docs/scenarios.md`). If a run stops half-way, check that the guardian is
paused: `kubectl -n guardian get configmap guardian-control -o yaml`.

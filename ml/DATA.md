# Training data card (commit 46)

`ml/data/training.csv` holds labelled 5-second feature windows for the
guardian's classifier (commit 47). It is the merge of the two halves of the
collection plan, `ml/data/<machine>-part1.csv` and `-part2.csv`, each made by
`ml/collect.py` (commit 45), and is the only input of `ml/train.py`.

**Both parts were collected on one machine**, `arshbir-VirtualBox`. The guide
plans one part per laptop; we used the one-PC variant, so the `machine` column
has a single value and the data has no machine-to-machine variation.
Cross-validation in commit 47 groups by `run_id`, which does not depend on it.

## What is in it

41 runs: all 27 of part 2 and 14 of part 1's 27 (`python -m ml.merge` prints this table):

| label | runs | rows | part 1 / part 2 runs |
|---|---|---|---|
| bad_release | 9 | 117 | 3 / 6 |
| cpu_hog | 9 | 111 | 3 / 6 |
| memory_leak | 9 (6 switch, 3 deploy) | 117 | 3 / 6 |
| normal | 5 rush runs | 100 | 2 / 3 |
| overload | 5 rush runs | 90 | 2 / 3 |
| slow_dependency | 9 | 117 | 3 / 6 |
| **total** | **41** | **652** | 14 / 27 |

Every fault has 3 runs at each load level (low, steady, peak). 19 windows were
skipped for missing features, all in part 1's CPU-hog runs (see *Problems*):
`p1-07-cpu_hog-steady` has 8 windows instead of 13, `p1-22-cpu_hog-low` 12.

What each class looks like (medians of the windows, both parts):

| label | load | req/s | p95 s | errors | CPU avg / busiest pod | memory KB/s | since deploy s |
|---|---|---|---|---|---|---|---|
| normal | rush holds | 5.1 | 0.05 | 0 | 0.03 / 0.04 | 1 | 3600 |
| overload | rush peak | 119 | 0.18 | 0 | 0.28 / 0.38 | 7 | 3600 |
| cpu_hog | low / steady / peak | 4 / 9 / 120 | 0.09 / 0.17 / 0.87 | 0 | 0.70 / 0.52 / 0.59 avg; 0.82 / 0.64 / 0.70 busiest | 1–53 | 3600 |
| memory_leak (switch) | low / steady / peak | 4 / 9 / 120 | 0.05 / 0.05 / 0.22 | 0 | 0.02 / 0.03 / 0.26 | 440–452 | 3600 |
| memory_leak (deploy) | low / steady / peak | 4 / 8 / 120 | 0.05 / 0.07 / 0.19 | 0 | 0.03 / 0.06 / 0.18 | 426–450 | 210 / 206 / 402 |
| slow_dependency | low / steady / peak | 4 / 9 / 120 | 0.73 / 0.73 / 2.93 | 0 | 0.02 / 0.03 / 0.16 | 0–38 | 3600 |
| bad_release | low / steady / peak | 4 / 8 / 120 | 0.05 / 0.05 / 0.10 | 0.10 | 0.03 / 0.04 / 0.19 | 5–19 | 217 / 309 / 451 |

Overlaps the model has to learn, visible here: `cpu_hog` and `overload` both
have high CPU at 120 req/s (the hog adds ~0.3 cores and pushes p95 to 0.87 s);
`slow_dependency` at peak has the highest p95 but also some CPU; a leak by
deploy has a small `since_deploy_s`, like a bad release, and differs only by
memory growth and the error rate.

One row is one window. Columns (`ml/collect.py` `COLUMNS`):

| Column | What |
|---|---|
| `machine` | hostname of the machine that collected the run (`arshbir-VirtualBox` for every row) |
| `part` | half of the collection plan (1 or 2) |
| `run_id` | `<machine>-p<part>-<nn>-<label>-<load>`; **group key for cross-validation**: all windows of a run, and both labels of a rush run, stay in one fold |
| `label` | `normal`, `overload`, `cpu_hog`, `memory_leak`, `slow_dependency`, `bad_release` |
| `load` | `low` (4 req/s), `steady` (8), `peak` (120), or `rush` for rush runs |
| `method` | `switch` (fault switched on in every pod), `deploy` (demo image deployed with Helm), `rush` |
| `t_s`, `time` | seconds after the fault (or the start of the rush), and the UTC time of the window |
| `rps`, `p95_s`, `err`, `cpu`, `mem_slope`, `restarts`, `since_deploy_s` | the 7 features, built by `guardian/features.py`, the same code the live guardian uses |
| `cpu_max`, `youngest_pod_age_s`, `pods` | context the rules use; not model features unless commit 47 adds them |

## How it was collected

`python -m ml.collect --part N --leak-tag <sha> --bad-tag <sha>`, both parts
on the same machine one after the other, with the guardian in dry-run so it did not fix the faults being
recorded. The plan (guide v2, Phase 6) is 54 runs: 6 `rush-short.js` runs and
12 runs of each fault, 4 at each load level.

**Part 1 was cut to 14 runs** to finish in time on this VM
(`--only 1,2,3,4,5,6,7,9,10,12,13,14,15,22`): each fault once at each load
level (the leak at low load by deploy) and 2 rush runs. With part 2 that is 9
runs per fault (above the guide's fallback of 8) and 5 rush runs. The run_ids
are those of the full plan, so the gaps in part 1's numbering are the skipped
runs.

- **Fault run.** Reset (faults off, cache off, 5 search slots, HPA floor 2) →
  switch the fault on in every pod, or `helm upgrade` to the demo image and wait
  for the rollout → 45 s warm-up, discarded → 13 windows, one every 5 s.
  Deploy runs end with `helm rollback` to the revision before.
- **Leak.** 8 runs by switch and 4 by deploying the `demo/leak` image (6 and 3
  collected), so the model sees a leak right after a deploy and does not learn "recent deploy =
  bad release".
- **Bad release.** Always the `demo/bad-release` image (`POST /book` answers
  500, ~10 % of the traffic).
- **Rush run.** `load/rush-short.js`, a 5-minute day: windows in the quiet and
  steady holds are `normal`, windows in the 120 req/s hold `overload`. Ramps
  and the first 20 s of each hold are discarded.
- Images: `demo/bad-release` = `dec6b3742916`, `demo/leak` = `b63c8e6f616a`;
  booking app `9f564f03832f`.

## The machine

| | Part 1 | Part 2 |
|---|---|---|
| Machine | `arshbir-VirtualBox`, same as part 2 | `arshbir-VirtualBox` (VirtualBox VM) |
| Host | same | 15 vCPUs, 8 GB RAM, Ubuntu, Python 3.11 venv |
| Minikube | same: 4 GB, CPU limit 8 | 4 GB; CPU limit raised from 4 to 8 for the collection (`docker update --cpus 8 minikube`): at 4 the node went `NotReady` with the CPU hog on |
| Collected | 15 Dec 2026, 17:06–18:50 IST (1 h 44 min; cut to 14 runs at 17:32, run 07 redone) | 15 Dec 2026, 13:19–16:47 IST (3 h 28 min, including a 15 min stop after the failed deploy, see below) |
| ELK | stopped | stopped (not enough memory on the VM); Filebeat not shipping |

The guide asks for Elasticsearch, Logstash and Filebeat to run during
collection so conditions match the demo. They did not run for either part, so
the windows have slightly less background CPU on the node than the demo
will.

## What it does not cover

- **Only these six classes, on this setup**: one-node Minikube, the booking
  API, synthetic k6 traffic. It says nothing about faults in general.
- **One fault at a time.** No run has two faults together, and the only
  overlap with load is each fault at the peak load level. A CPU hog *during the
  rush ramp* (the guide's known rule weakness) is not in the data.
- **The CPU hog runs in every pod.** `ml/collect.py` switches every fault on in
  every pod; the demo's CPU hog is in one pod (chaos panel, `fault.sh cpu_hog on
  one`). One pod's hog shows only in `cpu_max`, a third to a sixth of it in the
  average `cpu`. If the model uses `cpu`, it has never seen the demo's case.
- **Release faults have few runs.** 9 bad-release and 3 leaky-release runs in
  all; each run's 13 windows are strongly correlated, so the effective sample
  is the number of runs, not rows.
- **`since_deploy_s` is capped at 3600** and is 3600 in every switch and rush
  run. Deploy runs start their windows after the rollout (~1–5 min here), so
  the model never sees the first minute after a deploy.
- **Warm-up excluded.** The first 45 s after a fault are dropped, so the model
  is not trained on the onset of a fault, only on its steady state.
- **`mem_slope` uses a 1 min window** (commit 45). The guardian's recorded test
  fixtures are still from the earlier 3 min window.

## Problems found while collecting

- **The load stopped early on a slow machine** (fixed in commit 46,
  `ml/collect.py`). k6 was started for the run's nominal length plus 15 s, on
  the assumption that the reset and fault switch take ~10 s. On this VM they
  took 76 s (`kubectl exec` into up to 6 pods), so in a trial CPU-hog-at-peak
  run k6 stopped 61 s after the fault and the last windows were labelled `peak`
  while the load fell from 116 to 21 req/s. k6 now runs 5 min longer (6 min
  more for deploy runs) and is stopped by the runner at the end of each run.
  The trial run is not in the data.
- **A deploy at peak load timed out and left the demo image deployed**
  (fixed in commit 46). At 120 req/s the HPA is at 6 pods, and rolling all
  6 took longer than `helm upgrade --wait --timeout 5m` on this VM. The
  upgrade failed before `deploy()` returned the revision to go back to, so the
  run's cleanup did not roll back, and the collection stopped with the leak
  image live. Now a failed upgrade rolls back before raising, and Helm waits up
  to 10 min. The failed run wrote no rows; resuming the collection redid it.
- **Slow runs.** Part 2 took 3 h 28 min against the plan's ~76 min (part 1, 14 runs: 1 h 44 min): each
  `fault.sh` call (`kubectl exec` into every pod) took 20–30 s, a deploy run
  ~10 min, a deploy run at peak ~18 min (6 pods rolled forward and back).
  This changes only the wall-clock time, not the windows: each run still has a
  45 s warm-up and 13 windows 5 s apart after the fault or the rollout.

- **Prometheus lost the CPU data during part 1's CPU-hog runs.** In
  `p1-07-cpu_hog-steady` all 13 windows had no `cpu` and `mem_slope` (the hog
  in every pod on a busy host starved the scrape), so the run wrote no rows; redone
  at the end, it kept 8 of 13. One window of `p1-22-cpu_hog-low` had no
  metrics at all. `collect.py` skips such windows rather than guess; part 2,
  with the same setup, lost none.
- **Part 1 was cut** from 27 to 14 runs to finish the same evening (see *How
  it was collected*). It started with the full plan; runs 01–02 were done when
  it was restarted with `--only`, and run 03 was interrupted and redone.

## Rebuilding the file

```bash
# same commit, same image tags; one machine or two
make collect PART=1 LEAK_TAG=b63c8e6f616a BAD_TAG=dec6b3742916 PYTHON=.venv/bin/python \
    ARGS="--only 1,2,3,4,5,6,7,9,10,12,13,14,15,22"   # the cut part 1; drop ARGS for all 27
make collect PART=2 LEAK_TAG=b63c8e6f616a BAD_TAG=dec6b3742916 PYTHON=.venv/bin/python
# with both ml/data/<machine>-part<N>.csv in ml/data/:
python -m ml.merge          # -> ml/data/training.csv, plus the table at the top of this card
```

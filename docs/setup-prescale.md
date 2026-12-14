# Seasonal pre-scaling (commit 42, guardian/loadmgr.py)

The HPA reacts to load that is already there, and new pods need ~30 s. The
load manager learns the shape of a day from earlier `rush.js` runs and raises
the HPA floor one time bucket before the load arrives.

1. `make load-rush` records each run in `guardian/guardian-loadprofile`
   before k6 starts: `day_start` (the run's start is the "midnight" of the
   guardian's day clock), `day_seconds` (600) and `runs` (the last 20, as
   `start:seconds`).
2. When the guardian sees a new `day_start`, it learns from the earlier,
   finished runs (newest 5, from Prometheus, so within the 6 h retention): the
   request rate averaged per bucket. A day has 24 buckets (25 s each in the
   10 min rush).
3. Every cycle (also during the fault cooldown, not when paused), in bucket `b`:
   floor = `ceil(max(rate[b], rate[b+1]) / 20 req/s per pod)`, never below the
   floor from before the day, never above the HPA max. It raises at once and
   lowers when the plan changes; when the day ends the floor goes back to
   where it was.

During its day the load manager owns the floor: a floor the overload action
raised at the peak comes down with the plan afterwards (the overload rule
fires at nearly every peak, so leaving its raise alone kept the floor at 6).
If the load is really still too high, the overload rule raises it again after
its cooldown. Pause the guardian to stop all of it. A day that was already
over when the guardian (re)started is ignored.

| Setting | Default | |
|---|---|---|
| `GUARDIAN_PRESCALE` | `on` | `off` disables the load manager |
| `GUARDIAN_PRESCALE_RPS_PER_POD` | 20 | measured 0.005-0.007 cores per req/s per pod, so 20 req/s (~0.1-0.14 cores) is about the overload rule's 0.12; lower it if the overload rule keeps firing at the peak |
| `GUARDIAN_PRESCALE_LEAD` | 1 | buckets of look-ahead |
| `GUARDIAN_PRESCALE_MAX_RUNS` | 5 | newest finished runs to learn from |

Its log lines are `"event": "prescale"`. Check the learned profile and plan:

```bash
kubectl -n guardian exec deploy/guardian -- python -m guardian.loadmgr show
```

**Measured** (guardian live, `make load-rush`, learned from 3 earlier runs; 0 of
25,763 requests failed):

| Bucket (simulated hour) | Learned req/s (this bucket → next) | Floor |
|---|---|---|
| 7 | 33 → 54 | 2 → 3 |
| 8 | 54 → 83 | 3 → 5 |
| **9** | 83 → **112 (peak)** | 5 → **6**: one bucket before the peak |
| 12, 13 | 75 → 57 | 6 → 4 → 3 |
| 16 (evening bump) | 54 → 63 | 3 → 4 |
| 20, 21 | 47 → 33 | 4 → 3 → 2 |

The pods followed (2 → 3 → 5 → 6); the HPA scales them down after its usual
5 min. Without pre-scaling, the same rush runs on 2 pods until the HPA reacts
during the climb (docs/load-testing.md).

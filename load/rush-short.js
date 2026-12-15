// Short compressed day for ML data collection (commit 45): 5 minutes, no fault.
// One run gives two classes: windows in the quiet and steady holds are
// `normal`, windows in the peak hold are `overload`, ramps are discarded.
//
//   make load-rush-short                         # peak RUSH_PEAK_RPS (120)
//   make load-rush-short RUSH_PEAK_RPS=150 STEADY_RPS=8
//
// At start it logs one `rush-short-start` JSON line with the start time and
// every stage (start, end, target rate, label), so ml/collect.py labels the
// windows from the same table k6 runs.
import { requireUp, visit } from './lib/booking.js';

const STEADY = Number(__ENV.STEADY_RPS || 8);
const PEAK = Number(__ENV.RUSH_PEAK_RPS || 120); // above what 2 pods serve (~40 req/s): real overload
const LOW = Math.max(1, Math.round(STEADY / 2));

// [seconds, target req/s, label]; a "ramp" moves to its target over its seconds.
export const PLAN = [
  [70, LOW, 'normal'],     // quiet hours
  [15, STEADY, 'ramp'],
  [70, STEADY, 'normal'],  // the usual day
  [20, PEAK, 'ramp'],      // the booking window opens
  [110, PEAK, 'overload'],
  [15, STEADY, 'ramp'],
];

let t = 0;
export const STAGES = PLAN.map(([secs, rate, label]) => {
  const s = { start_s: t, end_s: t + secs, rate, label };
  t += secs;
  return s;
});

export const options = {
  scenarios: {
    rush_short: {
      executor: 'ramping-arrival-rate',
      startRate: LOW,
      timeUnit: '1s',
      // A hold is a stage whose target equals the previous one.
      stages: PLAN.map(([secs, rate]) => ({ duration: `${secs}s`, target: rate })),
      preAllocatedVUs: Math.max(10, Math.ceil(PEAK / 2)),
      maxVUs: Math.max(100, PEAK * 4),
    },
  },
  // No thresholds: the peak is meant to exceed capacity (429s, slower p95).
};

export function setup() {
  requireUp();
  console.log(JSON.stringify({
    event: 'rush-short-start',
    epoch: Date.now() / 1000,
    steady_rps: STEADY,
    peak_rps: PEAK,
    stages: STAGES,
  }));
}

export default function () {
  visit();
}

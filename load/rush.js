// Compressed-day rush (commit 32): one day of a ticket site replayed in 10
// minutes, with a quiet night, a morning climb, a clear peak at 10:00 when the
// booking window opens, and a smaller evening bump.
//   make load-rush                                   # peak RUSH_PEAK_RPS for 10 min
//   make load-rush RUSH_PEAK_RPS=120 RUSH_MINUTES=20
//
// The shape is the same on every run, so the seasonal pre-scaler (commit 42)
// can learn request rate per hour-of-day bucket from earlier runs: the run logs
// one `rush-start` JSON line with its start time and the per-hour schedule.
import { requireUp, visit } from './lib/booking.js';

// Share of the peak rate for each hour 00:00 ... 23:00.
export const DAY_PROFILE = [
  0.06, 0.04, 0.03, 0.03, 0.04, 0.08, // 00-05 night
  0.15, 0.30, 0.50, 0.75, 1.00, 0.85, // 06-11 morning climb, peak at 10:00
  0.55, 0.45, 0.40, 0.40, 0.45, 0.55, // 12-17 afternoon
  0.60, 0.50, 0.35, 0.25, 0.15, 0.10, // 18-23 evening bump, then quiet
];

// Measured on Minikube (4 CPUs): 2 pods (the HPA floor) serve ~40 req/s cleanly
// and start returning 429s near 100 req/s when it arrives at once. A 120 req/s
// peak needs the HPA (max 6) or the guardian to add pods during the climb
// (measured: 2 -> 5 pods, p95 x10, no failures). Overload runs use a higher peak.
const PEAK = Number(__ENV.RUSH_PEAK_RPS || 120);
const MINUTES = Number(__ENV.RUSH_MINUTES || 10);
const HOUR_MS = Math.round((MINUTES * 60 * 1000) / DAY_PROFILE.length);
const RAMP_MS = Math.round(HOUR_MS / 5);
const rateAt = (hour) => Math.max(1, Math.round(PEAK * DAY_PROFILE[hour]));

// Each simulated hour: a short ramp to its rate, then a hold, so every hour is a
// clean bucket in Prometheus.
const stages = DAY_PROFILE.flatMap((_, hour) => [
  { duration: `${RAMP_MS}ms`, target: rateAt(hour) },
  { duration: `${HOUR_MS - RAMP_MS}ms`, target: rateAt(hour) },
]);

export const options = {
  scenarios: {
    rush: {
      executor: 'ramping-arrival-rate',
      startRate: rateAt(0),
      timeUnit: '1s',
      stages,
      preAllocatedVUs: Math.max(10, Math.ceil(PEAK / 2)),
      maxVUs: Math.max(100, PEAK * 4),
    },
  },
  // No thresholds: at the peak the app is meant to run out of capacity (429s
  // from the search queue, slower p95) until the HPA or the guardian adds pods,
  // so failures there are the signal, not a failed run. Read them in the summary.
};

export function setup() {
  requireUp();
  console.log(JSON.stringify({
    event: 'rush-start',
    epoch: Math.floor(Date.now() / 1000),
    seconds_per_hour: HOUR_MS / 1000,
    peak_rps: PEAK,
    rps_by_hour: DAY_PROFILE.map((_, h) => rateAt(h)),
  }));
}

export default function () {
  visit();
}

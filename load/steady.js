// Steady load (commit 32): a constant request rate, for the baseline numbers of
// checkpoint 4 (request rate, p95, CPU per pod) and the "steady" load level of
// the training runs.
//   make load-steady                         # 8 req/s for 5 min
//   make load-steady STEADY_RPS=15 STEADY_DURATION=10m
import { requireUp, visit } from './lib/booking.js';

const RATE = Number(__ENV.STEADY_RPS || 8);

export const options = {
  scenarios: {
    steady: {
      executor: 'constant-arrival-rate',
      rate: RATE,
      timeUnit: '1s',
      duration: __ENV.STEADY_DURATION || '5m',
      preAllocatedVUs: Math.max(5, RATE * 2),
      maxVUs: Math.max(50, RATE * 10),
    },
  },
  thresholds: {
    // Reported, not aborting: a fault injected during the run is expected to break them.
    http_req_failed: ['rate<0.01'],
    http_req_duration: ['p(95)<500'],
    // k6 kept up with the rate: under 0.1 dropped per second (~1 % at 8 req/s).
    // A brief stall of a busy VM drops a few; that is not a broken baseline.
    dropped_iterations: ['rate<0.1'],
  },
};

export function setup() {
  requireUp();
  console.log(JSON.stringify({ event: 'steady-start', epoch: Math.floor(Date.now() / 1000), rps: RATE }));
}

export default function () {
  visit();
}

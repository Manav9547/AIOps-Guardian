// Smoke test (commit 32): every endpoint answers, zero failed requests.
// Run after each deploy (`make smoke`, Jenkins stage "Smoke test"), and for
// checkpoint 3 during a rollout with a longer window:
//   make smoke SMOKE_DURATION=3m
import { sleep } from 'k6';
import { book, health, home, requireUp, searchAll, searchRoute } from './lib/booking.js';

export const options = {
  scenarios: {
    smoke: {
      executor: 'constant-vus',
      vus: Number(__ENV.SMOKE_VUS || 2),
      duration: __ENV.SMOKE_DURATION || '30s',
    },
  },
  thresholds: {
    // Any failed request or failed check fails the run (and the Jenkins build).
    http_req_failed: ['rate==0'],
    checks: ['rate==1'],
    'http_req_duration{name:/search}': ['p(95)<500'],
  },
};

export function setup() {
  requireUp();
}

export default function () {
  health();
  home();
  searchRoute();
  searchAll();
  // One booking per VU per run: enough to prove the write path, without
  // using up the seed's seats on every Jenkins build.
  if (__ITER === 0) book();
  sleep(1);
}

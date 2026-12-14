// Shared by smoke.js, steady.js and rush.js (commit 32): the booking site's
// traffic mix and what counts as a good answer.
//
// BASE_URL is the booking-api Service, e.g. http://192.168.49.2:30080
// (`make smoke` / `make load-*` find it from the kubeconfig).
import http from 'k6/http';
import { check } from 'k6';

export const BASE_URL = (__ENV.BASE_URL || 'http://localhost:8000').replace(/\/+$/, '');

// 409 = sold out. Every k6 run books seats and the seed has ~1,900 in total,
// so long runs sell trains out: that is a normal answer, not a failure.
// 429 (search queue full) and 5xx stay failures: they are what overload looks like.
http.setResponseCallback(http.expectedStatuses({ min: 200, max: 399 }, 409));

// Routes in app/schema.sql. Train ids 1-11 are the normal trains; id 12 (T999,
// one seat) is kept for the last-seat test, so load never books it.
const ROUTES = [
  ['Delhi', 'Mumbai'], ['Mumbai', 'Delhi'], ['Mumbai', 'Goa'], ['Goa', 'Mumbai'],
  ['Bengaluru', 'Chennai'], ['Chennai', 'Bengaluru'], ['Delhi', 'Kolkata'],
  ['Kolkata', 'Delhi'], ['Pune', 'Mumbai'], ['Mumbai', 'Pune'], ['Delhi', 'Jaipur'],
];
const BOOKABLE_TRAINS = 11;
const JSON_HEADERS = { 'Content-Type': 'application/json' };

const pick = (list) => list[Math.floor(Math.random() * list.length)];

export function home() {
  const res = http.get(`${BASE_URL}/`, { tags: { name: '/' } });
  check(res, { 'home 200 with version': (r) => r.status === 200 && !!r.json('version') });
  return res;
}

export function health() {
  const res = http.get(`${BASE_URL}/health`, { tags: { name: '/health' } });
  check(res, { 'health ok': (r) => r.status === 200 && r.json('status') === 'ok' });
  return res;
}

export function searchRoute() {
  const [origin, destination] = pick(ROUTES);
  const res = http.get(
    `${BASE_URL}/search?origin=${encodeURIComponent(origin)}&destination=${encodeURIComponent(destination)}`,
    { tags: { name: '/search' } },
  );
  check(res, { 'search 200': (r) => r.status === 200 && Array.isArray(r.json('trains')) });
  return res;
}

export function searchAll() {
  const res = http.get(`${BASE_URL}/search`, { tags: { name: '/search' } });
  check(res, { 'search 200': (r) => r.status === 200 && Array.isArray(r.json('trains')) });
  return res;
}

export function book() {
  const body = JSON.stringify({
    train_id: 1 + Math.floor(Math.random() * BOOKABLE_TRAINS),
    passenger: `k6-${__VU}-${__ITER}`,
    seats: 1 + Math.floor(Math.random() * 2),
  });
  const res = http.post(`${BASE_URL}/book`, body, { headers: JSON_HEADERS, tags: { name: '/book' } });
  check(res, { 'book 201 or sold out': (r) => r.status === 201 || r.status === 409 });
  return res;
}

// One visitor action, weighted like a ticket site: mostly searching, few bookings.
const MIX = [
  [0.60, searchRoute],
  [0.15, searchAll],
  [0.15, home],
  [0.10, book],
];

export function visit() {
  let r = Math.random();
  for (const [weight, action] of MIX) {
    if (r < weight) return action();
    r -= weight;
  }
  return MIX[0][1]();
}

// Fails fast with a clear message instead of thousands of connection errors.
export function requireUp() {
  const res = http.get(`${BASE_URL}/health`, { tags: { name: 'setup' } });
  if (res.status !== 200) {
    throw new Error(`booking-api not healthy at ${BASE_URL}/health (status ${res.status} ${res.error || ''})`);
  }
}

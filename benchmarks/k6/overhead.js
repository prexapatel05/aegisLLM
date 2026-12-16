// Benchmark 1: gateway overhead.
//
// Mock provider answers in a fixed ~200 ms (20 tokens x 10 ms). Ramp the request
// rate, hold it 60 s, and find the highest rate where p99 overhead stays < 25 ms.
// Run with increasing PEAK_RPS (e.g. 100, 200, 400, 800) and keep the best passing one.
//
//   k6 run -e AEGIS_KEY=ak_live_... -e PEAK_RPS=400 benchmarks/k6/overhead.js
//
// Two overhead numbers:
//   * gateway_overhead_ms below: client-side total minus the mock's fixed time
//     (includes Nginx + loopback network, so it is an upper bound)
//   * aegis_overhead_seconds in Prometheus: measured inside the gateway. Report this one
//     in RESULTS.md, e.g. histogram_quantile(0.99, sum by (le) (rate(aegis_overhead_seconds_bucket[1m])))
import http from "k6/http";
import { check } from "k6";
import { Trend } from "k6/metrics";

const BASE = __ENV.BASE_URL || "http://localhost:8080";
const KEY = __ENV.AEGIS_KEY;
const PEAK = Number(__ENV.PEAK_RPS || 200);
const MOCK_MS = Number(__ENV.MOCK_MS || 200);
const STREAM = (__ENV.STREAM || "false") === "true";

const overhead = new Trend("gateway_overhead_ms", true);

export const options = {
  scenarios: {
    overhead: {
      executor: "ramping-arrival-rate",
      startRate: Math.max(1, Math.floor(PEAK / 10)),
      timeUnit: "1s",
      preAllocatedVUs: Math.max(50, PEAK),
      maxVUs: Math.max(200, PEAK * 4),
      stages: [
        { target: PEAK, duration: "30s" }, // ramp
        { target: PEAK, duration: "60s" }, // steady: the numbers that count
      ],
    },
  },
  thresholds: {
    gateway_overhead_ms: ["p(99)<25"],
    http_req_failed: ["rate<0.01"],
  },
  summaryTrendStats: ["avg", "p(50)", "p(95)", "p(99)", "max"],
};

const body = JSON.stringify({
  model: "aegis-fast",
  messages: [{ role: "user", content: "Benchmark prompt: reply with anything." }],
  temperature: 0.7, // not cacheable: every request goes upstream
  stream: STREAM,
});
const params = {
  headers: {
    "Content-Type": "application/json",
    Authorization: `Bearer ${KEY}`,
    "X-Aegis-Cache": "off",
  },
};

export function setup() {
  if (!KEY) throw new Error("set -e AEGIS_KEY=... (a key with a high rpm limit)");
}

export default function () {
  const r = http.post(`${BASE}/v1/chat/completions`, body, params);
  check(r, { "status 200": (x) => x.status === 200 });
  if (r.status === 200) overhead.add(Math.max(0, r.timings.duration - MOCK_MS));
}

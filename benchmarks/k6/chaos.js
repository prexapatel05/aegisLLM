// Benchmark 3: chaos and failover.
//
// Steady load for 150 s. The fault controller switches the mock PRIMARY:
//   0-30 s healthy | 30-60 s returns 429 | 60-90 s slow first token (12 s > 8 s timeout)
//   90-150 s healthy again (recovery)
// Metrics per phase: client success rate and latency. Read "time until the breaker
// opens" and "recovery time" from Grafana (aegis_breaker_state) or Prometheus.
//
//   k6 run -e AEGIS_KEY=ak_live_... -e RATE=100 benchmarks/k6/chaos.js
import http from "k6/http";
import { sleep } from "k6";
import { Rate, Trend } from "k6/metrics";

const BASE = __ENV.BASE_URL || "http://localhost:8080";
const MOCK = __ENV.MOCK_URL || "http://localhost:9000";
const KEY = __ENV.AEGIS_KEY;
const RATE = Number(__ENV.RATE || 100);

const PHASES = [
  { name: "healthy", until: 30 },
  { name: "primary_429", until: 60 },
  { name: "primary_slow", until: 90 },
  { name: "recovery", until: 150 },
];

const success = new Rate("success");
const latency = new Trend("latency_ms", true);

export const options = {
  scenarios: {
    load: {
      executor: "constant-arrival-rate",
      rate: RATE,
      timeUnit: "1s",
      duration: "150s",
      preAllocatedVUs: 200,
      maxVUs: 3000,
      exec: "load",
    },
    faults: {
      executor: "per-vu-iterations",
      vus: 1,
      iterations: 1,
      maxDuration: "160s",
      exec: "faults",
    },
  },
  // per-phase submetrics show up in the summary
  thresholds: Object.fromEntries(
    PHASES.flatMap((p) => [
      [`success{phase:${p.name}}`, ["rate>0"]],
      [`latency_ms{phase:${p.name}}`, ["p(95)>0"]],
    ]),
  ),
  summaryTrendStats: ["avg", "p(50)", "p(95)", "p(99)", "max"],
};

export function setup() {
  if (!KEY) throw new Error("set -e AEGIS_KEY=...");
  http.post(`${MOCK}/admin/reset`);
  return { start: Date.now() };
}

function phaseAt(start) {
  const t = (Date.now() - start) / 1000;
  return (PHASES.find((p) => t < p.until) || PHASES[PHASES.length - 1]).name;
}

const body = JSON.stringify({
  model: "aegis-fast",
  messages: [{ role: "user", content: "chaos test" }],
  temperature: 0.7,
  stream: true,
});

export function load(data) {
  const phase = phaseAt(data.start);
  const r = http.post(`${BASE}/v1/chat/completions`, body, {
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${KEY}`,
      "X-Aegis-Cache": "off",
    },
    timeout: "30s",
    tags: { phase },
  });
  // a 200 whose stream ends in an error frame is a failure too
  const ok = r.status === 200 && r.body.includes("[DONE]");
  success.add(ok, { phase });
  latency.add(r.timings.duration, { phase });
}

function setMode(mode) {
  http.post(`${MOCK}/admin/mode`, JSON.stringify({ provider: "primary", mode }), {
    headers: { "Content-Type": "application/json" },
  });
  console.log(`${new Date().toISOString()} primary -> ${mode}`);
}

export function faults() {
  sleep(30);
  setMode("429");
  sleep(30);
  setMode("slow_first_token");
  sleep(30);
  setMode("healthy");
}

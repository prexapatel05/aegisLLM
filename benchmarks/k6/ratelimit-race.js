// Benchmark 2: rate-limit correctness under load.
//
// 500 req/s for 60 s, spread over 20 keys with known RPM limits, through both
// gateway replicas. Target: 0 requests allowed above any key's limit.
//
//   uv run python scripts/create_key.py --tenant bench --count 20 --rpm 60 \
//       --budget 100000000 --out benchmarks/k6/keys.json
//   k6 run benchmarks/k6/ratelimit-race.js
//
// A token bucket of capacity L refilling L per minute may allow at most
// L + L * (duration_s / 60) requests in duration_s. Anything above that is a bug.
import http from "k6/http";
import { Counter } from "k6/metrics";

const BASE = __ENV.BASE_URL || "http://localhost:8080";
const RATE = Number(__ENV.RATE || 500);
const DURATION_S = Number(__ENV.DURATION_S || 60);
const keys = JSON.parse(open(__ENV.KEYS_FILE || "./keys.json"));

const allowed = keys.map((_, i) => new Counter(`allowed_key_${i}`));
const rejected = keys.map((_, i) => new Counter(`rejected_key_${i}`));
const otherErrors = new Counter("other_errors");

export const options = {
  scenarios: {
    race: {
      executor: "constant-arrival-rate",
      rate: RATE,
      timeUnit: "1s",
      duration: `${DURATION_S}s`,
      preAllocatedVUs: 200,
      maxVUs: 1000,
    },
  },
};

const body = JSON.stringify({
  model: "aegis-fast",
  messages: [{ role: "user", content: "rate limit race" }],
  temperature: 0.7,
  max_tokens: 5,
});

export default function () {
  const i = Math.floor(Math.random() * keys.length);
  const r = http.post(`${BASE}/v1/chat/completions`, body, {
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${keys[i].key}`,
      "X-Aegis-Cache": "off",
    },
  });
  if (r.status === 200) allowed[i].add(1);
  else if (r.status === 429) rejected[i].add(1);
  else otherErrors.add(1);
}

export function handleSummary(data) {
  const rows = [];
  let over = 0;
  keys.forEach((k, i) => {
    const a = data.metrics[`allowed_key_${i}`]?.values.count ?? 0;
    const r = data.metrics[`rejected_key_${i}`]?.values.count ?? 0;
    const max = k.rpm_limit + Math.floor(k.rpm_limit * (DURATION_S / 60));
    const excess = Math.max(0, a - max);
    over += excess;
    rows.push(`| ${i} | ${k.rpm_limit} | ${max} | ${a} | ${r} | ${excess} |`);
  });
  const table = [
    "| key | rpm | max allowed | allowed | 429s | over limit |",
    "| --- | --- | --- | --- | --- | --- |",
    ...rows,
    "",
    `**Requests allowed above the limit: ${over}** (target 0). ` +
      `Other errors: ${data.metrics.other_errors?.values.count ?? 0}.`,
  ].join("\n");
  return { stdout: table + "\n", "benchmarks/k6/out/ratelimit-race.md": table + "\n" };
}

// Live numbers for the overview page.
//
// Preferred source: Prometheus (it already scrapes every gateway replica).
// Fallback for the no-Docker dev stack: scrape one gateway's /actuator/prometheus
// text directly. Totals are then "since start" and the rate comes from the
// previous scrape, so it is per replica and approximate; the UI says which source
// it is showing.

const RATE = '[1m]';
const WIN = '[5m]';

export const QUERIES = {
  rps: `sum(rate(aegis_request_seconds_count${RATE}))`,
  successRate:
    `sum(rate(aegis_request_seconds_count{status=~"2.."}${RATE})) / ` +
    `sum(rate(aegis_request_seconds_count${RATE}))`,
  cacheHitRate:
    `sum(rate(aegis_cache_results_total{result=~"HIT.*"}${WIN})) / ` +
    `sum(rate(aegis_cache_results_total{result!="BYPASS"}${WIN}))`,
  p99OverheadS: `histogram_quantile(0.99, sum by (le) (rate(aegis_overhead_seconds_bucket${WIN})))`,
  p95TtftS: `histogram_quantile(0.95, sum by (le) (rate(aegis_ttft_seconds_bucket${WIN})))`,
  inflight: 'sum(aegis_inflight_streams)',
  loopLagS: 'max(aegis_event_loop_lag_seconds)',
  rateLimitedPerS: `sum(rate(aegis_ratelimit_rejections_total${WIN}))`,
};
const BREAKERS = 'max by (provider) (aegis_breaker_state)';
const BREAKER_NAMES = ['closed', 'half-open', 'open'];

const num = (v) => {
  const n = Number(v);
  return Number.isFinite(n) ? n : null; // Prometheus returns "NaN" for 0/0
};
const ms = (s) => (s == null ? null : Math.round(s * 10000) / 10);

function shape(raw, source, window) {
  return {
    source,
    window,
    stats: {
      rps: raw.rps,
      success_rate: raw.successRate,
      cache_hit_rate: raw.cacheHitRate,
      p99_overhead_ms: ms(raw.p99OverheadS),
      p95_ttft_ms: ms(raw.p95TtftS),
      inflight: raw.inflight,
      loop_lag_ms: ms(raw.loopLagS),
      rate_limited_per_s: raw.rateLimitedPerS,
    },
    breakers: raw.breakers
      .map(({ provider, value }) => ({ provider, state: BREAKER_NAMES[value] ?? 'unknown' }))
      .sort((a, b) => a.provider.localeCompare(b.provider)),
  };
}

async function promQuery(base, query, fetchImpl) {
  const url = `${base}/api/v1/query?query=${encodeURIComponent(query)}`;
  const r = await fetchImpl(url, { signal: AbortSignal.timeout(3000) });
  if (!r.ok) throw new Error(`prometheus ${r.status}`);
  const body = await r.json();
  return body.data?.result ?? [];
}

async function fromPrometheus(base, fetchImpl) {
  const names = Object.keys(QUERIES);
  const results = await Promise.all([
    ...names.map((n) => promQuery(base, QUERIES[n], fetchImpl)),
    promQuery(base, BREAKERS, fetchImpl),
  ]);
  const raw = {};
  names.forEach((n, i) => {
    raw[n] = results[i].length ? num(results[i][0].value[1]) : null;
  });
  raw.breakers = results.at(-1).map((s) => ({
    provider: s.metric.provider,
    value: num(s.value[1]),
  }));
  return shape(raw, 'prometheus', '1-5 min');
}

// ---------------------------------------------------------------- fallback

/** Prometheus text format -> [{name, labels, value}]. Enough for our own metrics. */
export function parsePromText(text) {
  const out = [];
  for (const line of text.split('\n')) {
    if (!line || line.startsWith('#')) continue;
    const m = line.match(/^([a-zA-Z_:][\w:]*)(?:\{(.*)\})?\s+(\S+)/);
    if (!m) continue;
    const labels = {};
    for (const lm of (m[2] ?? '').matchAll(/(\w+)="((?:[^"\\]|\\.)*)"/g)) labels[lm[1]] = lm[2];
    out.push({ name: m[1], labels, value: Number(m[3]) });
  }
  return out;
}

/** Same estimate as histogram_quantile, over cumulative buckets (since start). */
export function bucketQuantile(q, samples, name) {
  const byLe = new Map();
  for (const s of samples) {
    if (s.name !== `${name}_bucket`) continue;
    const le = s.labels.le === '+Inf' ? Infinity : Number(s.labels.le);
    byLe.set(le, (byLe.get(le) ?? 0) + s.value);
  }
  const buckets = [...byLe.entries()].sort((a, b) => a[0] - b[0]);
  const total = buckets.at(-1)?.[1] ?? 0;
  if (!total) return null;
  const rank = q * total;
  let prevLe = 0;
  let prevCount = 0;
  for (const [le, count] of buckets) {
    if (count >= rank) {
      if (le === Infinity) return prevLe; // like Prometheus: highest finite bound
      return prevLe + (le - prevLe) * ((rank - prevCount) / (count - prevCount || 1));
    }
    prevLe = le;
    prevCount = count;
  }
  return null;
}

const sum = (samples, name, pred = () => true) =>
  samples.filter((s) => s.name === name && pred(s.labels)).reduce((a, s) => a + s.value, 0);
const ratio = (a, b) => (b > 0 ? a / b : null);

let previous = null; // {t, count} from the last fallback scrape

async function fromGateway(url, fetchImpl) {
  const r = await fetchImpl(url, { signal: AbortSignal.timeout(3000) });
  if (!r.ok) throw new Error(`gateway metrics ${r.status}`);
  const samples = parsePromText(await r.text());
  const count = sum(samples, 'aegis_request_seconds_count');
  const now = Date.now();
  const rps =
    previous && now > previous.t && count >= previous.count
      ? (count - previous.count) / ((now - previous.t) / 1000)
      : null;
  previous = { t: now, count };
  const cacheAll = sum(samples, 'aegis_cache_results_total', (l) => l.result !== 'BYPASS');
  const raw = {
    rps,
    successRate: ratio(
      sum(samples, 'aegis_request_seconds_count', (l) => /^2\d\d$/.test(l.status ?? '')),
      count,
    ),
    cacheHitRate: ratio(
      sum(samples, 'aegis_cache_results_total', (l) => (l.result ?? '').startsWith('HIT')),
      cacheAll,
    ),
    p99OverheadS: bucketQuantile(0.99, samples, 'aegis_overhead_seconds'),
    p95TtftS: bucketQuantile(0.95, samples, 'aegis_ttft_seconds'),
    inflight: sum(samples, 'aegis_inflight_streams'),
    loopLagS: sum(samples, 'aegis_event_loop_lag_seconds'),
    rateLimitedPerS: null,
    breakers: samples
      .filter((s) => s.name === 'aegis_breaker_state')
      .map((s) => ({ provider: s.labels.provider, value: s.value })),
  };
  return { ...shape(raw, 'gateway', 'since start, one replica'), total_requests: count };
}

export async function liveMetrics(cfg, fetchImpl) {
  const errors = [];
  if (cfg.prometheusUrl) {
    try {
      return await fromPrometheus(cfg.prometheusUrl, fetchImpl);
    } catch (e) {
      errors.push(`Prometheus: ${e.message}`);
    }
  }
  if (cfg.gatewayMetricsUrl) {
    try {
      return await fromGateway(cfg.gatewayMetricsUrl, fetchImpl);
    } catch (e) {
      errors.push(`gateway metrics: ${e.message}`);
    }
  }
  return {
    source: 'none',
    window: null,
    stats: {},
    breakers: [],
    note: errors.join('; ') || 'No metrics source configured',
  };
}

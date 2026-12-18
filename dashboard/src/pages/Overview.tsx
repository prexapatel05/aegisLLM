import { api, type Key, type Overview as OverviewData, type UsageSummary } from '../api';
import { Card, Empty, ErrorNote, Stat, UsageBars } from '../components';
import { fmtMs, fmtNum, fmtPct, fmtRate } from '../format';
import { useLoad } from '../hooks';

const DAYS = 14;

const SOURCE_TEXT = {
  prometheus: 'Live from Prometheus (all replicas, last 1–5 min).',
  gateway: 'Prometheus unavailable: read from one gateway replica, totals since it started.',
  none: 'No live metrics source reachable.',
} as const;

export function Overview() {
  const live = useLoad(() => api<OverviewData>('GET', 'overview'), 5_000);
  const usage = useLoad(() => api<UsageSummary>('GET', 'usage'), 60_000);
  const keys = useLoad(() => api<{ keys: Key[] }>('GET', 'keys?include_revoked=true'));
  const names = new Map((keys.data?.keys ?? []).map((k) => [k.id, k.name || k.key_prefix]));
  const s = live.data?.stats ?? {};
  const t = usage.data?.totals;

  return (
    <div className="stack">
      <Card title="Live">
        <ErrorNote error={live.error} />
        <div className="stats">
          <Stat label="Requests / s" value={fmtRate(s.rps)} />
          <Stat label="Success rate" value={fmtPct(s.success_rate)} hint="2xx / all requests" />
          <Stat
            label="Cache hit rate"
            value={fmtPct(s.cache_hit_rate)}
            hint="Of cache-eligible requests (bypassed ones excluded)"
          />
          <Stat
            label="p99 gateway overhead"
            value={fmtMs(s.p99_overhead_ms)}
            hint="Time not spent waiting on the provider"
          />
          <Stat label="p95 time to first token" value={fmtMs(s.p95_ttft_ms)} />
          <Stat label="Streams in flight" value={fmtNum(s.inflight)} />
        </div>
        <div className="breakers">
          {(live.data?.breakers ?? []).map((b) => (
            <span key={b.provider} className={`pill state-${b.state}`} title="Circuit breaker">
              {b.provider}: {b.state}
            </span>
          ))}
        </div>
        {live.data && (
          <p className="muted small">
            {SOURCE_TEXT[live.data.source]}
            {live.data.note ? ` ${live.data.note}` : ''}
          </p>
        )}
      </Card>

      <Card title={`Usage, last ${DAYS} days`}>
        <ErrorNote error={usage.error} />
        {t && (
          <div className="stats">
            <Stat label="Requests" value={fmtNum(t.requests)} />
            <Stat label="Tokens" value={fmtNum(t.prompt_tokens + t.completion_tokens)} />
            <Stat
              label="Served from cache"
              value={fmtPct(t.requests ? t.cache_hits / t.requests : null)}
              hint={`${t.cache_hits} of all requests, bypassed ones included`}
            />
            <Stat label="Errors" value={fmtNum(t.errors)} />
          </div>
        )}
        {usage.data && <UsageBars days={usage.data.days} span={DAYS} />}
      </Card>

      <div className="grid-2">
        <Card title="Providers">
          {usage.data?.providers.length ? (
            <table>
              <thead>
                <tr>
                  <th>Provider</th>
                  <th className="num">Requests</th>
                  <th className="num">Errors</th>
                  <th className="num">Failovers</th>
                  <th className="num">p95 TTFT</th>
                </tr>
              </thead>
              <tbody>
                {usage.data.providers.map((p) => (
                  <tr key={p.provider}>
                    <td>{p.provider}</td>
                    <td className="num">{fmtNum(p.requests)}</td>
                    <td className="num">{fmtNum(p.errors)}</td>
                    <td className="num">{fmtNum(p.failovers)}</td>
                    <td className="num">{fmtMs(p.p95_ttft_ms)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <Empty>No requests in this period.</Empty>
          )}
        </Card>
        <Card title="Top keys by tokens">
          {usage.data?.top_keys.length ? (
            <table>
              <thead>
                <tr>
                  <th>Key</th>
                  <th className="num">Requests</th>
                  <th className="num">Tokens</th>
                </tr>
              </thead>
              <tbody>
                {usage.data.top_keys.map((k) => (
                  <tr key={k.key_id}>
                    <td>{names.get(k.key_id) ?? k.key_id.slice(0, 8)}</td>
                    <td className="num">{fmtNum(k.requests)}</td>
                    <td className="num">{fmtNum(k.tokens)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <Empty>No requests in this period.</Empty>
          )}
        </Card>
      </div>
    </div>
  );
}

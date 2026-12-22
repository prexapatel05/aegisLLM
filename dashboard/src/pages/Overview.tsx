import { useState } from 'react';
import { api, type Key, type Overview as OverviewData, type UsageSummary } from '../api';
import { Card, Empty, ErrorNote, Stat } from '../components';
import { DailyBars, type Series } from '../DailyBars';
import { fmtFull, fmtMs, fmtNum, fmtPct, fmtRate, lastDays } from '../format';
import { useLoad } from '../hooks';

const RANGES = [7, 14, 30];

const SOURCE_TEXT = {
  prometheus: 'From Prometheus, all replicas, over the last 1 to 5 minutes.',
  gateway: 'Read directly from the gateway. Counted since it last started.',
  none: 'No live numbers are available right now.',
} as const;

const BREAKER = {
  closed: ['ok', 'Healthy', 'Receiving requests'],
  'half-open': ['warn', 'Testing', 'Trying a few requests to see if it has recovered'],
  open: ['bad', 'Paused', 'Failing, so requests go to the next provider'],
  unknown: ['warn', 'Unknown', 'No state reported yet'],
} as const;

const OUTCOMES: Series[] = [
  { label: 'From the cache', className: 'c-cache', value: (d) => d.cache_hits },
  {
    label: 'From a provider',
    className: 'c-provider',
    value: (d) => Math.max(0, d.requests - d.cache_hits - d.errors),
  },
  { label: 'Refused or failed', className: 'c-none', value: (d) => d.errors },
];

function headline(live: OverviewData | null, error: string | null): string {
  if (error) return 'The console cannot read the gateway right now.';
  if (!live) return 'Checking the gateway…';
  if (live.source === 'none') return 'Live numbers are unavailable.';
  const paused = live.breakers.filter((b) => b.state === 'open').map((b) => b.provider);
  if (!live.breakers.length) return 'The gateway is running. No provider has been called yet.';
  if (!paused.length) return 'The gateway is running and no provider is paused.';
  if (paused.length === live.breakers.length) return 'Every provider is paused. Requests are failing.';
  return `${paused.join(', ')} is paused after repeated failures. Requests go to the next provider.`;
}

export function Overview() {
  const [span, setSpan] = useState(14);
  const live = useLoad(() => api<OverviewData>('GET', 'overview'), 5_000);
  const usage = useLoad(
    () => api<UsageSummary>('GET', `usage?from=${lastDays(span)[0]}`),
    60_000,
    String(span),
  );
  const keys = useLoad(() => api<{ keys: Key[] }>('GET', 'keys?include_revoked=true'));
  const names = new Map((keys.data?.keys ?? []).map((k) => [k.id, k.name || k.key_prefix]));
  const s = live.data?.stats ?? {};
  const t = usage.data?.totals;

  // "cache" and "none" are how the gateway records requests no provider answered
  const providers = usage.data?.providers.filter((p) => !['cache', 'none'].includes(p.provider));

  return (
    <div className="stack">
      <div className="page-head">
        <h1>Overview</h1>
        <p>{headline(live.data, live.error)}</p>
      </div>

      <Card title="Right now">
        <ErrorNote error={live.error} />
        <div className="now">
          {Boolean(live.data?.breakers.length) && (
            <ul className="providers">
              {live.data?.breakers.map((b) => {
                const [tone, word, what] = BREAKER[b.state];
                return (
                  <li key={b.provider}>
                    <span className={`dot ${tone}`} />
                    <div>
                      <strong>{b.provider}</strong> {word}
                      <p>{what}</p>
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
          <div className="stats">
            {live.data?.total_requests !== undefined ? (
              <Stat
                label="Requests"
                value={fmtNum(live.data.total_requests)}
                note="since the gateway started"
              />
            ) : (
              <Stat label="Requests per second" value={fmtRate(s.rps)} note="right now" />
            )}
            <Stat
              label="Succeeded"
              value={fmtPct(s.success_rate)}
              note="the rest were refused or failed"
            />
            <Stat
              label="First word after"
              value={fmtMs(s.p95_ttft_ms)}
              note="or sooner, for 95% of provider answers"
            />
            <Stat
              label="Added by the gateway"
              value={fmtMs(s.p99_overhead_ms)}
              note="or less, for 99% of requests"
            />
          </div>
        </div>
        {live.data && (
          <p className="muted small">
            {SOURCE_TEXT[live.data.source]}
            {live.data.note ? ` ${live.data.note}` : ''}
          </p>
        )}
      </Card>

      <div className="section-head">
        <h2>Usage</h2>
        <div className="segmented" role="group" aria-label="Period">
          {RANGES.map((n) => (
            <button key={n} type="button" aria-pressed={n === span} onClick={() => setSpan(n)}>
              {n} days
            </button>
          ))}
        </div>
      </div>
      <ErrorNote error={usage.error} />

      {t && t.requests === 0 && <FirstSteps hasKey={Boolean(keys.data?.keys.some((k) => k.is_active))} />}

      {t && t.requests > 0 && usage.data && (
        <div className={usage.loading ? 'stack loading' : 'stack'}>
          <Card title="How requests were answered">
            <div className="stats lead-stats">
              <Stat label="Requests" value={fmtNum(t.requests)} />
              <Stat
                label="From the cache"
                value={fmtPct(t.cache_hits / t.requests)}
                note={`${fmtFull(t.cache_hits)} answers with no provider call`}
              />
              <Stat
                label="Refused or failed"
                value={fmtPct(t.errors / t.requests)}
                note={`${fmtFull(t.errors)} requests, including over-limit ones`}
              />
              <Stat
                label="Tokens"
                value={fmtNum(t.prompt_tokens + t.completion_tokens)}
                note={`${fmtNum(t.prompt_tokens)} prompt, ${fmtNum(t.completion_tokens)} answer`}
              />
            </div>
            <DailyBars days={usage.data.days} span={span} series={OUTCOMES} unit="Requests" />
          </Card>

          <div className="grid-2">
            <Card title="Providers">
              {providers?.length ? (
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>Provider</th>
                        <th className="num">Requests</th>
                        <th className="num">Errors</th>
                        <th className="num" title="Requests it took over from another provider">
                          Took over
                        </th>
                        <th className="num" title="95% of answers started within this time">
                          First word
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      {providers.map((p) => (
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
                </div>
              ) : (
                <Empty>No provider was called in this period.</Empty>
              )}
            </Card>
            <Card title="Busiest keys" actions={<a href="#keys">All keys</a>}>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Key</th>
                      <th className="num">Requests</th>
                      <th className="num">Tokens</th>
                    </tr>
                  </thead>
                  <tbody>
                    {usage.data.top_keys.slice(0, 5).map((k) => (
                      <tr key={k.key_id}>
                        <td>{names.get(k.key_id) ?? k.key_id.slice(0, 8)}</td>
                        <td className="num">{fmtNum(k.requests)}</td>
                        <td className="num">{fmtNum(k.tokens)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
          </div>
        </div>
      )}
    </div>
  );
}

function FirstSteps({ hasKey }: { hasKey: boolean }) {
  return (
    <Card title="No requests in this period">
      <p>Charts appear here after the first request. To see the gateway work:</p>
      <ol className="first-steps">
        <li>{hasKey ? 'You have an active key. ' : 'Create an API key. '}<a href="#keys">Open Keys</a></li>
        <li>
          Paste the key and send a question. <a href="#playground">Open Playground</a>
        </li>
        <li>Send the same question again. The second answer comes from the cache.</li>
      </ol>
    </Card>
  );
}

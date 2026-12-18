import type { ReactNode } from 'react';
import type { UsageDay } from './api';
import { fmtNum, lastDays } from './format';

export function Stat({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="stat" title={hint ?? value}>
      <div className="stat-label">{label}</div>
      <div className="stat-value">{value}</div>
    </div>
  );
}

export function Card({
  title,
  actions,
  children,
}: {
  title: string;
  actions?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="card">
      <header className="card-head">
        <h2>{title}</h2>
        {actions}
      </header>
      {children}
    </section>
  );
}

export function ErrorNote({ error }: { error: string | null }) {
  return error ? <p className="error">{error}</p> : null;
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="empty">{children}</p>;
}

/**
 * Daily token bars (prompt + completion, stacked). Days with no traffic are drawn
 * as empty slots, so gaps are visible instead of silently skipped.
 */
export function UsageBars({ days, span }: { days: UsageDay[]; span: number }) {
  const byDay = new Map(days.map((d) => [String(d.day).slice(0, 10), d]));
  const slots = lastDays(span).map((day) => ({ day, d: byDay.get(day) }));
  const max = Math.max(1, ...slots.map(({ d }) => (d ? d.prompt_tokens + d.completion_tokens : 0)));
  const W = 1000; // ~1:1 with the card width on desktop, so labels stay readable
  const H = 170;
  const pad = { top: 8, bottom: 20, left: 0 };
  const slot = W / slots.length;
  const bar = Math.max(4, slot * 0.62);
  const y = (v: number) => (v / max) * (H - pad.top - pad.bottom);
  const labelEvery = Math.ceil(slots.length / 7);
  const total = slots.reduce((a, { d }) => a + (d ? d.prompt_tokens + d.completion_tokens : 0), 0);

  return (
    <figure className="chart">
      <svg
        viewBox={`0 0 ${W} ${H}`}
        role="img"
        aria-label={`Tokens per day over ${span} days, ${fmtNum(total)} in total`}
      >
        <line x1={0} x2={W} y1={H - pad.bottom} y2={H - pad.bottom} className="axis" />
        {slots.map(({ day, d }, i) => {
          const x = i * slot + (slot - bar) / 2;
          const base = H - pad.bottom;
          const p = d ? y(d.prompt_tokens) : 0;
          const c = d ? y(d.completion_tokens) : 0;
          return (
            <g key={day}>
              <title>
                {d
                  ? `${day}: ${fmtNum(d.requests)} requests, ${fmtNum(d.prompt_tokens)} prompt + ` +
                    `${fmtNum(d.completion_tokens)} completion tokens, ${d.cache_hits} cache hits, ` +
                    `${d.errors} errors`
                  : `${day}: no traffic`}
              </title>
              <rect x={i * slot} y={0} width={slot} height={H} className="hit" />
              {d && <rect x={x} y={base - p} width={bar} height={p} className="bar-prompt" rx={2} />}
              {d && (
                <rect x={x} y={base - p - c} width={bar} height={c} className="bar-completion" rx={2} />
              )}
              {i % labelEvery === 0 && (
                <text x={i * slot + slot / 2} y={H - 5} className="tick">
                  {day.slice(5)}
                </text>
              )}
            </g>
          );
        })}
      </svg>
      <figcaption>
        <span className="swatch bar-prompt" /> prompt <span className="swatch bar-completion" />{' '}
        completion · peak {fmtNum(max === 1 ? 0 : max)} tokens/day
      </figcaption>
    </figure>
  );
}

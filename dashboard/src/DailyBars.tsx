import { type KeyboardEvent, useState } from 'react';
import type { UsageDay } from './api';
import { fmtFull, fmtNum, lastDays } from './format';

export interface Series {
  label: string;
  className: 'c-cache' | 'c-provider' | 'c-none';
  value: (d: UsageDay) => number;
}

const dayLabel = (iso: string) =>
  new Date(`${iso}T00:00:00Z`).toLocaleDateString('en-GB', {
    day: 'numeric',
    month: 'short',
    timeZone: 'UTC',
  });

/** Next 1, 2 or 5 x 10^n: a clean number for the top gridline. */
function niceMax(v: number): number {
  if (v <= 4) return 4;
  const p = 10 ** Math.floor(Math.log10(v));
  return ([1, 2, 5, 10].find((m) => m * p >= v) ?? 10) * p;
}

/**
 * Stacked bars, one per day (UTC). Days with no traffic keep their slot, so gaps
 * stay visible. The plot is one tab stop; arrow keys move between days.
 */
export function DailyBars({
  days,
  span,
  series,
  unit,
}: {
  days: UsageDay[];
  span: number;
  series: Series[];
  unit: string;
}) {
  const [active, setActive] = useState<number | null>(null);
  const byDay = new Map(days.map((d) => [String(d.day).slice(0, 10), d]));
  const slots = lastDays(span).map((day) => {
    const d = byDay.get(day);
    const parts = series.map((s) => ({ ...s, n: d ? s.value(d) : 0 }));
    return { day, parts, total: parts.reduce((a, p) => a + p.n, 0) };
  });
  const top = niceMax(Math.max(...slots.map((s) => s.total)));
  const labelEvery = Math.ceil(slots.length / 7);
  const shown = active === null ? null : slots[active];

  function onKeyDown(e: KeyboardEvent) {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    if (!step) return;
    e.preventDefault();
    setActive((a) => Math.min(slots.length - 1, Math.max(0, (a ?? slots.length - 1) + step)));
  }

  return (
    <figure className="bars">
      <ul className="legend">
        {series.map((s) => (
          <li key={s.label}>
            <span className={`swatch ${s.className}`} />
            {s.label}
          </li>
        ))}
      </ul>
      <div
        className="plot"
        role="img"
        aria-label={`${unit} per day over ${span} days. ${
          shown ? `${dayLabel(shown.day)}: ${fmtFull(shown.total)}` : 'Use the arrow keys, or the table below.'
        }`}
        tabIndex={0}
        onFocus={() => setActive((a) => a ?? slots.length - 1)}
        onBlur={() => setActive(null)}
        onKeyDown={onKeyDown}
        onPointerLeave={() => setActive(null)}
      >
        {[1, 0.5, 0].map((f) => (
          <div key={f} className="gridline" style={{ bottom: `${f * 100}%` }}>
            <span>{fmtNum(top * f)}</span>
          </div>
        ))}
        <div className="cols">
          {slots.map((s, i) => (
            <div
              key={s.day}
              className={i === active ? 'col active' : 'col'}
              onPointerEnter={() => setActive(i)}
            >
              <div className="stackbar" style={{ height: `${(s.total / top) * 100}%` }}>
                {s.parts.map(
                  (p) =>
                    p.n > 0 && (
                      <span key={p.label} className={p.className} style={{ flexGrow: p.n }} />
                    ),
                )}
              </div>
              {i % labelEvery === 0 && (
                // every second label is hidden on phones, where they would collide
                <span className={(i / labelEvery) % 2 ? 'tick alt' : 'tick'}>{dayLabel(s.day)}</span>
              )}
            </div>
          ))}
        </div>
        {shown && active !== null && (
          <div
            className={active > slots.length / 2 ? 'tip left' : 'tip'}
            style={{ left: `${((active + 0.5) / slots.length) * 100}%` }}
          >
            <p>{dayLabel(shown.day)}</p>
            {shown.total === 0 && <p>No traffic</p>}
            {shown.total > 0 &&
              shown.parts.map((p) => (
                <div key={p.label}>
                  <span className={`key ${p.className}`} />
                  <b>{fmtFull(p.n)}</b> {p.label}
                </div>
              ))}
          </div>
        )}
      </div>
      <details>
        <summary>Show as a table</summary>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Day (UTC)</th>
                {series.map((s) => (
                  <th key={s.label} className="num">
                    {s.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {slots
                .filter((s) => s.total > 0)
                .map((s) => (
                  <tr key={s.day}>
                    <td>{dayLabel(s.day)}</td>
                    {s.parts.map((p) => (
                      <td key={p.label} className="num">
                        {fmtFull(p.n)}
                      </td>
                    ))}
                  </tr>
                ))}
            </tbody>
          </table>
        </div>
      </details>
    </figure>
  );
}

const TOKENS: Series[] = [
  { label: 'Prompt tokens', className: 'c-cache', value: (d) => d.prompt_tokens },
  { label: 'Answer tokens', className: 'c-provider', value: (d) => d.completion_tokens },
];

export const TokenBars = ({ days, span }: { days: UsageDay[]; span: number }) => (
  <DailyBars days={days} span={span} series={TOKENS} unit="Tokens" />
);

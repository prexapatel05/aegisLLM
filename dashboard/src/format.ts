const compact = new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 1 });

export const fmtNum = (n: number | null | undefined) => (n == null ? '—' : compact.format(n));

/** Every digit, for tooltips and tables. */
export const fmtFull = (n: number) => n.toLocaleString('en');

export const fmtPct = (r: number | null | undefined) =>
  r == null ? '—' : `${(r * 100).toFixed(r >= 0.995 || r === 0 ? 0 : 1)}%`;

export const fmtMs = (ms: number | null | undefined) =>
  ms == null ? '—' : ms >= 1000 ? `${(ms / 1000).toFixed(2)} s` : `${Math.round(ms * 10) / 10} ms`;

export const fmtRate = (r: number | null | undefined) =>
  r == null ? '—' : r < 10 ? r.toFixed(2) : compact.format(r);

export const fmtDate = (iso: string) =>
  new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });

/** YYYY-MM-DD in UTC (the gateway buckets usage by UTC day). */
export const isoDay = (d: Date) => d.toISOString().slice(0, 10);

export function lastDays(n: number): string[] {
  const out: string[] = [];
  const today = new Date();
  for (let i = n - 1; i >= 0; i--) {
    out.push(isoDay(new Date(today.getTime() - i * 86_400_000)));
  }
  return out;
}

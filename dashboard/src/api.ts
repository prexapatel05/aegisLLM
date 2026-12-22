// All calls go to the dashboard's own Node server (same origin, relative URLs, so
// the app also works under a path prefix). The session is an HttpOnly cookie.

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

export const UNAUTHORIZED_EVENT = 'aegis:unauthorized';
const HEADERS = { 'x-aegis-dashboard': '1' }; // CSRF guard, checked by the server

export async function api<T>(method: string, path: string, body?: unknown): Promise<T> {
  const r = await fetch(`api/${path}`, {
    method,
    credentials: 'same-origin',
    headers: body === undefined ? HEADERS : { ...HEADERS, 'content-type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    if (r.status === 401 && path !== 'login') window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
    throw new ApiError(r.status, data?.error?.message ?? r.statusText);
  }
  return data as T;
}

/** Raw fetch for the playground: the caller reads headers and the SSE body itself. */
export function playgroundFetch(
  path: 'models' | 'chat',
  apiKey: string,
  init: { body?: unknown; bypassCache?: boolean; signal?: AbortSignal } = {},
): Promise<Response> {
  return fetch(`api/playground/${path}`, {
    method: init.body === undefined ? 'GET' : 'POST',
    credentials: 'same-origin',
    headers: {
      ...HEADERS,
      'x-api-key': apiKey,
      ...(init.body === undefined ? {} : { 'content-type': 'application/json' }),
      ...(init.bypassCache ? { 'x-aegis-cache': 'off' } : {}),
    },
    body: init.body === undefined ? undefined : JSON.stringify(init.body),
    signal: init.signal,
  });
}

// ------------------------------------------------------------------ types

export interface Session {
  authenticated: boolean;
  configured: boolean;
}

export interface Overview {
  source: 'prometheus' | 'gateway' | 'none';
  window: string | null;
  note?: string;
  total_requests?: number; // since the gateway started; only without Prometheus
  stats: Partial<{
    rps: number | null;
    success_rate: number | null;
    cache_hit_rate: number | null;
    p99_overhead_ms: number | null;
    p95_ttft_ms: number | null;
    inflight: number | null;
    loop_lag_ms: number | null;
    rate_limited_per_s: number | null;
  }>;
  breakers: { provider: string; state: 'closed' | 'half-open' | 'open' | 'unknown' }[];
}

export interface Key {
  id: string;
  tenant_id: string;
  name: string;
  key_prefix: string;
  rpm_limit: number;
  daily_token_budget: number;
  allowed_models: string[];
  is_active: boolean;
  created_at: string;
  revoked_at: string | null;
}

export interface CreatedKey {
  id: string;
  key: string;
  tenant_id: string;
  name: string;
}

export interface UsageDay {
  day: string;
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  cache_hits: number;
  errors: number;
  p95_ms?: number | null;
}

export interface Totals {
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  cache_hits: number;
  errors: number;
}

export interface UsageSummary {
  from: string;
  to: string;
  totals: Totals;
  days: UsageDay[];
  providers: {
    provider: string;
    requests: number;
    errors: number;
    failovers: number;
    p95_ttft_ms: number | null;
  }[];
  top_keys: { key_id: string; requests: number; tokens: number }[];
}

export interface KeyUsage {
  key_id: string;
  from: string;
  to: string;
  totals: Totals;
  days: UsageDay[];
}

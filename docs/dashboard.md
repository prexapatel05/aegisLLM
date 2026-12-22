# Home page and admin console (React + Node)

One React app with two parts. The **home page** is public: it explains the gateway to
first-time visitors and needs no sign-in. The **console** is behind the admin token.

A minimal console for operators: live health, usage, key management, and a
playground that sends real requests through the gateway. Grafana stays the tool
for deep metrics; this is the place to *act* (create and revoke keys) and to
demo the gateway's behavior.

```
  browser ──(HttpOnly session cookie)──► dashboard  (Node 22, zero runtime deps)
  React SPA, relative URLs                 │  serves dist/ (built by Vite)
                                           │
              /api/status (public) ────────┼──► gateway /actuator/health/liveness (up or down only)
              /api/overview ───────────────┼──► Prometheus  /api/v1/query
                                           │      (fallback: one gateway's /actuator/prometheus)
              /api/keys, /api/usage ───────┼──► gateway /admin/*   + Bearer AEGIS_ADMIN_TOKEN
              /api/playground/* ───────────┴──► gateway /v1/*      + Bearer <key the user pasted>
```

## Why a Node backend-for-frontend, not a static SPA

| Concern | How the BFF handles it |
| --- | --- |
| The admin token is a master key | It never reaches the browser. The user types it once; the server compares it in constant time and sets an `HttpOnly; SameSite=Strict` cookie (`Secure` behind HTTPS). XSS cannot read the cookie. |
| Prometheus and the admin API are internal | Only the BFF talks to them, through fixed routes. It is not an open proxy: ids must be UUIDs and query params are whitelisted and validated. |
| CSRF | Every `/api` call needs the header `X-Aegis-Dashboard: 1`. Forms cannot set custom headers, and a cross-site `fetch` would need a CORS preflight the server never answers. `SameSite=Strict` is the second layer. |
| Brute force on the login | 10 failed attempts per minute per client address, then 429. (The token is also 32+ random bytes.) |
| Sessions | Stateless: `expiry.nonce.HMAC`. The HMAC key includes the admin token, so rotating the token signs everyone out. 8 h lifetime. |
| One origin in production | The same process serves the built app, so there is no CORS setup and the CSP is `default-src 'self'`. |

Zero runtime dependencies (only `node:http`, `fetch`, `crypto`) keep the image
small and the supply chain short. React and Vite are build-time only.

## Pages

| Page | Data | Refresh |
| --- | --- | --- |
| **Overview** | Live tiles (req/s, success rate, cache hit rate, p99 overhead, p95 TTFT, streams in flight) and breaker state per provider, from Prometheus. Usage for 14 days, providers and top keys, from Postgres via `GET /admin/usage`. | 5 s live, 60 s usage; paused while the tab is hidden |
| **Keys** | List (prefix only, never the hash), create (plaintext shown once with a copy button), revoke (immediate), 7-day usage per key. | on change |
| **Playground** | Chat request with a pasted API key, streamed. Shows `X-Aegis-Cache`, the provider, request id, rate-limit headers, plus TTFT and total time measured in the browser. Stop aborts the upstream stream. The key is kept in memory only. | per request |

## Gateway endpoints added for the console

- `GET /admin/keys?include_revoked=` returns key metadata only.
- `GET /admin/usage?from=&to=` returns totals, per day, per provider (requests, errors, failovers, p95 TTFT) and the top 10 keys by tokens. Ranges are capped at 92 days.

Both are behind the admin token, like the rest of `/admin`.

## Metrics source

The overview reads Prometheus, which scrapes every replica. When Prometheus is not
configured or is down, it falls back to one gateway's `/actuator/prometheus`:
totals since that replica started, plus a rate from the previous scrape. The page
says which source it is showing. In Compose the fallback is off, because Nginx
hides `/actuator/prometheus`.

## Code map

```
dashboard/
  server/app.mjs       routes, sessions, CSRF check, proxying, static files
  server/metrics.mjs   PromQL queries, text-format parser, histogram quantile
  server/*.test.mjs    node:test, no extra deps
  src/api.ts           fetch wrapper + response types
  src/hooks.ts         useLoad (load + poll, pauses when hidden)
  src/components.tsx   Stat, Card, small shared pieces
  src/DailyBars.tsx    stacked daily bars with tooltip and table view (no chart library)
  src/pages/           Landing + FollowRequest (public), Overview, Keys, Playground
  src/styles.css       one stylesheet, light and dark from prefers-color-scheme
```

No router (pages use `location.hash`; `#overview`, `#keys` and `#playground` are the
console, anything else is the home page), no state library, no CSS framework, no chart
library: about 253 kB of JS before gzip, 79 kB after.

The test numbers on the home page (`src/pages/Landing.tsx`) are copied by hand from
`benchmarks/RESULTS.md`. Update both together.

## Running it

Without Docker (uses `scripts/dev_stack.py`: mock provider + gateway on fakeredis,
in-memory keys and usage):

```bash
uv run python scripts/dev_stack.py          # terminal 1: prints a demo key
cd dashboard && npm install
npm run dev:server                          # terminal 2: BFF on :3001 (.env.dev)
npm run dev                                 # terminal 3: Vite on :5173, hot reload
# sign in with dev-admin-token
```

Or `npm run build && npm run dev:server` and open http://127.0.0.1:3001.

With Docker: the `dashboard` service in `deploy/docker-compose.yml`, at
http://localhost:3001. In production it sits behind Caddy at `/console/`;
on Render the site's own address (`/`) also opens it, on the home page.

| Env var | Default | Meaning |
| --- | --- | --- |
| `AEGIS_ADMIN_TOKEN` | none | required to sign in; same value as the gateway |
| `GATEWAY_URL` | `http://127.0.0.1:8080` | gateway (Nginx in Compose) |
| `PROMETHEUS_URL` | unset | live metrics source |
| `GATEWAY_METRICS_URL` | `$GATEWAY_URL/actuator/prometheus` | fallback; `off` disables |
| `DASHBOARD_SESSION_SECRET` | random per process | set it so restarts keep sessions |
| `COOKIE_SECURE` | `false` | `true` behind HTTPS |
| `PORT`, `HOST`, `STATIC_DIR` | `3001`, `0.0.0.0`, `dist/` | |

## Not in v1

Multiple admin users and roles (there is one shared admin token), an audit log of
admin actions, editing a key's limits (revoke and re-create instead), and the
cache-entry browser.

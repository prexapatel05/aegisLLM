# AegisLLM

**Live:** https://aegis-ww5e.onrender.com
([API reference](https://aegis-ww5e.onrender.com/docs)). It runs on free hosting, so the
first request after a quiet spell can take about a minute.

A self-hosted, OpenAI-compatible LLM gateway in Python (FastAPI on asyncio). Point
any OpenAI SDK at it by changing one base URL and you get:

- **Failover** Groq → Gemini through a circuit breaker shared by all replicas
  (Redis + Lua). Failover happens only before the first byte reaches the client.
- **Per-key rate limits and daily token budgets**, enforced atomically in one Lua
  script, then settled to the real token count after the stream.
- **Two-tier cache**: exact match in Redis, then semantic match in pgvector, using
  in-process ONNX embeddings that never block the event loop.
- **One-way PII masking** (emails, Indian mobile numbers, PAN, Luhn-checked cards,
  API keys) before anything is cached or sent upstream.
- **Usage records off the request path**: Redis Streams → worker → Postgres, with
  idempotent inserts, XAUTOCLAIM recovery and a dead-letter stream.
- **Prometheus metrics + a Grafana dashboard stored as code.**
- **Public home page** that explains the gateway to first-time visitors.
- **Admin console** (React + a zero-dependency Node server): live health, usage,
  key management and a streaming playground. See [docs/dashboard.md](docs/dashboard.md).

Architecture and tradeoffs: [docs/architecture.md](docs/architecture.md).
Benchmarks: [benchmarks/RESULTS.md](benchmarks/RESULTS.md).
Hosting for free without a card (Render + Neon + Grafana Cloud, one container):
[docs/deploy-free.md](docs/deploy-free.md).

## Quick start (Docker)

```bash
cp .env.example .env            # set AEGIS_ADMIN_TOKEN at least
docker compose -f deploy/docker-compose.yml --env-file .env up -d --build

# create a key (printed once; only its hash is stored)
uv run python scripts/create_key.py --admin-token "$AEGIS_ADMIN_TOKEN" --tenant demo --quiet
```

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key="ak_live_...")
stream = client.chat.completions.create(
    model="aegis-fast",
    messages=[{"role": "user", "content": "Hello!"}],
    stream=True,
)
for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="")
```

By default the stack uses the local **mock provider**, so it runs with no API keys.
To use real providers, fill `GROQ_API_KEY` / `GEMINI_API_KEY` in `.env` and set
`AEGIS_CONFIG_PATH=config/config.yaml`.

| URL | What |
| --- | --- |
| http://localhost:8080 | Gateway (through Nginx, 2 replicas) |
| http://localhost:3001 | Home page and admin console (sign in with `AEGIS_ADMIN_TOKEN`) |
| http://localhost:3000 | Grafana dashboard "AegisLLM gateway" |
| http://localhost:9090 | Prometheus |
| http://localhost:9000/admin/stats | Mock provider stats and fault switches |

## API

| Endpoint | Purpose |
| --- | --- |
| `POST /v1/chat/completions` | OpenAI-compatible, streaming and non-streaming. `model`: `aegis-fast`, `aegis-smart`, `aegis-auto`, or a provider model name the key allows |
| `GET /v1/models` | Virtual models |
| `POST /admin/keys` | Create a key: `{"tenant_id", "name", "rpm_limit", "daily_token_budget", "allowed_models"}` |
| `GET /admin/keys?include_revoked=` | List keys (metadata and display prefix only) |
| `GET /admin/usage?from=&to=` | Usage for all keys: per day, per provider, top keys |
| `DELETE /admin/keys/{id}` | Revoke (effective immediately) |
| `GET /admin/keys/{id}/usage?from=&to=` | Per-key usage by day |
| `GET /actuator/health`, `GET /actuator/prometheus` | Health; metrics (internal network only) |

Response headers: `X-Request-Id`, `X-Aegis-Cache: HIT-EXACT | HIT-SEMANTIC | MISS | BYPASS`,
`X-Aegis-Provider`, `X-RateLimit-Remaining`, `X-RateLimit-Remaining-Tokens`, and
`Retry-After` on 429. Send `X-Aegis-Cache: off` to skip the cache. Errors use
OpenAI's shape, so SDK exception classes work unchanged.

## Development

```bash
uv sync
uv run pytest -q          # unit + in-process + live-server SDK tests
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

Without Docker, Redis tests run on fakeredis (Lua included) and the Postgres tests
are skipped. With Docker (and in CI), Testcontainers starts real Redis 7 and
Postgres 17 + pgvector.

Run the gateway outside Docker against local Redis/Postgres:

```bash
uv run alembic upgrade head
uv run uvicorn mock_provider.main:app --port 9000 &
AEGIS_CONFIG_PATH=config/config.mock.yaml uv run uvicorn aegis_gateway.main:app --port 8080
uv run python -m aegis_worker
```

(For the mock config outside Docker, replace `http://mock:9000` with
`http://localhost:9000` in `config/config.mock.yaml`.)

No Docker at all? `uv run python scripts/dev_stack.py` runs the mock provider and
the gateway in one process on fakeredis with in-memory keys, which is enough to
work on the console (`dashboard/`, see [docs/dashboard.md](docs/dashboard.md)).

## Benchmarks

All numbers in `benchmarks/RESULTS.md` come from these scripts against the local
Compose stack and the mock provider. The real APIs are never load-tested.

| # | Script | Measures |
| --- | --- | --- |
| 1 | `k6 run benchmarks/k6/overhead.js` | peak req/s at p99 overhead < 25 ms |
| 2 | `k6 run benchmarks/k6/ratelimit-race.js` | requests allowed above each key's limit (target 0) |
| 3 | `k6 run benchmarks/k6/chaos.js` | success rate while the primary returns 429 / stalls |
| 4 | `uv run python benchmarks/cache_eval/run_eval.py` | hit rate vs false positives per threshold |

## Design choices worth asking about

- Why can't it fail over mid-stream? → [architecture](docs/architecture.md#key-decisions-and-tradeoffs)
- Why is the rate limit a Lua script? What breaks with two calls? → check-then-act race between replicas
- What happens when Redis is down? → per component, see the failure table in the architecture doc
- Why is tenant not a Prometheus label? → unbounded cardinality; per-key data is in Postgres
- Why one uvicorn worker per container? → simple in-process metrics; scale with containers

## Future work (out of v1)

Tool/function-calling beyond plain forwarding, an embeddings endpoint, multi-turn
caching, reversible PII, multi-user roles and an audit log for the console,
Kubernetes manifests.

## License

MIT

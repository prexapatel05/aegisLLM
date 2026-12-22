# What is left for you

The code is complete. These items need your accounts, your machine or your judgment.

## Blanks to fill (`.env`, copied from `.env.example`)

- [x] `GROQ_API_KEY`: https://console.groq.com/keys
- [x] `GEMINI_API_KEY`: https://aistudio.google.com/apikey
- [x] `AEGIS_ADMIN_TOKEN`: `python -c "import secrets; print(secrets.token_urlsafe(32))"`
- [x] `GF_SECURITY_ADMIN_PASSWORD`: Grafana admin password
- [x] `DASHBOARD_SESSION_SECRET`: random secret for console sessions (same command as above)
- [ ] ~~`DUCKDNS_DOMAIN`, `DUCKDNS_TOKEN`, `ACME_EMAIL`~~: only for the VM route; the free
      route gets HTTPS from Render
- [x] Check the model names in `config/config.yaml` against the current Groq and Gemini free tiers
      (2026-12-21: Groq Llama models retired, switched to `openai/gpt-oss-20b` / `-120b`;
      Gemini 2.5 Flash / Flash-Lite still listed)

## Needs Docker (not installed on this machine yet)

- [x] Install Docker Desktop, then `uv run pytest -q`: runs the 8 Postgres/pgvector/worker tests that are skipped now
- [x] `docker compose -f deploy/docker-compose.yml --env-file .env up -d --build`, then open Grafana
- [x] `uv lock` was generated on Windows; CI and the Dockerfile use `--frozen`, which is fine across platforms

## Decisions (from the plan's "Open decisions")

- [x] **Cache threshold.** Cosine alone never reached <= 1 % near-miss FPs, so semantic
      hits now go through a lexical re-check (`src/aegis_gateway/cache/recheck.py`).
      With it, 0.90 gives 36.1 % hit rate and 0 / 60 near-miss FPs; that is the new
      default. Held-out check done 2026-12-21: 31 new pairs added, still 0 / 91 at 0.90.
- [x] Set `AEGIS_CACHE_SIG_KEY` (random secret) in `.env`
- [x] Redis-down policy: rate limits fail closed (requests are refused, not unlimited)
- [x] Demo key created on Render in the console's Keys page. It is not published: the
      home page tells visitors to ask for a key
- [x] Hand-check every pair in `benchmarks/cache_eval/dataset.jsonl` (the plan asks for this)

## Sprint 4 work only you can do

Hosting: free, no card (Render + Neon + Grafana Cloud), step by step in
`docs/deploy-free.md`. The Oracle VM route (needs a card) still works with
`deploy/docker-compose.prod.yml` if you get a VM later.

- [x] Benchmarks 1–3 run and recorded in `benchmarks/RESULTS.md` (2026-12-22)
- [ ] Optional: the last `[X]` values there (cache hit vs miss latency, Groq / Gemini time
      to first token), and why throughput drops suddenly above 200 req/s
- [ ] Gemini backup for `aegis-fast`: `gemini-2.5-flash-lite` now answers 404 for new
      users (found 2026-12-22), so failover from Groq ends in an error. Google names
      `gemini-3.5-flash-lite` as the replacement; it answered in a direct test
- [x] Push to GitHub (CI runs lint, tests, console, image builds)
- [x] Neon: project (Singapore), compute 0.25 CU, direct connection string
- [x] Render: New > Blueprint from the repo, paste the secrets, check `/actuator/health`
- [x] Grafana Cloud: Metrics Endpoint scrape with `AEGIS_METRICS_TOKEN`
- [ ] Grafana Cloud: import the new `aegis.json` (shows small traffic) over the old one
- [ ] GitHub "About" box: description, website, topics
- [ ] Record the 2-minute demo video; update the resume bullets from RESULTS.md only

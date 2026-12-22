# Free hosting without a card

AegisLLM runs for free, with no credit or debit card, on four services. None of
them has a time limit; they stay free as long as you stay inside the limits below.

| What | Where | Free limit (checked 2026-12-21) |
| --- | --- | --- |
| Gateway + console + usage worker (one container) | Render, free web service | 512 MB RAM, 0.1 CPU, 750 instance hours / month |
| Redis | Render Key Value, free | 25 MB, in memory only |
| Postgres + pgvector | Neon, Free plan | 1 GB storage per project, 100 CU-hours / month, scales to zero |
| Metrics + Grafana | Grafana Cloud, Free | 10k series, 14 days retention |

Code and CI stay on GitHub (free). HTTPS comes from Render (`https://<name>.onrender.com`),
so DuckDNS, Caddy certificates and opening ports are no longer needed.

## How it differs from the Docker Compose stack

| Compose (your PC / a VM) | Free hosting |
| --- | --- |
| 2 gateway replicas behind Nginx | 1 gateway (free tier has one instance) |
| separate worker container | the same worker code as background tasks in the gateway (`AEGIS_INPROCESS_WORKER=true`) |
| Prometheus + Grafana containers | Grafana Cloud scrapes `/actuator/prometheus` with a login |
| Caddy (TLS) in front | Render terminates TLS; Caddy inside the container only routes |
| Postgres container | Neon; the pool closes idle connections after 60 s so Neon can sleep |

The single-container image is `deploy/render/Dockerfile`. Its `start.sh` runs
`alembic upgrade head`, then the gateway, the console server and Caddy; if one
of them exits, the container exits and Render restarts it.

Benchmarks are still run on your PC against the Compose stack
(`benchmarks/RESULTS.md`); 0.1 CPU says nothing about the gateway's own overhead.

### Things to know

- **Always awake, by design.** Render stops a free service after 15 minutes
  without traffic (the next request then waits about a minute). Grafana Cloud
  scrapes the metrics every minute, which keeps it awake. One service running all
  month is 744 hours, inside the 750-hour limit. Don't add a second free web
  service in the same Render workspace, or the hours run out before month end and
  Render suspends both.
- **Redis is in memory only.** A Render restart (deploy, maintenance) empties it:
  rate-limit counters and the exact-match cache start over. Usage events wait in
  Redis for at most about a second before the worker writes them to Postgres.
- **Neon sleeps after 5 idle minutes.** The first request after that waits about
  a second while it wakes. The health check Render runs every few seconds uses
  `/actuator/health/liveness`, which touches neither Redis nor Postgres, so it
  does not keep Neon awake.
- **Semantic cache on 0.1 CPU.** Embedding a prompt takes longer here than on
  your PC. If it misses its 250 ms budget, the request just skips the semantic
  cache (`aegis_embed_skips_total`) and goes to the provider.

## Steps

### 1. Push the code to GitHub

Render deploys from a GitHub repository. In the `aegis-llm` folder:

```powershell
git init -b main
git add .
git status
```

Check that `git status` does not list `.env`. Then:

```powershell
git commit -m "AegisLLM v2"
```

Create an empty repository on github.com (public or private), then:

```powershell
git remote add origin https://github.com/<you>/aegis-llm.git
git push -u origin main
```

CI runs on every push (lint, tests, console, Docker images).

### 2. Neon (Postgres)

1. Sign up at https://neon.com with GitHub or Google. No card.
2. Create a project: Postgres 17, region **AWS Asia Pacific (Singapore)** (or the
   region closest to your Render region, see step 3).
3. Under the project's compute settings, set autoscaling to **0.25 – 0.25 CU**.
   100 CU-hours at 0.25 CU is 400 awake hours a month; a larger compute uses
   them up faster.
4. Click **Connect**, switch **Connection pooling off**, and copy the connection
   string. It looks like
   `postgresql://neondb_owner:...@ep-...ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require`.
   That whole string is your `AEGIS_DATABASE_URL`; the gateway removes the
   parameter asyncpg cannot use. The `vector` extension is created by the first
   migration.

### 3. Render (gateway, console, Redis)

1. Sign up at https://render.com with GitHub. Don't add a payment method:
   without one, Render suspends free services instead of billing for overage.
2. **New → Blueprint**, pick your repository. Render reads `render.yaml` and
   shows two resources: the web service `aegis` and the Key Value `aegis-redis`,
   both in Singapore. To use another region, change both `region:` lines in
   `render.yaml` (and pick a nearby Neon region).
3. It asks for the secret values once:

   | Variable | Value |
   | --- | --- |
   | `AEGIS_DATABASE_URL` | the Neon string from step 2 |
   | `GROQ_API_KEY`, `GEMINI_API_KEY` | same as in your `.env` |
   | `AEGIS_ADMIN_TOKEN`, `AEGIS_CACHE_SIG_KEY`, `DASHBOARD_SESSION_SECRET` | new random values (below) |
   | `AEGIS_METRICS_TOKEN` | a new random value; you give it to Grafana Cloud in step 4 |

   New random value: `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
   Use new values here rather than the ones in your local `.env`.
4. **Apply**. The first build takes about 5 to 10 minutes. When the log shows
   `gateway started`, open `https://<name>.onrender.com/actuator/health`: it
   should say `"status":"UP"` with redis and postgres `UP`.
5. `https://<name>.onrender.com/` shows the public home page. Open
   `https://<name>.onrender.com/console/` and sign in with the
   `AEGIS_ADMIN_TOKEN` you set on Render.

Later pushes to `main` redeploy automatically (`autoDeploy: true`).

The admin API (`/admin/*`) is not reachable from outside; create keys in the
console instead. The public demo key: **Keys → New key**, tenant `demo`,
5 requests per minute, 20,000 tokens per day.

### 4. Grafana Cloud (metrics and dashboard)

1. Sign up at https://grafana.com (Free; no card). It creates a stack
   `https://<you>.grafana.net`.
2. In your stack: **Connections → Add new connection → Metrics Endpoint**.
   - Scrape job URL: `https://<name>.onrender.com/actuator/prometheus`
   - Authentication: **Basic**, username `aegis`, password: your
     `AEGIS_METRICS_TOKEN`. (**Bearer** works too: enter only the token, without
     the word `Bearer`.)
   - Scrape interval: 1 minute. Test the connection, then save.
3. **Dashboards → New → Import**, upload `deploy/grafana/dashboards/aegis.json`,
   and pick your Grafana Cloud Prometheus data source
   (`grafanacloud-<you>-prom`) in the **Data source** menu at the top.

Without the token, `/actuator/prometheus` answers 401 (login required).

### 5. Check it end to end

From your PC, with the demo key from step 3:

```powershell
$body = '{"model":"aegis-fast","messages":[{"role":"user","content":"Say hi in five words"}],"temperature":0}'
$r = Invoke-WebRequest -UseBasicParsing -Method Post -Uri https://<name>.onrender.com/v1/chat/completions -ContentType 'application/json' -Headers @{ Authorization = 'Bearer <demo key>' } -Body $body
"cache: $($r.Headers['x-aegis-cache'])"; ($r.Content | ConvertFrom-Json).choices[0].message.content
```

(PowerShell mangles JSON quotes passed to `curl.exe`, hence `Invoke-WebRequest`.)
Run it twice: the second answer says `cache: HIT-EXACT`. Usage appears in the
console's Overview within a few seconds, metrics in Grafana within a couple of
minutes.

## If something goes wrong

| Symptom | Cause |
| --- | --- |
| Deploy fails at `running migrations` | `AEGIS_DATABASE_URL` wrong, or the pooled (`-pooler`) string; use the direct one |
| `/actuator/health` shows `postgres: DOWN` once, then `UP` | Neon was waking up; normal |
| Service suspended before month end | a second free web service used up the 750 hours |
| Grafana Cloud's Test Connection fails | the token differs from the one in Render, or `Bearer ` was typed into the token field |
| Console sign-in loops | `DASHBOARD_SESSION_SECRET` changed between instances; set it once in Render |

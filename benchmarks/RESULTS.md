# Benchmark results

Every number on the resume comes from this file, and every number in this file
comes from a script in `/benchmarks` that anyone can re-run.

## Machine

| | |
| --- | --- |
| Host | AMD Ryzen 5 7530U (6 cores / 12 threads), 16 GB RAM, laptop on mains power |
| OS / Docker | Windows 11 Home, Docker 29.10.2 (WSL 2: 12 CPUs, 7.2 GiB) |
| Stack | `deploy/docker-compose.yml`: 2 gateway replicas, Nginx, Redis 7, Postgres 17 + pgvector, mock provider |
| Date | 2026-12-22 |

## 1. Gateway overhead (`benchmarks/k6/overhead.js`)

Mock provider fixed at ~200 ms. Highest sustained rate with p99 overhead < 25 ms, 60 s steady.

| peak req/s | p50 overhead | p95 overhead | p99 overhead | CPU / replica | memory / replica |
| --- | --- | --- | --- | --- | --- |
| **200** | 1.75 ms | 2.49 ms | 4.75 ms | 42 % | 306 MB |

0 of 15,299 requests failed. k6's client-side overhead: p50 5.5 ms, p95 8.3 ms, p99 11.5 ms.

Limit: 300 and 400 req/s both fail on this machine (3.8 % and 8.8 % errors, waits of
seconds). The drop is sudden, not gradual, and its cause is not investigated yet. An
earlier 200 req/s run (2026-12-21) was also slow (k6 p50 overhead 0.7 s), so 200 is
close to the edge here.

Overhead source: `aegis_overhead_seconds` (measured inside the gateway), cross-checked
with k6 `gateway_overhead_ms` (client side, includes Nginx).

## 2. Rate-limit correctness (`benchmarks/k6/ratelimit-race.js`)

500 req/s for 60 s across 20 keys, both replicas.

| keys | total requests | allowed above limit (target 0) |
| --- | --- | --- |
| 20 | 29,174 | **0** |

Each 60 RPM key got 119 requests through (at most 120 possible in 60 s from a full
bucket); the other 26,794 got 429. No other errors.

The script writes the full per-key table to `benchmarks/k6/out/ratelimit-race.md`
(create the `out` folder first).

## 3. Chaos and failover (`benchmarks/k6/chaos.js`)

| phase | client success rate | p95 latency |
| --- | --- | --- |
| healthy | 100 % | 223 ms |
| primary 429 | 100 % | 248 ms |
| primary slow first token | 100 % | 225 ms |
| recovery | 100 % | 275 ms |

15,001 of 15,001 streamed requests succeeded at 100 req/s; the slowest took 8.2 s (a
request that waited out the 8 s first-token timeout before failing over).

Time until the breaker opened: 28 s (gateway log; failover covered the requests until
then). Recovery after the fault cleared: ~41 s (`aegis_breaker_state`, 5 s resolution).

## 4. Cache quality (`benchmarks/cache_eval/run_eval.py`)

Offline sweep (bge-small-en-v1.5, 60 groups x 4 phrasings = 180 positive queries,
91 near-miss pairs): see `benchmarks/cache_eval/results.md` (full sweep, every
rejected pair). Run 2026-12-21 17:22 UTC:

| threshold | cosine only: hit rate | cosine only: wrong hits | + re-check: hit rate | + re-check: wrong hits |
| --- | --- | --- | --- | --- |
| 0.85 | 76.1 % | 42 / 91 | 64.4 % | 4 / 91 |
| 0.88 | 56.7 % | 33 / 91 | 47.8 % | 1 / 91 |
| **0.90** | 42.8 % | 25 / 91 | **36.1 %** | **0 / 91** |
| 0.93 | 23.9 % | 13 / 91 | 21.1 % | 0 / 91 |

Cosine alone never meets the <= 1 % target: reversed pairs score up to 0.999
("copy local to remote" vs "remote to local"). The lexical re-check on semantic
hits (reversal, one-word substitution, numbers, antonyms) fixes that, and the
result is the same without the hand-written antonym list. Chosen: **0.90 with
re-check**.

Held-out check: the threshold was chosen on the first 60 near-miss pairs. 31 new
pairs (n61-n91) were added afterwards; the
0.90 row stayed at 0 wrong hits. With 0 of 91, the true rate is below ~3.3 % at
95 % confidence (rule of three), so the claim is "0 wrong hits on 91 adversarial
pairs", not "< 1 %".

Latency through the gateway (`--gateway` mode, real Groq `openai/gpt-oss-20b`, run
2026-12-22 08:18 UTC, raw output in `benchmarks/cache_eval/results_gateway.md`). Whole
answers, not streamed, one request at a time, from the laptop:

| result | n | p50 | p95 |
| --- | --- | --- | --- |
| miss (answered by Groq) | 20 | 1,359 ms | 3,355 ms |
| exact hit | 60 | 3.9 ms | 8.1 ms |
| semantic hit | 23 | 15.8 ms | 52.1 ms |

Hits cost no provider tokens: 65,716 tokens were served from the cache against 15,901
spent on misses. That ratio comes from the test's design (each question repeated 3 times,
and only rephrasings the offline sweep predicts as hits), so it is not a saving to expect
from real traffic. The home connection dropped during the run: 5 tries reached no provider
and were asked again after a pause; they are not in the table.

## Real providers (context only, not load-tested)

Time to first token, calling each provider directly from the laptop
(`benchmarks/provider_ttft.py`, 2026-12-22, one short streaming question at a time):

| provider | model | n | p50 | min | max |
| --- | --- | --- | --- | --- | --- |
| Groq | `openai/gpt-oss-20b` | 10 | 741 ms | 437 ms | 1,080 ms |
| Gemini | `gemini-3.5-flash-lite` | 9 | 1,138 ms | 613 ms | 5,885 ms |
| Gemini | `gemini-2.5-flash` | 8 | 1,871 ms | 659 ms | 8,494 ms |

Small samples on free plans over a home connection, so read them as a rough guide. Three
Gemini requests got a 429 (free limit) and are left out. The two providers were measured a
few minutes apart.

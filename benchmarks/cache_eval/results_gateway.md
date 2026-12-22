# Cache latency through the gateway

`aegis-fast` at http://127.0.0.1:8080, run 2026-12-22 08:18 UTC. 20 questions: asked once (miss), 3 exact repeats each, then the rephrasings the offline sweep predicts as hits. Whole answers, not streamed, one request at a time.

| result | n | p50 ms | p95 ms |
| --- | --- | --- | --- |
| MISS | 20 | 1358.6 | 3354.7 |
| HIT-EXACT | 60 | 3.9 | 8.1 |
| HIT-SEMANTIC | 23 | 15.8 | 52.1 |

Tokens: 15901 spent on misses, 65716 saved by hits.
Failed tries (no provider reached; waited, then asked again): 5. Answers with another cache result than expected: 0.

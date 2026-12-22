"""Time to first token of the real providers, called directly (no gateway).

Context for the gateway's own numbers, not a load test: one small streaming request at
a time per provider, spaced out to stay inside the free plans. Keys come from the
environment or .env.

  uv run python benchmarks/provider_ttft.py groq=openai/gpt-oss-20b gemini=gemini-2.5-flash
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
QUESTIONS = [
    f"What is the capital of {c}? One word."
    for c in ("Japan", "Kenya", "Peru", "Norway", "Egypt", "Chile", "Nepal", "Spain")
]


async def one(c: httpx.AsyncClient, url: str, headers: dict[str, str], body: dict[str, Any]):
    """Milliseconds until the first piece of answer text, or an error string."""
    t0 = time.perf_counter()
    async with c.stream("POST", url, headers=headers, json=body) as r:
        if r.status_code != 200:
            return f"HTTP {r.status_code}"
        async for line in r.aiter_lines():
            if not line.startswith("data:") or line.endswith("[DONE]"):
                continue
            choices = json.loads(line[5:]).get("choices") or [{}]
            if (choices[0].get("delta") or {}).get("content"):
                return (time.perf_counter() - t0) * 1000
    return "no text"


async def measure(name: str, model: str, cfg: dict[str, Any], n: int, gap: float) -> str:
    headers = {"Authorization": f"Bearer {os.environ[cfg['api_key_env']]}"}
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    times: list[float] = []
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=30) as c:
        await c.get(cfg["base_url"].rstrip("/") + "/models", headers=headers)  # connect first
        for i in range(n):
            t0 = time.perf_counter()
            body = {
                "model": model,
                "temperature": 0,
                "stream": True,
                "messages": [{"role": "user", "content": QUESTIONS[i % len(QUESTIONS)]}],
                **(cfg.get("params") or {}),
            }
            got = await one(c, url, headers, body)
            if isinstance(got, float):
                times.append(got)
            else:
                errors.append(got)
            await asyncio.sleep(max(0.0, gap - (time.perf_counter() - t0)))
    if not times:
        return f"| {name} | `{model}` | 0 | - | - | - | {errors} |"
    return (
        f"| {name} | `{model}` | {len(times)} | {statistics.median(times):.0f} "
        f"| {min(times):.0f} | {max(times):.0f} | {errors or 'none'} |"
    )


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+", help="provider=model, provider as in config.yaml")
    ap.add_argument("-n", type=int, default=15)
    ap.add_argument("--gap", type=float, default=4.5, help="seconds between request starts")
    args = ap.parse_args()
    load_dotenv(ROOT / ".env")
    config = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"))
    providers = {p["name"]: p for p in config["providers"]}
    jobs = []
    for t in args.targets:
        name, model = t.split("=", 1)
        jobs.append(measure(name, model, providers[name], args.n, args.gap))
    rows = await asyncio.gather(*jobs)
    print(f"Run {datetime.now(UTC):%Y-%m-%d %H:%M} UTC, streaming, one request at a time\n")
    print("| provider | model | n | p50 ms | min | max | errors |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    print("\n".join(rows))


if __name__ == "__main__":
    asyncio.run(main())

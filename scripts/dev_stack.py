"""Local stack without Docker, for working on the dashboard.

Runs in one process:
  * the mock provider       http://127.0.0.1:9000
  * the gateway             http://127.0.0.1:8080   (fakeredis, in-memory key store)
  * a usage pump            stream -> in-memory store (stands in for the worker)

    uv run python scripts/dev_stack.py
    # admin token: dev-admin-token; a demo API key is printed at start

Nothing persists; everything is gone on Ctrl+C. The real stack is docker compose.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

ADMIN_TOKEN = "dev-admin-token"


async def pump_usage(redis: object, store: object, stream: str) -> None:
    from aegis_common.usage_event import UsageEvent

    last = "0-0"
    while True:
        resp = await redis.xread({stream: last}, count=500, block=1000)  # type: ignore[attr-defined]
        for _name, msgs in resp or []:
            for msg_id, fields in msgs:
                last = msg_id
                with contextlib.suppress(Exception):
                    store.record(UsageEvent.from_stream_fields(fields))  # type: ignore[attr-defined]


async def main(args: argparse.Namespace) -> None:
    import fakeredis
    import uvicorn

    from aegis_common.settings import GatewayConfig, Settings
    from aegis_gateway.keys import InMemoryKeyStore, NewKey
    from aegis_gateway.main import Overrides, create_app
    from mock_provider import main as mock

    redis = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(), decode_responses=True)
    store = InMemoryKeyStore()
    _, demo_key = await store.create(NewKey("demo", "demo key", 60, 200_000))

    mock_url = f"http://127.0.0.1:{args.mock_port}"
    config = GatewayConfig.model_validate(
        {
            "providers": [
                {
                    "name": "mock-primary",
                    "base_url": f"{mock_url}/primary/v1",
                    "api_key_env": "MOCK_API_KEY",
                    "models": {"aegis-fast": "mock-small", "aegis-smart": "mock-large"},
                },
                {
                    "name": "mock-backup",
                    "base_url": f"{mock_url}/backup/v1",
                    "api_key_env": "MOCK_API_KEY",
                    "models": {"aegis-fast": "mock-small", "aegis-smart": "mock-large"},
                },
            ]
        }
    )
    settings = Settings(
        admin_token=ADMIN_TOKEN,
        semantic_cache_enabled=False,  # needs Postgres; the exact cache still works
        config_path="unused.yaml",
        _env_file=None,  # type: ignore[call-arg]
    )
    gateway = create_app(
        settings,
        Overrides(
            redis=redis,
            key_store=store,
            use_postgres=False,
            gateway_config=config,
            env={"MOCK_API_KEY": "mock-key"},
        ),
    )
    servers = [
        uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
        )
        for app, port in ((mock.app, args.mock_port), (gateway, args.port))
    ]
    print(
        f"\n  gateway      http://127.0.0.1:{args.port}\n"
        f"  mock         {mock_url}  (POST /admin/mode to inject faults)\n"
        f"  admin token  {ADMIN_TOKEN}\n"
        f"  demo key     {demo_key}\n"
        f"  metrics      http://127.0.0.1:{args.port}/actuator/prometheus\n",
        flush=True,
    )
    pump = asyncio.create_task(pump_usage(redis, store, settings.usage_stream))
    try:
        await asyncio.gather(*(s.serve() for s in servers))
    finally:
        pump.cancel()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--mock-port", type=int, default=9000)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main(ap.parse_args()))

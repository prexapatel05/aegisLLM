"""Runtime settings, read from AEGIS_* environment variables (and .env)."""

from __future__ import annotations

import socket
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AEGIS_", env_file=".env", extra="ignore")

    # --- infrastructure ---------------------------------------------------
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "postgresql://aegis:aegis@localhost:5432/aegis"
    # Postgres pool. On a serverless Postgres (Neon) use min size 0 and a short idle
    # timeout, so idle connections close and the database can scale to zero.
    pg_pool_min_size: int = 1
    pg_pool_max_size: int = 10
    pg_idle_timeout_s: float = 300.0
    # Run the usage worker inside the gateway process (single-container free hosting).
    inprocess_worker: bool = False
    config_path: str = "config/config.yaml"
    # Empty admin token = admin API disabled (every /admin call gets 403).
    admin_token: str = ""
    instance_id: str = Field(default_factory=socket.gethostname)
    log_level: str = "INFO"
    # Prompts are never logged unless this is switched on explicitly.
    log_prompts: bool = False

    # --- upstream timeouts (seconds) ---------------------------------------
    connect_timeout_s: float = 2.0
    first_token_timeout_s: float = 8.0
    chunk_gap_timeout_s: float = 15.0
    total_timeout_s: float = 120.0
    http2: bool = True
    max_connections: int = 200
    max_keepalive_connections: int = 50

    # --- rate limit / budget -----------------------------------------------
    default_max_tokens: int = 1024
    # What to do when Redis is unreachable: False = reject (fail closed).
    ratelimit_fail_open: bool = False
    key_cache_ttl_s: int = 60
    key_negative_cache_ttl_s: int = 10

    # --- circuit breaker ---------------------------------------------------
    breaker_bucket_ms: int = 10_000
    breaker_buckets: int = 6
    breaker_min_failures: int = 5
    breaker_failure_rate: float = 0.5
    breaker_cooldown_ms: int = 30_000
    breaker_probe_ttl_ms: int = 10_000
    breaker_max_retry_after_ms: int = 300_000

    # --- cache -------------------------------------------------------------
    cache_enabled: bool = True
    semantic_cache_enabled: bool = True
    # 0.90 = highest hit rate with <= 1 % near-miss FPs *with the re-check on*
    # (benchmarks/cache_eval/results.md). Raise it if you turn the re-check off.
    cache_threshold: float = 0.90
    # Lexical re-check of semantic hits (cache/recheck.py); rejects near-miss prompts.
    cache_recheck_enabled: bool = True
    cache_candidates: int = 3  # nearest entries re-checked per lookup
    # HMAC key for the stored prompt-word signatures. Set it: without it the
    # signatures use a public default key.
    cache_sig_key: str = ""
    cache_ttl_s: int = 86_400
    cache_max_temperature: float = 0.2
    replay_chunk_chars: int = 20
    embed_model: str = "BAAI/bge-small-en-v1.5"
    embed_cache_dir: str | None = None
    embed_threads: int = 0  # 0 = number of CPU cores
    embed_wait_ms: int = 50  # max wait for a free embedding slot on the hot path
    embed_timeout_ms: int = 250  # max wait for the embedding itself on the hot path

    # --- usage events ------------------------------------------------------
    usage_stream: str = "usage_events"
    usage_dlq_stream: str = "usage_events_dlq"
    usage_stream_maxlen: int = 100_000

    # --- aegis-auto routing (stretch) --------------------------------------
    auto_long_prompt_chars: int = 2_000

    # --- worker ------------------------------------------------------------
    worker_group: str = "usage-writers"
    worker_batch_size: int = 500
    worker_batch_ms: int = 1_000
    worker_claim_idle_ms: int = 60_000
    worker_claim_every_s: float = 15.0
    worker_max_deliveries: int = 5
    worker_metrics_port: int = 9100
    worker_cache_cleanup_every_s: float = 600.0


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


# --- provider config (config.yaml) -----------------------------------------


class ProviderConfig(BaseModel):
    name: str
    base_url: str
    api_key_env: str
    # virtual model alias (aegis-fast / aegis-smart) -> provider's real model name
    models: dict[str, str]
    extra_headers: dict[str, str] = Field(default_factory=dict)
    # default request-body fields for this provider (e.g. reasoning_effort); a
    # field the client sent itself wins
    params: dict[str, Any] = Field(default_factory=dict)


class GatewayConfig(BaseModel):
    providers: list[ProviderConfig]

    @property
    def aliases(self) -> list[str]:
        seen: dict[str, None] = {}
        for p in self.providers:
            for alias in p.models:
                seen.setdefault(alias, None)
        return list(seen)


def load_gateway_config(path: str | Path) -> GatewayConfig:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return GatewayConfig.model_validate(data)

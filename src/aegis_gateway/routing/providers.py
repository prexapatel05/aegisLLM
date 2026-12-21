"""Upstream providers.

Groq and Gemini both expose an OpenAI-compatible /chat/completions endpoint, so
one adapter covers both: only base URL, key and model names differ (config.yaml).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

from aegis_common.models import message_text
from aegis_common.settings import GatewayConfig

log = logging.getLogger(__name__)

AUTO_ALIAS = "aegis-auto"


@dataclass(frozen=True, slots=True)
class Provider:
    name: str
    base_url: str
    api_key: str
    models: dict[str, str]  # alias -> real model name
    extra_headers: dict[str, str] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)  # body defaults (config.yaml)

    @property
    def chat_url(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"

    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
            **self.extra_headers,
        }

    def payload(self, body: dict[str, Any], **fields: Any) -> dict[str, Any]:
        """Upstream request body: provider defaults < client body < gateway fields."""
        return {**self.params, **body, **fields}

    def real_model(self, requested: str) -> str | None:
        """Alias -> real name; a real model name of this provider passes through."""
        if requested in self.models:
            return self.models[requested]
        if requested in self.models.values():
            return requested
        return None


def load_providers(cfg: GatewayConfig, env: dict[str, str] | None = None) -> list[Provider]:
    env = dict(os.environ) if env is None else env
    providers: list[Provider] = []
    for p in cfg.providers:
        key = env.get(p.api_key_env, "")
        if not key:
            log.warning(
                "provider skipped: API key env var is empty",
                extra={"provider": p.name, "env": p.api_key_env},
            )
            continue
        providers.append(
            Provider(p.name, p.base_url, key, dict(p.models), dict(p.extra_headers), dict(p.params))
        )
    if not providers:
        log.error("no upstream providers configured; every request will fail with 503")
    return providers


def resolve_auto(requested: str, messages: list[dict[str, Any]], long_prompt_chars: int) -> str:
    """Stretch goal: ``aegis-auto`` sends short prompts to the small model."""
    if requested != AUTO_ALIAS:
        return requested
    chars = sum(len(message_text(m)) for m in messages)
    return "aegis-smart" if chars > long_prompt_chars else "aegis-fast"

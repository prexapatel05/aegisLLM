"""Which requests may use the cache, and how prompts are normalized and keyed.

A cached answer is only safe when the request is (close to) deterministic and the
whole context is in one prompt. So a request is eligible only if:

* temperature <= 0.2 (a missing temperature means the provider default, ~1.0),
* no tools / tool_choice / functions,
* exactly one user message, plus an optional system prompt (single turn),
* n is 1 (or unset),
* the client did not send ``X-Aegis-Cache: off``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

from aegis_common.models import ChatCompletionRequest, message_text

_WS = re.compile(r"\s+")


def normalize(text: str) -> str:
    """Lowercase + collapse whitespace. Applied after PII masking."""
    return _WS.sub(" ", text).strip().lower()


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Eligibility:
    eligible: bool
    reason: str
    system_hash: str = ""
    prompt: str = ""  # normalized user prompt (masked)

    @property
    def prompt_hash(self) -> str:
        return sha256_hex(self.prompt)


def check(
    req: ChatCompletionRequest,
    masked_messages: list[dict[str, Any]],
    header: str | None,
    max_temperature: float,
) -> Eligibility:
    if header is not None and header.strip().lower() in {"off", "no", "bypass", "false", "0"}:
        return Eligibility(False, "header_off")
    if req.temperature is None or req.temperature > max_temperature:
        return Eligibility(False, "temperature")
    if req.tools or req.tool_choice is not None or req.functions:
        return Eligibility(False, "tools")
    if req.n not in (None, 1):
        return Eligibility(False, "n")

    system_parts: list[str] = []
    users: list[str] = []
    for m in masked_messages:
        role = m.get("role")
        if role in ("system", "developer"):
            system_parts.append(message_text(m))
        elif role == "user":
            users.append(message_text(m))
        else:
            return Eligibility(False, "multi_turn")
    if len(users) != 1 or len(system_parts) > 1:
        return Eligibility(False, "multi_turn")
    prompt = normalize(users[0])
    if not prompt:
        return Eligibility(False, "empty_prompt")
    system_hash = sha256_hex(normalize(system_parts[0]) if system_parts else "")[:32]
    return Eligibility(True, "ok", system_hash=system_hash, prompt=prompt)


def l1_key(tenant_id: str, model: str, e: Eligibility) -> str:
    return "c1:" + sha256_hex(f"{tenant_id}|{model}|{e.system_hash}|{e.prompt}")

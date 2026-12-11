"""One-way PII masking.

Applied to message content before the cache key is built and before anything goes
upstream. Matches are replaced with a type tag ([EMAIL], [PHONE], ...). There is no
restore vault, so there is no store of raw secrets that could leak. Matched text is
never logged; only counts per type go to metrics.

Patterns are compiled once at import. Order matters: API keys first (they contain
digit runs), then emails, cards (Luhn-checked), PAN, phone numbers.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from typing import Any


def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


_API_KEY = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"sk-(?:proj-|ant-)?[A-Za-z0-9_\-]{20,}"  # OpenAI / Anthropic style
    r"|gsk_[A-Za-z0-9]{20,}"  # Groq
    r"|AIza[0-9A-Za-z_\-]{35}"  # Google
    r"|AKIA[0-9A-Z]{16}"  # AWS access key id
    r"|ak_live_[A-Za-z0-9]{32}"  # our own keys
    r")"
)
_EMAIL = re.compile(
    r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
)
# 13-19 digits, optionally grouped by single spaces or dashes
_CARD = re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])")
_PAN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{5}[0-9]{4}[A-Z](?![A-Za-z0-9])")
# Indian mobile numbers: optional +91, then 10 digits starting 6-9
_PHONE = re.compile(r"(?<![\d+])(?:\+91[-\s]?)?[6-9]\d{9}(?!\d)")


def _is_card(m: re.Match[str]) -> bool:
    digits = re.sub(r"[ -]", "", m.group(0))
    return 13 <= len(digits) <= 19 and luhn_ok(digits)


# (kind, pattern, tag, extra check). The check lets a regex match be rejected,
# e.g. digit runs that fail the Luhn check are not cards.
_RULES: list[tuple[str, re.Pattern[str], str, Callable[[re.Match[str]], bool] | None]] = [
    ("api_key", _API_KEY, "[API_KEY]", None),
    ("email", _EMAIL, "[EMAIL]", None),
    ("card", _CARD, "[CARD]", _is_card),
    ("pan", _PAN, "[PAN]", None),
    ("phone", _PHONE, "[PHONE]", None),
]


def _apply(
    text: str,
    pattern: re.Pattern[str],
    tag: str,
    check: Callable[[re.Match[str]], bool] | None,
) -> tuple[str, int]:
    hits = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal hits
        if check is not None and not check(m):
            return m.group(0)
        hits += 1
        return tag

    out = pattern.sub(repl, text)
    return out, hits


def mask_text(text: str, counts: Counter[str] | None = None) -> str:
    for kind, pattern, tag, check in _RULES:
        text, hits = _apply(text, pattern, tag, check)
        if counts is not None and hits:
            counts[kind] += hits
    return text


def mask_messages(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], Counter[str]]:
    """Returns masked copies of the messages (inputs untouched) and counts by type."""
    counts: Counter[str] = Counter()
    out: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            out.append({**msg, "content": mask_text(content, counts)})
        elif isinstance(content, list):
            parts = [
                {**p, "text": mask_text(p["text"], counts)}
                if isinstance(p, dict)
                and p.get("type") == "text"
                and isinstance(p.get("text"), str)
                else p
                for p in content
            ]
            out.append({**msg, "content": parts})
        else:
            out.append(msg)
    return out, counts

"""Semantic-hit re-check: near-miss pairs are rejected, paraphrases pass."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
from redis.asyncio import Redis

from aegis_gateway import metrics
from aegis_gateway.cache import HIT_SEMANTIC, MISS, CacheService
from aegis_gateway.cache.eligibility import Eligibility, normalize
from aegis_gateway.cache.l1_exact import CachedAnswer
from aegis_gateway.cache.l2_semantic import SemanticHit
from aegis_gateway.cache.recheck import HitVerifier, content_words
from conftest import test_settings

V = HitVerifier("test-key")


def reason(cached: str, query: str) -> str | None:
    return V.reject_reason(V.signature(normalize(cached)), V.signature(normalize(query)))


@pytest.mark.parametrize(
    ("cached", "query", "expected"),
    [
        (
            "How do I convert Celsius to Fahrenheit?",
            "How do I convert Fahrenheit to Celsius?",
            "reversal",
        ),
        (
            "Python: how to convert a string to an integer?",
            "Python: how to convert an integer to a string?",
            "reversal",
        ),
        (
            "How do I turn on two-factor authentication?",
            "How do I turn off two-factor authentication?",
            "antonym",
        ),
        (
            "How long should I boil an egg for a hard-boiled egg?",
            "How long should I boil an egg for a soft-boiled egg?",
            "antonym",
        ),
        ("How can I export my data?", "How can I import my data?", "antonym"),
        ("What does HTTP 404 mean?", "What does HTTP 403 mean?", "number"),
        ("How do I undo the last git commit?", "How do I undo the last git push?", "substitution"),
        ("What is the capital of France?", "What is the capital of Germany?", "substitution"),
        ("What is a mutex?", "What is a semaphore?", None),  # nothing shared: embedding decides
    ],
)
def test_near_misses_rejected(cached: str, query: str, expected: str | None) -> None:
    assert reason(cached, query) == expected


@pytest.mark.parametrize(
    ("cached", "query"),
    [
        ("What is the difference between TCP and UDP?", "How is UDP different from TCP?"),
        ("What is the difference between Redis and Memcached?", "Redis vs Memcached?"),
        ("What is the capital of France?", "France's capital city is what?"),
        ("What is machine learning?", "What does machine learning mean?"),
        ("What is your refund policy?", "What is your refund policy?"),
        ("Tell me the capital of France.", "What is the capital of France?"),
    ],
)
def test_paraphrases_pass(cached: str, query: str) -> None:
    assert reason(cached, query) is None


@pytest.mark.parametrize(
    ("cached", "query"),
    [
        (
            "How do I list running Docker containers?",
            "How can I see which Docker containers are running?",
        ),
        ("How do I cancel my subscription?", "What are the steps to end my subscription?"),
    ],
)
def test_one_word_paraphrases_are_safe_misses(cached: str, query: str) -> None:
    """The price of the substitution rule: a one-word synonym swap is a miss.
    That costs one upstream call, never a wrong answer."""
    assert reason(cached, query) == "substitution"


def test_entries_without_signature_never_hit() -> None:
    assert V.reject_reason([], V.signature("anything")) == "no_signature"


def test_signature_hides_words_and_depends_on_key() -> None:
    sig = V.signature(normalize("How do I reset my password?"))
    assert len(sig) == 2 and all("password" not in t and "reset" not in t for t in sig)
    assert HitVerifier("other-key").signature("reset password") != V.signature("reset password")
    assert V.signature("what is 404")[0].startswith("n:")  # numbers are marked, still hashed


def test_content_words() -> None:
    words, is_cmp = content_words("how do i list the running docker containers")
    assert words == ["list", "running", "docker", "container"] and not is_cmp
    assert content_words("redis vs memcached")[1]


class MemoryL2:
    """In-memory stand-in for L2SemanticCache (exact cosine, same interface)."""

    def __init__(self, threshold: float) -> None:
        self.threshold = threshold
        self.rows: list[tuple[np.ndarray, str, str, str, CachedAnswer, tuple[str, ...]]] = []

    async def candidates(
        self, vector: Any, tenant_id: str, model: str, system_hash: str, limit: int = 3
    ) -> list[SemanticHit]:
        scored = [
            (float(np.dot(vector, v)), i, a, sig)
            for i, (v, t, m, s, a, sig) in enumerate(self.rows)
            if (t, m, s) == (tenant_id, model, system_hash)
        ]
        scored.sort(key=lambda x: -x[0])
        return [
            SemanticHit(i, a, sim, sig)
            for sim, i, a, sig in scored[:limit]
            if sim >= self.threshold
        ]

    async def store(
        self,
        vector: Any,
        tenant_id: str,
        model: str,
        system_hash: str,
        prompt_hash: str,
        answer: CachedAnswer,
        signature: Any = (),
    ) -> None:
        self.rows.append((vector, tenant_id, model, system_hash, answer, tuple(signature)))


def elig(prompt: str) -> Eligibility:
    return Eligibility(True, "ok", system_hash="s0", prompt=normalize(prompt))


def rejections(reason: str) -> float:
    return metrics.CACHE_RECHECK_REJECTIONS.labels(reason)._value.get()


async def test_service_rejects_reversed_prompt(redis: Redis, fake_embedder: Any) -> None:
    # the fake embedder is bag-of-words, so a reversed prompt scores 1.0: the exact
    # failure the re-check exists for
    l2 = MemoryL2(threshold=0.8)
    svc = CacheService(redis, test_settings(semantic_cache_enabled=True), l2, fake_embedder)  # type: ignore[arg-type]
    stored = elig("How do I convert Celsius to Fahrenheit")
    miss = await svc.lookup("t", "m", stored)
    await svc.store("t", "m", miss, CachedAnswer("F = C * 9/5 + 32", 9, 8))
    assert l2.rows[0][5] and "celsius" not in str(l2.rows[0][5])  # signature, no words

    before = rejections("reversal")
    reversed_ = await svc.lookup("t", "m", elig("How do I convert Fahrenheit to Celsius"))
    assert reversed_.result == MISS
    assert rejections("reversal") == before + 1

    paraphrase = await svc.lookup("t", "m", elig("please how do I convert Celsius to Fahrenheit"))
    assert paraphrase.result == HIT_SEMANTIC
    assert paraphrase.answer is not None and paraphrase.answer.text == "F = C * 9/5 + 32"


async def test_service_serves_second_candidate_when_first_fails(
    redis: Redis, fake_embedder: Any
) -> None:
    l2 = MemoryL2(threshold=0.5)
    svc = CacheService(redis, test_settings(semantic_cache_enabled=True), l2, fake_embedder)  # type: ignore[arg-type]
    for prompt, text in [
        ("python convert string to integer", "int(s)"),
        ("python convert integer to string please", "str(n)"),
    ]:
        e = elig(prompt)
        await svc.store("t", "m", await svc.lookup("t", "m", e), CachedAnswer(text, 1, 1))
    # nearest is the reversed entry (identical bag of words); the re-check skips it and
    # serves the real match
    hit = await svc.lookup("t", "m", elig("python convert integer to string"))
    assert hit.result != MISS and hit.answer is not None and hit.answer.text == "str(n)"


async def test_recheck_can_be_disabled(redis: Redis, fake_embedder: Any) -> None:
    l2 = MemoryL2(threshold=0.8)
    s = test_settings(semantic_cache_enabled=True, cache_recheck_enabled=False)
    svc = CacheService(redis, s, l2, fake_embedder)  # type: ignore[arg-type]
    e = elig("convert celsius to fahrenheit")
    await svc.store("t", "m", await svc.lookup("t", "m", e), CachedAnswer("x", 1, 1))
    assert (
        await svc.lookup("t", "m", elig("convert fahrenheit to celsius"))
    ).result == HIT_SEMANTIC

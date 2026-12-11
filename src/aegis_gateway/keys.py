"""API key format, hashing and the key store (Postgres, plus an in-memory one for tests).

Key format: ``ak_live_`` + 32 random base62 characters (~190 bits of entropy).
Only the SHA-256 hex digest is stored. The plaintext is returned once, at creation.
A fast hash (not bcrypt) is fine here: the key is high-entropy random data, so
there is nothing to brute-force, and the hot path needs a cheap lookup.
"""

from __future__ import annotations

import hashlib
import secrets
import string
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any, Protocol

from aegis_common.usage_event import UsageEvent

KEY_PREFIX = "ak_live_"
KEY_RANDOM_LEN = 32
DISPLAY_PREFIX_LEN = 12  # "ak_live_" + 4 random chars, for display only
_ALPHABET = string.ascii_letters + string.digits


def generate_key() -> str:
    return KEY_PREFIX + "".join(secrets.choice(_ALPHABET) for _ in range(KEY_RANDOM_LEN))


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


def looks_like_key(value: str) -> bool:
    return (
        value.startswith(KEY_PREFIX)
        and len(value) == len(KEY_PREFIX) + KEY_RANDOM_LEN
        and all(c in _ALPHABET for c in value[len(KEY_PREFIX) :])
    )


@dataclass(frozen=True, slots=True)
class KeyInfo:
    id: str
    tenant_id: str
    name: str
    rpm_limit: int
    daily_token_budget: int
    allowed_models: tuple[str, ...] = ()
    is_active: bool = True

    def allows_model(self, *names: str) -> bool:
        return not self.allowed_models or any(n in self.allowed_models for n in names)

    def to_redis(self) -> dict[str, str]:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "name": self.name,
            "rpm_limit": str(self.rpm_limit),
            "daily_token_budget": str(self.daily_token_budget),
            "allowed_models": ",".join(self.allowed_models),
            "is_active": "1" if self.is_active else "0",
        }

    @classmethod
    def from_redis(cls, d: dict[str, str]) -> KeyInfo:
        models = d.get("allowed_models", "")
        return cls(
            id=d["id"],
            tenant_id=d["tenant_id"],
            name=d.get("name", ""),
            rpm_limit=int(d["rpm_limit"]),
            daily_token_budget=int(d["daily_token_budget"]),
            allowed_models=tuple(m for m in models.split(",") if m),
            is_active=d.get("is_active", "1") == "1",
        )


@dataclass(frozen=True, slots=True)
class NewKey:
    tenant_id: str
    name: str
    rpm_limit: int
    daily_token_budget: int
    allowed_models: tuple[str, ...] = ()


class KeyStore(Protocol):
    async def get_by_hash(self, key_hash: str) -> KeyInfo | None: ...

    async def create(self, new: NewKey) -> tuple[KeyInfo, str]:
        """Returns (info, plaintext key). The plaintext is never stored."""
        ...

    async def revoke(self, key_id: str) -> str | None:
        """Deactivates the key. Returns its hash (to purge caches) or None if not found."""
        ...

    async def usage(self, key_id: str, start: date, end: date) -> dict[str, Any]: ...

    async def list_keys(self, include_revoked: bool) -> list[dict[str, Any]]:
        """Key metadata for the dashboard. Never the hash, never the plaintext."""
        ...

    async def usage_summary(self, start: date, end: date) -> dict[str, Any]:
        """All keys: per day, per provider, top keys."""
        ...


LIST_KEYS_SQL = """
SELECT id::text, tenant_id, name, key_prefix, rpm_limit, daily_token_budget,
       allowed_models, is_active, created_at, revoked_at
FROM api_keys
WHERE is_active OR $1
ORDER BY created_at DESC
LIMIT 1000
"""

_RANGE = "created_at >= $1::date AND created_at < $2::date + 1"

SUMMARY_DAYS_SQL = f"""
SELECT date_trunc('day', created_at)::date AS day,
       count(*) AS requests,
       coalesce(sum(prompt_tokens), 0) AS prompt_tokens,
       coalesce(sum(completion_tokens), 0) AS completion_tokens,
       count(*) FILTER (WHERE cache_result LIKE 'HIT%') AS cache_hits,
       count(*) FILTER (WHERE status_code >= 400) AS errors
FROM usage_records WHERE {_RANGE}
GROUP BY 1 ORDER BY 1
"""

SUMMARY_PROVIDERS_SQL = f"""
SELECT provider,
       count(*) AS requests,
       count(*) FILTER (WHERE status_code >= 400) AS errors,
       coalesce(sum(failover_count), 0) AS failovers,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY ttft_ms) AS p95_ttft_ms
FROM usage_records WHERE {_RANGE}
GROUP BY 1 ORDER BY 2 DESC
"""

SUMMARY_TOP_KEYS_SQL = f"""
SELECT key_id::text, count(*) AS requests,
       coalesce(sum(prompt_tokens + completion_tokens), 0) AS tokens
FROM usage_records WHERE {_RANGE}
GROUP BY 1 ORDER BY 3 DESC, 2 DESC
LIMIT 10
"""


def _p95(values: list[int]) -> float | None:
    """Same definition as Postgres percentile_cont(0.95) (linear interpolation)."""
    if not values:
        return None
    s = sorted(values)
    pos = 0.95 * (len(s) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _in_range(created: datetime, start: date, end: date) -> bool:
    return start <= created.astimezone(UTC).date() <= end


def _valid_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


class PostgresKeyStore:
    def __init__(self, pool: Any) -> None:  # asyncpg.Pool (untyped library)
        self._pool = pool

    async def get_by_hash(self, key_hash: str) -> KeyInfo | None:
        row = await self._pool.fetchrow(
            """SELECT id::text, tenant_id, name, rpm_limit, daily_token_budget,
                      allowed_models, is_active
               FROM api_keys WHERE key_hash = $1""",
            key_hash,
        )
        if row is None:
            return None
        return KeyInfo(
            id=row["id"],
            tenant_id=row["tenant_id"],
            name=row["name"],
            rpm_limit=row["rpm_limit"],
            daily_token_budget=row["daily_token_budget"],
            allowed_models=tuple(row["allowed_models"] or ()),
            is_active=row["is_active"],
        )

    async def create(self, new: NewKey) -> tuple[KeyInfo, str]:
        plaintext = generate_key()
        key_id = await self._pool.fetchval(
            """INSERT INTO api_keys (tenant_id, name, key_hash, key_prefix, rpm_limit,
                                     daily_token_budget, allowed_models)
               VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id::text""",
            new.tenant_id,
            new.name,
            hash_key(plaintext),
            plaintext[:DISPLAY_PREFIX_LEN],
            new.rpm_limit,
            new.daily_token_budget,
            list(new.allowed_models),
        )
        info = KeyInfo(
            id=key_id,
            tenant_id=new.tenant_id,
            name=new.name,
            rpm_limit=new.rpm_limit,
            daily_token_budget=new.daily_token_budget,
            allowed_models=new.allowed_models,
        )
        return info, plaintext

    async def revoke(self, key_id: str) -> str | None:
        if not _valid_uuid(key_id):
            return None
        result: str | None = await self._pool.fetchval(
            """UPDATE api_keys SET is_active = false, revoked_at = now()
               WHERE id = $1::uuid AND is_active RETURNING key_hash""",
            key_id,
        )
        return result

    async def usage(self, key_id: str, start: date, end: date) -> dict[str, Any]:
        if not _valid_uuid(key_id):
            return {"days": []}
        rows = await self._pool.fetch(
            """SELECT date_trunc('day', created_at)::date AS day,
                      count(*) AS requests,
                      coalesce(sum(prompt_tokens), 0) AS prompt_tokens,
                      coalesce(sum(completion_tokens), 0) AS completion_tokens,
                      count(*) FILTER (WHERE cache_result LIKE 'HIT%') AS cache_hits,
                      count(*) FILTER (WHERE status_code >= 400) AS errors,
                      percentile_cont(0.95) WITHIN GROUP (ORDER BY total_ms) AS p95_ms
               FROM usage_records
               WHERE key_id = $1::uuid AND created_at >= $2::date
                 AND created_at < $3::date + 1
               GROUP BY 1 ORDER BY 1""",
            key_id,
            start,
            end,
        )
        return {"days": [dict(r) for r in rows]}

    async def list_keys(self, include_revoked: bool) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(LIST_KEYS_SQL, include_revoked)
        return [{**dict(r), "allowed_models": list(r["allowed_models"] or ())} for r in rows]

    async def usage_summary(self, start: date, end: date) -> dict[str, Any]:
        async with self._pool.acquire() as conn:
            days = await conn.fetch(SUMMARY_DAYS_SQL, start, end)
            providers = await conn.fetch(SUMMARY_PROVIDERS_SQL, start, end)
            top = await conn.fetch(SUMMARY_TOP_KEYS_SQL, start, end)
        return {
            "days": [dict(r) for r in days],
            "providers": [dict(r) for r in providers],
            "top_keys": [dict(r) for r in top],
        }


@dataclass
class InMemoryKeyStore:
    """Dev/test store. Same behavior as PostgresKeyStore, no persistence.

    ``record()`` stands in for the usage worker, so the dev stack and tests can show
    usage without Postgres.
    """

    _by_hash: dict[str, KeyInfo] = field(default_factory=dict)
    _hash_by_id: dict[str, str] = field(default_factory=dict)
    _meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    records: list[UsageEvent] = field(default_factory=list)

    def record(self, event: UsageEvent) -> None:
        if all(r.request_id != event.request_id for r in self.records[-1000:]):
            self.records.append(event)

    def _rows(self, start: date, end: date, key_id: str | None = None) -> list[UsageEvent]:
        return [
            r
            for r in self.records
            if _in_range(r.created_at, start, end) and (key_id is None or r.key_id == key_id)
        ]

    @staticmethod
    def _by_day(rows: list[UsageEvent], with_p95: bool) -> list[dict[str, Any]]:
        days: dict[date, list[UsageEvent]] = {}
        for r in rows:
            days.setdefault(r.created_at.astimezone(UTC).date(), []).append(r)
        out = []
        for day in sorted(days):
            rs = days[day]
            d: dict[str, Any] = {
                "day": day,
                "requests": len(rs),
                "prompt_tokens": sum(r.prompt_tokens for r in rs),
                "completion_tokens": sum(r.completion_tokens for r in rs),
                "cache_hits": sum(r.cache_result.startswith("HIT") for r in rs),
                "errors": sum(r.status_code >= 400 for r in rs),
            }
            if with_p95:
                d["p95_ms"] = _p95([r.total_ms for r in rs])
            out.append(d)
        return out

    async def get_by_hash(self, key_hash: str) -> KeyInfo | None:
        return self._by_hash.get(key_hash)

    async def create(self, new: NewKey) -> tuple[KeyInfo, str]:
        plaintext = generate_key()
        info = KeyInfo(
            id=str(uuid.uuid4()),
            tenant_id=new.tenant_id,
            name=new.name,
            rpm_limit=new.rpm_limit,
            daily_token_budget=new.daily_token_budget,
            allowed_models=new.allowed_models,
        )
        h = hash_key(plaintext)
        self._by_hash[h] = info
        self._hash_by_id[info.id] = h
        self._meta[info.id] = {
            "key_prefix": plaintext[:DISPLAY_PREFIX_LEN],
            "created_at": datetime.now(UTC),
            "revoked_at": None,
        }
        return info, plaintext

    async def revoke(self, key_id: str) -> str | None:
        h = self._hash_by_id.get(key_id)
        if h is None or not self._by_hash[h].is_active:
            return None
        self._by_hash[h] = replace(self._by_hash[h], is_active=False)
        self._meta[key_id]["revoked_at"] = datetime.now(UTC)
        return h

    async def usage(self, key_id: str, start: date, end: date) -> dict[str, Any]:
        return {"days": self._by_day(self._rows(start, end, key_id), with_p95=True)}

    async def list_keys(self, include_revoked: bool) -> list[dict[str, Any]]:
        out = []
        for key_id, h in self._hash_by_id.items():
            info = self._by_hash[h]
            if not info.is_active and not include_revoked:
                continue
            out.append(
                {
                    "id": key_id,
                    "tenant_id": info.tenant_id,
                    "name": info.name,
                    "rpm_limit": info.rpm_limit,
                    "daily_token_budget": info.daily_token_budget,
                    "allowed_models": list(info.allowed_models),
                    "is_active": info.is_active,
                    **self._meta[key_id],
                }
            )
        return sorted(out, key=lambda k: k["created_at"], reverse=True)

    async def usage_summary(self, start: date, end: date) -> dict[str, Any]:
        rows = self._rows(start, end)
        by_provider: dict[str, list[UsageEvent]] = {}
        by_key: dict[str, list[UsageEvent]] = {}
        for r in rows:
            by_provider.setdefault(r.provider, []).append(r)
            by_key.setdefault(r.key_id, []).append(r)
        providers: list[dict[str, Any]] = [
            {
                "provider": p,
                "requests": len(rs),
                "errors": sum(r.status_code >= 400 for r in rs),
                "failovers": sum(r.failover_count for r in rs),
                "p95_ttft_ms": _p95([r.ttft_ms for r in rs if r.ttft_ms is not None]),
            }
            for p, rs in by_provider.items()
        ]
        top: list[dict[str, Any]] = [
            {
                "key_id": k,
                "requests": len(rs),
                "tokens": sum(r.prompt_tokens + r.completion_tokens for r in rs),
            }
            for k, rs in by_key.items()
        ]
        return {
            "days": self._by_day(rows, with_p95=False),
            "providers": sorted(providers, key=lambda p: -p["requests"]),
            "top_keys": sorted(top, key=lambda k: (-k["tokens"], -k["requests"]))[:10],
        }


def utc_today() -> date:
    return datetime.now(UTC).date()

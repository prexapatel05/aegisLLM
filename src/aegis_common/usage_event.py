"""The usage event that travels gateway -> Redis Stream -> worker -> Postgres."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, Field

_BOOL_FIELDS = {"usage_estimated"}
_INT_FIELDS = {
    "status_code",
    "ttft_ms",
    "total_ms",
    "overhead_ms",
    "prompt_tokens",
    "completion_tokens",
    "failover_count",
    "pii_masked",
}


class UsageEvent(BaseModel):
    request_id: str
    key_id: str
    tenant_id: str
    provider: str
    model_alias: str
    cache_result: str
    status_code: int
    ttft_ms: int | None = None
    total_ms: int
    overhead_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usage_estimated: bool = False
    failover_count: int = 0
    pii_masked: int = 0
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def to_stream_fields(self) -> dict[str, str]:
        """Flat string map for XADD. None is encoded as an empty string."""
        out: dict[str, str] = {}
        for name, value in self.model_dump().items():
            if value is None:
                out[name] = ""
            elif isinstance(value, bool):
                out[name] = "1" if value else "0"
            elif isinstance(value, datetime):
                out[name] = value.isoformat()
            else:
                out[name] = str(value)
        return out

    @classmethod
    def from_stream_fields(cls, fields: dict[str, str]) -> UsageEvent:
        data: dict[str, object] = {}
        for name, raw in fields.items():
            if name in _BOOL_FIELDS:
                data[name] = raw == "1"
            elif name in _INT_FIELDS:
                data[name] = None if raw == "" else int(raw)
            else:
                data[name] = raw
        return cls.model_validate(data)

    def as_row(self) -> tuple[object, ...]:
        """Row in the column order of USAGE_INSERT_SQL."""
        return (
            self.request_id,
            self.key_id,
            self.tenant_id,
            self.provider,
            self.model_alias,
            self.cache_result,
            self.status_code,
            self.ttft_ms,
            self.total_ms,
            self.overhead_ms,
            self.prompt_tokens,
            self.completion_tokens,
            self.usage_estimated,
            self.failover_count,
            self.pii_masked,
            self.created_at,
        )


USAGE_INSERT_SQL = """
INSERT INTO usage_records (
    request_id, key_id, tenant_id, provider, model_alias, cache_result, status_code,
    ttft_ms, total_ms, overhead_ms, prompt_tokens, completion_tokens, usage_estimated,
    failover_count, pii_masked, created_at
) VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16)
ON CONFLICT (request_id) DO NOTHING
"""

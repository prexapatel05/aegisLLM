"""Initial schema: api_keys, cache_entries (pgvector), usage_records.

Revision ID: 0001
Revises:
Create Date: 2026-12-21
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.execute("""
    CREATE TABLE api_keys (
        id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id           text NOT NULL,
        name                text NOT NULL DEFAULT '',
        key_hash            char(64) NOT NULL UNIQUE,
        key_prefix          text NOT NULL,           -- display only
        rpm_limit           integer NOT NULL CHECK (rpm_limit > 0),
        daily_token_budget  bigint NOT NULL CHECK (daily_token_budget > 0),
        allowed_models      text[] NOT NULL DEFAULT '{}',
        is_active           boolean NOT NULL DEFAULT true,
        created_at          timestamptz NOT NULL DEFAULT now(),
        revoked_at          timestamptz
    )
    """)
    op.execute("CREATE INDEX api_keys_tenant ON api_keys (tenant_id)")

    op.execute("""
    CREATE TABLE cache_entries (
        id                 bigserial PRIMARY KEY,
        tenant_id          text NOT NULL,
        model              text NOT NULL,
        system_hash        text NOT NULL,
        prompt_hash        text NOT NULL,             -- the raw prompt is never stored
        embedding          vector(384) NOT NULL,
        response_text      text NOT NULL,
        prompt_tokens      integer NOT NULL DEFAULT 0,
        completion_tokens  integer NOT NULL DEFAULT 0,
        hit_count          integer NOT NULL DEFAULT 0,
        created_at         timestamptz NOT NULL DEFAULT now(),
        expires_at         timestamptz NOT NULL
    )
    """)
    op.execute("""
    CREATE INDEX cache_entries_embedding_hnsw
        ON cache_entries USING hnsw (embedding vector_cosine_ops)
    """)
    op.execute("CREATE INDEX cache_entries_scope ON cache_entries (tenant_id, model, system_hash)")
    op.execute("""
    CREATE UNIQUE INDEX cache_entries_prompt
        ON cache_entries (tenant_id, model, system_hash, prompt_hash)
    """)
    op.execute("CREATE INDEX cache_entries_expires ON cache_entries (expires_at)")

    op.execute("""
    CREATE TABLE usage_records (
        request_id         text PRIMARY KEY,          -- makes redelivered events no-ops
        key_id             uuid NOT NULL,
        tenant_id          text NOT NULL,
        provider           text NOT NULL,
        model_alias        text NOT NULL,
        cache_result       text NOT NULL,
        status_code        integer NOT NULL,
        ttft_ms            integer,
        total_ms           integer NOT NULL,
        overhead_ms        integer NOT NULL,
        prompt_tokens      integer NOT NULL DEFAULT 0,
        completion_tokens  integer NOT NULL DEFAULT 0,
        usage_estimated    boolean NOT NULL DEFAULT false,
        failover_count     integer NOT NULL DEFAULT 0,
        pii_masked         integer NOT NULL DEFAULT 0,
        created_at         timestamptz NOT NULL DEFAULT now()
    )
    """)
    op.execute("CREATE INDEX usage_records_key_time ON usage_records (key_id, created_at)")
    op.execute("CREATE INDEX usage_records_time ON usage_records (created_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS usage_records")
    op.execute("DROP TABLE IF EXISTS cache_entries")
    op.execute("DROP TABLE IF EXISTS api_keys")

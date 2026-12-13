"""Add cache_entries.prompt_sig for the semantic-hit re-check.

The signature is the prompt's content words, each replaced by a keyed HMAC, in
order. It lets the gateway reject near-miss hits (reversed or swapped words)
without storing the prompt text. Entries without a signature are never served
as semantic hits.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-21
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE cache_entries ADD COLUMN prompt_sig text[] NOT NULL DEFAULT '{}'")


def downgrade() -> None:
    op.execute("ALTER TABLE cache_entries DROP COLUMN prompt_sig")

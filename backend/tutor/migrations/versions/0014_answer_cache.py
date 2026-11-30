"""answer_cache: qa-mode answers kept for repeat questions (D12, plan decision B2)

A dimensionless `vector` column plus the embedder's name, like `learner_facts`; lookups are scoped by roadmap, mode
and embedder. No question text is kept (D3): only `question_digest`, the sha256 hex of the normalized, redacted
question. Rows go with their roadmap.

Revision ID: 0014
Revises: 0013
"""
import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "answer_cache",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("roadmap_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("roadmaps.id", ondelete="CASCADE"), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("question_digest", sa.Text(), nullable=False),
        sa.Column("embedding", Vector(), nullable=False),
        sa.Column("embedder", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("sources", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_answer_cache_scope", "answer_cache", ["roadmap_id", "mode", "embedder"])


def downgrade() -> None:
    op.drop_table("answer_cache")

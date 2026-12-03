"""ingest_events: the live ingestion feed, one short plain-words line per step (live demo, plan 1)

Append-only; a line shows only what the ingestion report would show (URLs, titles, counts, outcomes, reasons).
Rows go with their roadmap.

Revision ID: 0015
Revises: 0014
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ingest_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("roadmap_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("roadmaps.id", ondelete="CASCADE"), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("level", sa.Text(), nullable=False, server_default="info"),
    )
    op.create_index("ix_ingest_events_roadmap_id_id", "ingest_events", ["roadmap_id", "id"])


def downgrade() -> None:
    op.drop_table("ingest_events")

"""demo_state: the one row of a live demo (clock, ticket and pass hashes, spend; live demo, plan 2)

At most one row (`id = 1`). Only SHA-256 hashes of the ticket and the pass are stored.

Revision ID: 0016
Revises: 0015
"""
import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "demo_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("budget_usd", sa.Numeric(8, 4), nullable=False),
        sa.Column("spent_usd", sa.Numeric(10, 6), nullable=False, server_default="0"),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("signin_deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("redeemed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ticket_sha256", sa.Text(), nullable=False),
        sa.Column("pass_sha256", sa.Text(), nullable=True),
        sa.Column("seed_slug", sa.Text(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_demo_state_single_row"),
    )


def downgrade() -> None:
    op.drop_table("demo_state")

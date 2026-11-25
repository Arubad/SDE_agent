"""study time and time zone; what each tutor session covered

`study_settings.study_time` and `timezone` place the calendar export's events. `tutor_sessions.skills` and
`mastery_changes` keep what a session covered once its checkpoint thread is gone (the notes export reads them).
Sessions curated earlier have `[]` for both.

Revision ID: 0011
Revises: 0010
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("study_settings", sa.Column("study_time", sa.Text(), nullable=False, server_default="19:00"))
    op.add_column("study_settings", sa.Column("timezone", sa.Text(), nullable=False, server_default="UTC"))
    for name in ("skills", "mastery_changes"):
        op.add_column("tutor_sessions", sa.Column(name, postgresql.JSONB(), nullable=False, server_default="[]"))


def downgrade() -> None:
    for name in ("mastery_changes", "skills"):
        op.drop_column("tutor_sessions", name)
    op.drop_column("study_settings", "timezone")
    op.drop_column("study_settings", "study_time")

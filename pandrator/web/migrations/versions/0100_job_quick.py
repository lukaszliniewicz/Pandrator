"""Mark short jobs so that they need not wait behind long ones.

``jobs.quick`` is false for every existing job: queued work keeps its order.
Adding a column with a constant default does not rewrite the table. The upgrade
is restart-safe: an existing column is accepted as done.

Revision ID: 0100_job_quick
Revises: 0099_speech_plan_status_indexes
"""

import sqlalchemy as sa
from alembic import op

revision = "0100_job_quick"
down_revision = "0099_speech_plan_status_indexes"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    return "quick" in {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns("jobs")
    }


def upgrade() -> None:
    if not _has_column():
        op.add_column(
            "jobs",
            sa.Column("quick", sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    if _has_column():
        op.drop_column("jobs", "quick")

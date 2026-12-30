"""Keep the size of each file in the index of a project's files.

The projects page says how much space each project takes. The size stands after the long
metadata in a row, so adding the sizes up read the whole table: 9 to 58 seconds for 81,000
files. Building the index again reads the table once. The upgrade is restart-safe.

Revision ID: 0103_artifact_sizes
Revises: 0102_packed_values
"""

import sqlalchemy as sa
from alembic import op

revision = "0103_artifact_sizes"
down_revision = "0102_packed_values"
branch_labels = None
depends_on = None

NAME = "idx_artifacts_session_created_roots"
COLUMNS: list[str | sa.TextClause] = [
    "session_id",
    sa.text("created_at DESC"),
    sa.text("id DESC"),
    "workspace_id",
    "project_id",
    "state",
    "role",
    "kind",
]


def _replace(*more: str) -> None:
    held = {
        index["name"]: index["column_names"]
        for index in sa.inspect(op.get_bind()).get_indexes("artifacts")
    }
    wanted = len(COLUMNS) + len(more)
    if len(held.get(NAME, ())) == wanted:
        return
    if NAME in held:
        op.drop_index(NAME, table_name="artifacts")
    op.create_index(NAME, "artifacts", [*COLUMNS, *more])


def upgrade() -> None:
    _replace("size_bytes")


def downgrade() -> None:
    _replace()

"""Index artifacts in creation order together with their ownership roots.

The artifact list shows the newest artifacts the reader may see, optionally
within one session or of one kind. Visibility reads each artifact's
workspace, project and session, and those columns, like the creation time,
are stored after the metadata JSON in every row, so the table answers them
only by walking the row's overflow pages. These indexes hold them in creation
order, overall, per session and per kind, so a page of the list reads index
entries until it has its rows and then loads only those rows. Building each
reads the artifacts table once. The upgrade is restart-safe: an existing
index is accepted as done. Downgrade drops the indexes.

Revision ID: 0098_artifact_list_indexes
Revises: 0097_translation_branch_holds
"""

import sqlalchemy as sa
from alembic import op

revision = "0098_artifact_list_indexes"
down_revision = "0097_translation_branch_holds"
branch_labels = None
depends_on = None

INDEXES: tuple[tuple[str, list[str | sa.TextClause]], ...] = (
    (
        "idx_artifacts_created_roots",
        [
            sa.text("created_at DESC"),
            sa.text("id DESC"),
            "workspace_id",
            "project_id",
            "session_id",
            "state",
            "role",
            "kind",
        ],
    ),
    (
        "idx_artifacts_session_created_roots",
        [
            "session_id",
            sa.text("created_at DESC"),
            sa.text("id DESC"),
            "workspace_id",
            "project_id",
            "state",
            "role",
            "kind",
        ],
    ),
    (
        "idx_artifacts_kind_created_roots",
        [
            "kind",
            sa.text("created_at DESC"),
            sa.text("id DESC"),
            "workspace_id",
            "project_id",
            "session_id",
            "state",
            "role",
        ],
    ),
)


def upgrade() -> None:
    existing = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("artifacts")}
    for name, columns in INDEXES:
        if name not in existing:
            op.create_index(name, "artifacts", columns)


def downgrade() -> None:
    existing = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("artifacts")}
    for name, _columns in reversed(INDEXES):
        if name in existing:
            op.drop_index(name, table_name="artifacts")

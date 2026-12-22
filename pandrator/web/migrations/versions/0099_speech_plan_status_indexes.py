"""Index the columns the speech plan status reads behind large JSON.

The status totals a plan's history from six fields of ``operation_json`` in
every revision of the plan, and asks whether the session has an active job or
generation run. Those columns are stored after settings and payload JSON, so
SQLite walks each row's overflow pages to reach them. These indexes hold them:
``idx_generation_plan_revisions_history`` on the plan, the revision order and
the six JSON expressions, which the query must spell exactly as here, and
``idx_jobs_session_status_id`` and ``idx_generation_runs_session_status_id``
on the session, status and id. The upgrade is restart-safe: an existing index
is accepted as done. Downgrade drops the indexes.

Revision ID: 0099_speech_plan_status_indexes
Revises: 0098_artifact_list_indexes
"""

import sqlalchemy as sa
from alembic import op

revision = "0099_speech_plan_status_indexes"
down_revision = "0098_artifact_list_indexes"
branch_labels = None
depends_on = None

HISTORY_INDEX = "idx_generation_plan_revisions_history"
JOBS_INDEX = "idx_jobs_session_status_id"
RUNS_INDEX = "idx_generation_runs_session_status_id"

HISTORY_PATHS = (
    "$.reason",
    "$.source_generation_run_id",
    "$.repair_status",
    "$.repair_reason",
    "$.source_block_ordinal",
    "$.repair_batch_snapshot",
)

INDEXES: tuple[tuple[str, str, list[str | sa.TextClause]], ...] = (
    (
        HISTORY_INDEX,
        "generation_plan_revisions",
        [
            "plan_id",
            "revision_number",
            "id",
            "parent_revision_id",
            *[
                sa.text(f"json_extract(operation_json, '{path}')")
                for path in HISTORY_PATHS
            ],
        ],
    ),
    (
        JOBS_INDEX,
        "jobs",
        ["session_id", "status", "id"],
    ),
    (
        RUNS_INDEX,
        "generation_runs",
        ["session_id", "status", "id"],
    ),
)


def _exists(name: str) -> bool:
    return (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'index' AND name = :name"
            ),
            {"name": name},
        )
        .first()
        is not None
    )


def upgrade() -> None:
    for name, table, columns in INDEXES:
        if not _exists(name):
            op.create_index(name, table, columns)


def downgrade() -> None:
    for name, table, _columns in reversed(INDEXES):
        if _exists(name):
            op.drop_index(name, table_name=table)

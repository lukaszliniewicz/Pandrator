"""Index the columns a deletion follows, and drop three indexes kept twice.

Deleting a passage removes its rows from ``generation_run_takes`` and
``performance_plan_entries``, and deleting a file clears the columns of
``output_assemblies`` and ``agent_runs`` that name it. None of these columns had
an index, so SQLite read each table from end to end for every passage and file
of a deleted project, while nobody else could save.

Two tables for sounds carry a plain index on the columns of a unique
constraint, and a database made since 0010 has the unique index of that
migration beside the constraint of the same name. Those go. Where 0010 added the
column to an older database, its index is the only one, and stays. The upgrade
is restart-safe: what exists or is gone is accepted as done.

Revision ID: 0101_deletion_indexes
Revises: 0100_job_quick
"""

import sqlalchemy as sa
from alembic import op

revision = "0101_deletion_indexes"
down_revision = "0100_job_quick"
branch_labels = None
depends_on = None

ADDED = (
    ("ix_generation_run_takes_block_id", "generation_run_takes", "block_id"),
    ("ix_performance_plan_entries_block_id", "performance_plan_entries", "block_id"),
    ("ix_output_assemblies_artifact_id", "output_assemblies", "artifact_id"),
    ("ix_agent_runs_source_artifact_id", "agent_runs", "source_artifact_id"),
    ("ix_agent_runs_result_artifact_id", "agent_runs", "result_artifact_id"),
)
DOUBLE = (
    ("ix_project_sound_plans_session_revision", "project_sound_plans", ["session_id", "revision"]),
    ("ix_project_sound_cues_plan_logical", "project_sound_cues", ["plan_id", "logical_id"]),
)
RUN_ORDER = "uq_generation_run_sequence"


def _exists(name: str) -> bool:
    found = op.get_bind().execute(
        sa.text("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = :name"),
        {"name": name},
    )
    return found.first() is not None


def _runs_have_the_constraint() -> bool:
    constraints = sa.inspect(op.get_bind()).get_unique_constraints("generation_runs")
    return any(item["column_names"] == ["session_id", "sequence_number"] for item in constraints)


def upgrade() -> None:
    for name, table, column in ADDED:
        if not _exists(name):
            op.create_index(name, table, [column])
    for name, table, _columns in DOUBLE:
        if _exists(name):
            op.drop_index(name, table_name=table)
    if _exists(RUN_ORDER) and _runs_have_the_constraint():
        op.drop_index(RUN_ORDER, table_name="generation_runs")


def downgrade() -> None:
    if not _exists(RUN_ORDER):
        op.create_index(
            RUN_ORDER, "generation_runs", ["session_id", "sequence_number"], unique=True
        )
    for name, table, columns in DOUBLE:
        if not _exists(name):
            op.create_index(name, table, columns)
    for name, table, _column in reversed(ADDED):
        if _exists(name):
            op.drop_index(name, table_name=table)

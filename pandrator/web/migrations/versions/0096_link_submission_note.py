"""Store a rejection note and key link submissions by link and request key.

A rejected link submission can now carry a short note for the reviewer, and
submission idempotency belongs to the link and the client-supplied request key
rather than to one visitor browser session. The upgrade adds the nullable
column and replaces the old per-session unique constraint when it is still
present, so an interrupted upgrade can be restarted.

Revision ID: 0096_link_submission_note
Revises: 0095_revision_attribution
"""

import sqlalchemy as sa
from alembic import op

revision = "0096_link_submission_note"
down_revision = "0095_revision_attribution"
branch_labels = None
depends_on = None

_TABLE = "project_link_submissions"
_REQUEST_UNIQUE = "uq_project_link_submissions_request"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if "rejection_note" not in columns:
        op.add_column(
            _TABLE,
            sa.Column("rejection_note", sa.String(length=2000), nullable=True),
        )
    inspector = sa.inspect(op.get_bind())
    unique = {
        tuple(constraint["column_names"]): constraint["name"]
        for constraint in inspector.get_unique_constraints(_TABLE)
    }
    if ("link_id", "request_key") in unique:
        return
    old_name = next(
        (
            name
            for columns, name in unique.items()
            if set(columns) == {"link_id", "browser_session_id", "request_key"}
        ),
        None,
    )
    bind = op.get_bind()
    duplicates = bind.execute(
        sa.text(
            "SELECT link_id, request_key FROM project_link_submissions "
            "GROUP BY link_id, request_key HAVING COUNT(*) > 1"
        )
    ).all()
    for link_id, request_key in duplicates:
        identifiers = (
            bind.execute(
                sa.text(
                    "SELECT id FROM project_link_submissions "
                    "WHERE link_id = :link_id AND request_key = :request_key "
                    "ORDER BY created_at, id"
                ),
                {"link_id": link_id, "request_key": request_key},
            )
            .scalars()
            .all()
        )
        for row_id in identifiers[1:]:
            bind.execute(
                sa.text(
                    "UPDATE project_link_submissions SET request_key = :replacement "
                    "WHERE id = :row_id"
                ),
                {
                    "replacement": f"{str(request_key)[:63]}:{row_id}",
                    "row_id": row_id,
                },
            )
    with op.batch_alter_table(_TABLE) as batch:
        if old_name is not None:
            batch.drop_constraint(old_name, type_="unique")
        batch.create_unique_constraint(
            _REQUEST_UNIQUE,
            ["link_id", "request_key"],
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    unique = {
        tuple(constraint["column_names"]): constraint["name"]
        for constraint in inspector.get_unique_constraints(_TABLE)
    }
    if ("link_id", "browser_session_id", "request_key") not in unique:
        with op.batch_alter_table(_TABLE) as batch:
            for columns, name in unique.items():
                if set(columns) == {"link_id", "request_key"} and name is not None:
                    batch.drop_constraint(name, type_="unique")
            batch.create_unique_constraint(
                _REQUEST_UNIQUE,
                ["link_id", "browser_session_id", "request_key"],
            )
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if "rejection_note" in columns:
        op.drop_column(_TABLE, "rejection_note")

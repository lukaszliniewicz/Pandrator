"""Store Attribution A on document revisions.

Every review-path subtitle revision records who made it (the actor from the
request principal, what a token asserted on whose behalf, and a note) in
``attribution_json``. Older revisions keep null and read back as unattributed.
The upgrade is restart-safe: an interrupted upgrade that already added the
column is accepted as done. Downgrade refuses a database that holds recorded
attribution, as that is the only record of who wrote those revisions.

Revision ID: 0095_revision_attribution
Revises: 0094_generation_run_takes
"""

import sqlalchemy as sa
from alembic import op

revision = "0095_revision_attribution"
down_revision = "0094_generation_run_takes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("document_revisions")}
    if "attribution_json" not in columns:
        op.add_column(
            "document_revisions",
            sa.Column("attribution_json", sa.JSON(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    recorded = bind.execute(
        sa.text("SELECT 1 FROM document_revisions WHERE attribution_json IS NOT NULL LIMIT 1")
    ).first()
    if recorded is not None:
        raise RuntimeError("Cannot discard recorded revision attribution.")
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("document_revisions")}
    if "attribution_json" in columns:
        op.drop_column("document_revisions", "attribution_json")

"""Let the revisions of an edited recording share their captions.

Moving a cut stored all captions with their words again, about 2 MB for two hours. A
revision that changes only the cuts now names the one that holds its captions. Older
revisions keep their own copy. The upgrade is restart-safe.

Revision ID: 0104_shared_cues
Revises: 0103_artifact_sizes
"""

import sqlalchemy as sa
from alembic import op

revision = "0104_shared_cues"
down_revision = "0103_artifact_sizes"
branch_labels = None
depends_on = None

TABLE = "media_edit_plan_revisions"
COLUMN = "cues_revision_id"
INDEX = f"ix_{TABLE}_{COLUMN}"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    if COLUMN not in _columns():
        op.execute(f"ALTER TABLE {TABLE} ADD COLUMN {COLUMN} VARCHAR(36) REFERENCES {TABLE} (id)")
    op.create_index(INDEX, TABLE, [COLUMN], if_not_exists=True)


def downgrade() -> None:
    if COLUMN not in _columns():
        return
    op.execute(
        f"UPDATE {TABLE} SET cues_json = (SELECT holder.cues_json FROM {TABLE} AS holder "
        f"WHERE holder.id = {TABLE}.{COLUMN}) WHERE {COLUMN} IS NOT NULL"
    )
    op.drop_index(INDEX, table_name=TABLE, if_exists=True)
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column(COLUMN)

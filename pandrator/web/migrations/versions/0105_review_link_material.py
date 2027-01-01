"""Let a link for reviewing a translation name the original text and the video it shows.

The person who makes the link decides about both. Links made before this show neither,
so their columns stay empty. The upgrade is restart-safe.

Revision ID: 0105_review_link_material
Revises: 0104_shared_cues
"""

import sqlalchemy as sa
from alembic import op

revision = "0105_review_link_material"
down_revision = "0104_shared_cues"
branch_labels = None
depends_on = None

TABLE = "project_links"
COLUMNS = ("original_artifact_id", "video_artifact_id")


def _held() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    held = _held()
    for name in COLUMNS:
        if name not in held:
            op.add_column(TABLE, sa.Column(name, sa.String(36), nullable=True))


def downgrade() -> None:
    held = _held()
    with op.batch_alter_table(TABLE) as batch:
        for name in COLUMNS:
            if name in held:
                batch.drop_column(name)

"""Keep a program that cannot read packed values out of the library.

Since this version the large values of eight JSON columns are written compressed
(``db/packed_json.py``). No table changes, and older rows are packed little by little
afterwards (``db/packing.py``). The revision is there so that an older program refuses the
library with its usual message, where it would otherwise take a packed value for data.

Revision ID: 0102_packed_values
Revises: 0101_deletion_indexes
"""

import json

import sqlalchemy as sa
from alembic import op

from pandrator.web.db.packed_json import PackedJSON

revision = "0102_packed_values"
down_revision = "0101_deletion_indexes"
branch_labels = None
depends_on = None

WHOLE = (
    ("dispatch_batches", "input_json"),
    ("generation_segments", "speech_block_provenance_json"),
    ("media_edit_plan_revisions", "cues_json"),
    ("workflow_execution_plans", "plan_json"),
)
NAMED = (
    ("artifacts", "metadata_json"),
    ("generation_plan_revisions", "settings_json"),
    ("generation_runs", "settings_snapshot_json"),
    ("jobs", "payload_json"),
)


def upgrade() -> None:
    pass


def downgrade() -> None:
    bind = op.get_bind()
    for columns, kind in ((WHOLE, PackedJSON(whole=True)), (NAMED, PackedJSON())):
        for table, column in columns:
            holding = sa.text(f"SELECT rowid FROM {table} WHERE instr({column}, '\"$packed\"')")
            for row in bind.execute(holding).scalars().all():
                packed = bind.scalar(
                    sa.text(f"SELECT {column} FROM {table} WHERE rowid = :row"), {"row": row}
                )
                plain = json.dumps(kind.process_result_value(json.loads(packed), bind.dialect))
                bind.execute(
                    sa.text(f"UPDATE {table} SET {column} = :plain WHERE rowid = :row"),
                    {"plain": plain, "row": row},
                )

"""Store the hash of each block's own content.

A revision's signature used to hash every field of every block it lists, which
costs a full read of the book on the hot path of the speaker plan. Each block
now carries the hash of its own content, and the upgrade fills it for the rows
written before the column existed.

The rows are read through a typed table construct rather than raw SQL text: a
boolean read raw is ``1``, and ``1`` does not hash as ``true``.

Revision ID: 0092_block_content_hash
Revises: 0091_block_parents
"""

import logging

import sqlalchemy as sa
from alembic import op

from pandrator.web.settings.settings_policy import stable_hash

revision = "0092_block_content_hash"
down_revision = "0091_block_parents"
branch_labels = None
depends_on = None

# The ten fields a block's content hash covers, spelled out here: a migration
# must not follow the application's tuple if that later changes.
_CONTENT_FIELDS = (
    "text",
    "optimized_text",
    "node_kind",
    "speaker",
    "language",
    "silence_after_ms",
    "source_segment_ids_json",
    "speech_block_provenance_json",
    "speech_plan_json",
    "paragraph_break_after",
)
_CHUNK = 1000
_REPORT_EVERY = 20_000

_log = logging.getLogger(__name__)


def _blocks() -> sa.TableClause:
    return sa.table(
        "generation_segments",
        sa.column("id", sa.String(length=36)),
        sa.column("content_hash", sa.String(length=64)),
        sa.column("text", sa.Text()),
        sa.column("optimized_text", sa.Text()),
        sa.column("node_kind", sa.String(length=40)),
        sa.column("speaker", sa.String(length=160)),
        sa.column("language", sa.String(length=40)),
        sa.column("silence_after_ms", sa.Integer()),
        sa.column("source_segment_ids_json", sa.JSON()),
        sa.column("speech_block_provenance_json", sa.JSON()),
        sa.column("speech_plan_json", sa.JSON()),
        sa.column("paragraph_break_after", sa.Boolean()),
    )


def _fill() -> int:
    """Give every block row the hash of its own content, in chunks."""

    blocks = _blocks()
    bind = op.get_bind()
    columns = [blocks.c[column] for column in _CONTENT_FIELDS]
    filled = 0
    reported = 0
    last = ""
    while True:
        # Paged by key: asking for "the next rows without a hash" would walk
        # past every row already filled, again for each chunk.
        rows = bind.execute(
            sa.select(blocks.c.id, *columns)
            .where(blocks.c.id > last)
            .order_by(blocks.c.id)
            .limit(_CHUNK)
        ).all()
        if not rows:
            break
        last = rows[-1][0]
        bind.execute(
            sa.update(blocks)
            .where(blocks.c.id == sa.bindparam("b_block_id"))
            .values(content_hash=sa.bindparam("b_content_hash")),
            [
                {
                    "b_block_id": values[0],
                    "b_content_hash": stable_hash(
                        dict(zip(_CONTENT_FIELDS, values[1:], strict=True))
                    ),
                }
                for values in (tuple(row) for row in rows)
            ],
        )
        filled += len(rows)
        if filled // _REPORT_EVERY > reported:
            reported = filled // _REPORT_EVERY
            _log.info("Filled the content hash of %d plan blocks.", filled)
    return filled


def upgrade() -> None:
    op.add_column(
        "generation_segments",
        sa.Column("content_hash", sa.String(length=64), nullable=True),
    )
    _fill()


def downgrade() -> None:
    op.drop_column("generation_segments", "content_hash")

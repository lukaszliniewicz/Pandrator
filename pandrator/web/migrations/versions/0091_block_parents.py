"""Record which blocks a block was made from.

A revision that lists a block other revisions also list writes its content
edits to a successor with its own ID. The successor names the block it was
made from, so lineage composes across revisions without a copy of every block.

Revision ID: 0091_block_parents
Revises: 0090_revision_block_lists
"""

import sqlalchemy as sa
from alembic import op

revision = "0091_block_parents"
down_revision = "0090_revision_block_lists"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "generation_block_parents",
        sa.Column("block_id", sa.String(length=36), nullable=False),
        sa.Column("parent_id", sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(
            ["block_id"], ["generation_segments.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["parent_id"], ["generation_segments.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("block_id", "parent_id"),
    )
    op.create_index(
        "ix_generation_block_parents_parent_id",
        "generation_block_parents",
        ["parent_id"],
    )


def downgrade() -> None:
    op.drop_table("generation_block_parents")

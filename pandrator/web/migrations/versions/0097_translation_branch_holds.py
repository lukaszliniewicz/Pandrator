"""Store live review holds on translation branches.

A hold belongs to a live review in this Pandrator instance: it is not part of
project copies and the copy state keeps its current version. The upgrade is
restart-safe: an interrupted upgrade that already created the table or index
is accepted as done. Downgrade drops the table and its rows.

Revision ID: 0097_translation_branch_holds
Revises: 0096_link_submission_note
"""

import sqlalchemy as sa
from alembic import op

revision = "0097_translation_branch_holds"
down_revision = "0096_link_submission_note"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("translation_branch_holds"):
        op.create_table(
            "translation_branch_holds",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("branch_id", sa.String(length=36), nullable=False),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("holder", sa.String(length=80), nullable=False),
            sa.Column("ref", sa.String(length=255), nullable=False),
            sa.Column("label", sa.String(length=120), nullable=False),
            sa.Column("request_key", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("attribution_json", sa.JSON(), nullable=False),
            sa.Column("overrides_json", sa.JSON(), nullable=False),
            sa.Column("release_note", sa.Text(), nullable=True),
            sa.Column("release_attribution_json", sa.JSON(), nullable=True),
            sa.ForeignKeyConstraint(
                ["branch_id"],
                ["translation_project_branches.id"],
                ondelete="CASCADE",
                name="fk_translation_branch_holds_branch_id_translation_project_branches",
            ),
            sa.UniqueConstraint(
                "branch_id",
                "request_key",
                name="uq_translation_branch_holds_branch_request_key",
            ),
        )
    indexes = sa.inspect(op.get_bind()).get_indexes("translation_branch_holds")
    if not any(index["name"] == "ix_translation_branch_holds_branch_id" for index in indexes):
        op.create_index(
            "ix_translation_branch_holds_branch_id",
            "translation_branch_holds",
            ["branch_id"],
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("translation_branch_holds"):
        indexes = inspector.get_indexes("translation_branch_holds")
        if any(index["name"] == "ix_translation_branch_holds_branch_id" for index in indexes):
            op.drop_index(
                "ix_translation_branch_holds_branch_id",
                table_name="translation_branch_holds",
            )
        op.drop_table("translation_branch_holds")

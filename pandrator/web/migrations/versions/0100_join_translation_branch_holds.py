"""Join the fork's 0099 with upstream's 0097_translation_branch_holds.

Both follow 0096_link_submission_note and both have shipped, so neither can be
renumbered. With two parents, a database from either line gets the migrations
it is missing.

Revision ID: 0100_join_translation_branch_holds
Revises: 0099_join_link_submission_note, 0097_translation_branch_holds
"""

revision = "0100_join_translation_branch_holds"
down_revision = ("0099_join_link_submission_note", "0097_translation_branch_holds")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Nothing to change: the two parents did the work."""


def downgrade() -> None:
    """Nothing to change: the two parents are undone on their own."""

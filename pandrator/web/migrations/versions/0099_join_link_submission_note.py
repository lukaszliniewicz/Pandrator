"""Join the fork's 0098 with upstream's 0096_link_submission_note.

Both follow 0095_revision_attribution and both have shipped, so neither can be
renumbered. With two parents, a database from either line gets the migrations
it is missing.

Revision ID: 0099_join_link_submission_note
Revises: 0098_join_revision_attribution, 0096_link_submission_note
"""

revision = "0099_join_link_submission_note"
down_revision = ("0098_join_revision_attribution", "0096_link_submission_note")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Nothing to change: the two parents did the work."""


def downgrade() -> None:
    """Nothing to change: the two parents are undone on their own."""

"""Join the fork's 0095 to 0097 with upstream's 0095_revision_attribution.

Both follow 0094 and both have shipped, so neither can be renumbered. With two
parents, a database from either line gets the migrations it is missing.

Revision ID: 0098_join_revision_attribution
Revises: 0097_recast_audio_version_segments, 0095_revision_attribution
"""

revision = "0098_join_revision_attribution"
down_revision = ("0097_recast_audio_version_segments", "0095_revision_attribution")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Nothing to change: the two parents did the work."""


def downgrade() -> None:
    """Nothing to change: the two parents are undone on their own."""

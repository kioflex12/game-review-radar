"""Refresh opinions produced before explicit authorship validation."""

from alembic import op

revision = "1f0f3a5b44c1"
down_revision = "6c2fd3a74900"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE enrichment
        SET status = 'queued', attempts = 0, available_at = now(), error = NULL
        WHERE kind = 'video' AND status = 'completed'
          AND result -> 'summary' ->> 'opinion_version' = '2'
        """
    )


def downgrade() -> None:
    pass

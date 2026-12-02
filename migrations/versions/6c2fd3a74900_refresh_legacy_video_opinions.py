"""Refresh video opinions generated before the evaluation-only format."""

from alembic import op

revision = "6c2fd3a74900"
down_revision = "69e1f177f8a7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE enrichment
        SET status = 'queued', attempts = 0, available_at = now(), error = NULL
        WHERE kind = 'video' AND status = 'completed'
          AND json_typeof(result -> 'summary') = 'object'
          AND (result -> 'summary' ->> 'opinion_version') IS DISTINCT FROM '2'
        """
    )


def downgrade() -> None:
    # Completed work remains valid when moving between application versions.
    pass

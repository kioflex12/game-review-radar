"""Replace opinions based on truncated transcripts with full-video analysis."""

from alembic import op

revision = "897ede348a15"
down_revision = "1f0f3a5b44c1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE enrichment
        SET status = CASE WHEN status IN ('completed', 'empty') THEN 'queued' ELSE status END,
            attempts = CASE WHEN status IN ('completed', 'empty') THEN 0 ELSE attempts END,
            available_at = CASE WHEN status IN ('completed', 'empty') THEN now() ELSE available_at END,
            result = CAST(CAST(result AS jsonb) - 'transcript_excerpt' - 'supadata_cues' AS json)
        WHERE kind = 'video' AND result ->> 'video_id' IS NOT NULL
          AND (result -> 'summary' ->> 'opinion_version') IS DISTINCT FROM '4'
          AND (status IN ('completed', 'empty') OR json_typeof(result -> 'supadata_cues') = 'array')
        """
    )


def downgrade() -> None:
    pass

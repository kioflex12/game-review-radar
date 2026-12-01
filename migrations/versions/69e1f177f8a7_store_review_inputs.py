"""Store review inputs fetched while collecting platform scores."""

import sqlalchemy as sa
from alembic import op

revision = "69e1f177f8a7"
down_revision = "48d26708ce64"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("enrichment", sa.Column("source_reviews", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("enrichment", "source_reviews")

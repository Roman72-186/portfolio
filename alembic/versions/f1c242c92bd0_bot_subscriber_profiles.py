"""Store the latest consented Telegram profile for each subscriber."""

import sqlalchemy as sa
from alembic import op

revision = "f1c242c92bd0"
down_revision = "edd3bc8cf789"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "bot_subscriber_profiles",
        sa.Column("uid", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("username", sa.String(64)),
        sa.Column("first_name", sa.String(128)),
        sa.Column("last_name", sa.String(128)),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("bot_subscriber_profiles")

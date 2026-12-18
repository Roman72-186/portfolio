"""Queue Telegram messages and retain delivery results."""

import sqlalchemy as sa
from alembic import op

revision = "f74c11d3b5a2"
down_revision = "f1c242c92bd0"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "bot_message_rules",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("step", sa.String(150), nullable=False),
        sa.Column("delay_minutes", sa.Integer(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("material", sa.String(40), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("actor_name", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("disabled_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "bot_message_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("uid", sa.BigInteger(), nullable=False),
        sa.Column("rule_id", sa.String(32), sa.ForeignKey("bot_message_rules.id")),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("material", sa.String(40), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("actor_name", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("claim", sa.String(32)),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("follow_until", sa.DateTime(timezone=True)),
        sa.Column("telegram_message_id", sa.BigInteger()),
        sa.Column("reason", sa.String(32)),
        sa.UniqueConstraint("rule_id", "uid", name="uq_bot_message_rule_recipient"),
    )
    op.create_index("ix_bot_message_jobs_due", "bot_message_jobs", ["status", "due_at"])
    op.create_index("ix_bot_message_jobs_recipient", "bot_message_jobs", ["uid", "created_at"])


def downgrade():
    op.drop_table("bot_message_jobs")
    op.drop_table("bot_message_rules")

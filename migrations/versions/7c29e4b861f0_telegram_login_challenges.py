"""single-use website login via Telegram bot

Revision ID: 7c29e4b861f0
Revises: a2b3c4d5e6f7
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "7c29e4b861f0"
down_revision = "a2b3c4d5e6f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Local startup may already have added this new table via create_all.
    # Leave its active challenges intact when the same checkout is migrated.
    if sa.inspect(op.get_bind()).has_table("telegram_login_challenges"):
        return
    op.create_table(
        "telegram_login_challenges",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("browser_hash", sa.String(64), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("site_host", sa.String(255), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
    )
    op.create_index("ix_telegram_login_challenges_expires_at", "telegram_login_challenges", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_telegram_login_challenges_expires_at", table_name="telegram_login_challenges")
    op.drop_table("telegram_login_challenges")

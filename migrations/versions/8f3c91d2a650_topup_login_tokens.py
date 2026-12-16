"""Single-use payment links from Telegram into the website.

Revision ID: 8f3c91d2a650
Revises: 7c29e4b861f0
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "8f3c91d2a650"
down_revision = "7c29e4b861f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("topup_login_tokens"):
        return
    op.create_table(
        "topup_login_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("used_at", sa.BigInteger(), nullable=True),
    )
    op.create_index("ix_topup_login_tokens_user_id", "topup_login_tokens", ["user_id"])
    op.create_index("ix_topup_login_tokens_expires_at", "topup_login_tokens", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_topup_login_tokens_expires_at", table_name="topup_login_tokens")
    op.drop_index("ix_topup_login_tokens_user_id", table_name="topup_login_tokens")
    op.drop_table("topup_login_tokens")

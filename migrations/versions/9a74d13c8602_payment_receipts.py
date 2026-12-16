"""Unique provider transaction receipts for TON and Telegram Stars."""
from alembic import op
import sqlalchemy as sa

revision = "9a74d13c8602"
down_revision = "8f3c91d2a650"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("payment_receipts"):
        return
    op.create_table(
        "payment_receipts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("transaction_id", sa.String(255), nullable=False),
        sa.Column("payment_id", sa.Integer(), sa.ForeignKey("payments.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("provider", "transaction_id", name="uq_payment_receipt_transaction"),
    )


def downgrade():
    op.drop_table("payment_receipts")

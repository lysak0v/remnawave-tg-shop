"""Schedule verification and remember YooKassa entitlements across restarts."""
from alembic import op
import sqlalchemy as sa

revision = "0006_yookassa_reconciliation"
down_revision = "0005_payment_receipts"
branch_labels = None
depends_on = None

_DATES = ("yk_next_check_at", "yk_review_at", "yk_base_at", "yk_target_at")


def upgrade():
    for name in _DATES:
        op.add_column("payments", sa.Column(name, sa.DateTime(timezone=True)))
    op.add_column("payments", sa.Column("yk_target_bytes", sa.BigInteger()))


def downgrade():
    for name in (*_DATES, "yk_target_bytes"):
        op.drop_column("payments", name)

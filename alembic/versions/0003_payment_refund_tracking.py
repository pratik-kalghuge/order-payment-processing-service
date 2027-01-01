"""Remember late successful payments requiring refund attention."""

from alembic import op
import sqlalchemy as sa

revision = "0003_payment_refund_tracking"
down_revision = "0002_seed_demo_products"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payments", sa.Column("refund_required", sa.Boolean(), nullable=False, server_default=sa.text("false")))


def downgrade() -> None:
    op.drop_column("payments", "refund_required")

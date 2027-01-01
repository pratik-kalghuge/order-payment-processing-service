"""Seed five demo products and their initial inventory."""

from alembic import op
import sqlalchemy as sa

revision = "0002_seed_demo_products"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None

PRODUCTS = (
    ("DEMO-KEYBOARD", "Mechanical Keyboard", 249900, 20),
    ("DEMO-MOUSE", "Wireless Mouse", 49900, 50),
    ("DEMO-HEADPHONES", "USB Headphones", 149900, 15),
    ("DEMO-CABLE", "USB-C Cable", 29900, 100),
    ("DEMO-STAND", "Laptop Stand", 99900, 10),
)


def upgrade() -> None:
    # Literal SQL also allows `alembic upgrade head --sql` on a clean machine.
    for sku, name, price_paise, stock in PRODUCTS:
        op.execute(
            sa.text(
                "INSERT INTO products (sku, name, price_paise) "
                "VALUES (:sku, :name, :price) ON CONFLICT (sku) DO NOTHING"
            ).bindparams(
                sa.bindparam("sku", sku, literal_execute=True),
                sa.bindparam("name", name, literal_execute=True),
                sa.bindparam("price", price_paise, literal_execute=True),
            )
        )
        op.execute(
            sa.text(
                "INSERT INTO inventory (product_id, available, reserved) "
                "SELECT id, :stock, 0 FROM products WHERE sku = :sku "
                "ON CONFLICT (product_id) DO NOTHING"
            ).bindparams(
                sa.bindparam("stock", stock, literal_execute=True),
                sa.bindparam("sku", sku, literal_execute=True),
            )
        )


def downgrade() -> None:
    # Foreign keys intentionally prevent removal of demo products used by orders.
    sku_list = ", ".join("'" + product[0] + "'" for product in PRODUCTS)
    op.execute(f"DELETE FROM inventory WHERE product_id IN (SELECT id FROM products WHERE sku IN ({sku_list}))")
    op.execute(f"DELETE FROM products WHERE sku IN ({sku_list})")

"""Allow 'return_in_progress' in orders_status_check.

initiate_return sets this status, but the CHECK constraint from 003 predates
it, so every real return failed with a CheckViolationError (found in the first
online smoke test, 2026-12-02). Tests and evals missed it: the test schema
came from the models (no constraint) and evals use mock tools. The model now
carries the same constraint (Order.__table_args__).

Revision ID: 008
Revises: 007
Create Date: 2026-12-02
"""
from alembic import op

revision = "008"
down_revision = "007"
branch_labels = None
depends_on = None

_NEW = ("placed", "processing", "shipped", "delivered", "return_in_progress", "returned", "cancelled", "refunded")
_OLD = ("placed", "processing", "shipped", "delivered", "returned", "cancelled", "refunded")


def _check(statuses) -> str:
    values = ", ".join(f"'{s}'" for s in statuses)
    return f"ALTER TABLE orders ADD CONSTRAINT orders_status_check CHECK (status IN ({values}))"


def upgrade() -> None:
    op.execute("ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_status_check")
    op.execute(_check(_NEW))


def downgrade() -> None:
    op.execute("UPDATE orders SET status = 'delivered' WHERE status = 'return_in_progress'")
    op.execute("ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_status_check")
    op.execute(_check(_OLD))

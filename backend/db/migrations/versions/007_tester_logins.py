"""Online launch: tester logins, who-did-what events, daily spend.

- testers: invited users (username + scrypt password hash, active/admin flags)
- tester_events: logins, failed logins, customers/conversations created, limits hit
- daily_spend: measured agent cost per UTC day (site-wide daily budget)
- customers.tester_id / conversations.tester_id: owner of a demo customer and its chats

Revision ID: 007
Revises: 006
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID, JSONB

revision = "007"
down_revision = "006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "testers",
        sa.Column("id", UUID(as_uuid=False), primary_key=True),
        sa.Column("username", sa.String, nullable=False, unique=True),
        sa.Column("password_hash", sa.String, nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("is_admin", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("session_version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("note", sa.String, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "tester_events",
        sa.Column("id", UUID(as_uuid=False), primary_key=True),
        sa.Column("tester_id", UUID(as_uuid=False), nullable=True),
        sa.Column("kind", sa.String, nullable=False),
        sa.Column("detail", JSONB, nullable=False, server_default="{}"),
        sa.Column("ip_hash", sa.String, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("idx_tester_events_tester", "tester_events", ["tester_id", "created_at"])
    op.create_table(
        "daily_spend",
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=False, server_default="0"),
        sa.Column("turns", sa.Integer, nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    for table in ("customers", "conversations"):
        op.add_column(table, sa.Column("tester_id", UUID(as_uuid=False), sa.ForeignKey("testers.id"), nullable=True))
        op.create_index(f"ix_{table}_tester_id", table, ["tester_id"])


def downgrade() -> None:
    for table in ("conversations", "customers"):
        op.drop_index(f"ix_{table}_tester_id", table_name=table)
        op.drop_column(table, "tester_id")
    op.drop_table("daily_spend")
    op.drop_index("idx_tester_events_tester", table_name="tester_events")
    op.drop_table("tester_events")
    op.drop_table("testers")

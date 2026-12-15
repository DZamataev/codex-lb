"""Add codex-lb upstream pool members: account kind, member origin, key generation and hold record.

Existing rows backfill to ``kind='chatgpt'`` and zero counters through the
server defaults. ``usage_history.capacity_credits`` is written only for member
rows. Downgrade refuses while members exist: deleting them through the
dashboard keeps the request-log and rollup attribution handling of the normal
deletion flow, which a column drop would bypass.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261216_000000_add_codex_lb_upstream_members"
down_revision = "20261214_010000_add_account_subscription_info"
branch_labels = None
depends_on = None


def _account_columns() -> tuple[sa.Column, ...]:
    return (
        sa.Column("kind", sa.String(length=16), nullable=False, server_default=sa.text("'chatgpt'")),
        sa.Column("upstream_base_url", sa.Text(), nullable=True),
        sa.Column("upstream_key_generation", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("member_hold_reason", sa.String(length=32), nullable=True),
        sa.Column("member_hold_until", sa.Integer(), nullable=True),
        sa.Column("member_hold_level", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("member_hold_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )


def _column_names(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    account_columns = _column_names("accounts")
    for column in _account_columns():
        if column.name not in account_columns:
            op.add_column("accounts", column)
    if "capacity_credits" not in _column_names("usage_history"):
        op.add_column("usage_history", sa.Column("capacity_credits", sa.Float(), nullable=True))


def downgrade() -> None:
    account_columns = _column_names("accounts")
    if "kind" in account_columns:
        members = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM accounts WHERE kind = 'codex_lb'")).scalar_one()
        if members:
            raise RuntimeError(
                f"Refusing to downgrade: {members} codex-lb upstream member account(s) exist. "
                "Delete them in the dashboard (Accounts) first, then retry the downgrade."
            )
    if "capacity_credits" in _column_names("usage_history"):
        op.drop_column("usage_history", "capacity_credits")
    for column in reversed(_account_columns()):
        if column.name in account_columns:
            op.drop_column("accounts", column.name)

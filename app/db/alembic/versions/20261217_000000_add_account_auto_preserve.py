"""Add automatic preserve on sustained errors: per-account opt-in flag, arming time and marker.

``auto_preserve_enabled`` is NOT NULL with a ``false`` server default; existing
``codex_lb`` members are backfilled to ``true`` (members default on, ChatGPT
accounts default off) and armed at the upgrade time so the job only counts
faults recorded after the feature exists. The marker columns stay NULL until the
job switches an account to ``preserve``. Downgrade drops the columns; routing
policies the job already set stay as they are.
"""

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "20261217_000000_add_account_auto_preserve"
down_revision = "20261216_000000_add_codex_lb_upstream_members"
branch_labels = None
depends_on = None


def _account_columns() -> tuple[sa.Column, ...]:
    return (
        sa.Column("auto_preserve_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("auto_preserve_armed_at", sa.DateTime(), nullable=True),
        sa.Column("auto_preserved_at", sa.DateTime(), nullable=True),
        sa.Column("auto_preserve_previous_policy", sa.String(length=16), nullable=True),
        sa.Column("auto_preserve_fault_count", sa.Integer(), nullable=True),
        sa.Column("auto_preserve_attempt_count", sa.Integer(), nullable=True),
        sa.Column("auto_preserve_top_codes", sa.String(length=255), nullable=True),
    )


def _column_names() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns("accounts")}


def upgrade() -> None:
    existing = _column_names()
    for column in _account_columns():
        if column.name not in existing:
            op.add_column("accounts", column)
    accounts = sa.table(
        "accounts",
        sa.column("kind", sa.String()),
        sa.column("auto_preserve_enabled", sa.Boolean()),
        sa.column("auto_preserve_armed_at", sa.DateTime()),
    )
    op.execute(
        accounts.update()
        .where(accounts.c.kind == "codex_lb")
        .values(
            auto_preserve_enabled=True,
            # Naive UTC, like every application timestamp; bound from Python so
            # PostgreSQL's session time zone cannot shift it.
            auto_preserve_armed_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    )


def downgrade() -> None:
    existing = _column_names()
    for column in reversed(_account_columns()):
        if column.name in existing:
            op.drop_column("accounts", column.name)

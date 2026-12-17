"""Identify key-limit holds written by usage polls. Existing holds have unknown origin."""

import sqlalchemy as sa
from alembic import op

revision = "20261217_010000_add_member_hold_poll_version"
down_revision = "20261217_000000_add_account_auto_preserve"
branch_labels = None
depends_on = None


def _exists() -> bool:
    return any(c["name"] == "member_hold_poll_version" for c in sa.inspect(op.get_bind()).get_columns("accounts"))


def upgrade() -> None:
    if not _exists():
        op.add_column("accounts", sa.Column("member_hold_poll_version", sa.Integer(), nullable=True))


def downgrade() -> None:
    if _exists():
        op.drop_column("accounts", "member_hold_poll_version")

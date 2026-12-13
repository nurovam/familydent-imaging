"""Short-lived in-person TOTP recovery. A consumed code may still need enrollment."""

import sqlalchemy as sa

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("recovery_hash", sa.String(64)))
    op.add_column("users", sa.Column("recovery_until", sa.DateTime(timezone=True)))

    # Older application versions must never complete ordinary first enrollment
    # for an account whose recovery is still pending.
    op.create_check_constraint(
        "user_recovery_state",
        "users",
        "(recovery_until IS NULL AND recovery_hash IS NULL) OR "
        "(recovery_until IS NOT NULL AND totp_secret IS NULL)",
    )


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM users WHERE recovery_until IS NOT NULL LIMIT 1")):
        raise RuntimeError("Finish pending TOTP recovery before downgrade")
    op.drop_constraint("user_recovery_state", "users", type_="check")
    op.drop_column("users", "recovery_until")
    op.drop_column("users", "recovery_hash")

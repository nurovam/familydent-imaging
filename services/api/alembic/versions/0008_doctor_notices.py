"""One current notification per doctor assignment, no historical backfill."""

import sqlalchemy as sa

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "doctor_notices",
        sa.Column("assignment_id", sa.Uuid(), sa.ForeignKey("assignments.id"), primary_key=True),
        sa.Column("delivery_id", sa.Uuid(), unique=True, nullable=False),
        sa.Column("recipient_digest", sa.String(64), nullable=False),
        sa.Column("smtp", sa.Boolean(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("error_code", sa.String(32)),
        sa.CheckConstraint(
            "state IN ('PENDING','SENDING','PREVIEW','SENT','FAILED','UNKNOWN','CANCELLED')",
            name="notice_state",
        ),
        sa.CheckConstraint("attempts BETWEEN 0 AND 3", name="notice_attempts"),
    )
    op.create_index("ix_notice_due", "doctor_notices", ["state", "due_at"])
    op.execute("GRANT SELECT, INSERT, UPDATE ON doctor_notices TO familydent_app")


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM doctor_notices LIMIT 1")):
        raise RuntimeError("Cannot discard the notification queue")
    op.drop_table("doctor_notices")

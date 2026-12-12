"""Optional phone and referring doctor for staff profiles."""

import sqlalchemy as sa

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("patients", sa.Column("phone", sa.String(16)))
    op.add_column("patients", sa.Column("referring_doctor_id", sa.Uuid()))
    op.add_column("patients", sa.Column("referring_clinic_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_patient_referral",
        "patients",
        "memberships",
        ["referring_doctor_id", "referring_clinic_id"],
        ["user_id", "clinic_id"],
        match="FULL",
    )


def downgrade():
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM patients WHERE phone IS NOT NULL OR referring_doctor_id IS NOT NULL LIMIT 1")
    ):
        raise RuntimeError("Cannot discard patient contact or referral data")
    op.drop_constraint("fk_patient_referral", "patients", type_="foreignkey")
    op.drop_column("patients", "referring_clinic_id")
    op.drop_column("patients", "referring_doctor_id")
    op.drop_column("patients", "phone")

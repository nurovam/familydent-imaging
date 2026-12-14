"""Patient profiles and independent, confirmed DICOM identity."""

import sqlalchemy as sa

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("patients", sa.Column("birth_date", sa.Date()))
    op.add_column("patients", sa.Column("dicom_patient_id", sa.String(80)))
    # Legacy profiles already require an exact local_identifier match.
    op.execute("UPDATE patients SET dicom_patient_id = local_identifier")
    op.create_unique_constraint("uq_patient_dicom_id", "patients", ["dicom_patient_id"])
    op.add_column("dicom_import_jobs", sa.Column("dicom_patient_id", sa.String(80)))
    op.execute("""UPDATE dicom_import_jobs j SET dicom_patient_id = p.dicom_patient_id
        FROM studies s JOIN patients p ON p.id=s.patient_id
        WHERE j.study_id=s.id AND j.state IN ('REVIEW','PUBLISHED')""")


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM patients WHERE birth_date IS NOT NULL LIMIT 1")):
        raise RuntimeError("Cannot discard patient profiles and their confirmed DICOM identities")
    op.drop_column("dicom_import_jobs", "dicom_patient_id")
    op.drop_constraint("uq_patient_dicom_id", "patients", type_="unique")
    op.drop_column("patients", "dicom_patient_id")
    op.drop_column("patients", "birth_date")

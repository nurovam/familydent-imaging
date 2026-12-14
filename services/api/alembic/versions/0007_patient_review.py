"""Preserve non-identifying patient review reasons per import."""

import sqlalchemy as sa

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "dicom_import_jobs",
        sa.Column("patient_warnings", sa.ARRAY(sa.String(32)), nullable=False, server_default="{}"),
    )


def downgrade():
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM dicom_import_jobs WHERE cardinality(patient_warnings) > 0 LIMIT 1")
    ):
        raise RuntimeError("Cannot discard manual patient review requirements")
    op.drop_column("dicom_import_jobs", "patient_warnings")

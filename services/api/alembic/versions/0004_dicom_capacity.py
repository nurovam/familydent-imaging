"""Resumable intake, bounded retries and per-instance frame authorization."""

import sqlalchemy as sa

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def state_constraint(uploading: bool):
    op.drop_constraint("import_state", "dicom_import_jobs", type_="check")
    states = "'QUEUED','REVIEW','FAILED','PUBLISHED'"
    if uploading:
        states += ",'UPLOADING'"
    op.create_check_constraint("import_state", "dicom_import_jobs", f"state IN ({states})")


def upgrade():
    state_constraint(True)
    for column in [
        sa.Column("upload_size", sa.Integer()),
        sa.Column("chunk_hashes", sa.Text()),
        sa.Column("next_chunk", sa.Integer(), server_default="0", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_chunk_at", sa.DateTime(timezone=True)),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
    ]:
        op.add_column("dicom_import_jobs", column)
    op.add_column("dicom_instances", sa.Column("frames", sa.Integer(), server_default="1", nullable=False))
    op.create_check_constraint("instance_frames", "dicom_instances", "frames BETWEEN 1 AND 2048")


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM dicom_import_jobs WHERE state='UPLOADING' LIMIT 1")):
        raise RuntimeError("Finish or cancel all active uploads before reverting 0004")
    state_constraint(False)
    op.drop_constraint("instance_frames", "dicom_instances", type_="check")
    op.drop_column("dicom_instances", "frames")
    for field in ("upload_size", "chunk_hashes", "next_chunk", "attempts", "last_chunk_at", "retry_at"):
        op.drop_column("dicom_import_jobs", field)

"""Admin-managed legal library: pipeline jobs for every stage, per-document mode, upload batches.

Additive. Existing laws, revisions, chunks, vectors and publications are kept as they are.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261201_24"
down_revision = "20261127_23"
branch_labels = None
depends_on = None

_TARGETS = "num_nonnulls(target_file_id, target_extraction_id, target_revision_id)"


def upgrade():
    # A category can carry a short description for the people who assign it.
    op.add_column("categories", sa.Column("description", sa.Text(), nullable=True))

    # How an edition moves through the pipeline, and which bulk upload it came from.
    op.add_column("legal_versions", sa.Column("pipeline_mode", sa.String(12), nullable=False,
                                              server_default="manual"))
    op.add_column("legal_versions", sa.Column("metadata_confirmed", sa.Boolean(), nullable=False,
                                              server_default=sa.true()))
    op.add_column("legal_versions", sa.Column("ingest_batch_id", sa.Uuid(), nullable=True))
    op.add_column("legal_versions", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint("ck_legal_versions_pipeline_mode", "legal_versions",
                               "pipeline_mode IN ('automatic', 'manual')")
    op.create_index("ix_legal_versions_ingest_batch", "legal_versions", ["ingest_batch_id"],
                    postgresql_where=sa.text("ingest_batch_id IS NOT NULL"))

    # Chunking, embedding and publishing become durable jobs like extraction and
    # structure, so every stage has the same status, retry and history.
    op.add_column("processing_jobs", sa.Column("payload", postgresql.JSONB(), nullable=False,
                                               server_default=sa.text("'{}'::jsonb")))
    op.drop_constraint("ck_processing_jobs_type", "processing_jobs", type_="check")
    op.create_check_constraint(
        "ck_processing_jobs_type", "processing_jobs",
        "task_type IN ('extract', 'structure', 'verify', 'chunk', 'embed', 'publish')")
    # A publication covers the whole library, so it is the one job with no single target.
    op.drop_constraint("ck_processing_jobs_one_target", "processing_jobs", type_="check")
    op.create_check_constraint(
        "ck_processing_jobs_one_target", "processing_jobs",
        f"(task_type = 'publish' AND {_TARGETS} = 0) OR (task_type <> 'publish' AND {_TARGETS} = 1)")
    op.create_index("ix_processing_jobs_type_status_created", "processing_jobs",
                    ["task_type", "status", "created_at"])
    op.create_index("ix_processing_jobs_target_revision", "processing_jobs", ["target_revision_id"],
                    postgresql_where=sa.text("target_revision_id IS NOT NULL"))
    op.create_index("ix_processing_jobs_target_file", "processing_jobs", ["target_file_id"],
                    postgresql_where=sa.text("target_file_id IS NOT NULL"))


def downgrade():
    op.execute("DELETE FROM job_attempts WHERE job_id IN "
               "(SELECT id FROM processing_jobs WHERE task_type IN ('chunk', 'embed', 'publish'))")
    op.execute("DELETE FROM processing_jobs WHERE task_type IN ('chunk', 'embed', 'publish')")
    for name in ("ix_processing_jobs_target_file", "ix_processing_jobs_target_revision",
                 "ix_processing_jobs_type_status_created"):
        op.drop_index(name, table_name="processing_jobs")
    op.drop_constraint("ck_processing_jobs_one_target", "processing_jobs", type_="check")
    op.create_check_constraint("ck_processing_jobs_one_target", "processing_jobs", f"{_TARGETS} = 1")
    op.drop_constraint("ck_processing_jobs_type", "processing_jobs", type_="check")
    op.create_check_constraint("ck_processing_jobs_type", "processing_jobs",
                               "task_type IN ('extract', 'structure', 'verify')")
    op.drop_column("processing_jobs", "payload")
    op.drop_index("ix_legal_versions_ingest_batch", table_name="legal_versions")
    op.drop_constraint("ck_legal_versions_pipeline_mode", "legal_versions", type_="check")
    for name in ("archived_at", "ingest_batch_id", "metadata_confirmed", "pipeline_mode"):
        op.drop_column("legal_versions", name)
    op.drop_column("categories", "description")

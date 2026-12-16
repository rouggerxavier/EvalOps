"""Project and organization deletion: closed organizations, durable jobs and one purge index.

Revision ID: 0025_project_org_deletion
Revises: 0024_trace_retention
"""
import sqlalchemy as sa
from alembic import op

revision = "0025_project_org_deletion"
down_revision = "0024_trace_retention"
branch_labels = None
depends_on = None

INDEX = "ix_predictions_snapshot_sample"


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        # Same rules as 0024: the index never blocks writes and survives a retry after an interrupted build.
        with op.get_context().autocommit_block():
            if not op.get_context().as_sql and op.get_bind().execute(
                sa.text("SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": INDEX}
            ).scalar():
                op.execute(f"DROP INDEX CONCURRENTLY {INDEX}")
            op.create_index(INDEX, "predictions", ["snapshot_id", "sample_id"], postgresql_concurrently=True, if_not_exists=True)
        # Fail instead of queueing in front of live traffic. Just run it again.
        op.execute("SET LOCAL lock_timeout = '500ms'")
    else:
        op.create_index(INDEX, "predictions", ["snapshot_id", "sample_id"])
    op.add_column("organizations", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "deletion_jobs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("target_id", sa.String(64), nullable=False),
        sa.Column("organization_id", sa.String(64), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("requested_by", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.Column("deleted_rows", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("scope IN ('project','organization')", name="ck_deletion_jobs_scope"),
        sa.CheckConstraint("status IN ('requested','running','blocked','cancelled','completed')", name="ck_deletion_jobs_status"),
    )
    op.create_index("ix_deletion_jobs_organization_id", "deletion_jobs", ["organization_id"])
    op.create_index("uq_deletion_jobs_target", "deletion_jobs", ["target_id"], unique=True,
                    postgresql_where=sa.text("status <> 'cancelled'"), sqlite_where=sa.text("status <> 'cancelled'"))


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("LOCK TABLE deletion_jobs")  # no deletion may be accepted between the check and the drop
    if op.get_bind().execute(sa.text("SELECT COUNT(*) FROM deletion_jobs WHERE status <> 'cancelled'")).scalar():
        # Older code ignores closed organizations and cannot finish what was accepted.
        raise RuntimeError("deletion_downgrade_would_reopen_deleted_targets")
    op.drop_table("deletion_jobs")
    op.drop_column("organizations", "archived_at")
    op.drop_index(INDEX, table_name="predictions")

"""Project and organization deletion: closed organizations, durable jobs, purge indexes and the project of old audit rows.

Revision ID: 0026_project_org_deletion
Revises: 0025_execution_reconciliations
"""
import sqlalchemy as sa
from alembic import op

revision = "0026_project_org_deletion"
down_revision = "0025_execution_reconciliations"
branch_labels = None
depends_on = None

# Columns of foreign keys checked for each deleted parent: without them every check scans all tenants.
INDEXES = {
    "ix_predictions_snapshot_sample": ("predictions", ["snapshot_id", "sample_id"]),
    "ix_evaluation_scores_evaluator_row_id": ("evaluation_scores", ["evaluator_row_id"]),
    "ix_sampling_jobs_rubric_version": ("evaluation_sampling_jobs", ["rubric_id", "rubric_version"]),
}
# Older audit rows about a trace name only the trace. Once retention deletes it, nobody could tell whose they are.
PROJECT_OF_TRACE_AUDIT = {
    # As text: PostgreSQL refuses to parse a stored JSON with an escaped NUL, and one such row would stop the upgrade.
    # A replay may have a variable called project_id, so its rows only count as done when the key comes first.
    "postgresql": r"""
        UPDATE audit_logs SET payload = ('{"project_id": "' || traces.project_id || '"'
            || CASE WHEN payload::text ~ '^\{\s*\}' THEN '}' ELSE ', ' || substr(payload::text, 2) END)::json
        FROM traces WHERE traces.id = audit_logs.target_id AND traces.organization_id = audit_logs.organization_id
        AND left(payload::text, 1) = '{' AND (strpos(payload::text, '"project_id"') = 0
            OR action = 'trace.rerun_requested' AND strpos(payload::text, '{"project_id": ') <> 1)""",
    "sqlite": """
        UPDATE audit_logs SET payload = json_set(payload, '$.project_id', (SELECT project_id FROM traces WHERE id = audit_logs.target_id))
        WHERE json_extract(payload, '$.project_id') IS NULL AND EXISTS (
            SELECT 1 FROM traces WHERE traces.id = audit_logs.target_id AND traces.organization_id = audit_logs.organization_id)""",
}


def upgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        # Same rules as 0024: the indexes never block writes and survive a retry after an interrupted build.
        with op.get_context().autocommit_block():
            for name, (table, columns) in INDEXES.items():
                if not op.get_context().as_sql and op.get_bind().execute(
                    sa.text("SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": name}
                ).scalar():
                    op.execute(f"DROP INDEX CONCURRENTLY {name}")
                op.create_index(name, table, columns, postgresql_concurrently=True, if_not_exists=True)
            op.execute(PROJECT_OF_TRACE_AUDIT[dialect])  # repeatable, and out of the transaction that may give up below
    else:
        for name, (table, columns) in INDEXES.items():
            op.create_index(name, table, columns)
        op.execute(PROJECT_OF_TRACE_AUDIT[dialect])
    if dialect == "postgresql":
        # Fail instead of queueing in front of live traffic. Just run it again.
        op.execute("SET LOCAL lock_timeout = '500ms'")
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
    for name, (table, _) in INDEXES.items():
        op.drop_index(name, table_name=table)

"""Opt-in trace retention, preserved evaluation cost and purge indexes.

Revision ID: 0024_trace_retention
Revises: 0023_attempt_delete_guard
"""
import sqlalchemy as sa
from alembic import op

revision = "0024_trace_retention"
down_revision = "0023_attempt_delete_guard"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_traces_project_created_id", "traces", ["project_id", "created_at", "id"]),
    ("ix_spans_parent_span_id", "spans", ["parent_span_id"]),
    ("ix_spans_fallback_from_span_id", "spans", ["fallback_from_span_id"]),
    ("ix_evaluation_sampling_jobs_run_id", "evaluation_sampling_jobs", ["run_id"]),
)


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        # Large tables: never block ingestion. The block commits earlier work, so it runs before any column DDL
        # and can be repeated after a failure, which leaves an invalid index behind.
        with op.get_context().autocommit_block():
            for name, table, columns in INDEXES:
                if not op.get_context().as_sql and op.get_bind().execute(
                    sa.text("SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": name}
                ).scalar():
                    op.execute(f"DROP INDEX CONCURRENTLY {name}")
                op.create_index(name, table, columns, postgresql_concurrently=True, if_not_exists=True)
        # Fail instead of queueing: a waiting ALTER TABLE blocks every later query on the table. Below the default
        # deadlock_timeout, so this migration gives way before an evaluation that locks both tables. Just run it again.
        op.execute("SET LOCAL lock_timeout = '500ms'")
    else:
        for name, table, columns in INDEXES:
            op.create_index(name, table, columns)
    # Inline CHECK: the same statement works on PostgreSQL and on SQLite, which cannot add table constraints.
    op.execute(
        "ALTER TABLE projects ADD COLUMN trace_retention_days INTEGER "
        "CONSTRAINT ck_projects_trace_retention_days CHECK (trace_retention_days BETWEEN 1 AND 36500)"
    )
    op.add_column(
        "usage_counters",
        sa.Column("purged_evaluation_cost_usd", sa.Numeric(12, 6), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("LOCK TABLE usage_counters")  # no purge may transfer cost between the check and the drop
    if op.get_bind().execute(
        sa.text("SELECT COUNT(*) FROM usage_counters WHERE purged_evaluation_cost_usd <> 0")
    ).scalar():
        # The deleted runs cannot be restored, so this column is the only record of what they spent.
        raise RuntimeError("trace_retention_downgrade_would_lose_evaluation_cost")
    op.drop_column("usage_counters", "purged_evaluation_cost_usd")
    op.drop_column("projects", "trace_retention_days")
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)

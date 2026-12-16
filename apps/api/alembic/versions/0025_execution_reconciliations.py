"""Owner reconciliation of uncertain executions, as a new immutable record.

Revision ID: 0025_execution_reconciliations
Revises: 0024_trace_retention
"""
import sqlalchemy as sa
from alembic import op

revision = "0025_execution_reconciliations"
down_revision = "0024_trace_retention"
branch_labels = None
depends_on = None

TABLE = "execution_reconciliations"
COLUMNS = "id,execution_id,project_id,amount_units,reason,created_by,created_at"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("execution_id", sa.String(length=64), nullable=False),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("amount_units", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["execution_id", "project_id"], ["executions.id", "executions.project_id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("execution_id"),
    )
    dialect = op.get_bind().dialect.name
    for name, event in ((f"immutable_{TABLE}", f"UPDATE OF {COLUMNS}"), (f"immutable_{TABLE}_delete", "DELETE")):
        if dialect == "sqlite":
            op.execute(f"CREATE TRIGGER {name} BEFORE {event} ON {TABLE} BEGIN SELECT RAISE(ABORT, 'immutable_task_resource'); END")
        elif dialect == "postgresql":
            op.execute(f"CREATE TRIGGER {name} BEFORE {event} ON {TABLE} FOR EACH ROW EXECUTE FUNCTION evalops_immutable_task_row()")


def downgrade() -> None:
    # Who declared a cost, and why, is spend evidence: never drop it to unblock a rollback.
    if op.get_bind().execute(sa.text(f"SELECT COUNT(*) FROM {TABLE}")).scalar():
        raise RuntimeError("execution_reconciliations_downgrade_requires_empty_table")
    op.drop_table(TABLE)

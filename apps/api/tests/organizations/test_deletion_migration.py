"""0025→0026→0025→0026 keeps data; an accepted deletion blocks the downgrade."""
from datetime import datetime, timezone
from io import StringIO
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError

from retention_helpers import pg_target
from test_trace_retention_migration import API_ROOT, finish, migration_state, pg_schema  # noqa: F401

BEFORE, AFTER = "0025_execution_reconciliations", "0026_project_org_deletion"
INDEX = "ix_predictions_snapshot_sample"
INDEXES = {("predictions", INDEX), ("evaluation_scores", "ix_evaluation_scores_evaluator_row_id"), ("evaluation_sampling_jobs", "ix_sampling_jobs_rubric_version")}
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def has_index(engine):
    present = {(table, name) for table, name in INDEXES if name in {index["name"] for index in inspect(engine).get_indexes(table)}}
    assert present in (set(), INDEXES)
    return bool(present)


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql"])
def test_deletion_migration_roundtrip(monkeypatch, tmp_path, dialect):
    target, schema, admin = f"sqlite:///{tmp_path / 'deletion.db'}", None, None
    if dialect == "postgresql":
        target, schema = pg_target(), "deletion_migration_" + uuid4().hex
        admin = create_engine(target)
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        monkeypatch.setenv("PGOPTIONS", "-csearch_path=" + schema)
    monkeypatch.setenv("DATABASE_URL", target)
    cfg = Config()
    cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    engine = create_engine(target, connect_args={"options": f"-csearch_path={schema}"} if schema else {})
    try:
        command.upgrade(cfg, BEFORE)
        metadata = MetaData()
        metadata.reflect(engine)
        rows = {
            "organizations": {"id": "org", "name": "Org", "slug": "org", "created_at": NOW},
            "projects": {"id": "p", "organization_id": "org", "name": "P", "slug": "p", "default_environment": "dev",
                         "created_at": NOW, "archived_at": NOW, "trace_retention_days": 30},
        }
        trace = {"id": "t", "project_id": "p", "organization_id": "org", "name": "t", "environment": "dev", "status": "ok", "started_at": NOW,
                 "ended_at": NOW, "duration_ms": 1, "total_tokens_in": 0, "total_tokens_out": 0, "total_cost_usd": 0, "tags": {}, "metadata": {},
                 "redacted": False, "created_at": NOW}
        audit = {  # target and payload before, and whether the upgrade may add the project
            "old": ("t", {"note": "x", "odd": "\x00 \ud83d"}, True), "empty": ("t", {}, True), "known": ("t", {"project_id": "other"}, False),
            "replay": ("t", {"variables": {"project_id": "42"}}, True),
            "gone": ("purged", {"note": "x"}, False), "list": ("t", ["x"], False),
        }
        with engine.begin() as conn:
            for table, values in rows.items():
                conn.execute(metadata.tables[table].insert().values(**values))
            conn.execute(metadata.tables["traces"].insert().values(**trace))
            for audit_id, (target, payload, _) in audit.items():
                conn.execute(metadata.tables["audit_logs"].insert().values(
                    id=audit_id, organization_id="org", action="trace.rerun_requested" if audit_id == "replay" else "trace.flagged", target_type="trace", target_id=target, payload=payload, created_at=NOW))
            if schema:  # what an interrupted CREATE INDEX CONCURRENTLY leaves behind
                conn.execute(text(f"CREATE INDEX {INDEX} ON predictions (sample_id)"))
                conn.execute(text(f"UPDATE pg_index SET indisvalid = false WHERE indexrelid = '{INDEX}'::regclass"))

        def stored():
            with engine.connect() as conn:
                return [tuple(conn.execute(select(metadata.tables[table])).one()) for table in rows]

        expected = stored()
        command.upgrade(cfg, AFTER)
        assert stored() == expected and has_index(engine)
        logs = metadata.tables["audit_logs"]
        with engine.connect() as conn:
            assert {row.id: row.payload for row in conn.execute(select(logs.c.id, logs.c.payload))} == {
                audit_id: {"project_id": "p", **payload} if added else payload for audit_id, (_, payload, added) in audit.items()}
            assert conn.execute(text("SELECT archived_at FROM organizations")).scalar() is None, "no organization is closed by the upgrade"
            assert conn.execute(text("SELECT count(*) FROM deletion_jobs")).scalar() == 0
            if schema:
                assert "(snapshot_id, sample_id)" in conn.execute(
                    text("SELECT indexdef FROM pg_indexes WHERE schemaname = :s AND indexname = :i"), {"s": schema, "i": INDEX}).scalar()

        insert = text("INSERT INTO deletion_jobs (id, scope, target_id, organization_id, requested_by, status, deleted_rows, created_at, updated_at)"
                      " VALUES (:id, :scope, 'p', 'org', 'u', :status, 0, :now, :now)")

        def job(job_id, status="requested", scope="project"):
            with engine.begin() as conn:
                conn.execute(insert, {"id": job_id, "scope": scope, "status": status, "now": NOW.isoformat()})

        job("old", "cancelled")
        job("current")
        for refused in (("second",), ("status", "cancelled?"), ("scope", "cancelled", "account")):
            with pytest.raises(IntegrityError):
                job(*refused)
        with pytest.raises(RuntimeError, match="deletion_downgrade_would_reopen_deleted_targets"):
            command.downgrade(cfg, BEFORE)
        with engine.begin() as conn:
            assert conn.execute(text("SELECT count(*) FROM deletion_jobs")).scalar() == 2, "the refusal keeps the jobs"
            conn.execute(text("UPDATE deletion_jobs SET status = 'cancelled'"))

        command.downgrade(cfg, BEFORE)
        assert stored() == expected and not has_index(engine)
        assert "deletion_jobs" not in inspect(engine).get_table_names()
        command.upgrade(cfg, "head")
        assert stored() == expected and has_index(engine)
        if schema:
            command.check(cfg)
    finally:
        engine.dispose()
        if admin:
            with admin.begin() as conn:
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            admin.dispose()


def test_two_migrators_at_once_take_turns(pg_schema):  # noqa: F811
    engine, start = pg_schema
    results = [finish(process) for process in [start("upgrade", AFTER) for _ in range(2)]]
    assert [code for code, _ in results] == [0, 0], results
    assert migration_state(engine) == (AFTER, 0) and has_index(engine)


def test_migration_gives_up_instead_of_queueing_behind_a_long_transaction(pg_schema):  # noqa: F811
    engine, start = pg_schema
    code, output = finish(start("upgrade", BEFORE))
    assert code == 0, output
    with engine.connect() as reader:
        reader.execute(text("SELECT count(*) FROM organizations"))  # like a backup: the table stays locked until it ends
        code, output = finish(start("upgrade", AFTER))
        assert code != 0 and "LockNotAvailable" in output
        assert migration_state(engine) == (BEFORE, 0)
    code, output = finish(start("upgrade", AFTER))
    assert code == 0, output
    assert migration_state(engine) == (AFTER, 0) and has_index(engine)


def test_migration_can_be_written_as_sql(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://nobody@127.0.0.1:1/none")  # never connected to
    sql = StringIO()
    cfg = Config(output_buffer=sql)
    cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    command.upgrade(cfg, f"{BEFORE}:{AFTER}", sql=True)
    for _, name in INDEXES:
        assert f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} " in sql.getvalue()
    assert "%%" not in sql.getvalue() and "UPDATE audit_logs" in sql.getvalue()
    assert sql.getvalue().index("lock_timeout") < sql.getvalue().index("ALTER TABLE organizations")

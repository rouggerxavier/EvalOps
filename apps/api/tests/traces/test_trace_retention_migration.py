"""0023→0024→0023→0024 keeps data; a transferred cost blocks the downgrade."""
import os
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError

from retention_helpers import pg_target

API_ROOT = Path(__file__).resolve().parents[2]
INDEXES = {"traces": {"ix_traces_project_created_id"}, "spans": {"ix_spans_parent_span_id", "ix_spans_fallback_from_span_id"},
           "evaluation_sampling_jobs": {"ix_evaluation_sampling_jobs_run_id"}}


def indexes(engine):
    return {table: {index["name"] for index in inspect(engine).get_indexes(table)} & names for table, names in INDEXES.items()}


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql"])
def test_trace_retention_migration_roundtrip(monkeypatch, tmp_path, dialect):
    target, schema, admin = f"sqlite:///{tmp_path / 'retention.db'}", None, None
    if dialect == "postgresql":
        target, schema = pg_target(), "retention_migration_" + uuid4().hex
        admin = create_engine(target)
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    cfg = Config()
    cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    engine = create_engine(target, connect_args={"options": f"-csearch_path={schema}"} if schema else {})
    try:
        monkeypatch.setenv("DATABASE_URL", target)
        if schema:
            monkeypatch.setenv("PGOPTIONS", "-csearch_path=" + schema)
        command.upgrade(cfg, "0023_attempt_delete_guard")
        metadata = MetaData()
        metadata.reflect(engine)
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = {
            "organizations": {"id": "org", "name": "Org", "slug": "org", "created_at": now},
            "projects": {"id": "p", "organization_id": "org", "name": "P", "slug": "p", "default_environment": "dev", "created_at": now},
            "traces": {"id": "t", "project_id": "p", "organization_id": "org", "name": "t", "environment": "dev", "status": "ok",
                       "started_at": now, "ended_at": now, "duration_ms": 1, "total_tokens_in": 0, "total_tokens_out": 0,
                       "total_cost_usd": 0, "tags": {}, "metadata": {}, "redacted": False, "created_at": now},
            "usage_counters": {"id": "c", "organization_id": "org", "period": "2026-01", "traces_ingested": 1, "evaluations_run": 2,
                               "exports_created": 3, "cost_usd": 4, "spans_ingested": 5, "tokens_ingested": 6,
                               "replay_cost_usd": Decimal("0.5"), "updated_at": now},
        }
        with engine.begin() as conn:
            for table, values in rows.items():
                conn.execute(metadata.tables[table].insert().values(**values))
            if schema:  # what an interrupted CREATE INDEX CONCURRENTLY leaves behind
                conn.execute(text("CREATE INDEX ix_spans_parent_span_id ON spans (name)"))
                conn.execute(text("UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'ix_spans_parent_span_id'::regclass"))

        def stored():
            with engine.connect() as conn:
                return [tuple(conn.execute(select(metadata.tables[table])).one()) for table in rows]

        expected = stored()
        command.upgrade(cfg, "0024_trace_retention")
        assert stored() == expected
        assert indexes(engine) == INDEXES
        if schema:
            with engine.connect() as conn:
                assert conn.execute(text("SELECT count(*) FROM pg_index WHERE NOT indisvalid AND indrelid = 'spans'::regclass")).scalar() == 0
                assert "(parent_span_id)" in conn.execute(
                    text("SELECT indexdef FROM pg_indexes WHERE schemaname = :s AND indexname = 'ix_spans_parent_span_id'"), {"s": schema}).scalar()
        with engine.connect() as conn:
            assert conn.execute(text("SELECT trace_retention_days FROM projects")).scalar() is None
            assert conn.execute(text("SELECT purged_evaluation_cost_usd FROM usage_counters")).scalar() == 0
        for days in (0, -1, 36501):
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(text("UPDATE projects SET trace_retention_days = :days"), {"days": days})
        with engine.begin() as conn:
            conn.execute(text("UPDATE projects SET trace_retention_days = 30"))
            conn.execute(text("UPDATE usage_counters SET purged_evaluation_cost_usd = 0.000001"))
        with pytest.raises(RuntimeError, match="would_lose_evaluation_cost"):
            command.downgrade(cfg, "0023_attempt_delete_guard")
        with engine.begin() as conn:
            assert conn.execute(text("SELECT trace_retention_days FROM projects")).scalar() == 30
            conn.execute(text("UPDATE usage_counters SET purged_evaluation_cost_usd = 0"))

        command.downgrade(cfg, "0023_attempt_delete_guard")
        assert stored() == expected
        assert indexes(engine) == {table: set() for table in INDEXES}
        command.upgrade(cfg, "head")
        assert stored() == expected
        if schema:
            command.check(cfg)
    finally:
        engine.dispose()
        if admin:
            with admin.begin() as conn:
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            admin.dispose()


@pytest.fixture
def pg_schema():
    target, schema = pg_target(), "retention_migration_" + uuid4().hex
    admin = create_engine(target)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(target, connect_args={"options": f"-csearch_path={schema}"})

    def start(*args):  # a process of its own, like each API instance or a manual run
        return subprocess.Popen([sys.executable, "-m", "alembic", *args], cwd=API_ROOT, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env={**os.environ, "DATABASE_URL": target, "PGOPTIONS": f"-csearch_path={schema}"})

    try:
        yield engine, start
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def finish(process):
    output, _ = process.communicate(timeout=120)
    return process.returncode, output


def migration_state(engine):
    with engine.connect() as conn:
        invalid = conn.execute(text("SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid "
                                    "WHERE NOT i.indisvalid AND c.relnamespace = current_schema()::regnamespace")).scalar()
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one(), invalid


def test_two_migrators_at_once_take_turns(pg_schema):
    engine, start = pg_schema
    results = [finish(process) for process in [start("upgrade", "0024_trace_retention") for _ in range(2)]]
    assert [code for code, _ in results] == [0, 0], results
    assert migration_state(engine) == ("0024_trace_retention", 0)
    assert indexes(engine) == INDEXES


def test_migration_gives_up_instead_of_queueing_behind_a_long_transaction(pg_schema):
    engine, start = pg_schema
    code, output = finish(start("upgrade", "0023_attempt_delete_guard"))
    assert code == 0, output
    with engine.connect() as reader:
        reader.execute(text("SELECT count(*) FROM projects"))  # like a backup: the table stays locked until it ends
        code, output = finish(start("upgrade", "0024_trace_retention"))
        assert code != 0 and "LockNotAvailable" in output
        assert migration_state(engine) == ("0023_attempt_delete_guard", 0)
    code, output = finish(start("upgrade", "0024_trace_retention"))
    assert code == 0, output
    assert migration_state(engine) == ("0024_trace_retention", 0) and indexes(engine) == INDEXES


def test_migration_can_be_written_as_sql(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://nobody@127.0.0.1:1/none")  # never connected to
    sql = StringIO()
    cfg = Config(output_buffer=sql)
    cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    command.upgrade(cfg, "0023_attempt_delete_guard:0024_trace_retention", sql=True)
    for names in INDEXES.values():
        for name in names:
            assert f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} " in sql.getvalue()
    assert sql.getvalue().index("lock_timeout") < sql.getvalue().index("ALTER TABLE projects")


def test_existing_development_database_gets_the_columns(monkeypatch, tmp_path):
    from app import db
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE projects (id VARCHAR(64) PRIMARY KEY, default_environment VARCHAR(16))"))
        conn.execute(text("CREATE TABLE usage_counters (id VARCHAR(64) PRIMARY KEY)"))
        conn.execute(text("INSERT INTO projects VALUES ('p', 'prod')"))
        conn.execute(text("INSERT INTO usage_counters VALUES ('c')"))
    monkeypatch.setattr(db, "engine", engine)
    db.ensure_schema_compatibility()
    db.ensure_schema_compatibility()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT trace_retention_days FROM projects")).scalar() is None
        assert conn.execute(text("SELECT purged_evaluation_cost_usd FROM usage_counters")).scalar() == 0
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text("UPDATE projects SET trace_retention_days = 0"))
    engine.dispose()

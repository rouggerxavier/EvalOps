"""Synthetic retention workspace on SQLite with foreign keys on, and on a disposable PostgreSQL 16 schema."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app import models as m
from app.db import Base, get_db
from app.main import app
from app.security import create_access_token

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)


def pg_target():
    target = os.getenv("EVALOPS_OFFLINE_TEST_DATABASE_URL")
    if not target:
        pytest.skip("dedicated PostgreSQL target not configured")
    url = make_url(target)
    assert (url.host, url.port, url.database) == ("127.0.0.1", 15636, "offline_test"), "must target the disposable PG16"
    return target


@pytest.fixture(params=["sqlite", "postgres"])
def retention_env(request, tmp_path):
    yield from _environment(request.param, tmp_path)


@pytest.fixture
def pg_env(tmp_path):
    yield from _environment("postgres", tmp_path)


def _environment(dialect, tmp_path):
    admin = schema = None
    if dialect == "postgres":
        target = pg_target()
        schema = "retention_" + uuid4().hex
        admin = create_engine(target)
        with admin.begin() as conn:
            assert conn.execute(text("SHOW server_version_num")).scalar().startswith("16")
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        # A non-UTC session proves that months and cutoffs do not depend on the server time zone.
        engine = create_engine(target, pool_size=10, pool_timeout=10, connect_args={
            "options": f"-csearch_path={schema} -cTimeZone=America/Fortaleza -clock_timeout=15s"})
    else:
        engine = create_engine(f"sqlite:///{tmp_path / 'retention.db'}", connect_args={"check_same_thread": False})
        event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        for org in ("org", "foreign"):
            db.add(m.Organization(id=org, name=org, slug=org))
        for user in ("owner", "member", "outsider"):
            db.add(m.User(id=user, email=f"{user}@example.invalid", name=user))
        db.flush()
        db.add_all([m.Membership(user_id="owner", organization_id="org", role="owner"),
                    m.Membership(user_id="member", organization_id="org", role="member"),
                    m.Membership(user_id="outsider", organization_id="foreign", role="owner")])
        for project, org in (("p1", "org"), ("p2", "org"), ("pf", "foreign")):
            db.add(m.Project(id=project, organization_id=org, name=project, slug=project))
            db.flush()
            db.add(m.Rubric(id=f"r-{project}", project_id=project, slug="rubric", current_version=9))
            db.flush()
            for version in range(1, 10):
                db.add(m.RubricVersion(id=f"rv-{project}-{version}", rubric_id=f"r-{project}", version=version, yaml_source="",
                                       parsed_spec={}, created_by="owner"))
                db.flush()
                db.add(m.EvaluatorRow(id=f"ev-{project}-{version}", rubric_version_id=f"rv-{project}-{version}", slug="length",
                                      type="length_bounds", config={"min": 1}))
        db.commit()

    def get_test_db():
        with factory() as db:
            yield db

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = get_test_db
    try:
        yield SimpleNamespace(factory=factory, engine=engine, dialect=dialect, client=TestClient(app))
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        engine.dispose()
        if admin:
            with admin.begin() as conn:
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            admin.dispose()


def headers(user="owner"):
    return {"Authorization": "Bearer " + create_access_token(sub=user, email=f"{user}@example.invalid", name=user)}


def set_days(env, days, project="p1"):
    with env.factory() as db:
        db.get(m.Project, project).trace_retention_days = days
        db.commit()


def add_trace(env, trace_id, *, age_days=100, created_at=None, project="p1", costs=(), **fields):
    """A trace with every dependent row; ``costs`` is ``[(run created_at, cost_usd)]``."""
    created_at = created_at or NOW - timedelta(days=age_days)
    org = "foreign" if project == "pf" else "org"
    span = {"trace_id": trace_id, "type": "llm_call", "name": "llm", "status": "ok",
            "started_at": created_at, "ended_at": created_at, "duration_ms": 1}
    with env.factory() as db:
        db.add(m.Trace(id=trace_id, project_id=project, organization_id=org, client_trace_id=f"client-{trace_id}", name="t",
                       environment="prod", status="ok", started_at=created_at, ended_at=created_at, duration_ms=1,
                       created_at=created_at, **fields))
        db.flush()
        db.add(m.Span(id=f"{trace_id}-a", messages_in=[{"role": "user", "content": "hi"}], model="m", **span))
        db.flush()
        db.add(m.Span(id=f"{trace_id}-b", parent_span_id=f"{trace_id}-a", fallback_from_span_id=f"{trace_id}-a", **span))
        db.flush()
        db.add(m.Event(id=f"{trace_id}-event", span_id=f"{trace_id}-b", type="log", occurred_at=created_at, payload={}))
        db.add(m.HumanFeedback(id=f"{trace_id}-feedback", trace_id=trace_id, comment="private"))
        db.add(m.TraceFlag(id=f"{trace_id}-flag", trace_id=trace_id, org_id=org, user_id="owner", reason="manual"))
        for version, (when, cost) in enumerate(costs, 1):
            run_id = f"{trace_id}-run{version}"
            db.add(m.EvaluationRun(id=run_id, project_id=project, trace_id=trace_id, rubric_id=f"r-{project}", rubric_version=version,
                                   triggered_by="test", status="completed", cost_usd=cost, created_at=when))
            db.flush()
            db.add(m.EvaluationScore(id=f"{run_id}-score", run_id=run_id, evaluator_row_id=f"ev-{project}-{version}",
                                     evaluator_slug="length", score=1, passed=True))
            db.add(m.Notification(id=f"{run_id}-notice", project_id=project, kind="err", title="Falha",
                                  meta={"trace_id": trace_id, "run_id": run_id}))
        db.add(m.EvaluationSamplingJob(trace_id=trace_id, project_id=project, rubric_id=f"r-{project}", rubric_version=1,
                                       status="completed", run_id=f"{trace_id}-run1" if costs else None))
        db.commit()
    return trace_id


def snapshot(env):
    with env.factory() as db:
        return {table.name: db.execute(select(table).order_by(*table.primary_key.columns)).all()
                for table in Base.metadata.sorted_tables}


def trace_ids(env):
    with env.factory() as db:
        return {row.id for row in db.query(m.Trace.id)}


def purged_costs(env, org="org"):
    with env.factory() as db:
        counter = m.UsageCounter
        return {period: cost for period, cost in db.query(counter.period, counter.purged_evaluation_cost_usd).filter(
            counter.organization_id == org) if cost}

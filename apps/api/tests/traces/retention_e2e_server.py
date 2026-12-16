"""Opt-in API for e2e/trace-retention.spec.ts and e2e/deletion.spec.ts: the real app and jobs on disposable PostgreSQL 16,
synthetic data only.

Start from apps/api with E2E_RETENTION=1 and EVALOPS_OFFLINE_TEST_DATABASE_URL targeting
127.0.0.1:15636/offline_test. Test controls are loopback-only and exist solely in this process.
"""
import os
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


def main():
    assert os.environ.get("E2E_RETENTION") == "1"
    target = os.environ["EVALOPS_OFFLINE_TEST_DATABASE_URL"]
    url = make_url(target)
    assert (url.host, url.port, url.database) == ("127.0.0.1", 15636, "offline_test")
    schema = "retention_e2e_" + uuid4().hex
    admin = create_engine(target)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    os.environ.update(DATABASE_URL=target, PGOPTIONS="-csearch_path=" + schema, APP_ENV="test", EVALOPS_USE_ALEMBIC="1")
    from app import models as m
    from app.db import Base, SessionLocal
    from app.main import app
    from app.security import create_session_token
    from app.workers import deletion_worker, queue
    from app.workers.maintenance_worker import _cleanup
    import uvicorn

    async def no_queue():
        return None

    queue.create_arq_pool = no_queue

    @app.post("/_test/reset", include_in_schema=False)
    def reset():
        with SessionLocal() as db:
            tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
            db.execute(text(f"TRUNCATE {tables} CASCADE"))
            db.add(m.Organization(id="org", name="Retenção QA", slug="org"))
            for user in ("owner", "member"):
                db.add(m.User(id=user, email=f"{user}@example.invalid", name=f"{user.title()} QA"))
            db.flush()
            for user in ("owner", "member"):
                db.add(m.Membership(user_id=user, organization_id="org", role=user))
            db.add(m.Project(id="project", organization_id="org", slug="project", name="Projeto QA"))
            db.flush()
            for age in (100, 50, 40, 10, 0):
                moment = m.utcnow() - timedelta(days=age)
                db.add(m.Trace(id=f"trace-{age}", project_id="project", organization_id="org", name=f"Trace de {age} dias",
                               environment="prod", status="ok", started_at=moment, ended_at=moment, duration_ms=1, created_at=moment))
            db.commit()
        return {}

    @app.get("/_test/session/{user}", include_in_schema=False)
    def session(user: str):
        return {"token": create_session_token(sub=user, email=f"{user}@example.invalid", name=user)}

    @app.get("/_test/state", include_in_schema=False)
    def state():
        with SessionLocal() as db:
            return {"days": db.get(m.Project, "project").trace_retention_days, "traces": sorted(row.id for row in db.query(m.Trace.id))}

    @app.get("/_test/closed", include_in_schema=False)
    def closed():
        with SessionLocal() as db:
            return {row.id: row.archived_at is not None for model in (m.Project, m.Organization) for row in db.query(model)}

    @app.post("/_test/uncertain/{state}", include_in_schema=False)
    def uncertain(state: str):
        """An execution whose spend is still ``unknown``, or already ``settled``."""
        with SessionLocal() as db:
            if (reservation := db.get(m.ExecutionReservation, "execution")) is None:
                db.add(m.Execution(id="execution", project_id="project", environment="dev", origin="controlled_runner", mode="fixture", status="uncertain",
                                   manifest_hash="h", manifest_content="", access_label={}, created_by="owner"))
                db.flush()
                reservation = m.ExecutionReservation(execution_id="execution", project_id="project", organization_id="org", period="2026-03",
                                                     reserved_units=1, slots=1, active=False)
                db.add(reservation)
            reservation.state = state
            db.commit()
        return {}

    @app.post("/_test/deletions", include_in_schema=False)
    def deletions():
        return deletion_worker._run(SessionLocal, lambda: False)

    @app.post("/_test/cleanup", include_in_schema=False)
    def cleanup():
        return _cleanup(SessionLocal)

    try:
        uvicorn.run(app, host="127.0.0.1", port=18148, log_level="warning")
    finally:
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


if __name__ == "__main__":
    main()

"""A success response must mean that the write was committed."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import models as m
from app.api.routes_tasks import task_db
from app.db import Base, SessionLocal, engine
from app.main import app
import test_offline_task_api as h


@pytest.fixture(autouse=True)
def isolated():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


def test_revocation_is_not_confirmed_when_the_commit_fails(monkeypatch):
    headers, project, _ = h.bootstrap()
    runner = h.post(f"/projects/{project}/runners", {"name": "Fixture", "environments": ["dev"],
                    "adapter_versions": [{"id": "fixture", "version": "1"}]}, headers)
    credential = h.client.post(f"/v1/runners/{runner['id']}/credentials", headers=headers,
                               json={"expires_at": (m.utcnow() + timedelta(hours=1)).isoformat()}).json()

    def refuse(session):
        raise RuntimeError("commit refused")

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", refuse)
        response = TestClient(app, raise_server_exceptions=False).post(
            f"/v1/runners/{runner['id']}/credentials/{credential['id']}/revoke", headers=headers)
    with SessionLocal() as db:
        assert db.get(m.RunnerCredential, credential["id"]).revoked_at is None
    assert response.status_code == 500


def test_failed_last_used_update_keeps_the_answer(monkeypatch):
    headers, project, _ = h.bootstrap()
    key, _, _ = h.key_for(headers, project, scopes=("read",))
    commit, calls = Session.commit, []

    def busy_after_the_first(session):
        calls.append(session)
        if len(calls) > 1:
            raise OperationalError("UPDATE api_keys", {}, Exception("database is locked"))
        commit(session)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", busy_after_the_first)
        response = h.client.get(f"/v1/projects/{project}/capabilities", headers=key)
    assert len(calls) == 2
    assert response.status_code == 200


def test_every_route_commits_before_the_response():
    def dependants(dependant):
        for child in dependant.dependencies:
            yield child
            yield from dependants(child)

    routes = [route for registered in app.routes for route in (
        registered.effective_route_contexts() if hasattr(registered, "effective_route_contexts") else [registered])]
    scopes = [(route.path, child.scope) for route in routes if getattr(route, "dependant", None)
              for child in dependants(route.dependant) if child.call is task_db]
    assert scopes
    assert [path for path, scope in scopes if scope != "function"] == []

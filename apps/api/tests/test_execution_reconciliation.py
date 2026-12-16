"""Owner reconciliation of uncertain executions: no provider calls; every cost is a declared fixture value."""
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app import models as m
from app.db import Base, engine
from app.domain.tasks import execution_budget as b
from app.security import create_access_token
import test_offline_task_api as h
import test_runner_leases as t
from test_execution_imports import payload as import_payload


@pytest.fixture(autouse=True)
def isolated():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


def reconcile(ctx, amount="0.25", reason="Checked the provider invoice", key="reconcile", headers=None, **body):
    return h.client.post(f"/v1/executions/{ctx['execution']}/reconciliation",
                         headers={**(headers or ctx["headers"]), "Idempotency-Key": key}, json={"amount_usd": amount, "reason": reason, **body})


def record(ctx, headers=None):
    return h.client.get(f"/v1/executions/{ctx['execution']}/reconciliation", headers=headers or ctx["headers"])


def lapsed(**kwargs):
    ctx = t.setup(**kwargs)
    ctx["lease"] = t.leased(ctx)
    t.expire(ctx["execution"])
    return ctx


def possible_charges(ctx):
    preview = h.client.get(f"/v1/projects/{ctx['project']}/deletion-preview", headers=ctx["headers"]).json()
    return {row["code"]: row["count"] for row in preview["dependencies"]}.get("executions_possible_charge", 0)


def state():
    with h.SessionLocal() as db:
        return {table: db.execute(text(f"SELECT * FROM {table}")).all() for table in (
            "executions", "execution_leases", "execution_attempts", "execution_late_reports", "execution_reservations",
            "execution_ledger_entries", "organization_execution_accounts", "project_execution_accounts", "execution_reconciliations")}


def test_owner_settles_once_in_the_original_period_and_frees_the_slot(monkeypatch):
    monkeypatch.setattr(b, "current_period", lambda: "2026-01")
    ctx = t.setup(parallel=1)
    lease = t.leased(ctx)
    t.expire(ctx["execution"])
    assert t.finish(ctx, lease, t.report()).status_code == 409  # refused report: kept, never settled
    assert possible_charges(ctx) == 1
    monkeypatch.setattr(b, "current_period", lambda: "2026-02")
    t.enqueue(ctx["headers"], ctx["project"], ctx["plan"], expected=429)
    before, evidence = t.execution(ctx), state()
    assert record(ctx).json() == {"execution_id": ctx["execution"], "reconciliation": None}

    done = reconcile(ctx)
    assert done.status_code == 201, done.text
    body = done.json()
    assert (body["execution_id"], body["amount_usd"], body["reason"], body["created_by"], body["warnings"]) == (
        ctx["execution"], "0.25000000", "Checked the provider invoice", "user", [])
    assert body["created_at"] and record(ctx).json()["reconciliation"] == body

    after = t.execution(ctx)
    assert (after["status"], after["attempts"], after["control"]["lease"]) == ("uncertain", before["attempts"], before["control"]["lease"])
    assert possible_charges(ctx) == 0
    unchanged = state()
    for table in ("executions", "execution_leases", "execution_attempts", "execution_late_reports"):
        assert unchanged[table] == evidence[table] and evidence[table]
    balance = t.budget(ctx)
    assert (balance["state"], balance["known_spent_usd"], balance["held_usd"], balance["slots_active"]) == ("settled", "0.25000000", "0.00000000", False)
    with h.SessionLocal() as db:
        for model in (m.OrganizationExecutionAccount, m.ProjectExecutionAccount):
            assert [(row.period, row.reserved_units, row.spent_units) for row in db.query(model)] == [("2026-01", 0, 25000000)]
        settle = db.query(m.ExecutionLedgerEntry).filter_by(kind="settle").one()
        assert (settle.actor_id, settle.attempt_id, settle.period, settle.amount_units, settle.measurement_source) == (
            "user", lease["attempt_id"], "2026-01", 25000000, "owner_reconciliation")

    settled = state()
    assert reconcile(ctx).json() == body
    assert reconcile(ctx, amount="0.5").json()["detail"] == "idempotency_conflict"
    for amount in ("0.25", "0.5"):
        again = reconcile(ctx, amount=amount, key=f"again-{amount}")
        assert again.status_code == 409 and again.json()["detail"] == "execution_already_settled"
    assert state() == settled
    assert t.finish(ctx, lease, t.report(amount="0.5")).status_code == 409  # a later report is still evidence only
    late = state()
    assert len(late.pop("execution_late_reports")) == 2
    settled.pop("execution_late_reports")
    assert late == settled
    t.enqueue(ctx["headers"], ctx["project"], ctx["plan"])


@pytest.mark.parametrize("amount, warnings, next_status", [
    ("0", [], 202), ("1", [], 202), ("9.5", ["reported_cost_exceeds_reserved_limit"], 402)])
def test_declared_zero_and_overspend_are_recorded_exactly(amount, warnings, next_status):
    ctx = lapsed()
    done = reconcile(ctx, amount=amount)  # also notices the lapsed lease: no runner has to call first
    assert done.status_code == 201 and done.json()["warnings"] == warnings
    assert t.execution(ctx)["status"] == "uncertain"
    with h.SessionLocal() as db:
        account = db.query(m.OrganizationExecutionAccount).one()
        assert (account.reserved_units, account.spent_units) == (0, b.units(amount))
    t.enqueue(ctx["headers"], ctx["project"], ctx["plan"], expected=next_status)


@pytest.mark.parametrize("body", [
    {"reason": "no amount"}, {"amount_usd": None, "reason": "r"}, {"amount_usd": "-1", "reason": "r"}, {"amount_usd": "0.000000001", "reason": "r"},
    {"amount_usd": "NaN", "reason": "r"}, {"amount_usd": "1"}, {"amount_usd": "1", "reason": "  "}, {"amount_usd": "1", "reason": "a\x00b"},
    {"amount_usd": "1", "reason": "x" * 2001}, {"amount_usd": "1", "reason": "r", "status": "succeeded"}])
def test_cost_and_reason_are_required(body):
    ctx = lapsed()
    before = state()
    path = f"/v1/executions/{ctx['execution']}/reconciliation"
    assert h.client.post(path, headers={**ctx["headers"], "Idempotency-Key": "k"}, json=body).status_code == 422
    assert h.client.post(path, headers=ctx["headers"], json={"amount_usd": "1", "reason": "no key"}).status_code == 422
    assert state() == before


def test_refused_while_the_lease_may_be_active_or_the_execution_is_not_uncertain():
    ctx = t.setup()
    def refused(detail, target=ctx):
        before = state()
        response = reconcile(target)
        assert (response.status_code, response.json()["detail"]) == (409, detail)
        assert state() == before
    refused("execution_not_uncertain")
    lease = t.leased(ctx)
    refused("execution_lease_may_be_active")
    h.post(f"/runners/{ctx['runner']}/disable", {}, ctx["headers"], expected=200)
    assert t.execution(ctx)["status"] == "uncertain"
    refused("execution_lease_may_be_active")  # the worker has not been told yet
    with h.SessionLocal() as db:
        expires_at = db.get(m.ExecutionLease, ctx["execution"]).expires_at
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(m, "utcnow", lambda: t.leases.server_timestamp(expires_at) + timedelta(seconds=1))
        assert reconcile(ctx).status_code == 201


@pytest.mark.parametrize("status, amount, detail", [
    ("succeeded", None, "execution_not_uncertain"), ("succeeded", "0.1", "execution_not_uncertain"),
    ("uncertain", "0.1", "execution_already_settled"), ("uncertain", None, None)])
def test_runner_report_decides_what_is_left_to_reconcile(status, amount, detail):
    ctx = t.setup()
    assert t.finish(ctx, t.leased(ctx), t.report(status=status, amount=amount)).status_code == 200
    response = reconcile(ctx)  # a terminal report is the isolation ack: no wait for the lease deadline
    assert (response.status_code, response.json().get("detail")) == (409 if detail else 201, detail)


def test_imported_execution_has_no_reservation_to_settle():
    headers, project, _ = h.bootstrap()
    _, snapshot, model, predictions = h.fixture(headers, project)
    imported = h.post(f"/projects/{project}/execution-imports", import_payload(snapshot, model, predictions), headers)
    response = reconcile({"headers": headers, "execution": imported["id"]})
    assert (response.status_code, response.json()["detail"]) == (409, "execution_has_no_reservation")


def test_only_a_personal_owner_login_of_the_same_organization_reaches_it():
    ctx = lapsed()
    key, _, _ = h.key_for(ctx["headers"], ctx["project"])
    with h.SessionLocal() as db:
        for user in ("member", "viewer", "stranger"):
            db.add(m.User(id=user, email=f"{user}@example.com", name=user))
        db.flush()
        for role in ("member", "viewer"):
            db.add(m.Membership(user_id=role, organization_id=ctx["org"], role=role))
        db.commit()
    tokens = {user: {"Authorization": "Bearer " + create_access_token(sub=user, email=f"{user}@example.com", name=user)}
              for user in ("member", "viewer", "stranger")}
    other = h.client.post("/v1/organizations", headers=tokens["stranger"], json={"name": "Other", "slug": "other-org"}).json()
    other_project = h.client.post("/v1/projects", headers=tokens["stranger"],
                                  json={"organization_id": other["id"], "name": "Other", "slug": "other"}).json()["id"]
    other_key, _, _ = h.key_for(tokens["stranger"], other_project)
    before = state()
    for headers, status in ((tokens["member"], 403), (tokens["viewer"], 403), (key, 403), (tokens["stranger"], 404), (other_key, 403),
                            ({"X-EvalOps-Runner-Key": ctx["key"]}, 401), ({"Authorization": "Bearer invalid"}, 401)):
        assert reconcile({**ctx, "headers": headers}).status_code == status
        assert record(ctx, headers).status_code == status
    missing = {**ctx, "execution": "missing"}
    assert reconcile(missing, headers=tokens["stranger"]).status_code == 404
    assert reconcile(missing, headers=other_key).status_code == 403  # a service key cannot probe which IDs exist
    assert state() == before


def test_owner_reconciles_work_hidden_by_a_source_restriction_without_seeing_it():
    headers, project, org = h.bootstrap()
    t.configure(headers, project, monthly="10")
    with h.SessionLocal() as db:
        db.add(m.User(id="member", email="member@example.com", name="Member")); db.flush()
        db.add(m.Membership(user_id="member", organization_id=org, role="member")); db.commit()
    member = {"Authorization": "Bearer " + create_access_token(sub="member", email="member@example.com", name="Member")}
    access = {"environment": "dev", "independent": True, "allowed_environments": ["dev", "prod"],
              "justification": "Independent synthetic fixture", "evidence": "Synthetic construction v1"}
    dataset = h.post(f"/projects/{project}/datasets", {"slug": "shared", "task_type": "regression", "task_schema": {"target": {"name": "price", "unit": "BRL"}},
        "access": access, "items": [{"sample_id": "s1", "input": {}, "expected_output": {"value": 1}}]}, headers)
    snap = h.post(f"/datasets/{dataset['id']}/snapshots", {"environment": "dev", "allowed_environments": ["dev", "prod"]}, headers)
    model = h.post(f"/projects/{project}/model-versions", {"model": {"name": "shared", "version_ref": "v1"}, "access": access}, headers)
    runner = t.create_runner(headers, project)
    sealed = h.post(f"/projects/{project}/execution-plans", {"runner_id": runner["id"], "manifest": import_payload(snap, model)["manifest"]}, headers)
    ctx = {"headers": headers, "runner": runner["id"], "key": t.credential(headers, runner)["key"], "execution": t.enqueue(headers, project, sealed)["id"]}
    lease = t.leased(ctx)
    assert reconcile(ctx, headers=member).status_code == record(ctx, member).status_code == 403
    h.post(f"/task-resources/dataset/{dataset['id']}/restrict", {"allowed_environments": ["prod"], "access_revision": 1}, headers, expected=200)
    assert t.beat(ctx, lease).status_code == 409
    assert h.client.get(f"/v1/executions/{ctx['execution']}", headers=headers).status_code == 404
    assert reconcile(ctx, headers=member).status_code == record(ctx, member).status_code == 404
    with h.SessionLocal() as db:
        deadline = t.leases.server_timestamp(db.get(m.ExecutionLease, ctx["execution"]).expires_at)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(m, "utcnow", lambda: deadline + timedelta(seconds=1))
        done = reconcile(ctx)
        assert done.status_code == 201 and "manifest" not in done.text
        assert reconcile(ctx).json() == done.json() == record(ctx).json()["reconciliation"]


def test_reconciliation_record_is_immutable():
    ctx = lapsed()
    assert reconcile(ctx).status_code == 201
    with h.SessionLocal() as db:
        for statement in ("UPDATE execution_reconciliations SET reason='changed'", "UPDATE execution_reconciliations SET amount_units=0",
                          "DELETE FROM execution_reconciliations"):
            with pytest.raises(DBAPIError, match="immutable_task_resource"):
                db.execute(text(statement)); db.commit()
            db.rollback()

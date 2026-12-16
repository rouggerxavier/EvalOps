"""Runtime budget revalidation through public APIs, without provider calls."""
import pytest

from app import models as m
from app.domain.tasks import execution_budget as b
import test_runner_leases as t
from test_execution_imports import payload as import_payload
from test_runner_control import credential, runner_body


RUNTIME_BUDGET_CHANGES = ("overspend", "project_cost", "project_budget", "project_parallel", "organization_parallel")


def put_policy(ctx, **limits):
    response = t.h.client.put(f"/v1/projects/{ctx['project']}/execution-policy",
        headers={**ctx["headers"], "If-Match": "1", "Idempotency-Key": "changed-policy"},
        json={"enabled": True, "allowed_adapters": [{"id": "fixture", "version": "1"}],
              "max_cost_per_run_usd": "1", "monthly_budget_usd": "10", "max_parallel": 2, **limits})
    assert response.status_code == 200, response.text


def put_organization(ctx, **limits):
    response = t.h.client.put(f"/v1/projects/{ctx['project']}/organization-execution-budget",
        headers={**ctx["headers"], "If-Match": "1"}, json={"enabled": True, "monthly_budget_usd": "10", "max_parallel": 2, **limits})
    assert response.status_code == 200, response.text


def assert_cancelled_before_lease(ctx):
    assert t.execution(ctx)["status"] == "cancelled"
    balance = t.budget(ctx)
    assert (balance["state"], balance["known_spent_usd"], balance["held_usd"], balance["slots_active"]) == (
        "settled", "0.00000000", "0.00000000", False)
    with t.h.SessionLocal() as db:
        assert db.get(m.ExecutionLease, ctx["execution"]) is None


def assert_runtime_budget_revalidation(change):
    """Lower limits stop new work only. Shared HTTP/state assertions also run against the disposable PostgreSQL schema."""
    ctx = t.setup(monthly="3" if change == "overspend" else "10", parallel=2)
    first = t.leased(ctx)
    second_ctx = {**ctx, "execution": t.enqueue(ctx["headers"], ctx["project"], ctx["plan"])["id"]}
    if change == "overspend":
        assert t.finish(ctx, first, t.report(amount="3.00000000")).status_code == 200
        response = t.claim(ctx, "after-overspend")
        assert response.status_code == 200 and response.json() == {"lease": None, "retry_after_s": 5}
        assert_cancelled_before_lease(second_ctx)
        with t.h.SessionLocal() as db:
            account = db.query(m.OrganizationExecutionAccount).one()
            assert (account.reserved_units, account.spent_units) == (0, 300000000)
        return

    parallel = change.endswith("parallel")
    if parallel:  # two already running: lowering the limit to one interrupts neither
        second = t.claim(ctx, "second-claim").json()["lease"]
        assert second["execution_id"] == second_ctx["execution"]
    if change == "organization_parallel":
        put_organization(ctx, max_parallel=1)
    else:
        put_policy(ctx, **{"project_cost": {"max_cost_per_run_usd": "0.5"}, "project_budget": {"monthly_budget_usd": "1.5"},
                           "project_parallel": {"max_parallel": 1}}[change])

    replay = t.claim(ctx)
    assert replay.status_code == 200 and replay.json()["lease"]["attempt_id"] == first["attempt_id"]
    first = replay.json()["lease"]
    assert t.beat(ctx, first).status_code == 200
    if parallel:
        assert t.beat(second_ctx, second).status_code == 200
    else:  # still queued: the new limit applies at claim
        assert t.claim(ctx, "second-claim").json() == {"lease": None, "retry_after_s": 5}
        assert_cancelled_before_lease(second_ctx)

    body = {"runner_id": ctx["runner"], "manifest": ctx["plan"]["manifest"]}
    if change == "project_cost":
        t.h.post(f"/projects/{ctx['project']}/execution-plans", body, ctx["headers"], expected=422)
    else:
        sealed = t.h.post(f"/projects/{ctx['project']}/execution-plans", body, ctx["headers"])
        t.enqueue(ctx["headers"], ctx["project"], sealed, expected=429 if parallel else 402)

    assert t.finish(ctx, first, t.report()).json()["status"] == "succeeded"
    if parallel:
        assert t.finish(second_ctx, second, t.report()).json()["status"] == "succeeded"
    balance = t.budget(ctx)
    assert (balance["state"], balance["known_spent_usd"], balance["held_usd"], balance["slots_active"]) == (
        "settled", "0.12345678", "0.00000000", False)
    assert [entry["kind"] for entry in balance["entries"]].count("settle") == 1


@pytest.mark.parametrize("change", RUNTIME_BUDGET_CHANGES)
def test_runtime_budget_revalidation(change):
    assert_runtime_budget_revalidation(change)


def assert_runs_to_the_end(ctx):
    lease = t.claim(ctx).json()["lease"]
    assert t.beat(ctx, lease).status_code == 200
    assert t.finish(ctx, lease, t.report()).json()["status"] == "succeeded"


@pytest.mark.parametrize("put", [put_policy, put_organization])
def test_parallelism_below_what_one_running_execution_uses_does_not_interrupt_it(put):
    headers, project, _ = t.h.bootstrap()
    t.configure(headers, project, monthly="10", parallel=2)
    _, snapshot, model, predictions = t.h.fixture(headers, project)
    runner = t.h.post(f"/projects/{project}/runners", {**runner_body(), "max_parallel": 2}, headers)
    manifest = import_payload(snapshot, model, predictions)["manifest"]
    manifest["limits"].update(max_cost_usd="1", max_parallel=2)
    sealed = t.h.post(f"/projects/{project}/execution-plans", {"runner_id": runner["id"], "manifest": manifest}, headers)
    ctx = {"headers": headers, "project": project, "runner": runner["id"], "key": credential(headers, runner)["key"],
           "execution": t.enqueue(headers, project, sealed)["id"]}
    t.leased(ctx)
    put(ctx, max_parallel=1)
    assert_runs_to_the_end(ctx)


def test_next_month_budget_below_one_running_execution_does_not_interrupt_it(monkeypatch):
    monkeypatch.setattr(b, "current_period", lambda: "2026-01")
    ctx = t.setup()
    t.leased(ctx)
    monkeypatch.setattr(b, "current_period", lambda: "2026-02")  # no commitments yet, so any budget is accepted
    put_organization(ctx, monthly_budget_usd="0.1")
    assert_runs_to_the_end(ctx)


@pytest.mark.parametrize("call", ["replay", "heartbeat", "complete"])
@pytest.mark.parametrize("change", ["policy_disabled", "budget_disabled", "wall_time", "tool_calls", "tokens", "adapter", "environment"])
def test_emergency_switches_and_safety_limits_still_interrupt_running_work(change, call):
    ctx = t.setup()
    lease = t.leased(ctx)
    if change == "budget_disabled":
        put_organization(ctx, enabled=False)
    else:
        limits = ctx["plan"]["manifest"]["limits"]
        put_policy(ctx, **{"policy_disabled": {"enabled": False}, "environment": {"environments": ["prod"]},
                           "adapter": {"allowed_adapters": [{"id": "other", "version": "1"}]},
                           "wall_time": {"max_wall_time_s": limits["wall_time_s"] - 1},
                           "tool_calls": {"max_tool_calls": limits["max_tool_calls"] - 1},
                           "tokens": {"max_tokens": limits["max_tokens"] - 1}}[change])
    response = {"replay": lambda: t.claim(ctx), "heartbeat": lambda: t.beat(ctx, lease),
                "complete": lambda: t.finish(ctx, lease, t.report(amount=None))}[call]()
    assert response.status_code == 409
    view = t.execution(ctx)
    assert view["status"] == "uncertain" and view["control"]["lease"]["state"] == "lost"
    balance = t.budget(ctx)
    assert (balance["state"], balance["held_usd"], balance["slots_active"]) == ("unknown", "1.00000000", True)


def test_running_report_still_records_spend_after_other_execution_overspends():
    ctx = t.setup(monthly="3", parallel=2)
    first = t.leased(ctx)
    second = t.enqueue(ctx["headers"], ctx["project"], ctx["plan"])
    second_lease = t.claim(ctx, "second-claim").json()["lease"]
    assert second_lease["execution_id"] == second["id"]
    assert t.finish(ctx, first, t.report(amount="3.00000000")).status_code == 200
    assert t.finish(ctx, second_lease, t.report(amount="0.25000000")).status_code == 200
    with t.h.SessionLocal() as db:
        account = db.query(m.OrganizationExecutionAccount).one()
        assert (account.reserved_units, account.spent_units) == (0, 325000000)
        assert db.query(m.ExecutionLedgerEntry).filter_by(kind="settle").count() == 2


def test_expired_claim_replay_commits_expiry_before_refusal():
    ctx = t.setup()
    t.leased(ctx)
    t.expire(ctx["execution"])
    response = t.claim(ctx)
    assert response.status_code == 409
    view = t.execution(ctx)
    assert view["status"] == "uncertain" and view["control"]["lease"]["state"] == "expired"
    assert len(view["attempts"]) == 1
    assert t.budget(ctx)["slots_active"] is True

"""D3 on PostgreSQL 16: acceptance, purge and live traffic racing for the same project."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier, Event
from time import monotonic

import pytest
from fastapi import HTTPException
from sqlalchemy import event, text

from app import models as m
from app.api import routes_phase5
from app.domain.evaluators.base import EvaluatorResult
from app.domain.services import deletion_service as deletion, eval_service
from app.domain.tasks import execution_budget
from app.ownership import load_project
from app.workers.evaluation_worker import _evaluate
from deletion_helpers import KEYS, MAR, accept, fill_everything, request, work
from retention_helpers import add_trace, headers, pg_env, purged_costs, snapshot, trace_ids  # noqa: F401
from test_trace_retention_concurrency import WAIT, advisory_locks, wait_until_blocked

WRITES_IN_FLIGHT = {"detail": {"error": "deletion_blocked", "pending": [{"code": "writes_in_flight", "count": 1}]}}


@pytest.fixture
def env(pg_env, tmp_path, monkeypatch):  # noqa: F811
    fill_everything(pg_env, tmp_path, monkeypatch)
    yield pg_env
    assert advisory_locks(pg_env) == 0


def test_acceptance_waits_for_a_write_in_progress_and_the_purge_finds_it(env):
    with env.factory() as writer, ThreadPoolExecutor() as pool:
        writer.add(m.Prompt(id="p1-late", project_id="p1", slug="late"))
        writer.flush()
        accepting = pool.submit(request, env)
        wait_until_blocked(env, accepting)
        writer.commit()
        assert accepting.result(WAIT).status_code == 202
    assert list(work(env).values()) == ["completed"]
    with env.factory() as db:
        assert db.get(m.Prompt, "p1-late") is None


@pytest.mark.parametrize("options", [{}, {"org": "org"}])
def test_acceptance_gives_up_on_a_long_write_and_changes_nothing(env, monkeypatch, options):
    monkeypatch.setattr(deletion, "LOCK_WAIT_SECONDS", 1)
    before = snapshot(env)
    with env.factory() as writer:
        writer.add(m.Prompt(id="p1-late", project_id="p1", slug="late"))
        writer.flush()
        refused = request(env, **options)
        assert (refused.status_code, refused.json()) == (409, WRITES_IN_FLIGHT)
    assert snapshot(env) == before
    accept(env, **options)


def test_write_that_reaches_the_database_during_the_acceptance_is_refused(env, monkeypatch):
    entered, release = Event(), Event()
    original = deletion.record_audit

    def pause(*args, **kwargs):  # the acceptance holds its locks and has not committed
        entered.set()
        assert release.wait(WAIT)
        original(*args, **kwargs)

    def write():
        with env.factory() as db:
            load_project(db, "owner", "p1")  # still open for everybody else
            db.add(m.Prompt(id="p1-late", project_id="p1", slug="late"))
            db.commit()

    monkeypatch.setattr(deletion, "record_audit", pause)
    with ThreadPoolExecutor() as pool:
        accepting = pool.submit(request, env)
        assert entered.wait(WAIT)
        writing = pool.submit(write)
        wait_until_blocked(env, writing)
        release.set()
        assert accepting.result(WAIT).status_code == 202
        with pytest.raises(HTTPException) as refused:
            writing.result(WAIT)
    assert refused.value.status_code == 404


def reconcile(env, execution):
    return env.client.post(f"/v1/executions/{execution}/reconciliation", headers={**headers(), "Idempotency-Key": "race"},
                           json={"amount_usd": "0.25", "reason": "Checked the invoice"})


def test_acceptance_waits_for_a_reconciliation_and_its_record_stays(env, monkeypatch):
    with env.factory() as db:
        db.add(m.Execution(id="p1-odd", project_id="p1", environment="dev", origin="controlled_runner", mode="fixture", status="uncertain",
                           manifest_hash="h", manifest_content="", access_label={}, created_by="owner"))
        db.flush()
        db.add(m.ExecutionReservation(execution_id="p1-odd", project_id="p1", organization_id="org", period="2026-03", reserved_units=10,
                                      slots=1, active=True, state="unknown"))
        for account in (db.get(m.ProjectExecutionAccount, ("p1", "2026-03")), db.get(m.OrganizationExecutionAccount, ("org", "2026-03"))):
            account.reserved_units += 10
        db.commit()
    assert request(env).json()["detail"]["pending"] == [{"code": "executions_uncertain", "count": 1}]
    entered, release = Event(), Event()
    original = execution_budget.settle

    def pause(*args, **kwargs):  # the reconciliation holds its locks and has not committed
        original(*args, **kwargs)
        entered.set()
        assert release.wait(WAIT)

    monkeypatch.setattr(execution_budget, "settle", pause)
    with ThreadPoolExecutor() as pool:
        try:
            reconciling = pool.submit(reconcile, env, "p1-odd")
            assert entered.wait(WAIT)
            accepting = pool.submit(request, env)
            wait_until_blocked(env, accepting)
        finally:
            release.set()
        assert reconciling.result(WAIT).status_code == 201
        assert accepting.result(WAIT).status_code == 202
    assert list(work(env).values()) == ["completed"]
    with env.factory() as db:
        row = db.query(m.ExecutionReconciliation).filter_by(execution_id="p1-odd").one()
        assert (row.amount_units, row.reason, row.created_by) == (25_000_000, "Checked the invoice", "owner")
        assert db.get(m.ExecutionReservation, "p1-odd").state == "settled"


def test_reconciliation_that_arrives_during_the_acceptance_finds_nothing(env, monkeypatch):
    entered, release = Event(), Event()
    original = deletion.record_audit

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(WAIT)
        original(*args, **kwargs)

    monkeypatch.setattr(deletion, "record_audit", pause)
    with ThreadPoolExecutor() as pool:
        try:
            accepting = pool.submit(request, env)
            assert entered.wait(WAIT)
            reconciling = pool.submit(reconcile, env, "p1-exec")
            wait_until_blocked(env, reconciling)
        finally:
            release.set()
        assert accepting.result(WAIT).status_code == 202
        assert reconciling.result(WAIT).status_code == 404


def test_evaluation_in_flight_finishes_first_and_its_cost_is_kept(env, monkeypatch):
    add_trace(env, "p1-evaluating")
    entered, release = Event(), Event()

    def provider(context, config):
        entered.set()
        assert release.wait(WAIT)
        return EvaluatorResult(score=1, passed=True, cost_usd=0.03)

    monkeypatch.setitem(eval_service.REGISTRY, "length_bounds", provider)
    with ThreadPoolExecutor() as pool:
        evaluating = pool.submit(_evaluate, env.factory, "p1-evaluating", "r-p1", 1, "batch")
        try:
            assert entered.wait(WAIT)
            deletion_id = accept(env)
            assert work(env) == {deletion_id: "running"}
            assert {trace for trace in trace_ids(env) if trace.startswith("p1")} == {"p1-evaluating"}
        finally:
            release.set()
        assert evaluating.result(WAIT)["status"] == "completed"
    assert _evaluate(env.factory, "p1-evaluating", "r-p1", 2, "batch") == {"status": "skipped", "reason": "not_found"}
    assert work(env) == {deletion_id: "completed"}
    assert sum(purged_costs(env).values()) == Decimal("0.373457") + Decimal("1.51") + Decimal("0.03")


def test_experiment_in_flight_refuses_the_acceptance_and_its_cost_is_kept(env, monkeypatch):
    monkeypatch.setattr(deletion, "LOCK_WAIT_SECONDS", 1)
    entered, release = Event(), Event()

    def execute(experiment, db):
        entered.set()
        assert release.wait(WAIT)
        return {"passed": True, "by_variant": {"a": {"total_cost_usd": 0.07}}, "comparisons": {}, "criteria_failures": [], "run_metadata": {}}

    monkeypatch.setattr(routes_phase5, "execute_experiment", execute)
    with ThreadPoolExecutor() as pool:
        running = pool.submit(env.client.post, "/v1/experiments/p1-exp/run", headers=headers(), json={})
        try:
            assert entered.wait(WAIT)
            assert request(env).json() == WRITES_IN_FLIGHT
        finally:
            release.set()
        assert running.result(WAIT).status_code == 202
    deletion_id = accept(env)
    assert work(env) == {deletion_id: "completed"}
    assert sum(purged_costs(env).values()) == Decimal("0.373457") + Decimal("1.51") + Decimal("0.07")


def test_second_worker_steps_aside_and_cost_counts_once(env, monkeypatch):
    entered, release = Event(), Event()
    original = deletion._commit_batch

    def pause(db, job, deleted):
        if not entered.is_set():
            entered.set()
            assert release.wait(WAIT)
        original(db, job, deleted)

    monkeypatch.setattr(deletion, "_commit_batch", pause)
    deletion_id = accept(env)
    with ThreadPoolExecutor() as pool:
        first = pool.submit(work, env)
        try:
            assert entered.wait(WAIT)
            before = snapshot(env)
            assert work(env) == {deletion_id: "running"}
            assert snapshot(env) == before
        finally:
            release.set()
        assert first.result(WAIT) == {deletion_id: "completed"}
    assert purged_costs(env) == {"2026-01": Decimal("0.373457"), "2026-03": Decimal("1.51")}


def test_project_and_organization_deletions_at_once_do_not_double_cost(env, monkeypatch):
    monkeypatch.setattr(deletion, "TRACE_BATCH_SIZE", 1)
    for index in range(10):
        add_trace(env, f"p1-extra{index}", costs=[(MAR, "0.01")])
    ids = [accept(env), accept(env, org="org")]
    barrier = Barrier(2)

    def run(deletion_id):
        barrier.wait(WAIT)
        for _ in range(30):
            with env.factory() as db:
                if (status := deletion.run_deletion(db, deletion_id)) != "running":
                    return status
        pytest.fail("never finished")

    with ThreadPoolExecutor() as pool:
        project, organization = [future.result(60) for future in [pool.submit(run, deletion_id) for deletion_id in ids]]
    assert organization == "completed" and project in ("completed", "cancelled")  # its job may go with the organization
    assert purged_costs(env) == {"2026-01": Decimal("0.746914"), "2026-03": Decimal("3.11")}


def test_cancelling_a_project_deletion_never_reopens_it_inside_an_organization_that_is_closing(env, monkeypatch):
    with env.factory() as db:
        db.add(m.Membership(user_id="outsider", organization_id="org", role="owner"))
        db.commit()
    deletion_id = accept(env)
    with env.factory() as db:
        db.get(m.Membership, ("owner", "org")).role = "member"
        db.commit()
    entered, release = Event(), Event()
    original = deletion.record_audit

    def pause(db, action, **kwargs):
        original(db, action, **kwargs)
        if action == "project.deletion_cancelled":  # reopened, not committed
            entered.set()
            assert release.wait(WAIT)

    monkeypatch.setattr(deletion, "record_audit", pause)
    with ThreadPoolExecutor() as pool:
        cancelling = pool.submit(work, env)
        try:
            assert entered.wait(WAIT)
            closing = pool.submit(request, env, org="org", user="outsider")
            wait_until_blocked(env, closing)
        finally:
            release.set()
        assert cancelling.result(WAIT)[deletion_id] == "cancelled"
        assert closing.result(WAIT).status_code == 202
    with env.factory() as db:
        assert db.query(m.Project).filter(m.Project.organization_id == "org", m.Project.archived_at.is_(None)).count() == 0


def test_ingestion_in_progress_does_not_refuse_a_membership_change(env):
    with env.factory() as writer:
        writer.add(m.Trace(id="p1-open", project_id="p1", organization_id="org", name="t", environment="prod", status="ok",
                           started_at=MAR, ended_at=MAR, duration_ms=0))
        writer.flush()
        changed = env.client.patch("/v1/organizations/org/members/member", headers=headers(), json={"role": "viewer"})
        assert changed.status_code == 200, changed.text


def test_budget_change_locks_only_the_organization(env):
    """Its audit names the project it was made from. Locking that too would invert the order of the acceptance."""
    with env.factory() as holder, env.factory() as db:
        holder.query(m.Project).filter_by(id="p1").with_for_update().one()
        db.execute(text("SET LOCAL lock_timeout = '500ms'"))
        db.add(m.AuditLog(id="budget", organization_id="org", action="execution.organization_budget.updated", target_type="orgbudget",
                          target_id="x", payload={"project_id": "p1"}))
        db.commit()


def test_steady_ingestion_cannot_hold_the_acceptance_forever(env, monkeypatch):
    """New writers do not queue behind a waiting FOR UPDATE, and each one restarts lock_timeout."""
    monkeypatch.setattr(deletion, "LOCK_WAIT_SECONDS", 1)
    stop = Event()

    def writer(turn):
        while not stop.is_set():
            with env.factory() as db:
                db.execute(text("SELECT 1 FROM projects WHERE id = 'p1' FOR KEY SHARE"))
                turn.wait(0.4)

    with ThreadPoolExecutor() as pool:
        for _ in range(3):
            pool.submit(writer, Event())
        try:
            started = monotonic()
            refused = pool.submit(request, env).result(WAIT)
            assert monotonic() - started < 5
        finally:
            stop.set()
    assert refused.status_code == 202 or refused.json() == WRITES_IN_FLIGHT


def test_simultaneous_requests_create_one_job(env):
    barrier = Barrier(4)

    def ask():
        barrier.wait(WAIT)
        return request(env)

    with ThreadPoolExecutor(4) as pool:
        responses = [future.result(WAIT * 2) for future in [pool.submit(ask) for _ in range(4)]]
    assert {response.status_code for response in responses} == {202}
    assert len({response.json()["deletion_id"] for response in responses}) == 1
    with env.factory() as db:
        assert db.query(m.DeletionJob).count() == 1


def test_project_created_while_its_organization_closes_is_never_left_open(env):
    with env.factory() as creator, ThreadPoolExecutor() as pool:
        creator.add(m.Project(id="new", organization_id="org", name="new", slug="new"))
        creator.flush()
        accepting = pool.submit(request, env, org="org")
        wait_until_blocked(env, accepting)
        creator.commit()
        refused = accepting.result(WAIT)
    assert (refused.status_code, refused.json()) == (409, WRITES_IN_FLIGHT)
    deletion_id = accept(env, org="org")
    assert work(env) == {deletion_id: "completed"}
    with env.factory() as db:
        assert db.get(m.Project, "new").name == "Projeto excluído"


def test_live_ingestion_never_leaves_a_trace_behind_nor_disturbs_the_other_project(env):
    stop, moment = Event(), MAR.isoformat()

    def ingest(project):
        codes = []
        while not stop.is_set():
            trace = {"name": "t", "environment": "prod", "status": "ok", "started_at": moment, "ended_at": moment,
                     "spans": [{"client_span_id": "a", "type": "llm_call", "name": "s", "status": "ok", "started_at": moment, "ended_at": moment}]}
            codes.append(env.client.post("/v1/traces", headers={"X-EvalOps-Key": KEYS[project]}, json={"traces": [trace]}).status_code)
            if project == "p1" and codes[-1] == 404:
                break
        return codes

    with ThreadPoolExecutor(4) as pool:
        closing, staying = [pool.submit(ingest, "p1") for _ in range(2)], pool.submit(ingest, "p2")
        try:
            response = request(env)
            while response.status_code == 409:  # a deadlock with a first insert is resolved by refusing, never by waiting forever
                assert response.json() == WRITES_IN_FLIGHT
                response = request(env)
            deletion_id = response.json()["deletion_id"]
            codes = [future.result(WAIT) for future in closing]
            assert work(env) == {deletion_id: "completed"}
        finally:
            stop.set()
        others = staying.result(WAIT)
    assert all(set(result) <= {202, 404} and result[-1] == 404 for result in codes)
    assert set(others) == {202}
    with env.factory() as db:
        assert db.query(m.Trace).filter_by(project_id="p1").count() == 0
        assert db.query(m.Trace).filter_by(project_id="p2").count() == 2 + len(others)
        ingested = sum(count for (count,) in db.query(m.UsageCounter.traces_ingested).filter_by(organization_id="org"))
        assert ingested == 3 + len(others) + sum(result.count(202) for result in codes)


def test_budget_never_misses_experiment_cost_that_moves_during_the_check(env, monkeypatch):
    monkeypatch.setattr(eval_service, "_utcnow", lambda: MAR)
    with env.factory() as db:
        db.get(m.ExperimentRun, "p1-run1").created_at = MAR
        db.commit()
        spent = eval_service._judge_spent_this_month("p2", db)
        db.rollback()
    deletion_id = accept(env)
    moved = []

    def purge_now(conn, cursor, statement, *_):
        if "by_variant" in statement and not moved:
            moved.append(True)
            with ThreadPoolExecutor() as pool:
                assert pool.submit(work, env).result(60) == {deletion_id: "completed"}

    event.listen(env.engine, "after_cursor_execute", purge_now)
    try:
        with env.factory() as db:
            during = eval_service._judge_spent_this_month("p2", db)
    finally:
        event.remove(env.engine, "after_cursor_execute", purge_now)
    with env.factory() as db:
        after = eval_service._judge_spent_this_month("p2", db)
    assert moved and during >= after == pytest.approx(spent, abs=1e-6)

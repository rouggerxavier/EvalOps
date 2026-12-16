"""D3: deleting a project or an organization, on SQLite with foreign keys and on PostgreSQL 16."""
import asyncio
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import event, text

from app import models as m
from app.api import routes_phase5, routes_rubrics
from app.config import exports_dir
from app.db import Base
from app.deps import get_current_user
from app.domain.services import deletion_service as deletion, eval_service, usage_service
from app.domain.tasks.runner_control import authenticate_runner
from app.maintenance import cleanup
from app.ownership import load_project
from app.schemas import PromptVersionCreate, RubricVersionCreate
from app.workers import deletion_worker, maintenance_worker, replay_worker
from deletion_helpers import JAN, KEPT, KEYS, MAR, SECRET, accept, fill_everything, request, work
from test_audit_read_key_and_prompt_refs import RUBRIC
from retention_helpers import add_trace, headers, pg_env, purged_costs, retention_env, snapshot  # noqa: F401

ORGANIZATION_TABLES = {"organizations", "usage_counters", "organization_execution_accounts", "deletion_jobs", "audit_logs"}
GLOBAL_TABLES = {"users", "password_resets", "plans", "revoked_tokens"}  # never reached by a project or organization ID


@pytest.fixture
def env(retention_env, tmp_path, monkeypatch):  # noqa: F811
    fill_everything(retention_env, tmp_path, monkeypatch)
    return retention_env


def belonging(rows, *tokens):
    """Split a snapshot: rows whose primary key names one of the tokens, and all the others."""
    mine, others = {}, {}
    for table in Base.metadata.sorted_tables:
        for row in rows[table.name]:
            key = [str(row._mapping[column]) for column in table.primary_key.columns]
            (mine if any(token in part for token in tokens for part in key) else others).setdefault(table.name, []).append(row)
    return mine, others


def budget_spent(env, monkeypatch, when, project="p2"):
    monkeypatch.setattr(eval_service, "_utcnow", lambda: when)
    with env.factory() as db:
        return round(eval_service._judge_spent_this_month(project, db), 6)


def job(env, deletion_id):
    with env.factory() as db:
        return db.get(m.DeletionJob, deletion_id)


def test_project_deletion_keeps_only_its_financial_record_and_touches_no_other_row(env, monkeypatch):
    before = snapshot(env)
    mine, others = belonging(before, "p1")
    spent = [budget_spent(env, monkeypatch, when) for when in (JAN, MAR)]
    assert spent == [0.746914, 3.51]  # both projects' evaluations and experiments, replays and earlier purges

    deletion_id = accept(env)
    assert work(env) == {deletion_id: "completed"}

    kept, still_others = belonging(snapshot(env), "p1")
    assert set(kept) == KEPT
    jobs, audit = still_others.pop("deletion_jobs"), {row.id for row in others["audit_logs"]}
    records = [row for row in still_others["audit_logs"] if row.id not in audit]
    still_others["audit_logs"] = [row for row in still_others["audit_logs"] if row.id in audit]
    counters = still_others.pop("usage_counters")
    assert [row for row in counters if row.organization_id == "foreign"] == [
        row for row in others["usage_counters"] if row.organization_id == "foreign"]
    del others["usage_counters"]
    assert still_others == others, "another project, the organization or another organization changed"

    # Guarded rows stay exactly as they were; the rest of the record is only references and money.
    for table in KEPT - {"projects", "runner_credentials"}:
        assert kept[table] == [row for row in mine[table] if "bare" not in str(row) and "idle" not in str(row)], table
    (credential,) = kept["runner_credentials"]
    assert (credential.id, credential.prefix, credential.hash) == ("p1-cred-used", "", "") and credential.revoked_at
    (project,) = kept["projects"]
    assert (project.name, project.slug, project.description, project.trace_retention_days) == ("Projeto excluído", "excluido-p1", None, None)
    (record,) = records
    assert (record.action, record.actor_user_id, record.target_type, record.target_id, record.payload) == (
        "project.deleted", "owner", "project", "p1", {})
    (done,) = jobs
    assert (done.id, done.status, done.requested_by, done.reason) == (deletion_id, "completed", "owner", None)
    assert done.completed_at and done.deleted_rows > 40

    assert [budget_spent(env, monkeypatch, when) for when in (JAN, MAR)] == spent
    assert purged_costs(env) == {"2026-01": Decimal("0.373457"), "2026-03": Decimal("1.51")}
    assert sorted(path.name for path in exports_dir().iterdir()) == ["p2-export.jsonl", "pf-export.jsonl"]
    with env.factory() as db:  # the slug is free again
        db.add(m.Project(id="again", organization_id="org", name="p1", slug="p1"))
        db.commit()


def test_organization_deletion_keeps_only_its_financial_record_and_no_user_is_removed(env):
    before = snapshot(env)
    _, others = belonging(before, "p1", "p2", "org")
    foreign_only = {table: [row for row in rows if "foreign" in str(row) or "pf" in str(row)] for table, rows in others.items()}
    earlier = accept(env, "p2")
    deletion_id = accept(env, org="org")
    assert work(env)[deletion_id] == "completed"

    after = snapshot(env)
    mine, still_others = belonging(after, "p1", "p2", "org")
    for table, rows in foreign_only.items():
        assert [row for row in still_others.get(table, []) if row in rows] == rows, table
    assert after["users"] == before["users"]
    assert [row.id for row in after["plans"]] == ["plan-org-foreign", "plan-shared"]
    assert after["memberships"] == [row for row in before["memberships"] if row.organization_id == "foreign"]

    assert set(mine) - {"plans"} | {"audit_logs", "deletion_jobs"} == KEPT | ORGANIZATION_TABLES
    assert {row.name for row in mine["projects"]} == {"Projeto excluído"}
    (organization,) = mine["organizations"]
    assert (organization.name, organization.slug) == ("Organização excluída", "excluida-org") and organization.archived_at
    assert [row for row in after["audit_logs"] if row.organization_id == "org"] == [
        row for row in after["audit_logs"] if (row.action, row.actor_user_id, row.target_id, row.payload) == ("organization.deleted", "owner", "org", {})]
    assert [row.id for row in after["deletion_jobs"]] == [deletion_id] and earlier != deletion_id
    assert purged_costs(env) == {"2026-01": Decimal("0.746914"), "2026-03": Decimal("3.01")}
    assert [path.name for path in exports_dir().iterdir()] == ["pf-export.jsonl"]


def test_every_table_is_seeded_so_a_new_one_must_be_classified(env):
    """A table this suite does not fill could leave content behind without any test noticing."""
    mine, _ = belonging(snapshot(env), "p1", "org")
    assert {table.name for table in Base.metadata.sorted_tables} - set(mine) == GLOBAL_TABLES - {"plans"} | {"deletion_jobs"}


def test_content_only_survives_in_guarded_rows(env):
    """The exact columns the runbook and the pull request declare."""
    accept(env, org="org")
    work(env)
    found = {(table, column) for table, rows in belonging(snapshot(env), "p1", "p2", "org")[0].items() for row in rows
             for column, value in row._mapping.items() if SECRET in json.dumps(value, default=str, ensure_ascii=False)}
    assert found == {("executions", "manifest_content"), ("execution_attempts", "result_content"), ("execution_late_reports", "content"),
                     ("execution_reconciliations", "reason")}


def test_acceptance_closes_every_door_at_once(env):
    key = {"X-EvalOps-Key": KEYS["p1"]}
    client, session = env.client, headers()
    doors = (
        lambda: client.get("/v1/traces/p1-t1", headers=session), lambda: client.get("/v1/traces", params={"project_id": "p1"}, headers=session),
        lambda: client.patch("/v1/projects/p1", headers=session, json={"name": "Outro"}),
        lambda: client.post("/v1/traces/p1-t1/flags", headers=session, json={"reason": "manual"}),
        lambda: client.get("/v1/datasets/p1-data/items", headers=session), lambda: client.get("/v1/investigations/p1-inv", headers=session),
        lambda: client.post("/v1/traces", headers=key, json={"traces": []}), lambda: client.get("/v1/traces/p1-t1", headers=key),
        lambda: client.get("/v1/resolve", params={"org_slug": "org", "project_slug": "p1"}, headers=session),
    )
    assert {door().status_code for door in doors} <= {200, 201, 202}, "the doors must be open before"
    accept(env)
    assert [door().status_code for door in doors] == [404] * len(doors)
    assert client.get("/v1/traces/p2-t1", headers=session).status_code == 200
    assert client.post("/v1/traces", headers={"X-EvalOps-Key": KEYS["p2"]}, json={"traces": []}).status_code == 202
    assert [row["id"] for row in client.get("/v1/projects", params={"organization_id": "org"}, headers=session).json()["data"]] == ["p2"]


def test_closed_organization_disappears_for_every_member(env):
    client = env.client
    accept(env, org="org")
    for user in ("owner", "member"):
        for path in ("/v1/organizations/org/members", "/v1/organizations/org/usage", "/v1/organizations/org/invitations",
                     "/v1/organizations/org/deletion-preview", "/v1/traces/p2-t1"):
            assert client.get(path, headers=headers(user)).status_code == 404, path
        assert client.get("/v1/me", headers=headers(user)).json()["organizations"] == []
    assert client.get("/v1/traces/p2-t1", headers={"X-EvalOps-Key": KEYS["p2"]}).status_code == 404
    assert client.post("/v1/projects", headers=headers(), json={"organization_id": "org", "name": "Novo", "slug": "novo"}).status_code == 404
    assert client.patch("/v1/organizations/org/members/member", headers=headers(), json={"role": "viewer"}).status_code == 404
    assert client.get("/v1/me", headers=headers("outsider")).json()["organizations"][0]["id"] == "foreign"
    with env.factory() as db, pytest.raises(HTTPException) as refused:
        authenticate_runner(db, "p1-runner-used", "anything")
    assert refused.value.status_code == 401


def test_runner_of_a_closed_project_is_refused(env):
    from app.security import hash_api_key
    with env.factory() as db:
        db.query(m.RunnerCredential).filter_by(id="p1-cred-used").update({"prefix": "evr_0123456789", "hash": hash_api_key("evr_0123456789abc")})
        db.commit()
        assert authenticate_runner(db, "p1-runner-used", "evr_0123456789abc")[0].id == "p1-runner-used"
    accept(env)
    with env.factory() as db, pytest.raises(HTTPException):
        authenticate_runner(db, "p1-runner-used", "evr_0123456789abc")


@pytest.mark.parametrize("options,status", [
    ({"user": "member"}, 403), ({"user": "outsider"}, 404), ({"project": "missing"}, 404), ({"slug": "P1"}, 422), ({"slug": "p1 "}, 422),
    ({"org": "org", "user": "member"}, 403), ({"org": "org", "user": "outsider"}, 404), ({"org": "org", "slug": "p1"}, 422),
])
def test_only_an_owner_who_types_the_slug_is_accepted(env, options, status):
    before = snapshot(env)
    assert request(env, **options).status_code == status
    for path in ("/v1/projects/p1/deletion", "/v1/organizations/org/deletion"):
        denied = env.client.post(path, headers={"X-EvalOps-Key": KEYS["p1"]}, json={"confirm_slug": "p1"})
        assert denied.status_code == 401
    assert snapshot(env) == before


def test_repeated_request_returns_the_same_job_and_only_to_who_may_see_it(env):
    with env.factory() as db:
        db.add(m.User(id="second", email="second@example.invalid", name="second"))
        db.flush()
        db.add(m.Membership(user_id="second", organization_id="org", role="owner"))
        db.commit()
    deletion_id = accept(env)
    assert accept(env) == deletion_id == accept(env, user="second")
    assert [request(env, user=user).status_code for user in ("member", "outsider")] == [404, 404]
    status = f"/v1/deletions/{deletion_id}"
    assert [env.client.get(status, headers=headers(user)).status_code for user in ("owner", "second", "member", "outsider")] == [200, 200, 404, 404]
    work(env)
    assert accept(env) == deletion_id, "a finished deletion is not a new one"
    body = env.client.get(status, headers=headers()).json()
    assert (body["status"], body["target_id"], body["reason"]) == ("completed", "p1", None) and body["completed_at"]

    whole = accept(env, org="org")
    work(env)
    assert accept(env, org="org") == whole
    # The organization took the memberships with it: only who asked can still read the result.
    assert [env.client.get(f"/v1/deletions/{whole}", headers=headers(user)).status_code for user in ("owner", "second")] == [200, 404]


@pytest.mark.parametrize("change,code", [
    (lambda db: db.add(m.Execution(id="p1-live", project_id="p1", environment="dev", origin="controlled_runner", mode="fixture",
                                   status="queued", manifest_hash="h", manifest_content="", access_label={}, created_by="owner")), "executions_in_flight"),
    (lambda db: db.add(m.ExecutionLease(execution_id="p1-bare", project_id="p1", attempt_id="live", runner_id="p1-runner-used",
                                        credential_id="p1-cred-used", claim_key="live", token_hash="t", state="active", expires_at=MAR)),
     "execution_leases_active"),
    (lambda db: setattr(db.get(m.ExecutionReservation, "p1-exec"), "state", "reserved"), "execution_reservations_held"),
    (lambda db: setattr(db.get(m.ExecutionReservation, "p1-exec"), "state", "unknown"), "executions_uncertain"),
])
def test_unfinished_or_uncertain_execution_refuses_the_deletion_with_the_list(env, change, code):
    with env.factory() as db:
        change(db)
        db.commit()
    before = snapshot(env)
    expected = {"detail": {"error": "deletion_blocked", "pending": [{"code": code, "count": 1}]}}
    for options in ({}, {"org": "org"}):
        refused = request(env, **options)
        assert (refused.status_code, refused.json()) == (409, expected)
    assert snapshot(env) == before
    accept(env, "p2")  # the other project has nothing pending


def test_finished_execution_with_unknown_cost_does_not_block_and_stays_unknown(env):
    """Only an uncertain execution can be reconciled: blocking on this one would last forever."""
    with env.factory() as db:
        db.add(m.ExecutionReservation(execution_id="p1-bare", project_id="p1", organization_id="org", period="2026-03", reserved_units=5,
                                      slots=1, active=False, state="unknown"))
        db.commit()
    accept(env)
    assert set(work(env).values()) == {"completed"}
    with env.factory() as db:
        row = db.get(m.ExecutionReservation, "p1-bare")
        assert (row.state, row.reserved_units, db.get(m.Execution, "p1-bare").status) == ("unknown", 5, "succeeded")


def test_authority_is_checked_again_when_the_work_starts(env):
    before = snapshot(env)
    for options in ({}, {"org": "org"}):
        deletion_id = accept(env, **options)
        with env.factory() as db:
            db.get(m.Membership, ("owner", "org")).role = "member"
            db.commit()
        assert work(env) == {deletion_id: "cancelled"}
        assert job(env, deletion_id).reason == "authority_lost"
        with env.factory() as db:
            db.get(m.Membership, ("owner", "org")).role = "owner"
            db.commit()
    after = snapshot(env)
    for table in set(before) - {"deletion_jobs", "audit_logs"}:
        assert after[table] == before[table], table  # open again, with nothing lost
    assert env.client.get("/v1/traces/p1-t1", headers=headers()).status_code == 200
    deletion_id = accept(env)  # and it may be asked for again
    assert work(env) == {deletion_id: "completed"}


def test_losing_authority_never_reopens_a_project_archived_before_or_closed_with_its_organization(env):
    with env.factory() as db:
        db.add(m.User(id="second", email="second@example.invalid", name="second"))
        db.flush()
        db.add(m.Membership(user_id="second", organization_id="org", role="owner"))
        db.get(m.Project, "p2").archived_at = JAN
        db.commit()
    accept(env, "p2")
    accept(env, "p1")
    whole = accept(env, org="org", user="second")
    with env.factory() as db:
        db.get(m.Membership, ("owner", "org")).role = "member"
        db.commit()
        due = deletion.due_deletions(db, include_blocked=False)
        assert [deletion.run_deletion(db, deletion_id) for deletion_id in due if deletion_id != whole] == ["cancelled", "cancelled"]
        assert db.query(m.Project).filter(m.Project.organization_id == "org", m.Project.archived_at.is_(None)).count() == 0
    assert work(env) == {whole: "completed"}


def test_project_closed_by_both_deletions_reopens_only_when_both_are_cancelled(env):
    ids = [accept(env), accept(env, org="org")]
    with env.factory() as db:
        db.get(m.Membership, ("owner", "org")).role = "member"
        db.commit()
        for deletion_id, reopened in zip(ids, (False, True)):
            assert deletion.run_deletion(db, deletion_id) == "cancelled"
            assert (db.query(m.Project.archived_at).filter_by(id="p1").scalar() is None) == reopened


@pytest.mark.parametrize("options", [{}, {"org": "org"}])
def test_crash_at_any_commit_resumes_without_losing_or_doubling_cost(env, monkeypatch, options):
    original, left = deletion._commit_batch, {"commits": 0}

    def crash(db, current, deleted):
        if left["commits"] == 0:
            raise RuntimeError("the worker died")
        left["commits"] -= 1
        original(db, current, deleted)

    monkeypatch.setattr(deletion, "_commit_batch", crash)
    monkeypatch.setattr(deletion, "BATCH_SIZE", 2)
    monkeypatch.setattr(deletion, "TRACE_BATCH_SIZE", 1)
    deletion_id = accept(env, **options)
    crashes = 0
    while True:
        left["commits"] = 1  # one batch further each time
        with env.factory() as db:
            try:
                status = deletion.run_deletion(db, deletion_id)
                break
            except RuntimeError:
                crashes += 1
        assert job(env, deletion_id).status == "running" and crashes < 400
    assert status == "completed" and crashes > 20
    expected = {"2026-01": "0.746914", "2026-03": "3.01"} if options else {"2026-01": "0.373457", "2026-03": "1.51"}
    assert purged_costs(env) == {period: Decimal(cost) for period, cost in expected.items()}


def test_tick_that_waited_behind_a_long_run_gives_way(env):
    deletion_id = accept(env)
    ctx = {"db_session_factory": env.factory, "enqueue_time": m.utcnow() - timedelta(seconds=90)}
    assert asyncio.run(deletion_worker.run_deletions_job(ctx)) == {}
    assert asyncio.run(deletion_worker.run_deletions_job({**ctx, "enqueue_time": m.utcnow()})) == {deletion_id: "completed"}


def test_owner_can_retry_an_organization_deletion_that_blocks_near_the_end(env):
    with env.factory() as db:  # corrupt: another organization's plan cites this one's budget
        db.add(m.ExecutionPlan(id="pf-odd", project_id="pf", environment="dev", runner_id="pf-runner-used", policy_revision_id="pf-policy",
                               organization_budget_revision_id="budget-org", manifest_content="", manifest_hash="h", access_label={}, created_by="owner"))
        db.commit()
    deletion_id = accept(env, org="org")
    assert work(env) == {deletion_id: "blocked"}
    with env.factory() as db:
        assert job(env, deletion_id).reason == "foreign_reference"
        db.query(m.ExecutionPlan).filter_by(id="pf-odd").delete()
        db.commit()
    assert request(env, org="org").json()["status"] == "running"
    assert work(env) == {deletion_id: "completed"}


def test_crash_between_the_export_file_and_its_row_is_resumed(env, monkeypatch):
    with env.factory() as db:
        db.get(m.ExportJob, "p1-export").file_path = "storage/exports/p1-export.jsonl"
        db.commit()
    original = deletion._commit_batch

    def crash(db, current, deleted):
        if not (exports_dir() / "p1-export.jsonl").exists():
            raise RuntimeError("the worker died")
        original(db, current, deleted)

    deletion_id = accept(env)
    with monkeypatch.context() as patch:
        patch.setattr(deletion, "_commit_batch", crash)
        assert work(env) == {deletion_id: "error"}
    assert work(env) == {deletion_id: "completed"}


def test_overlapping_calls_never_move_the_same_experiment_cost_twice(env):
    if env.dialect == "postgres":
        pytest.skip("row locks make the second call wait; see test_second_worker_steps_aside_and_cost_counts_once")
    deletion_id, overlapped = accept(env), []

    def overlap(conn, cursor, statement, *_):
        if statement.startswith("DELETE FROM experiment_runs") and not overlapped:
            overlapped.append(True)
            assert work(env) == {deletion_id: "completed"}

    event.listen(env.engine, "before_cursor_execute", overlap)
    work(env)
    assert overlapped and purged_costs(env) == {"2026-01": Decimal("0.373457"), "2026-03": Decimal("1.51")}


def test_worker_stops_in_time_and_the_next_tick_continues(env, monkeypatch):
    deletion_id = accept(env)
    monkeypatch.setattr(deletion_worker, "TIME_BUDGET_SECONDS", -1)
    assert work(env) == {}
    with env.factory() as db:
        calls = iter([False] * 3 + [True] * 100)
        assert deletion.run_deletion(db, deletion_id, lambda: next(calls)) == "running"
    monkeypatch.undo()
    monkeypatch.setenv("EVALOPS_EXPORTS_DIR", str(exports_dir()))
    assert work(env) == {deletion_id: "completed"}


def test_request_that_was_already_authorized_cannot_write_after_the_acceptance(env):
    """The loaders passed before the acceptance; the flush is the last door."""
    late = {
        "row with the project": lambda db, project: db.add(m.Prompt(id="late", project_id=project.id, slug="late")),
        "project itself": lambda db, project: setattr(project, "name", "voltou"),
        "audit only": lambda db, project: db.add(m.AuditLog(id="late", organization_id="org", action="x", target_type="item", target_id="i",
                                                            payload={"project_id": project.id})),
        "audit of the project": lambda db, project: db.add(m.AuditLog(id="late", organization_id="org", action="x", target_type="project", target_id="p1")),
    }
    sessions = {}
    for name in late:
        sessions[name] = env.factory()
        sessions[name].info["project"] = load_project(sessions[name], "owner", "p1")
        sessions[name].rollback()
    accept(env)
    before = snapshot(env)
    for name, write in late.items():
        with sessions[name] as db, pytest.raises(HTTPException) as refused:
            write(db, db.info["project"])
            db.commit()
        assert refused.value.status_code == 404, name
    assert snapshot(env) == before


def test_new_version_authorized_before_the_acceptance_leaves_nothing_behind(env, monkeypatch):
    """Versions carry no project: only the project in their audit record gives them away."""
    monkeypatch.setattr(routes_phase5, "_prompt_or_404", lambda prompt_id, actor, db, permission: db.get(m.Prompt, prompt_id))
    late = {
        "prompt": lambda db, user: routes_phase5.create_prompt_version("p1-prompt", PromptVersionCreate(template="late"), user, db),
        "rubric": lambda db, user: routes_rubrics.create_rubric_version(RubricVersionCreate(yaml_source=RUBRIC), db.get(m.Rubric, "r-p1"), user, db),
    }
    accept(env)
    before = snapshot(env)
    for name, write in late.items():
        with env.factory() as db, pytest.raises(HTTPException) as refused:
            write(db, db.get(m.User, "owner"))
        assert refused.value.status_code == 404, name
    assert snapshot(env) == before


def test_closed_organization_refuses_late_rows_but_keeps_counting_cost(env):
    accept(env, org="org")
    for row in (m.Project(id="late", organization_id="org", name="late", slug="late"), m.AuditLog(id="late", organization_id="org", action="x"),
                m.Subscription(id="late", organization_id="org", plan_id="plan-shared")):
        with env.factory() as db, pytest.raises(HTTPException):
            db.add(row)
            db.commit()
    with env.factory() as db:
        usage_service.get_or_create_counter(db, "org", "2026-02")
        db.commit()


def test_quota_warning_for_a_closed_project_is_dropped_without_failing_the_others(env):
    accept(env)
    with env.factory() as db:
        db.add_all([m.Notification(id=f"{p}-late", project_id=p, kind="warn", title="Cota", meta={}) for p in ("p1", "p2")])
        db.commit()
        assert [row.id for row in db.query(m.Notification).filter(m.Notification.id.like("%-late"))] == ["p2-late"]


def test_pending_replay_gets_time_to_return_its_reservation_and_is_never_paid(env, monkeypatch):
    now = m.utcnow()
    with env.factory() as db:
        db.add(m.UsageCounter(id="now", organization_id="org", period=usage_service.current_period(now), replay_cost_usd=Decimal("0.4")))
        for name in ("settles", "abandoned"):
            db.add(m.Trace(id=f"p1-{name}", project_id="p1", organization_id="org", name="t", environment="prod", status="partial", started_at=now,
                           ended_at=now, duration_ms=0, created_at=now, metadata_json={"replay_status": "queued", "replay_reserved_usd": "0.1"}))
        db.commit()

    async def provider(*args, **kwargs):
        pytest.fail("a closed project must not call the provider")

    monkeypatch.setattr(replay_worker, "_call_provider", provider)
    deletion_id = accept(env)
    assert work(env) == {deletion_id: "running"}
    with env.factory() as db:
        assert {row.id for row in db.query(m.Trace.id).filter_by(project_id="p1")} == {"p1-settles", "p1-abandoned"}, "the rest is already gone"
    assert asyncio.run(replay_worker.replay_trace({"db_session_factory": env.factory}, "p1-abandoned", "p1-settles"))["reason"] == "project_unavailable"
    monkeypatch.setattr(deletion, "REPLAY_GRACE", timedelta(0))
    assert work(env) == {deletion_id: "completed"}
    with env.factory() as db:  # the abandoned reservation may have been spent: it stays counted
        assert db.get(m.UsageCounter, "now").replay_cost_usd == Decimal("0.3")


def test_unsafe_export_file_blocks_before_its_row_is_lost_and_a_new_request_retries(env, tmp_path):
    outside, link = tmp_path / "outside.txt", exports_dir() / "p1-export.jsonl"
    outside.write_text("not ours")
    link.unlink()
    link.symlink_to(outside)
    deletion_id = accept(env)
    assert work(env) == {deletion_id: "blocked"}
    assert job(env, deletion_id).reason == "unsafe_export_file" and outside.read_text() == "not ours"
    with env.factory() as db:
        assert db.get(m.ExportJob, "p1-export") is not None
    assert work(env) == {}, "every minute would only repeat the same failure"
    link.unlink()
    with env.factory() as db:  # whoever asked may still read it, but only an owner restarts it
        db.get(m.Membership, ("owner", "org")).role = "member"
        db.commit()
        assert request(env).json()["status"] == "blocked"
        db.get(m.Membership, ("owner", "org")).role = "owner"
        db.commit()
    assert accept(env) == deletion_id
    assert work(env) == {deletion_id: "completed"}


@pytest.mark.parametrize("stored,status", [
    (lambda folder: str(folder / "p1-export.jsonl"), "completed"), (lambda folder: "storage/exports/p1-export.jsonl", "completed"),
    (lambda folder: str(folder.parent / "before" / "p1-export.jsonl"), "blocked"),
])
def test_export_written_to_another_folder_keeps_the_only_clue_to_its_file(env, stored, status):
    with env.factory() as db:
        db.get(m.ExportJob, "p1-export").file_path = stored(exports_dir())
        db.commit()
    deletion_id = accept(env)
    assert work(env) == {deletion_id: status}
    assert job(env, deletion_id).reason == ("unsafe_export_file" if status == "blocked" else None)
    with env.factory() as db:
        assert (db.get(m.ExportJob, "p1-export") is not None) == (status == "blocked")


def test_relative_export_path_that_cannot_be_found_blocks(env):
    (exports_dir() / "p1-export.jsonl").unlink()
    with env.factory() as db:
        db.get(m.ExportJob, "p1-export").file_path = "storage/exports/p1-export.jsonl"
        db.commit()
    assert list(work(env).values()) == [] and accept(env)
    assert list(work(env).values()) == ["blocked"]


def test_audit_text_that_postgres_cannot_parse_does_not_stop_the_deletion(env):
    with env.factory() as db:
        for project in ("p1", "p2"):
            db.add(m.AuditLog(id=f"{project}-odd", organization_id="org", action="x", target_type="item", target_id="i",
                              payload={"project_id": project, "reason": "\x00 \ud83d \\u0000"}))
        db.commit()
    deletion_id = accept(env)
    assert work(env) == {deletion_id: "completed"}
    with env.factory() as db:
        assert [row.id for row in db.query(m.AuditLog.id).filter(m.AuditLog.id.like("%-odd"))] == ["p2-odd"]


def _span_child(db):
    db.add(m.Span(id="pf-child", trace_id="pf-t1", parent_span_id="p1-t1-a", type="llm", name="x", status="ok", started_at=MAR, ended_at=MAR, duration_ms=1))


def _foreign_run(db):
    db.add(m.ExperimentRun(id="pf-odd", project_id="pf", experiment_id="p1-exp", by_variant={"a": {"total_cost_usd": 9}}))


def _foreign_rubric(db):
    db.add(m.Experiment(id="pf-odd", project_id="pf", name="x", dataset_id="pf-data", rubric_id="r-p1"))


@pytest.mark.parametrize("corrupt", [_span_child, _foreign_run, _foreign_rubric])
def test_corrupt_reference_from_another_tenant_blocks_instead_of_reaching_it(env, corrupt):
    with env.factory() as db:
        corrupt(db)
        db.commit()
    _, others = belonging(snapshot(env), "p1", "org")
    deletion_id = accept(env)
    assert work(env) == {deletion_id: "blocked"}
    assert job(env, deletion_id).reason == "foreign_reference"
    _, after = belonging(snapshot(env), "p1", "org")
    after.pop("deletion_jobs")
    for table in set(others) - {"audit_logs"}:  # this organization's own counter already holds the cost of what went
        rows = [row for row in after[table] if table != "usage_counters" or row.organization_id != "org"]
        assert rows == [row for row in others[table] if row in rows] and len(rows) == len(others[table]), table


def test_preview_says_what_goes_what_stays_and_what_blocks(env):
    with env.factory() as db:
        db.get(m.ExecutionReservation, "p1-exec").state = "unknown"
        db.commit()
    body = env.client.get("/v1/projects/p1/deletion-preview", headers=headers()).json()
    assert body["execution_available"] is True
    assert [(row["code"], row["count"]) for row in body["pending"]] == [("executions_uncertain", 1)]
    assert body["kept_counts"] == {table: 1 for table in KEPT - {"projects"}}
    whole = env.client.get("/v1/organizations/org/deletion-preview", headers=headers()).json()
    assert whole["kept_counts"] == {**{table: 2 for table in KEPT - {"projects"}}, "usage_counters": 1, "organization_execution_accounts": 1}


def test_cli_dry_run_only_reads_and_apply_finishes_what_was_confirmed(env, monkeypatch, capsys):
    monkeypatch.setattr("app.db.SessionLocal", env.factory)
    assert cleanup.main(["--target", "deletions", "--apply", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["totals"]["scanned"] == 0
    accept(env)
    before, statements = snapshot(env), []
    event.listen(env.engine, "before_cursor_execute", lambda *args: statements.append(args[2].lstrip().split()[0].upper()))
    assert cleanup.main(["--json"]) == 0  # every target, dry run by default
    assert {row["target"]: row["scanned"] for row in json.loads(capsys.readouterr().out)["summaries"]}["deletions"] == 1
    assert set(statements) == {"SELECT"} and snapshot(env) == before
    assert cleanup.main(["--target", "deletions", "--apply", "--json"]) == 0
    (summary,) = json.loads(capsys.readouterr().out)["summaries"]
    assert summary["deleted_rows"] > 40 and summary["skipped_unsafe"] == summary["skipped_busy"] == 0
    assert env.client.get("/v1/traces/p1-t1", headers=headers()).status_code == 404


def test_daily_maintenance_retries_a_blocked_deletion(env):
    path = exports_dir() / "p1-export.jsonl"
    path.unlink()
    path.mkdir()
    deletion_id = accept(env)
    assert work(env) == {deletion_id: "blocked"}
    daily = lambda: asyncio.run(maintenance_worker.maintenance_cleanup_job({"db_session_factory": env.factory}))  # noqa: E731
    assert daily()["skipped_unsafe"] == 1
    path.rmdir()
    assert daily()["skipped_unsafe"] == 0 and job(env, deletion_id).status == "completed"


def test_login_opens_another_workspace_after_the_first_project_is_deleted(env):
    from app.api.routes_auth import _default_workspace_for_user
    with env.factory() as db:
        user = db.get(m.User, "owner")
        assert _default_workspace_for_user(db, user).project_id == "p1"
        db.rollback()
        accept(env)
        assert _default_workspace_for_user(db, user).project_id == "p2"
        db.rollback()
        accept(env, org="org")
        assert _default_workspace_for_user(db, user) is None

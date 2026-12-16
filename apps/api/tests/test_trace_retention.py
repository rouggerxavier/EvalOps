"""D2: opt-in physical retention of traces, on SQLite with foreign keys and on PostgreSQL 16."""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Event

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError, OperationalError

from app import models as m
from app.db import Base
from app.domain.services import eval_service, trace_retention_service as retention
from app.domain.services.sampling_service import process_sample
from app.domain.services.usage_service import current_period
from app.logging_config import _JsonFormatter
from app.maintenance import cleanup
from app.workers import maintenance_worker, replay_worker
from app.workers.evaluation_worker import _evaluate
from retention_helpers import (
    NOW, add_trace, headers, pg_env, purged_costs, retention_env, set_days, snapshot, trace_ids,  # noqa: F401
)

LABEL = {"label_schema_version": 1, "access_revision": 1, "origin_environments": ["prod"], "allowed_environments": ["prod"]}


def purge(env, **options):
    options.setdefault("dry_run", False)
    with env.factory() as db:
        return cleanup.cleanup_expired_traces(db, now=NOW, **options)


def budget_spent(env, monkeypatch, when):
    monkeypatch.setattr(eval_service, "_utcnow", lambda: when)
    with env.factory() as db:
        return round(eval_service._judge_spent_this_month("p2", db), 6)


def test_purge_deletes_the_whole_trace_and_keeps_its_cost_in_each_month(retention_env, monkeypatch):
    env = retention_env
    january, march = datetime(2026, 1, 31, 23, 30, tzinfo=timezone.utc), datetime(2026, 3, 1, 1, 0, tzinfo=timezone.utc)
    months = [january, january + timedelta(hours=1), march]  # 23:30Z and 00:30Z fall in different UTC months
    add_trace(env, "old", costs=[(months[0], "0.123456"), (months[1], "0.000001"), (march, "1.5"), (march, None), (march, "0.25")])
    add_trace(env, "recent", age_days=1, costs=[(march, "0.1")])
    add_trace(env, "sibling", project="p2", costs=[(march, "0.2")])
    add_trace(env, "foreign", project="pf", costs=[(march, "9")])
    with env.factory() as db:
        db.add(m.UsageCounter(id="march", organization_id="org", period="2026-03", traces_ingested=3, evaluations_run=7,
                              exports_created=2, spans_ingested=6, tokens_ingested=5, cost_usd=4, replay_cost_usd=Decimal("0.5")))
        db.add(m.Dataset(id="data", project_id="p1", slug="data"))
        db.flush()
        db.add(m.DatasetItem(id="copy", dataset_id="data", metadata_json={"source_trace_id": "old"}))
        db.add(m.AuditLog(id="audit", organization_id="org", action="trace.flagged", target_id="old"))
        db.add(m.ExportJob(id="export", project_id="p1", status="completed"))
        db.add(m.Notification(id="quota", project_id="p1", kind="warn", title="Cota", meta={"scope": "organization"}))
        db.commit()
    spent = [budget_spent(env, monkeypatch, when) for when in months]
    assert spent == [0.123456, 0.000001, 2.55]  # March: both projects of the organization plus replays
    before = snapshot(env)

    assert purge(env).deleted_rows == 0, "retention is off by default"
    assert snapshot(env) == before
    set_days(env, 30)
    summary = purge(env)

    assert (summary.deleted_rows, summary.errors) == (1, 0)
    assert [budget_spent(env, monkeypatch, when) for when in months] == spent
    assert purged_costs(env) == {"2026-01": Decimal("0.123456"), "2026-02": Decimal("0.000001"), "2026-03": Decimal("1.75")}
    assert purged_costs(env, "foreign") == {}
    after = snapshot(env)
    graph = {"traces", "spans", "events", "human_feedback", "trace_flags", "evaluation_runs", "evaluation_scores",
             "evaluation_sampling_jobs", "notifications"}
    for table in Base.metadata.tables:
        if table in graph:
            assert after[table] == [row for row in before[table] if not row[0].startswith("old")], table
        elif table not in {"projects", "usage_counters"}:
            assert after[table] == before[table], table
    with env.factory() as db:
        counter = db.get(m.UsageCounter, "march")
        assert (counter.traces_ingested, counter.evaluations_run, counter.exports_created, counter.spans_ingested,
                counter.tokens_ingested, counter.cost_usd, counter.replay_cost_usd) == (3, 7, 2, 6, 5, 4, Decimal("0.5"))
    assert purge(env).deleted_rows == 0
    assert snapshot(env) == after
    add_trace(env, "new", age_days=0)  # the purge freed nothing but the old identifiers
    with env.factory() as db:
        db.get(m.Trace, "new").client_trace_id = "client-old"
        db.commit()


def test_every_table_that_hangs_from_a_trace_is_deleted_explicitly():
    """SQLite runs without foreign keys in development: a new child table must join _delete_trace."""
    parents = {"traces", "spans", "evaluation_runs"}
    children = {table.name for table in Base.metadata.sorted_tables for fk in table.foreign_keys
                if fk.column.table.name in parents}
    assert children == {"spans", "events", "evaluation_runs", "evaluation_scores", "evaluation_sampling_jobs",
                        "human_feedback", "trace_flags"}


def test_without_a_period_neither_the_cron_nor_the_cli_with_apply_deletes_a_trace(retention_env, monkeypatch, capsys):
    env = retention_env
    monkeypatch.setattr("app.db.SessionLocal", env.factory)
    for project in ("p1", "p2", "pf"):  # as created: nobody set a period
        add_trace(env, f"ancient-{project}", project=project, age_days=3650, costs=[(NOW, "1")])
    add_trace(env, "hidden", age_days=3650, deleted_at=NOW)
    with env.factory() as db:
        assert {days for (days,) in db.query(m.Project.trace_retention_days)} == {None}
    before = snapshot(env)

    def run_everything():
        totals = asyncio.run(maintenance_worker.maintenance_cleanup_job({"db_session_factory": env.factory}))
        assert totals["errors"] == 0
        for target in ("all", "trace-retention"):
            assert cleanup.main(["--target", target, "--apply", "--json"]) == 0
            summaries = {row["target"]: row for row in json.loads(capsys.readouterr().out)["summaries"]}
            yield summaries["trace_retention"]["deleted_rows"], totals["deleted_rows"]

    assert list(run_everything()) == [(0, 0), (0, 0)] and snapshot(env) == before
    set_days(env, 30, "p2")  # the same runs do delete once one owner opts in, and only in that project
    assert list(run_everything()) == [(0, 1), (0, 1)]
    assert trace_ids(env) == {"ancient-p1", "ancient-pf", "hidden"}


def test_cutoff_is_inclusive_and_hidden_traces_are_included(retention_env):
    env = retention_env
    set_days(env, 30)
    cutoff = NOW - timedelta(days=30)
    add_trace(env, "at-cutoff", created_at=cutoff)
    add_trace(env, "after-cutoff", created_at=cutoff + timedelta(microseconds=1))
    add_trace(env, "hidden", deleted_at=NOW)
    add_trace(env, "other-project", project="p2")
    assert purge(env).deleted_rows == 2
    assert trace_ids(env) == {"after-cutoff", "other-project"}


def test_dry_run_only_reads_and_matches_the_real_run(retention_env):
    env = retention_env
    set_days(env, 30)
    set_days(env, 30, "pf")
    add_trace(env, "a", costs=[(NOW, "1")])
    add_trace(env, "foreign", project="pf")
    add_trace(env, "replay", metadata_json={"replay_status": "running"})
    before, statements = snapshot(env), []
    event.listen(env.engine, "before_cursor_execute", lambda *args: statements.append(args[2].lstrip().split()[0].upper()))
    forecast = purge(env, dry_run=True)
    assert set(statements) == {"SELECT"}
    assert snapshot(env) == before
    assert (forecast.scanned, forecast.deleted_rows, forecast.skipped_pending) == (3, 2, 1)
    real = purge(env)
    assert {**real.as_dict(), "dry_run": True} == forecast.as_dict()


def test_blocked_first_windows_do_not_stop_cron_nor_limited_cli(retention_env, monkeypatch):
    env = retention_env
    monkeypatch.setattr(retention, "WINDOW_SIZE", 2)
    monkeypatch.setattr(maintenance_worker, "CLEANUP_BATCH_SIZE", 2)
    set_days(env, 30)
    same_instant = NOW - timedelta(days=200)
    for index in range(5):
        add_trace(env, f"stuck{index}", created_at=same_instant, metadata_json={"replay_status": "queued"})
    for index in range(5):
        add_trace(env, f"free{index}", age_days=100 - index)
    limited = purge(env, limit=2)
    assert (limited.deleted_rows, limited.skipped_pending) == (2, 5)
    assert trace_ids(env) == {*(f"stuck{i}" for i in range(5)), "free2", "free3", "free4"}
    totals = asyncio.run(maintenance_worker.maintenance_cleanup_job({"db_session_factory": env.factory}))
    assert (totals["deleted_rows"], totals["skipped_pending"], totals["errors"]) == (3, 5, 0)
    assert trace_ids(env) == {f"stuck{i}" for i in range(5)}


def test_worker_log_says_what_was_deleted_and_what_failed(retention_env, monkeypatch):
    env = retention_env
    set_days(env, 30)
    for index in range(3):
        add_trace(env, f"t{index}", age_days=100 - index)
    original, lines = retention._delete_trace, []

    def fail(db, trace, run_ids):
        if trace.id == "t1":
            raise OperationalError("synthetic", {}, Exception("lost"))
        original(db, trace, run_ids)

    class Lines(logging.Handler):
        def emit(self, record):
            lines.append(json.loads(self.format(record)))

    handler, logger = Lines(), logging.getLogger("evalops")
    handler.setFormatter(_JsonFormatter())
    monkeypatch.setattr(retention, "_delete_trace", fail)
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        asyncio.run(maintenance_worker.maintenance_cleanup_job({"db_session_factory": env.factory}))
        monkeypatch.setattr(maintenance_worker, "cleanup_expired_traces", lambda *args, **kwargs: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            asyncio.run(maintenance_worker.maintenance_cleanup_job({"db_session_factory": env.factory}))
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
    messages = {line["event"]: line["msg"] for line in lines}
    assert messages["maintenance.cleanup.trace_retention_failed"].endswith("trace_id=t1 error=OperationalError")
    for event in ("maintenance.cleanup.trace_retention", "maintenance.cron_done"):
        counts = json.loads(messages[event].removeprefix(event))
        assert (counts["deleted_rows"], counts["errors"]) == (2, 1)
    assert messages["maintenance.cron_failed"].endswith("error=ZeroDivisionError")


def test_stopped_worker_loop_ends_the_purge_after_the_current_trace(retention_env, monkeypatch):
    env = retention_env
    set_days(env, 30)
    for index in range(3):
        add_trace(env, f"t{index}", age_days=100 - index)
    original_delete, original_totals = retention._delete_trace, maintenance_worker._totals
    entered, release, finished = Event(), Event(), Event()

    def pause(db, trace, run_ids):
        entered.set()
        assert release.wait(15)
        original_delete(db, trace, run_ids)

    def totals(summaries):
        finished.set()
        return original_totals(summaries)

    monkeypatch.setattr(retention, "_delete_trace", pause)
    monkeypatch.setattr(maintenance_worker, "_totals", totals)
    monkeypatch.setattr(maintenance_worker, "REPORT_AFTER_SECONDS", 0.05)

    async def worker():
        status = await maintenance_worker.maintenance_cleanup_job({"db_session_factory": env.factory})
        assert await asyncio.to_thread(entered.wait, 15)
        return status

    loop = asyncio.new_event_loop()  # like arq, which stops its loop without waiting for the executor
    try:
        assert loop.run_until_complete(worker()) == {"status": "running"}
    finally:
        loop.close()
        release.set()
    assert finished.wait(15)
    assert trace_ids(env) == {"t1", "t2"}


@pytest.mark.parametrize("stage", ["before-delete", "before-commit"])
def test_failure_rolls_back_cost_and_rows_then_the_retry_counts_once(retention_env, monkeypatch, stage):
    env = retention_env
    set_days(env, 30)
    add_trace(env, "broken", age_days=101, costs=[(NOW, "0.4")])
    add_trace(env, "fine", age_days=100, costs=[(NOW, "0.6")])
    before = {name: rows for name, rows in snapshot(env).items() if name != "usage_counters"}
    original = retention._delete_trace

    def fail(db, trace, run_ids):
        if trace.id == "broken":
            if stage == "before-commit":
                original(db, trace, run_ids)
            raise OperationalError("synthetic", {}, Exception("lost"))
        original(db, trace, run_ids)

    with monkeypatch.context() as patch:
        patch.setattr(retention, "_delete_trace", fail)
        summary = purge(env)
    assert (summary.deleted_rows, summary.errors) == (1, 1)
    assert purged_costs(env) == {"2026-03": Decimal("0.6")}
    after = snapshot(env)
    assert [row for row in after["evaluation_runs"] if row.id.startswith("broken")] == [
        row for row in before["evaluation_runs"] if row.id.startswith("broken")]
    assert len(after["spans"]) == 2 and trace_ids(env) == {"broken"}
    assert purge(env).deleted_rows == 1
    assert purged_costs(env) == {"2026-03": Decimal("1.0")}


@pytest.mark.parametrize("anomaly", ["parent", "fallback", "run-project", "sampling-project", "sampling-run", "flag-org", "trace-org"])
def test_rows_tied_to_another_owner_block_the_purge(retention_env, anomaly):
    env = retention_env
    set_days(env, 30)
    add_trace(env, "target", costs=[(NOW, "1")])
    add_trace(env, "alien", project="pf", age_days=1, costs=[(NOW, "2")])
    add_trace(env, "free", age_days=99)
    with env.factory() as db:
        if anomaly == "parent":
            db.get(m.Span, "alien-a").parent_span_id = "target-a"
        elif anomaly == "fallback":
            db.get(m.Span, "alien-a").fallback_from_span_id = "target-b"
        elif anomaly == "run-project":
            db.get(m.EvaluationRun, "target-run1").project_id = "pf"
        elif anomaly == "sampling-project":
            db.get(m.EvaluationSamplingJob, "target").project_id = "pf"
        elif anomaly == "sampling-run":
            db.get(m.EvaluationSamplingJob, "alien").run_id = "target-run1"
        elif anomaly == "flag-org":
            db.get(m.TraceFlag, "target-flag").org_id = "foreign"
        else:
            db.get(m.Trace, "target").organization_id = "foreign"
        db.commit()
    before = {name: [row for row in rows if not str(row[0]).startswith("free")] for name, rows in snapshot(env).items()
              if name != "usage_counters"}
    for dry_run in (True, False):
        summary = purge(env, dry_run=dry_run)
        assert (summary.deleted_rows, summary.skipped_unsafe, summary.unsafe_ids) == (1, 1, ["target"])
    after = snapshot(env)
    assert {name: after[name] for name in before} == before
    assert purged_costs(env) == purged_costs(env, "foreign") == {}


@pytest.mark.parametrize("kind", ["item", "investigation", "execution"])
def test_active_trace_cited_by_classified_evidence_is_kept(retention_env, kind):
    env = retention_env
    set_days(env, 30)
    for trace_id in ("tr_1", "trX1"):  # "_" must not behave as a LIKE wildcard
        add_trace(env, trace_id)
    label = {**LABEL, "source_refs": ["dataset:data", "trace:tr_1"]}
    with env.factory() as db:
        db.add(m.Dataset(id="data", project_id="p1", slug="data"))
        db.flush()
        if kind == "item":
            db.add(m.DatasetItem(id="case", dataset_id="data", access_label=label))
        elif kind == "investigation":
            db.add(m.Investigation(id="case", project_id="p1", environment="prod", revision=1, state={}, access_label=label))
        else:
            db.add(m.Execution(id="case", project_id="p1", environment="prod", mode="application_adapter", status="succeeded",
                               manifest_hash="sha256:" + "0" * 64, manifest_content="{}", access_label=label, created_by="owner"))
        db.commit()
    summary = purge(env)
    assert (summary.deleted_rows, summary.skipped_referenced) == (1, 1)
    assert trace_ids(env) == {"tr_1"}
    with env.factory() as db:  # hiding already closes the evidence, so it also releases the trace
        db.get(m.Trace, "tr_1").deleted_at = NOW
        db.commit()
    assert purge(env).deleted_rows == 1


@pytest.mark.parametrize("days", [None, 1000])
def test_turning_off_or_extending_during_a_run_stops_the_next_delete(retention_env, monkeypatch, days):
    env = retention_env
    set_days(env, 30)
    for index in range(4):
        add_trace(env, f"t{index}", age_days=100 - index)
    original = retention.purge_trace

    def change_after_first(db, project_id, trace_id, now, *, dry_run):
        outcome = original(db, project_id, trace_id, now, dry_run=dry_run)
        if trace_id == "t0":
            set_days(env, days)
        return outcome

    monkeypatch.setattr(retention, "purge_trace", change_after_first)
    summary = purge(env)
    assert (summary.deleted_rows, summary.errors) == (1, 0)
    assert trace_ids(env) == {"t1", "t2", "t3"}


def test_jobs_delivered_after_the_purge_never_call_a_provider(retention_env, monkeypatch):
    env = retention_env
    set_days(env, 30)
    add_trace(env, "origin")
    period = current_period(NOW)
    add_trace(env, "placeholder", created_at=NOW, metadata_json={
        "replay_of": "origin", "replay_status": "queued", "replay_reserved_usd": "0.5"})
    with env.factory() as db:
        replay_worker.book_replay_cost(db, "org", period, Decimal("0.5"))
        db.commit()

    def unexpected(*args, **kwargs):
        pytest.fail("provider called for a purged trace")

    monkeypatch.setitem(eval_service.REGISTRY, "length_bounds", unexpected)
    monkeypatch.setattr(replay_worker, "_call_provider", unexpected)
    assert purge(env).deleted_rows == 1
    assert _evaluate(env.factory, "origin", "r-p1", 1, "batch") == {"status": "skipped", "reason": "not_found"}
    assert process_sample(env.factory, "origin") == {"status": "skipped", "reason": "not_found"}
    result = asyncio.run(replay_worker.replay_trace({"db_session_factory": env.factory}, "origin", "placeholder"))
    assert result == {"status": "failed", "reason": "original_trace_not_found"}
    with env.factory() as db:
        assert db.query(m.UsageCounter.replay_cost_usd).filter_by(organization_id="org", period=period).scalar() == 0


def test_cli_simulates_by_default_and_reports_no_content(retention_env, monkeypatch, capsys):
    env = retention_env
    monkeypatch.setattr("app.db.SessionLocal", env.factory)
    monkeypatch.setattr(cleanup, "_now", lambda now: now or NOW)
    set_days(env, 30)
    add_trace(env, "old", costs=[(NOW, "1")])
    assert cleanup.main(["--target", "trace-retention", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["dry_run"], payload["totals"]["deleted_rows"]) == (True, 1)
    assert "private" not in json.dumps(payload) and trace_ids(env) == {"old"}
    assert cleanup.main(["--target", "trace-retention", "--apply"]) == 0
    assert "target=trace_retention scanned=1 deleted_rows=1" in capsys.readouterr().out
    assert trace_ids(env) == set()


@pytest.mark.parametrize("days", [0, -1, 36501])
def test_database_rejects_periods_outside_the_contract(retention_env, days):
    with pytest.raises(IntegrityError):
        set_days(retention_env, days)


# HTTP contract. Roles, API keys and outsiders are covered by the permission matrix.

URL = "/v1/projects/p1/trace-retention"


def put(env, days, expected, confirm=None, user="owner"):
    body = {"days": days, "expected_current_days": expected}
    if confirm is not None:
        body["confirm_historical_deletion"] = confirm
    return env.client.put(URL, headers=headers(user), json=body)


def stored_days(env):
    with env.factory() as db:
        return db.get(m.Project, "p1").trace_retention_days


def test_preview_counts_only_this_project_and_writes_nothing(retention_env):
    env = retention_env
    now = m.utcnow()
    add_trace(env, "old", created_at=now - timedelta(days=40))
    add_trace(env, "hidden", created_at=now - timedelta(days=40), deleted_at=now)
    add_trace(env, "recent", created_at=now)
    add_trace(env, "sibling", project="p2", created_at=now - timedelta(days=40))
    before = snapshot(env)
    body = env.client.post(f"{URL}/preview", headers=headers(), json={"days": 30}).json()
    assert (body["current_days"], body["proposed_days"], body["eligible_traces"]) == (None, 30, 2)
    assert datetime.fromisoformat(body["as_of"]) - datetime.fromisoformat(body["cutoff"]) == timedelta(days=30)
    assert {"audit_logs", "exports", "backups", "dataset_copies", "traces_cited_as_evidence"} <= set(body["excluded_scopes"])
    off = env.client.post(f"{URL}/preview", headers=headers(), json={"days": None}).json()
    assert (off["cutoff"], off["eligible_traces"]) == (None, 0)
    assert snapshot(env) == before


def test_activation_and_reduction_need_confirmation_and_never_purge(retention_env):
    env = retention_env
    add_trace(env, "old", created_at=m.utcnow() - timedelta(days=400))
    assert put(env, 90, None).json() == {"detail": "retention_confirmation_required"}
    assert put(env, 90, None, False).status_code == 409
    assert stored_days(env) is None
    active = put(env, 90, None, True)
    assert active.status_code == 200 and active.json()["current_days"] == 90 and active.json()["cutoff"]
    assert put(env, 89, 90).json() == {"detail": "retention_confirmation_required"}
    assert put(env, 120, 90).status_code == 200  # keeps more: nothing to confirm
    assert put(env, 120, 120).status_code == 200
    assert put(env, 30, 90, True).json() == {"detail": "retention_changed"}
    assert stored_days(env) == 120
    assert put(env, None, 120).json()["cutoff"] is None
    assert stored_days(env) is None and trace_ids(env) == {"old"}
    with env.factory() as db:
        changes = [row.payload for row in db.query(m.AuditLog).filter_by(action="trace_retention.updated", actor_user_id="owner")]
    assert sorted(changes, key=str) == sorted([{"from": None, "to": 90}, {"from": 90, "to": 120}, {"from": 120, "to": None}], key=str)
    projects = env.client.get("/v1/projects?organization_id=org", headers=headers()).json()["data"]
    assert {project["id"]: project["trace_retention_days"] for project in projects} == {"p1": None, "p2": None}


@pytest.mark.parametrize("body", [
    {}, {"days": 30}, {"days": 0, "expected_current_days": None}, {"days": -1, "expected_current_days": None},
    {"days": 36501, "expected_current_days": None}, {"days": 1.5, "expected_current_days": None},
    {"days": "30", "expected_current_days": None}, {"days": True, "expected_current_days": None},
    {"days": 30, "expected_current_days": None, "confirm_historical_deletion": "yes"},
    {"days": 30, "expected_current_days": None, "force": True},
])
def test_invalid_configuration_is_rejected(retention_env, body):
    assert retention_env.client.put(URL, headers=headers(), json=body).status_code == 422
    assert stored_days(retention_env) is None


def test_other_tenants_and_lower_roles_cannot_reach_the_configuration(retention_env):
    env = retention_env
    assert put(env, 30, None, True, user="member").status_code == 403
    assert put(env, 30, None, True, user="outsider").status_code == 404
    assert env.client.post(f"{URL}/preview", headers=headers("outsider"), json={"days": 1}).status_code == 404
    assert stored_days(env) is None


def test_owner_demoted_after_authorization_cannot_write(retention_env, monkeypatch):
    from app.api import routes_retention
    env = retention_env
    original = routes_retention.owner_lock

    def demote_first(db, org_id, actor_id):
        with env.factory() as other:
            other.get(m.Membership, ("owner", "org")).role = "member"
            other.commit()
        return original(db, org_id, actor_id)

    monkeypatch.setattr(routes_retention, "owner_lock", demote_first)
    assert put(env, 30, None, True).status_code == 403
    assert stored_days(env) is None

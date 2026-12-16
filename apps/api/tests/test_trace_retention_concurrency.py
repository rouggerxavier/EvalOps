"""D2 on PostgreSQL 16: cleaners, workers, ingestion and configuration changes racing for the same rows."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from threading import Event
from time import monotonic, sleep

import pytest
from sqlalchemy import text

from app import models as m
from app.api import routes_sampling
from app.domain.evaluators.base import EvaluatorResult
from app.domain.services import eval_service, trace_retention_service as retention
from app.domain.services.sampling_service import process_sample
from app.domain.services.trace_lock_service import trace_execution_lock
from app.domain.services.usage_service import current_period
from app.domain.tasks import service as task_service
from app.maintenance import cleanup
from app.security import generate_api_key, hash_api_key
from app.workers import replay_worker
from app.workers.evaluation_worker import _evaluate
from retention_helpers import NOW, add_trace, headers, pg_env, purged_costs, set_days, trace_ids  # noqa: F401

WAIT = 15


def purge(env):
    with env.factory() as db:
        return cleanup.cleanup_expired_traces(db, now=NOW, dry_run=False)


def advisory_locks(env):
    with env.engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND database ="
                                 " (SELECT oid FROM pg_database WHERE datname = current_database())")).scalar()


def wait_until_blocked(env, running, waiting=1):
    """Return once ``waiting`` connections wait for a row lock, so the race under test is really happening."""
    deadline = monotonic() + WAIT
    with env.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        while conn.execute(text("SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted")).scalar() < waiting:
            assert monotonic() < deadline and not running.done()
            sleep(0.02)


@contextmanager
def paused_purge(env, monkeypatch, trace_id, *, after_delete=False):
    """Run a cleanup in a thread and stop it inside the transaction that deletes ``trace_id``."""
    entered, release = Event(), Event()
    original = retention._delete_trace

    def pause(db, trace, run_ids):
        stop_here = trace.id == trace_id and not entered.is_set()
        if after_delete:
            original(db, trace, run_ids)
        if stop_here:
            entered.set()
            assert release.wait(WAIT)
        if not after_delete:
            original(db, trace, run_ids)

    monkeypatch.setattr(retention, "_delete_trace", pause)
    with ThreadPoolExecutor() as pool:
        running = pool.submit(purge, env)
        try:
            assert entered.wait(WAIT)
            yield pool, running, release
        finally:
            release.set()


def test_second_cleaner_moves_past_the_trace_being_purged_and_cost_counts_once(pg_env, monkeypatch):
    env = pg_env
    set_days(env, 30)
    for index in range(6):
        add_trace(env, f"t{index}", age_days=100 - index, costs=[(NOW, "0.100001"), (NOW - timedelta(days=60), "0.02")])
    with paused_purge(env, monkeypatch, "t0") as (_, running, release):
        second = purge(env)
        assert (second.skipped_busy, second.deleted_rows, second.errors) == (1, 5, 0)
        release.set()
        first = running.result(WAIT)
    assert (first.deleted_rows, first.errors) == (1, 0)
    assert trace_ids(env) == set()
    assert purged_costs(env) == {"2026-01": Decimal("0.12"), "2026-03": Decimal("0.600006")}
    assert advisory_locks(env) == 0


def test_simultaneous_cleaners_share_the_work_without_losing_or_doubling_cost(pg_env):
    env = pg_env
    for project in ("p1", "p2"):  # two projects feed the same organization counters
        set_days(env, 30, project)
        for index in range(12):
            add_trace(env, f"{project}-{index}", project=project, age_days=100 - index,
                      costs=[(NOW, "0.01"), (NOW - timedelta(days=60), "0.003")])
    with ThreadPoolExecutor(3) as pool:
        summaries = [future.result(60) for future in [pool.submit(purge, env) for _ in range(3)]]
    assert sum(s.errors for s in summaries) == 0
    leftover = len(trace_ids(env))  # each cleaner skips what another one holds
    assert sum(s.deleted_rows for s in summaries) == 24 - leftover
    assert purge(env).deleted_rows == leftover and trace_ids(env) == set()
    assert purged_costs(env) == {"2026-01": Decimal("0.072"), "2026-03": Decimal("0.24")}
    assert advisory_locks(env) == 0


@pytest.mark.parametrize("executor", ["batch", "sampling"])
def test_trace_in_evaluation_is_skipped_and_its_new_cost_survives_the_next_purge(pg_env, monkeypatch, executor):
    env = pg_env
    set_days(env, 30)
    add_trace(env, "evaluating")
    add_trace(env, "free", age_days=99)
    with env.factory() as db:
        db.get(m.EvaluationSamplingJob, "evaluating").status = "pending"
        db.commit()
    entered, release = Event(), Event()

    def provider(context, config):
        entered.set()
        assert release.wait(WAIT)
        return EvaluatorResult(score=1, passed=True, cost_usd=0.03)

    monkeypatch.setitem(eval_service.REGISTRY, "length_bounds", provider)
    run = {"batch": lambda: _evaluate(env.factory, "evaluating", "r-p1", 1, "batch"),
           "sampling": lambda: process_sample(env.factory, "evaluating")}[executor]
    with ThreadPoolExecutor() as pool:
        running = pool.submit(run)
        try:
            assert entered.wait(WAIT)
            summary = purge(env)
        finally:
            release.set()
        assert running.result(WAIT)["status"] == "completed"
    assert (summary.skipped_busy, summary.deleted_rows, summary.errors) == (1, 1, 0)
    with env.factory() as db:
        period = current_period(m.utcnow())
        assert db.query(m.EvaluationRun).filter_by(trace_id="evaluating").one().cost_usd == Decimal("0.03")
    assert purge(env).deleted_rows == 1
    assert purged_costs(env) == {period: Decimal("0.03")}


def test_replay_protects_its_origin_until_settlement(pg_env, monkeypatch):
    env = pg_env
    set_days(env, 30)
    add_trace(env, "origin")
    add_trace(env, "placeholder", age_days=99, metadata_json={"replay_of": "origin", "replay_status": "queued"})
    entered, release = Event(), Event()

    async def provider(*args, **kwargs):
        entered.set()
        assert await asyncio.to_thread(release.wait, WAIT)
        return replay_worker._ReplayResult(messages_out_text="ok", tokens_in=1, tokens_out=1, cost_usd=Decimal("0.2"),
                                           duration_ms=1, provider="p", model="m")

    monkeypatch.setattr(replay_worker, "_call_provider", provider)
    with ThreadPoolExecutor() as pool:
        running = pool.submit(lambda: asyncio.run(
            replay_worker.replay_trace({"db_session_factory": env.factory}, "origin", "placeholder")))
        try:
            assert entered.wait(WAIT)
            summary = purge(env)
        finally:
            release.set()
        assert running.result(WAIT)["status"] == "completed"
    assert (summary.skipped_busy, summary.deleted_rows) == (2, 0)
    assert purge(env).deleted_rows == 2
    with env.factory() as db:
        counter = db.query(m.UsageCounter).filter_by(organization_id="org", period=current_period(NOW - timedelta(days=99))).one()
        assert (counter.replay_cost_usd, counter.purged_evaluation_cost_usd) == (Decimal("0.2"), 0)


def test_turning_retention_off_waits_for_one_trace_and_saves_the_rest(pg_env, monkeypatch):
    env = pg_env
    set_days(env, 30)
    for index in range(4):
        add_trace(env, f"t{index}", age_days=100 - index)
    with paused_purge(env, monkeypatch, "t0") as (pool, running, release):
        request = pool.submit(lambda: env.client.put("/v1/projects/p1/trace-retention", headers=headers(),
                                                     json={"days": None, "expected_current_days": 30}))
        wait_until_blocked(env, request)
        release.set()
        assert request.result(WAIT).status_code == 200
        summary = running.result(WAIT)
    assert (summary.deleted_rows, summary.errors) == (1, 0)
    assert trace_ids(env) == {"t1", "t2", "t3"}


def test_saving_the_period_never_deadlocks_with_an_audited_project_change(pg_env, monkeypatch):
    """Sampling settings lock the project and then, through the audit row, the organization."""
    env = pg_env
    original, retention_put = routes_sampling.record_audit, []

    def race(*args, **kwargs):
        retention_put.append(pool.submit(lambda: env.client.put(
            "/v1/projects/p1/trace-retention", headers=headers(),
            json={"days": 30, "expected_current_days": None, "confirm_historical_deletion": True})))
        wait_until_blocked(env, retention_put[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(routes_sampling, "record_audit", race)
    with ThreadPoolExecutor() as pool:
        sampling = env.client.put("/v1/projects/p1/evaluation-sampling", headers=headers(), json={
            "enabled": False, "percentage": 10, "rubric_id": None, "rubric_version": None})
        saved = retention_put[0].result(WAIT)
    assert (sampling.status_code, saved.status_code) == (200, 200)


def test_saving_the_period_never_deadlocks_an_evaluation_and_the_purge(pg_env, monkeypatch):
    """The evaluation holds the usage counter that the purge wants, and its audit row wants the organization."""
    env = pg_env
    set_days(env, 30)
    add_trace(env, "old", costs=[(m.utcnow(), "0.1")])
    add_trace(env, "fresh", created_at=NOW)
    monkeypatch.setitem(eval_service.REGISTRY, "length_bounds",
                        lambda context, config: EvaluatorResult(score=1, passed=True, cost_usd=0.03))
    original, rivals = eval_service.record_audit, []

    def race(*args, **kwargs):
        if not rivals:
            rivals.append(pool.submit(purge, env))
            wait_until_blocked(env, rivals[0])
            rivals.append(pool.submit(lambda: env.client.put("/v1/projects/p1/trace-retention", headers=headers(),
                                                             json={"days": 60, "expected_current_days": 30})))
            wait_until_blocked(env, rivals[1], waiting=2)
        return original(*args, **kwargs)

    monkeypatch.setattr(eval_service, "record_audit", race)
    with ThreadPoolExecutor() as pool:
        assert _evaluate(env.factory, "fresh", "r-p1", 1, "batch")["status"] == "completed"
        summary, saved = (rival.result(WAIT) for rival in rivals)
    assert (summary.deleted_rows, summary.errors, saved.status_code) == (1, 0, 200)
    assert purged_costs(env) == {current_period(m.utcnow()): Decimal("0.1")}


@pytest.mark.parametrize("method,path,body", [
    ("POST", "/v1/traces/old/feedback", {"source": "human", "comment": "late"}),
    ("POST", "/v1/traces/old/flags", {"reason": "other", "note": "late"}),
    ("POST", "/v1/traces/bulk-flag", {"trace_ids": ["old"], "reason": "other", "note": "late"}),
    ("DELETE", "/v1/traces/old", None),
])
def test_writing_to_a_trace_being_purged_answers_not_found(pg_env, monkeypatch, method, path, body):
    env = pg_env
    set_days(env, 30)
    add_trace(env, "old")
    with paused_purge(env, monkeypatch, "old") as (pool, running, release):
        request = pool.submit(lambda: env.client.request(method, path, headers=headers(), json=body))
        wait_until_blocked(env, request)
        release.set()
        assert running.result(WAIT).deleted_rows == 1
        assert request.result(WAIT).status_code == 404


def test_marking_notifications_read_while_they_are_purged(pg_env, monkeypatch):
    env = pg_env
    set_days(env, 30)
    add_trace(env, "old", costs=[(NOW, "0.1"), (NOW, "0.2")])
    with paused_purge(env, monkeypatch, "old", after_delete=True) as (pool, running, release):
        request = pool.submit(lambda: env.client.post("/v1/projects/p1/notifications/mark-read", headers=headers(),
                                                      json={"ids": ["old-run1-notice", "old-run2-notice"]}))
        wait_until_blocked(env, request)
        release.set()
        assert running.result(WAIT).deleted_rows == 1
        response = request.result(WAIT)
    assert (response.status_code, response.json()) == (200, {"updated": 0})


def test_purge_locks_notifications_in_id_order(pg_env):
    """The same order as "mark as read": with opposite orders, two notifications of one trace would deadlock."""
    env = pg_env
    set_days(env, 30)
    add_trace(env, "old", costs=[(NOW, "0.1"), (NOW, "0.2")])
    with env.factory() as db:  # written in reverse, so a plain scan finds the second one first
        db.query(m.Notification).delete()
        for run in ("old-run2", "old-run1"):
            db.add(m.Notification(id=f"{run}-notice", project_id="p1", kind="err", title="Falha",
                                  meta={"trace_id": "old", "run_id": run}))
            db.flush()
        db.commit()
    with env.factory() as reader, ThreadPoolExecutor() as pool:
        reader.execute(text("SELECT id FROM notifications WHERE id = 'old-run1-notice' FOR UPDATE"))
        running = pool.submit(purge, env)
        wait_until_blocked(env, running)
        reader.execute(text("SELECT id FROM notifications WHERE id = 'old-run2-notice' FOR UPDATE NOWAIT"))
        reader.commit()
        assert running.result(WAIT).deleted_rows == 1


def test_trace_held_by_a_stuck_transaction_is_skipped_and_frees_the_project(pg_env, monkeypatch):
    env = pg_env
    monkeypatch.setattr(retention, "LOCK_WAIT_SECONDS", 1)
    set_days(env, 30)
    add_trace(env, "held", costs=[(NOW, "0.1")])
    add_trace(env, "free", age_days=99, costs=[(NOW, "0.2")])
    with env.factory() as stuck:
        stuck.execute(text("SELECT id FROM traces WHERE id = 'held' FOR UPDATE"))
        summary = purge(env)  # returns while the other transaction is still open
        assert (summary.skipped_busy, summary.deleted_rows, summary.errors) == (1, 1, 0)
        stuck.execute(text("SELECT id FROM projects WHERE id = 'p1' FOR UPDATE NOWAIT"))
    assert advisory_locks(env) == 0
    assert purge(env).deleted_rows == 1
    assert purged_costs(env) == {"2026-03": Decimal("0.3")}


def test_run_written_without_the_execution_lock_is_never_deleted_uncounted(pg_env, monkeypatch):
    env = pg_env
    set_days(env, 30)
    add_trace(env, "old", costs=[(NOW, "0.1")])
    original = retention.get_or_create_counter

    def intruder(db, *args, **kwargs):
        with env.factory() as other:
            other.add(m.EvaluationRun(id="intruder", project_id="p1", trace_id="old", rubric_id="r-p1", rubric_version=2,
                                      triggered_by="test", status="completed", cost_usd=Decimal("0.5"), created_at=NOW))
            other.commit()
        return original(db, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(retention, "get_or_create_counter", intruder)
        summary = purge(env)
    assert (summary.skipped_busy, summary.deleted_rows, summary.errors) == (1, 0, 0)
    assert purge(env).deleted_rows == 1
    assert purged_costs(env) == {"2026-03": Decimal("0.6")}


@pytest.mark.parametrize("first", ["citation", "purge"])
def test_citation_racing_with_the_purge_never_points_to_a_missing_trace(pg_env, monkeypatch, first):
    env = pg_env
    set_days(env, 30)
    add_trace(env, "old")
    label = {"label_schema_version": 1, "access_revision": 1, "origin_environments": ["prod"],
             "allowed_environments": ["prod"], "source_refs": []}
    with env.factory() as db:
        db.add(m.Dataset(id="data", project_id="p1", slug="data", task_type="text", access_label=label))
        db.commit()

    def cite():
        return env.client.post("/v1/datasets/data/cases", headers={**headers(), "Idempotency-Key": "k"}, json={
            "environment": "prod", "source_refs": ["trace:old"],
            "case": {"sample_id": "s", "input": {"messages": []}, "expected_output": None, "metadata": {},
                     "reference_status": "draft"}})

    if first == "purge":
        with paused_purge(env, monkeypatch, "old") as (pool, running, release):
            request = pool.submit(cite)
            wait_until_blocked(env, request)
            release.set()
            assert running.result(WAIT).deleted_rows == 1
            assert request.result(WAIT).status_code == 404
    else:
        original, rivals = task_service.audit, []

        def race(*args, **kwargs):
            if not rivals:
                rivals.append(pool.submit(purge, env))
                wait_until_blocked(env, rivals[0])
            return original(*args, **kwargs)

        monkeypatch.setattr(task_service, "audit", race)
        with ThreadPoolExecutor() as pool:
            assert cite().status_code == 201
            summary = rivals[0].result(WAIT)
        assert (summary.deleted_rows, summary.skipped_referenced, summary.errors) == (0, 1, 0)
    with env.factory() as db:
        assert (db.query(m.DatasetItem).count() == 1) == (trace_ids(env) == {"old"}) == (first == "citation")


def test_ingestion_goes_on_while_a_trace_is_purged(pg_env, monkeypatch):
    env = pg_env
    set_days(env, 30)
    add_trace(env, "old", costs=[(m.utcnow(), "0.1")])  # same counter row that ingestion updates
    raw, prefix = generate_api_key("prod")
    with env.factory() as db:
        db.add(m.ApiKey(id="key", project_id="p1", prefix=prefix, hash=hash_api_key(raw), name="k", environment="prod",
                        scopes="ingest"))
        db.commit()
    moment = m.utcnow().isoformat()
    trace = {"client_trace_id": "fresh", "name": "t", "environment": "prod", "status": "ok",
             "started_at": moment, "ended_at": moment, "spans": []}
    with paused_purge(env, monkeypatch, "old") as (pool, running, release):
        response = pool.submit(lambda: env.client.post("/v1/traces", headers={"X-EvalOps-Key": raw},
                                                       json={"traces": [trace]})).result(WAIT)
        assert response.status_code == 202 and response.json()["errors"] == []
        assert not running.done()
        release.set()
        assert running.result(WAIT).deleted_rows == 1


def test_feedback_racing_with_the_purge_leaves_no_orphan(pg_env, monkeypatch):
    env = pg_env
    set_days(env, 30)
    add_trace(env, "old")
    with env.factory() as writer:
        writer.add(m.HumanFeedback(id="late", trace_id="old", comment="late"))
        writer.flush()  # holds the trace row: the purge has to wait, then remove this row too
        with ThreadPoolExecutor() as pool:
            running = pool.submit(purge, env)
            wait_until_blocked(env, running)
            writer.commit()
            assert running.result(WAIT).deleted_rows == 1
    with env.factory() as db:
        assert db.query(m.HumanFeedback).count() == 0


def test_interrupted_cleaner_releases_the_trace(pg_env, monkeypatch):
    env = pg_env
    set_days(env, 30)
    add_trace(env, "old", costs=[(NOW, "0.1")])

    class Killed(BaseException):
        pass

    def kill(*args):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(retention, "_delete_trace", kill)
        with pytest.raises(Killed):
            purge(env)
    assert advisory_locks(env) == 0 and purged_costs(env) == {}
    with env.factory() as db, trace_execution_lock(db, "old") as acquired:
        assert acquired
    assert purge(env).deleted_rows == 1

"""Deletion of a whole project or organization (D3): content goes, the financial record stays.

Acceptance closes the target in one transaction. From then on every loader answers 404 and
``closed_target_guard`` refuses writes, so the purge never races new content. A worker then deletes in
committed batches. Each call works out what is left from the rows themselves, so a crash needs no cursor
and a second call repeats nothing.

What stays: ledger, accounts, reservations, usage counters, the rows DELETE guards protect, and the rows
those need as parents. Project and organization become nameless rows that only hold these references.
"""
from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from collections.abc import Callable
from contextlib import contextmanager
from datetime import timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import JSON, Text, and_, cast, delete, exists, func, inspect, or_, select, text, tuple_, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, aliased

from app import models as m
from app.config import exports_dir
from app.deps import ROLE_PERMISSIONS, ensure_org_membership
from app.domain.services.audit_service import record_audit
from app.domain.services.closed_target_guard import writes_to_closed_targets
from app.domain.services.trace_lock_service import trace_execution_lock
from app.domain.services.trace_retention_service import _any_exists, delete_trace_rows
from app.domain.services.usage_service import current_period, get_or_create_counter
from app.maintenance.cleanup import _safe_export_path
from app.security import new_id
from app.timestamps import server_timestamp

logger = logging.getLogger("evalops.deletion")

BATCH_SIZE = 1000
TRACE_BATCH_SIZE = 50
# A replay still queued or running gets this long to settle its reservation before its trace goes.
REPLAY_GRACE = timedelta(minutes=10)
LOCK_WAIT_SECONDS = 5
LOCK_ERRORS = {"55P03", "40P01"}  # lock_timeout and deadlock: somebody else was first, try again later

Stop = Callable[[], bool]


class _Blocked(Exception):
    """Needs an operator; the argument is the stable reason code."""


def _limit_lock_wait(db: Session, setting: str = "lock_timeout") -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text(f"SET LOCAL {setting} = '{LOCK_WAIT_SECONDS}s'"))


def _is_lock_error(exc: OperationalError) -> bool:
    return getattr(exc.orig, "sqlstate", None) in LOCK_ERRORS


# ── What blocks, what goes and what stays ─────────────────────────────────────

def pending(db: Session, projects) -> list[tuple[str, int]]:
    """Controlled executions that are running, or uncertain and not reconciled. ``projects`` selects project IDs."""
    # Reconciling settles the reservation and never changes the status. A run that ended in any other way with an
    # unknown cost cannot be reconciled: it does not block, and its reservation stays as it is.
    unsettled = exists().where(m.ExecutionReservation.execution_id == m.Execution.id, m.ExecutionReservation.state == "unknown")
    counts = (
        (code, db.query(func.count()).select_from(model).filter(model.project_id.in_(projects), condition).scalar())
        for code, model, condition in (
            ("executions_in_flight", m.Execution, m.Execution.status.in_(["queued", "running"])),
            ("execution_leases_active", m.ExecutionLease, m.ExecutionLease.state == "active"),
            ("execution_reservations_held", m.ExecutionReservation, m.ExecutionReservation.state == "reserved"),
            ("executions_uncertain", m.Execution, and_(m.Execution.status == "uncertain", unsettled)),
        )
    )
    return [(code, count) for code, count in counts if count]


EXECUTION_RECORDS = (m.ExecutionLedgerEntry, m.ExecutionReservation, m.ExecutionReconciliation, m.ExecutionLease, m.ExecutionAttempt, m.ExecutionLateReport)
KEPT_EXECUTION = or_(*(exists().where(model.execution_id == m.Execution.id) for model in EXECUTION_RECORDS))
KEPT_RUNNER = exists().where(m.ExecutionLease.runner_id == m.Runner.id)
KEPT_CREDENTIAL = exists().where(m.ExecutionLease.credential_id == m.RunnerCredential.id)


def kept_counts(db: Session, projects, organization_id: str | None = None) -> dict[str, int]:
    """Rows that survive the deletion, by table."""
    conditions = [(model, model.project_id.in_(projects)) for model in (*EXECUTION_RECORDS, m.ProjectExecutionAccount)]
    conditions += [(model, and_(model.project_id.in_(projects), kept)) for model, kept in (
        (m.Execution, KEPT_EXECUTION), (m.Runner, KEPT_RUNNER), (m.RunnerCredential, KEPT_CREDENTIAL))]
    if organization_id is not None:
        conditions += [(model, model.organization_id == organization_id) for model in (m.UsageCounter, m.OrganizationExecutionAccount)]
    counts = {model.__tablename__: db.query(func.count()).select_from(model).filter(condition).scalar()
              for model, condition in conditions}
    return {table: count for table, count in sorted(counts.items()) if count}


def _content(project_id: str) -> list[tuple]:
    """``(model, condition)`` of the project's plain content, children before parents.

    Traces, experiment runs, export files and audit have their own steps.
    """
    def owned(model):
        return model.project_id == project_id

    def child(column, parent):
        return column.in_(select(parent.id).where(owned(parent)))

    versions = select(m.RubricVersion.id).where(child(m.RubricVersion.rubric_id, m.Rubric))
    return [
        (m.Notification, owned(m.Notification)),
        (m.EvaluationSamplingConfig, owned(m.EvaluationSamplingConfig)),
        (m.QualityGateConfig, owned(m.QualityGateConfig)),
        (m.Experiment, owned(m.Experiment)),
        (m.MetricFact, child(m.MetricFact.task_evaluation_id, m.TaskEvaluation)),
        (m.TaskEvaluation, owned(m.TaskEvaluation)),
        (m.Prediction, child(m.Prediction.set_id, m.PredictionSet)),
        (m.PredictionSet, owned(m.PredictionSet)),
        (m.ModelVersion, owned(m.ModelVersion)),
        (m.SnapshotItem, child(m.SnapshotItem.snapshot_id, m.DatasetSnapshot)),
        (m.DatasetSnapshot, owned(m.DatasetSnapshot)),
        (m.DatasetItem, child(m.DatasetItem.dataset_id, m.Dataset)),
        (m.Dataset, owned(m.Dataset)),
        (m.EvaluatorRow, m.EvaluatorRow.rubric_version_id.in_(versions)),
        (m.RubricVersion, child(m.RubricVersion.rubric_id, m.Rubric)),
        (m.Rubric, owned(m.Rubric)),
        (m.PromptVersion, child(m.PromptVersion.prompt_id, m.Prompt)),
        (m.Prompt, owned(m.Prompt)),
        (m.InvestigationRevision, child(m.InvestigationRevision.investigation_id, m.Investigation)),
        (m.Investigation, owned(m.Investigation)),
        (m.ApiKey, owned(m.ApiKey)),
        (m.ServicePrincipal, owned(m.ServicePrincipal)),
        (m.ExecutionSchedule, child(m.ExecutionSchedule.execution_id, m.Execution)),
        (m.ExecutionPlan, owned(m.ExecutionPlan)),
        (m.ExecutionPolicyRevision, owned(m.ExecutionPolicyRevision)),
        (m.RunnerCredential, and_(child(m.RunnerCredential.runner_id, m.Runner), ~KEPT_CREDENTIAL)),
        (m.Runner, and_(owned(m.Runner), ~KEPT_RUNNER)),
        (m.Execution, and_(owned(m.Execution), ~KEPT_EXECUTION)),
        (m.TaskReceipt, owned(m.TaskReceipt)),
    ]


def _project_audit(db: Session, project_id: str, organization_id: str):
    """Audit rows about the project. Older rows name only the resource, so this runs while the resources exist."""
    document = m.AuditLog.payload
    if db.get_bind().dialect.name == "postgresql":
        # PostgreSQL stores an escaped NUL or half an emoji, but then refuses to read any key of that document: one
        # such reason or justification would stop the deletion. The IDs compared here never hold an escape.
        document = cast(func.regexp_replace(cast(document, Text), r"\\u[0-9a-fA-F]{4}", r"\\ufffd", "g"), JSON)

    def payload(key):
        return document[key].as_string()

    def about(model, column):
        return exists().where(model.id == column, model.project_id == project_id)

    return and_(
        m.AuditLog.organization_id == organization_id,
        m.AuditLog.target_type.is_distinct_from("orgbudget"),  # the organization's budget, only edited from this project
        or_(
            m.AuditLog.target_id == project_id,
            payload("project_id") == project_id,
            about(m.Trace, m.AuditLog.target_id),
            about(m.Rubric, m.AuditLog.target_id),
            about(m.Trace, payload("trace_id")),
            about(m.Rubric, payload("rubric_id")),
            about(m.Prompt, payload("prompt_id")),
            about(m.Experiment, payload("experiment_id")),
        ),
    )


def variant_costs(by_variant) -> tuple[Decimal, bool]:
    """Known cost of an experiment run, and whether some of it is unknown. Runs have no scalar cost column."""
    total, unknown = Decimal(0), not isinstance(by_variant, dict) or not by_variant
    for metrics in by_variant.values() if not unknown else ():
        try:
            value = Decimal(str(metrics["total_cost_usd"]))
            if not value.is_finite() or value < 0:
                raise ValueError("invalid_cost")
        except (KeyError, TypeError, ValueError, InvalidOperation):
            unknown = True
        else:
            total += value
    return total, unknown


# ── Acceptance ────────────────────────────────────────────────────────────────

def find_job(db: Session, target_id: str) -> m.DeletionJob | None:
    return db.query(m.DeletionJob).filter(
        m.DeletionJob.target_id == target_id, m.DeletionJob.status != "cancelled").populate_existing().one_or_none()


def _is_owner(db: Session, organization_id: str, user_id: str) -> bool:
    """Straight from the membership: ``ensure_org_membership`` answers 404 once the organization is closed."""
    role = db.query(m.Membership.role).filter_by(user_id=user_id, organization_id=organization_id).scalar()
    return "destructive" in ROLE_PERMISSIONS.get(role, ())


def can_see(db: Session, job: m.DeletionJob, user_id: str) -> bool:
    """Whoever asked, even after losing the organization itself, or a current owner."""
    if job.requested_by == user_id:
        return True
    try:
        ensure_org_membership(db, user_id, job.organization_id, "destructive")
    except HTTPException:
        return False
    return True


def _refuse(codes: list[tuple[str, int]]) -> HTTPException:
    return HTTPException(status_code=409, detail={
        "error": "deletion_blocked", "pending": [{"code": code, "count": count} for code, count in codes]})


def _repeat(db: Session, job: m.DeletionJob, user_id: str) -> m.DeletionJob:
    if not can_see(db, job, user_id):
        raise HTTPException(status_code=404, detail="not_found")
    # Asking again is how an owner retries after the cause was fixed.
    if job.status == "blocked" and _is_owner(db, job.organization_id, user_id):
        job.status, job.reason, job.updated_at = "running", None, m.utcnow()
        db.commit()
    return job


def request_deletion(db: Session, scope: str, target_id: str, user_id: str, confirm_slug: str) -> m.DeletionJob:
    """Close the target and record the job, or return the job that already exists. Commits."""
    if (job := find_job(db, target_id)) is not None:
        return _repeat(db, job, user_id)
    model = m.Project if scope == "project" else m.Organization
    target = db.get(model, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="not_found")
    organization_id = target.organization_id if scope == "project" else target.id
    ensure_org_membership(db, user_id, organization_id, "destructive")
    if confirm_slug != target.slug:
        raise HTTPException(status_code=422, detail="confirmation_mismatch")

    own_projects = m.Project.id == target_id if scope == "project" else m.Project.organization_id == organization_id
    db.rollback()
    try:
        # lock_timeout restarts for each writer that gets in first; under steady ingestion only this one ends the wait.
        _limit_lock_wait(db, "statement_timeout")
        # FOR UPDATE waits for every open transaction that already wrote to the project, an experiment run included.
        locked = db.scalars(select(m.Project.id).where(own_projects).order_by(m.Project.id).with_for_update()).all()
        if scope == "organization":
            db.scalars(select(m.Organization.id).where(m.Organization.id == organization_id).with_for_update()).all()
            if set(db.scalars(select(m.Project.id).where(own_projects))) != set(locked):
                raise _refuse([("writes_in_flight", 1)])  # a project was created meanwhile
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SET LOCAL statement_timeout TO DEFAULT"))
        db.expire_all()
        if (job := find_job(db, target_id)) is not None:
            return _repeat(db, job, user_id)
        ensure_org_membership(db, user_id, organization_id, "destructive")
        if codes := pending(db, select(m.Project.id).where(own_projects)):
            raise _refuse(codes)
        now = m.utcnow()
        job = m.DeletionJob(id=new_id("del"), scope=scope, target_id=target_id, organization_id=organization_id,
                            requested_by=user_id, status="requested", created_at=now, updated_at=now)
        db.add(job)
        db.execute(update(m.Project).where(own_projects, m.Project.archived_at.is_(None)).values(archived_at=now),
                   execution_options={"synchronize_session": False})
        if scope == "organization":
            db.execute(update(m.Organization).where(m.Organization.id == organization_id).values(archived_at=now),
                       execution_options={"synchronize_session": False})
        record_audit(db, f"{scope}.deletion_requested", organization_id=organization_id, actor_user_id=user_id,
                     target_type=scope, target_id=target_id)
        with writes_to_closed_targets(db):
            db.commit()
        return job
    except OperationalError as exc:
        db.rollback()
        if not _is_lock_error(exc) and getattr(exc.orig, "sqlstate", None) != "57014":  # the statement_timeout above
            raise
        raise _refuse([("writes_in_flight", 1)]) from None
    except IntegrityError:
        # Two first requests at once: SQLite has no row lock, so the unique index decides.
        db.rollback()
        if (job := find_job(db, target_id)) is None:
            raise
        return _repeat(db, job, user_id)
    except HTTPException:
        db.rollback()
        raise


# ── Execution ─────────────────────────────────────────────────────────────────

def due_deletions(db: Session, *, include_blocked: bool) -> list[str]:
    statuses = ["requested", "running", *(["blocked"] if include_blocked else [])]
    ids = list(db.scalars(select(m.DeletionJob.id).where(m.DeletionJob.status.in_(statuses)).order_by(m.DeletionJob.created_at)))
    db.rollback()
    return ids


@contextmanager
def _only_worker(db: Session, deletion_id: str):
    engine = db.get_bind()
    if engine.dialect.name != "postgresql":
        yield True  # shortcut: SQLite is for one worker process; overlapping calls only repeat empty queries
        return
    key = int.from_bytes(hashlib.sha256(f"deletion:{deletion_id}".encode()).digest()[:8], "big", signed=True)
    with engine.connect() as connection:
        connection.detach()  # really disconnects at the end, which frees the lock on every way out
        acquired = connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": key}).scalar()
        connection.commit()
        yield acquired


def run_deletion(db: Session, deletion_id: str, should_stop: Stop = lambda: False) -> str:
    """Advance one accepted deletion as far as possible and return its status; ``running`` means call again later."""
    db.rollback()
    with _only_worker(db, deletion_id) as acquired, writes_to_closed_targets(db):
        if not acquired:
            return "running"
        try:
            return _advance(db, deletion_id, should_stop)
        except _Blocked as exc:
            reason = exc.args[0]
        except IntegrityError:
            reason = "foreign_reference"  # a row of another project points here: never reach into it
        except OperationalError as exc:
            db.rollback()
            if not _is_lock_error(exc):
                raise
            logger.warning("deletion.lock_wait deletion_id=%s", deletion_id, extra={"event": "deletion.lock_wait"})
            return "running"
        db.rollback()
        db.execute(update(m.DeletionJob).where(m.DeletionJob.id == deletion_id, m.DeletionJob.status == "running")
                   .values(status="blocked", reason=reason, updated_at=m.utcnow()),
                   execution_options={"synchronize_session": False})
        db.commit()
        logger.error("deletion.blocked deletion_id=%s reason=%s", deletion_id, reason, extra={"event": "deletion.blocked"})
        return "blocked"


def _advance(db: Session, deletion_id: str, should_stop: Stop) -> str:
    job = db.query(m.DeletionJob).filter_by(id=deletion_id).populate_existing().with_for_update().one_or_none()
    if job is None or job.status in ("completed", "cancelled"):
        db.rollback()
        return job.status if job else "cancelled"
    if job.status == "requested" and not _is_owner(db, job.organization_id, job.requested_by):
        return _cancel(db, job)
    job.status, job.reason, job.updated_at = "running", None, m.utcnow()
    db.commit()

    projects = [job.target_id] if job.scope == "project" else list(db.scalars(
        select(m.Project.id).where(m.Project.organization_id == job.organization_id).order_by(m.Project.id)))
    for project_id in projects:
        if not _purge_project(db, job, project_id, should_stop):
            db.rollback()
            return "running"
    if job.scope == "organization" and not _purge_organization(db, job, should_stop):
        return "running"
    return _finish(db, job, projects)


def _cancel(db: Session, job: m.DeletionJob) -> str:
    """Nothing was deleted yet, so give the target back exactly as the acceptance found it."""
    mine = and_(m.Project.organization_id == job.organization_id, m.Project.archived_at == job.created_at)
    # The same locks as the acceptance of the whole organization: it cannot close between the check and the reopening.
    db.scalars(select(m.Project.id).where(mine).order_by(m.Project.id).with_for_update()).all()
    if job.scope == "organization":
        db.execute(update(m.Organization).where(m.Organization.id == job.organization_id, m.Organization.archived_at == job.created_at)
                   .values(archived_at=None), execution_options={"synchronize_session": False})
    # If the organization is closing too, the project stays closed with it, and reopens if that is cancelled.
    closed_at = select(m.Organization.archived_at).where(m.Organization.id == job.organization_id).scalar_subquery()
    db.execute(update(m.Project).where(mine).values(archived_at=closed_at), execution_options={"synchronize_session": False})
    now = m.utcnow()
    job.status, job.reason, job.updated_at, job.completed_at = "cancelled", "authority_lost", now, now
    record_audit(db, f"{job.scope}.deletion_cancelled", organization_id=job.organization_id, actor_user_id=None,
                 target_type=job.scope, target_id=job.target_id, payload={"reason": "authority_lost"})
    db.commit()
    logger.warning("deletion.cancelled deletion_id=%s", job.id, extra={"event": "deletion.cancelled"})
    return "cancelled"


def _commit_batch(db: Session, job: m.DeletionJob, deleted: int) -> None:
    db.execute(update(m.DeletionJob).where(m.DeletionJob.id == job.id).values(
        deleted_rows=m.DeletionJob.deleted_rows + deleted, updated_at=m.utcnow()),
        execution_options={"synchronize_session": False})
    db.commit()


def _sweep(db: Session, job: m.DeletionJob, model, condition, should_stop: Stop) -> bool:
    """Delete every matching row, one committed batch at a time; False when asked to stop first."""
    columns = inspect(model).primary_key
    key = columns[0] if len(columns) == 1 else tuple_(*columns)
    while not should_stop():
        _limit_lock_wait(db)
        rows = [tuple(row) for row in db.execute(select(*columns).where(condition).limit(BATCH_SIZE))]
        if not rows:
            return True
        values = [row[0] for row in rows] if len(columns) == 1 else rows
        deleted = db.execute(delete(model).where(key.in_(values)), execution_options={"synchronize_session": False}).rowcount
        _commit_batch(db, job, deleted)
    return False


def _transfer_costs(db: Session, organization_id: str, rows: list[tuple]) -> None:
    """Move ``(created_at, cost)`` of rows being deleted to the organization's counters, in the same commit."""
    costs: dict[str, Decimal] = defaultdict(Decimal)
    for created_at, cost in rows:
        if cost:  # NULL is an unknown cost, and stays unknown
            costs[current_period(server_timestamp(created_at).astimezone(timezone.utc))] += Decimal(str(cost))
    for period, cost in sorted(costs.items()):
        get_or_create_counter(db, organization_id, period, lock=True)
        db.execute(update(m.UsageCounter).where(
            m.UsageCounter.organization_id == organization_id, m.UsageCounter.period == period,
        ).values(purged_evaluation_cost_usd=m.UsageCounter.purged_evaluation_cost_usd + cost),
            execution_options={"synchronize_session": False})


def _purge_project(db: Session, job: m.DeletionJob, project_id: str, should_stop: Stop) -> bool:
    """True once the project holds no content. False: stopped, or a worker still uses a trace."""
    # An organization loses its whole audit at the end: looking for each project's part would only scan it many times.
    audit = job.scope == "organization" or _sweep(db, job, m.AuditLog, _project_audit(db, project_id, job.organization_id), should_stop)
    if not (audit
            and _purge_traces(db, job, project_id, should_stop)
            and _purge_exports(db, job, project_id, should_stop)
            and _sweep(db, job, m.ExperimentRunEvaluation, m.ExperimentRunEvaluation.project_id == project_id, should_stop)
            and _purge_experiment_runs(db, job, project_id, should_stop)):
        return False
    for model, condition in _content(project_id):
        if not _sweep(db, job, model, condition, should_stop):
            return False
    # A lease keeps its credential row alive: the secret inside goes.
    db.execute(update(m.RunnerCredential).where(m.RunnerCredential.project_id == project_id).values(
        prefix="", hash="", revoked_at=func.coalesce(m.RunnerCredential.revoked_at, m.utcnow())),
        execution_options={"synchronize_session": False})
    db.commit()
    return True


def _purge_traces(db: Session, job: m.DeletionJob, project_id: str, should_stop: Stop) -> bool:
    last, complete = "", True
    while True:
        trace_ids = list(db.scalars(select(m.Trace.id).where(m.Trace.project_id == project_id, m.Trace.id > last)
                                    .order_by(m.Trace.id).limit(TRACE_BATCH_SIZE)))
        if not trace_ids:
            return complete
        last = trace_ids[-1]
        if should_stop():
            return False
        if not _purge_trace_batch(db, job, project_id, trace_ids):
            # One trace in use must not hold back the other ones.
            for trace_id in trace_ids:
                if should_stop():
                    return False
                complete &= _purge_trace_batch(db, job, project_id, [trace_id])


def _purge_trace_batch(db: Session, job: m.DeletionJob, project_id: str, trace_ids: list[str]) -> bool:
    db.rollback()  # the execution lock rebinds the session, which must not carry a transaction
    with trace_execution_lock(db, trace_ids) as acquired:
        if not acquired:
            return False
        _limit_lock_wait(db)
        traces = db.query(m.Trace.organization_id, m.Trace.metadata_json["replay_status"].as_string().label("replay_status")).filter(
            m.Trace.id.in_(trace_ids)).order_by(m.Trace.id).with_for_update().all()
        waiting = any(trace.replay_status in ("queued", "running") for trace in traces)
        if waiting and m.utcnow() < server_timestamp(job.created_at) + REPLAY_GRACE:
            return False
        runs = db.query(m.EvaluationRun.id, m.EvaluationRun.project_id, m.EvaluationRun.created_at, m.EvaluationRun.cost_usd).filter(
            m.EvaluationRun.trace_id.in_(trace_ids)).all()
        if (any(trace.organization_id != job.organization_id for trace in traces) or any(run.project_id != project_id for run in runs)
                or _reaches_other_projects(db, project_id, job.organization_id, trace_ids)):
            raise _Blocked("foreign_reference")
        deleted = delete_trace_rows(db, trace_ids, [run.id for run in runs])
        _transfer_costs(db, job.organization_id, [(run.created_at, run.cost_usd) for run in runs])
        _commit_batch(db, job, deleted)
    return True


def _reaches_other_projects(db: Session, project_id: str, organization_id: str, trace_ids: list[str]) -> bool:
    """Corrupt rows a cascade would delete or change outside this project."""
    child, target, owner = aliased(m.Span), aliased(m.Span), aliased(m.Trace)
    job = m.EvaluationSamplingJob
    return _any_exists(db, (
        *(db.query(child.id).join(target, column == target.id).join(owner, child.trace_id == owner.id)
          .filter(target.trace_id.in_(trace_ids), owner.project_id != project_id)
          for column in (child.parent_span_id, child.fallback_from_span_id)),
        db.query(m.TraceFlag.id).filter(m.TraceFlag.trace_id.in_(trace_ids), m.TraceFlag.org_id != organization_id),
        db.query(job.trace_id).filter(job.trace_id.in_(trace_ids), job.project_id != project_id),
        db.query(job.trace_id).join(m.EvaluationRun, job.run_id == m.EvaluationRun.id)
        .filter(m.EvaluationRun.trace_id.in_(trace_ids), job.project_id != project_id),
    ))


def _stored_elsewhere(file_path: str | None, path: Path) -> bool:
    """The export was written to a folder this process does not use: its row is the only clue to the file."""
    if not file_path:
        return False
    # A relative path depends on the folder the API was started from, so only finding the file settles it.
    return Path(file_path).resolve() != path if Path(file_path).is_absolute() else not path.exists()


def _purge_exports(db: Session, job: m.DeletionJob, project_id: str, should_stop: Stop) -> bool:
    """File first: the row is the only record of which file to delete."""
    for export_id, file_path in db.execute(select(m.ExportJob.id, m.ExportJob.file_path).where(
            m.ExportJob.project_id == project_id).order_by(m.ExportJob.id)).all():
        if should_stop():
            return False
        path = _safe_export_path(export_id, exports_dir())
        if path is None or _stored_elsewhere(file_path, path):
            raise _Blocked("unsafe_export_file")
        if file_path and not Path(file_path).is_absolute():
            # Found here. Say so first, or a crash after the unlink would look like a file stored elsewhere.
            db.execute(update(m.ExportJob).where(m.ExportJob.id == export_id).values(file_path=str(path)),
                       execution_options={"synchronize_session": False})
            db.commit()
        try:
            path.unlink(missing_ok=True)
        except OSError:
            raise _Blocked("export_file_not_removed") from None
        deleted = db.execute(delete(m.ExportJob).where(m.ExportJob.id == export_id), execution_options={"synchronize_session": False}).rowcount
        _commit_batch(db, job, deleted)
    return True


def _purge_experiment_runs(db: Session, job: m.DeletionJob, project_id: str, should_stop: Stop) -> bool:
    run, experiment = m.ExperimentRun, m.Experiment
    if _any_exists(db, (
        db.query(run.id).join(experiment, run.experiment_id == experiment.id)
        .filter(or_(and_(experiment.project_id == project_id, run.project_id != project_id),
                    and_(run.project_id == project_id, experiment.project_id != project_id))),
    )):
        raise _Blocked("foreign_reference")
    while not should_stop():
        _limit_lock_wait(db)
        rows = db.query(run.id, run.created_at, run.by_variant).filter(run.project_id == project_id).order_by(
            run.id).limit(BATCH_SIZE).with_for_update().all()
        if not rows:
            return True
        deleted = db.execute(delete(run).where(run.id.in_([row.id for row in rows])), execution_options={"synchronize_session": False}).rowcount
        if deleted != len(rows):  # SQLite has no row lock: another call deleted them and moved their cost
            db.rollback()
            continue
        _transfer_costs(db, job.organization_id, [(row.created_at, variant_costs(row.by_variant)[0]) for row in rows])
        _commit_batch(db, job, deleted)
    return False


def _purge_organization(db: Session, job: m.DeletionJob, should_stop: Stop) -> bool:
    """What belongs to the organization itself. User accounts are never touched."""
    def owned(model):
        return model, model.organization_id == job.organization_id

    # The plan made for this organization alone; shared plans stay.
    own_plan = and_(m.Plan.code == f"org-{job.organization_id}", ~exists().where(m.Subscription.plan_id == m.Plan.id))
    # Memberships last: while something blocks, an owner can still ask for another attempt.
    return all(_sweep(db, job, model, condition, should_stop) for model, condition in (
        owned(m.OrganizationInvitation), owned(m.Subscription), (m.Plan, own_plan), owned(m.OrganizationExecutionBudgetRevision),
        owned(m.AuditLog), owned(m.Membership)))


def _finish(db: Session, job: m.DeletionJob, projects: list[str]) -> str:
    """One transaction: nameless rows, the single audit record and the completed job."""
    for project_id in projects:
        if _any_exists(db, (
            db.query(model).filter(condition) for model, condition in (
                (m.Trace, m.Trace.project_id == project_id), (m.ExperimentRun, m.ExperimentRun.project_id == project_id),
                (m.ExportJob, m.ExportJob.project_id == project_id), *_content(project_id))
        )):
            db.rollback()
            return "running"
        db.execute(update(m.Project).where(m.Project.id == project_id).values(
            name="Projeto excluído", slug=f"excluido-{project_id}", description=None, default_environment="prod",
            trace_retention_days=None), execution_options={"synchronize_session": False})
    audit = m.AuditLog.organization_id == job.organization_id
    if job.scope == "project":
        audit = _project_audit(db, job.target_id, job.organization_id)
    else:
        db.execute(update(m.Organization).where(m.Organization.id == job.organization_id).values(
            name="Organização excluída", slug=f"excluida-{job.organization_id}"), execution_options={"synchronize_session": False})
        # Records of earlier project deletions go with the organization they belonged to.
        db.execute(delete(m.DeletionJob).where(m.DeletionJob.organization_id == job.organization_id, m.DeletionJob.id != job.id),
                   execution_options={"synchronize_session": False})
    db.execute(delete(m.AuditLog).where(audit), execution_options={"synchronize_session": False})
    record_audit(db, f"{job.scope}.deleted", organization_id=job.organization_id, actor_user_id=job.requested_by,
                 target_type=job.scope, target_id=job.target_id)
    now = m.utcnow()
    job.status, job.updated_at, job.completed_at = "completed", now, now
    db.commit()
    logger.info("deletion.completed deletion_id=%s", job.id, extra={"event": "deletion.completed"})
    return "completed"

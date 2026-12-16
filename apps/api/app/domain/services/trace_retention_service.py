"""Physical purge of traces older than ``Project.trace_retention_days`` (opt-in, D2).

One trace per transaction: the known cost of its evaluation runs moves to the
organization's counter in the same commit that deletes the rows. Every executor
holds ``trace_execution_lock`` until its final commit, so a trace in use is
skipped, never waited for.

Row locks follow one order, Project, Trace, UsageCounter. The project is locked
FOR SHARE: ingestion (FOR KEY SHARE) goes on, while a configuration change or a
new reference to a trace (both update the project row) waits for this trace only.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import Text, cast, delete, literal, or_, select, text, tuple_
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, aliased

from app.domain.services.trace_lock_service import trace_execution_lock
from app.domain.services.usage_service import current_period, get_or_create_counter
from app.models import (
    Dataset,
    DatasetItem,
    EvaluationRun,
    EvaluationSamplingJob,
    EvaluationScore,
    Event,
    Execution,
    HumanFeedback,
    Investigation,
    Notification,
    Project,
    Span,
    Trace,
    TraceFlag,
    UsageCounter,
)
from app.timestamps import server_timestamp

WINDOW_SIZE = 500
LOCK_WAIT_SECONDS = 5
LOCK_NOT_AVAILABLE = "55P03"  # PostgreSQL SQLSTATE after lock_timeout

# Outcomes of one trace; the DELETED/SKIPPED_* values are CleanupSummary counters.
DELETED = "deleted_rows"
SKIPPED_BUSY = "skipped_busy"
SKIPPED_PENDING = "skipped_pending"
SKIPPED_REFERENCED = "skipped_referenced"
SKIPPED_UNSAFE = "skipped_unsafe"
GONE = "gone"
CONFIG_CHANGED = "config_changed"


def retention_cutoff(now: datetime, days: int) -> datetime:
    return server_timestamp(now).astimezone(timezone.utc) - timedelta(days=days)


def expired_traces(db: Session, project_id: str, now: datetime, after: tuple[datetime, str] | None) -> list[tuple[datetime, str]]:
    """Next ``(created_at, id)`` keys after ``after``, under the project's current configuration. Read-only."""
    days = db.query(Project.trace_retention_days).filter(Project.id == project_id).scalar()
    if days is None:
        db.rollback()
        return []
    query = db.query(Trace.created_at, Trace.id).filter(
        Trace.project_id == project_id, Trace.created_at <= retention_cutoff(now, days)
    )
    if after is not None:
        query = query.filter(
            tuple_(Trace.created_at, Trace.id) > tuple_(literal(after[0], Trace.created_at.type), literal(after[1]))
        )
    rows = [tuple(row) for row in query.order_by(Trace.created_at, Trace.id).limit(WINDOW_SIZE)]
    db.rollback()
    return rows


def _any_exists(db: Session, queries) -> bool:
    return db.query(or_(*(query.exists() for query in queries))).scalar()


def _used_as_evidence(db: Session, project_id: str, trace_id: str) -> bool:
    """Classified resources resolve their sources on every read, so a missing trace would lock them forever."""
    # shortcut: scans the project's access labels once per trace; add a reference table if labeled evidence gets large.
    ref = f'"trace:{trace_id}"'
    return _any_exists(db, (
        query.filter(cast(label, Text).contains(ref, autoescape=True))
        for label, query in (
            (DatasetItem.access_label, db.query(DatasetItem.id).join(Dataset).filter(Dataset.project_id == project_id)),
            (Investigation.access_label, db.query(Investigation.id).filter(Investigation.project_id == project_id)),
            (Execution.access_label, db.query(Execution.id).filter(Execution.project_id == project_id)),
        )
    ))


def _touches_other_owners(db: Session, trace, project: Project, runs) -> bool:
    """Rows that contradict the trace's own tenant, or that a cascade would reach outside this trace."""
    if trace.organization_id != project.organization_id or any(run.project_id != trace.project_id for run in runs):
        return True
    child, target = aliased(Span), aliased(Span)
    job = EvaluationSamplingJob
    return _any_exists(db, (
        db.query(child.id).join(target, child.parent_span_id == target.id)
        .filter(target.trace_id == trace.id, child.trace_id != trace.id),
        db.query(child.id).join(target, child.fallback_from_span_id == target.id)
        .filter(target.trace_id == trace.id, child.trace_id != trace.id),
        db.query(TraceFlag.id).filter(TraceFlag.trace_id == trace.id, TraceFlag.org_id != trace.organization_id),
        db.query(job.trace_id).filter(job.trace_id == trace.id, job.project_id != trace.project_id),
        db.query(job.trace_id).join(EvaluationRun, job.run_id == EvaluationRun.id)
        .filter(EvaluationRun.trace_id == trace.id, job.trace_id != trace.id),
    ))


def delete_trace_rows(db: Session, trace_ids: list[str], run_ids: list[str]) -> int:
    """Children first, explicitly: SQLite only cascades when foreign keys are switched on."""
    spans = select(Span.id).where(Span.trace_id.in_(trace_ids))
    return sum(db.execute(delete(model).where(condition), execution_options={"synchronize_session": False}).rowcount
               for model, condition in (
        (Event, Event.span_id.in_(spans)),
        (EvaluationScore, EvaluationScore.run_id.in_(run_ids)),
        (EvaluationSamplingJob, EvaluationSamplingJob.trace_id.in_(trace_ids)),
        (EvaluationRun, EvaluationRun.trace_id.in_(trace_ids)),
        (HumanFeedback, HumanFeedback.trace_id.in_(trace_ids)),
        (TraceFlag, TraceFlag.trace_id.in_(trace_ids)),
        (Span, Span.trace_id.in_(trace_ids)),
        (Trace, Trace.id.in_(trace_ids)),
    ))


def _delete_trace(db: Session, trace, run_ids: list[str]) -> None:
    if run_ids:  # only evaluations write trace notifications
        # Locked in id order, like "mark as read", so the two cannot deadlock.
        notifications = db.scalars(select(Notification.id).where(
            Notification.project_id == trace.project_id,
            or_(Notification.meta["trace_id"].as_string() == trace.id, Notification.meta["run_id"].as_string().in_(run_ids)),
        ).order_by(Notification.id).with_for_update()).all()
        db.execute(delete(Notification).where(Notification.id.in_(notifications)), execution_options={"synchronize_session": False})
    delete_trace_rows(db, [trace.id], run_ids)


def _runs(db: Session, trace_id: str):
    run = EvaluationRun
    return db.query(run.id, run.project_id, run.created_at, run.cost_usd).filter(run.trace_id == trace_id).all()


def _inspect(db: Session, project_id: str, trace_id: str, now: datetime, *, lock: bool):
    """Return ``(outcome, trace, project, runs)`` from fresh rows; DELETED means nothing blocks the purge."""
    projects = db.query(Project.organization_id, Project.trace_retention_days).filter(Project.id == project_id)
    traces = db.query(
        Trace.id, Trace.project_id, Trace.organization_id, Trace.created_at, Trace.deleted_at,
        Trace.metadata_json["replay_status"].as_string().label("replay_status"),
    ).filter(Trace.id == trace_id)
    if lock:
        projects, traces = projects.with_for_update(read=True), traces.with_for_update()
    project, trace = projects.one_or_none(), traces.one_or_none()
    if trace is None:
        return GONE, None, project, []
    if (project is None or project.trace_retention_days is None
            or server_timestamp(trace.created_at) > retention_cutoff(now, project.trace_retention_days)):
        return CONFIG_CHANGED, trace, project, []
    runs = _runs(db, trace_id)
    if _touches_other_owners(db, trace, project, runs):
        outcome = SKIPPED_UNSAFE
    elif trace.replay_status in ("queued", "running"):
        outcome = SKIPPED_PENDING  # its metadata settles the reserved budget
    # A hidden trace already denies access to what cites it, so purging it changes nothing for readers.
    elif trace.deleted_at is None and _used_as_evidence(db, project_id, trace_id):
        outcome = SKIPPED_REFERENCED
    else:
        outcome = DELETED
    return outcome, trace, project, runs


def purge_trace(db: Session, project_id: str, trace_id: str, now: datetime, *, dry_run: bool) -> str:
    """Delete one expired trace, or only classify it on a dry run. Owns its transactions."""
    db.rollback()  # the execution lock rebinds the session, which must not carry a transaction
    if dry_run:
        outcome = _inspect(db, project_id, trace_id, now, lock=False)[0]
        db.rollback()
        return outcome
    with trace_execution_lock(db, trace_id) as acquired:
        if not acquired:
            return SKIPPED_BUSY
        try:
            return _purge_locked(db, project_id, trace_id, now)
        except OperationalError as exc:
            if getattr(exc.orig, "sqlstate", None) != LOCK_NOT_AVAILABLE:
                raise
            return SKIPPED_BUSY  # leaving the execution lock rolls back


def _purge_locked(db: Session, project_id: str, trace_id: str, now: datetime) -> str:
    # Evaluation runs only change under the execution lock. Missing counters are created in their own transaction:
    # the insert locks the organization, which must never happen while this purge holds the project.
    costed_runs = _runs(db, trace_id)
    costs: dict[str, Decimal] = defaultdict(Decimal)
    for run in costed_runs:
        if run.cost_usd:  # NULL is an unknown cost, and stays unknown
            period = current_period(server_timestamp(run.created_at).astimezone(timezone.utc))
            costs[period] += Decimal(str(run.cost_usd))
    organization_id = db.query(Project.organization_id).filter(Project.id == project_id).scalar()
    for period in sorted(costs) if organization_id else ():
        get_or_create_counter(db, organization_id, period)
    db.commit()

    if db.get_bind().dialect.name == "postgresql":
        # While this waits for the trace it holds the project, which runners and settings need.
        db.execute(text(f"SET LOCAL lock_timeout = '{LOCK_WAIT_SECONDS}s'"))
    outcome, trace, project, runs = _inspect(db, project_id, trace_id, now, lock=True)
    if outcome != DELETED:
        return outcome
    if set(runs) != set(costed_runs):
        return SKIPPED_BUSY  # a writer without the execution lock: never delete a run whose cost was not counted
    _delete_trace(db, trace, [run.id for run in runs])
    # Last: ingestion and other purges of the organization update the same counter row.
    for period, cost in sorted(costs.items()):
        db.query(UsageCounter).filter(
            UsageCounter.organization_id == project.organization_id, UsageCounter.period == period
        ).update(
            {UsageCounter.purged_evaluation_cost_usd: UsageCounter.purged_evaluation_cost_usd + cost},
            synchronize_session=False,
        )
    db.commit()
    return DELETED

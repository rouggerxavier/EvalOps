from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.domain.services.rag_service import consolidate_rag
from app.db import get_db
from app.deps import get_current_user
from app.domain.services.audit_service import record_audit
from app.domain.services.eval_service import judge_budget_status
from app.domain.services.usage_service import current_period, get_or_create_counter
from app.workers.queue import get_arq_pool
from app.workers.replay_worker import book_replay_cost, estimate_replay_reservation, set_replay_status
from app.models import Span, Trace, TraceFlag, User, utcnow
from app.ownership import hold_trace, load_trace
from app.schemas import (
    BulkTraceFlagIn,
    BulkTraceFlagOut,
    RagConsolidatedOut,
    TraceCompareIn,
    TraceCompareOut,
    TraceFlagIn,
    TraceFlagOut,
    TraceOut,
    TraceRerunIn,
    TraceRerunOut,
)
from app.security import new_id

router = APIRouter(prefix="/v1")


def _trace_flag(trace: Trace, user: User, payload: TraceFlagIn) -> TraceFlag:
    return TraceFlag(
        id=new_id("tfl"),
        trace_id=trace.id,
        org_id=trace.organization_id,
        user_id=user.id,
        reason=payload.reason,
        note=payload.note,
    )


_FLAG_DEDUP_WINDOW = timedelta(seconds=10)


def _find_recent_flag(db: Session, trace_id: str, user_id: str, reason: str) -> TraceFlag | None:
    cutoff = utcnow() - _FLAG_DEDUP_WINDOW
    return (
        db.query(TraceFlag)
        .filter(
            TraceFlag.trace_id == trace_id,
            TraceFlag.user_id == user_id,
            TraceFlag.reason == reason,
            TraceFlag.created_at >= cutoff,
        )
        .order_by(TraceFlag.created_at.desc())
        .first()
    )


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _decimal_to_float(value: Decimal | float | int | None) -> float:
    return float(value or 0)


def _span_summary(spans: list[Span]) -> dict[tuple[str, str], dict]:
    summary: dict[tuple[str, str], dict] = defaultdict(
        lambda: {"count": 0, "duration_ms": 0, "errors": 0, "models": set()}
    )
    for span in spans:
        key = (span.type, span.name)
        item = summary[key]
        item["count"] += 1
        item["duration_ms"] += span.duration_ms or 0
        if span.status == "error":
            item["errors"] += 1
        if span.model:
            item["models"].add(span.model)
    return summary


def _compare_spans(left_spans: list[Span], right_spans: list[Span]) -> list[dict]:
    left = _span_summary(left_spans)
    right = _span_summary(right_spans)
    rows = []
    for span_type, name in sorted(set(left) | set(right)):
        left_item = left.get((span_type, name), {"count": 0, "duration_ms": 0, "errors": 0, "models": set()})
        right_item = right.get((span_type, name), {"count": 0, "duration_ms": 0, "errors": 0, "models": set()})
        rows.append(
            {
                "type": span_type,
                "name": name,
                "left_count": left_item["count"],
                "right_count": right_item["count"],
                "duration_delta_ms": right_item["duration_ms"] - left_item["duration_ms"],
                "error_delta": right_item["errors"] - left_item["errors"],
                "left_models": sorted(left_item["models"]),
                "right_models": sorted(right_item["models"]),
            }
        )
    return rows


@router.post(
    "/traces/{trace_id}/flags",
    status_code=status.HTTP_201_CREATED,
    response_model=TraceFlagOut,
)
def flag_trace(
    trace_id: str,
    payload: TraceFlagIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TraceFlag:
    trace = load_trace(db, user.id, trace_id, "write")
    existing = _find_recent_flag(db, trace.id, user.id, payload.reason)
    if existing:
        return existing
    hold_trace(db, trace)
    flag = _trace_flag(trace, user, payload)
    db.add(flag)
    record_audit(
        db,
        "trace.flagged",
        organization_id=trace.organization_id,
        actor_user_id=user.id,
        target_type="trace",
        target_id=trace.id,
        payload={"project_id": trace.project_id, "reason": payload.reason, "note": payload.note, "flag_id": flag.id},
    )
    db.commit()
    db.refresh(flag)
    return flag


@router.get("/traces/{trace_id}/rag", response_model=RagConsolidatedOut)
def get_trace_rag(
    trace_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    trace = load_trace(db, user.id, trace_id)
    spans = db.query(Span).filter(Span.trace_id == trace.id).order_by(Span.started_at.asc()).all()
    return consolidate_rag(trace, spans)


@router.post(
    "/traces/bulk-flag",
    status_code=status.HTTP_201_CREATED,
    response_model=BulkTraceFlagOut,
)
def bulk_flag_traces(
    payload: BulkTraceFlagIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    flags: list[TraceFlag] = []
    created_ids: list[str] = []
    skipped_ids: list[str] = []
    created_by_project: dict[tuple[str, str], list[str]] = defaultdict(list)
    traces = [load_trace(db, user.id, trace_id, "write") for trace_id in payload.trace_ids]
    for trace in traces:
        existing = _find_recent_flag(db, trace.id, user.id, payload.reason)
        if existing:
            flags.append(existing)
            skipped_ids.append(trace.id)
            continue
        hold_trace(db, trace)
        flag = _trace_flag(trace, user, payload)
        db.add(flag)
        flags.append(flag)
        created_ids.append(trace.id)
        created_by_project[(trace.organization_id, trace.project_id)].append(trace.id)
    projects = {trace.id: trace.project_id for trace in traces}
    # One record per project, so deleting a project removes its own and nothing else.
    for (org_id, project_id), trace_ids in created_by_project.items():
        record_audit(
            db,
            "trace.bulk_flagged",
            organization_id=org_id,
            actor_user_id=user.id,
            target_type="trace",
            target_id=trace_ids[0],
            payload={
                "project_id": project_id,
                "trace_ids": trace_ids,
                "skipped_dedup": [trace_id for trace_id in skipped_ids if projects[trace_id] == project_id],
                "reason": payload.reason,
                "note": payload.note,
            },
        )
    db.commit()
    for flag in flags:
        db.refresh(flag)
    return {"data": flags, "created": len(created_ids)}


@router.post("/traces/{trace_id}/rerun", response_model=TraceRerunOut)
async def rerun_trace(
    trace_id: str,
    payload: TraceRerunIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    arq_pool=Depends(get_arq_pool),
) -> dict:
    trace = load_trace(db, user.id, trace_id, "write")
    now = utcnow()
    period = current_period(now)
    # Replay calls the provider with platform keys, so it spends the same judge budget.
    # Lock the org's counter first so concurrent replays see each other's reservations.
    # shortcut: evaluations do not take this lock and SQLite ignores it, so an eval racing a replay can still overshoot by one call; move evals onto the counter if that matters.
    get_or_create_counter(db, trace.organization_id, period, lock=True)
    has_budget, spent, budget = judge_budget_status(trace.project_id, db)
    if not has_budget:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={"error": "judge_budget_exhausted", "spent_usd": round(spent, 6), "budget_usd": round(budget, 6)},
        )
    reserved = estimate_replay_reservation(db, trace.id, payload.model, payload.variables)
    book_replay_cost(db, trace.organization_id, period, reserved)
    metadata = dict(trace.metadata_json or {})
    metadata.update(
        {
            "replay_of": trace.id,
            "replay_status": "queued",
            "replay_reserved_usd": str(reserved),
            "rerun_model": payload.model,
            "rerun_variables": payload.variables,
        }
    )
    new_trace = Trace(
        id=new_id("tr"),
        project_id=trace.project_id,
        organization_id=trace.organization_id,
        client_trace_id=None,
        name=trace.name,
        service=trace.service,
        environment=trace.environment,
        status="partial",
        started_at=now,
        ended_at=now,
        duration_ms=0,
        total_tokens_in=0,
        total_tokens_out=0,
        total_cost_usd=0,
        tags=dict(trace.tags or {}),
        user_ref=trace.user_ref,
        metadata_json=metadata,
        created_at=now,
    )
    db.add(new_trace)
    new_trace_id = new_trace.id
    original_id = trace.id
    org_id = trace.organization_id
    actor_id = user.id

    record_audit(
        db,
        "trace.rerun_requested",
        organization_id=org_id,
        actor_user_id=actor_id,
        target_type="trace",
        target_id=original_id,
        payload={
            "project_id": trace.project_id,
            "new_trace_id": new_trace_id,
            "model": payload.model,
            "variables": payload.variables,
        },
    )
    # Commit before enqueueing: the worker opens its own session and must find the placeholder.
    db.commit()

    try:
        await arq_pool.enqueue_job(
            "replay_trace",
            original_trace_id=original_id,
            new_trace_id=new_trace_id,
        )
    except Exception as exc:
        # Never leave a placeholder stuck in `queued` with no job behind it; this also frees the reservation.
        set_replay_status(db, new_trace, "failed", error="queue_unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="replay_unavailable",
        ) from exc

    return {"new_trace_id": new_trace_id, "status": "queued", "replay_status": "queued"}


@router.post("/traces/compare", response_model=TraceCompareOut)
def compare_traces(
    payload: TraceCompareIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    left = load_trace(db, user.id, payload.left_trace_id)
    right = load_trace(db, user.id, payload.right_trace_id)
    if left.project_id != right.project_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="trace_project_mismatch")

    left_spans = db.query(Span).filter(Span.trace_id == left.id).all()
    right_spans = db.query(Span).filter(Span.trace_id == right.id).all()
    diff = {
        "status_changed": left.status != right.status,
        "duration_delta_ms": right.duration_ms - left.duration_ms,
        "cost_delta_usd": _decimal_to_float(right.total_cost_usd) - _decimal_to_float(left.total_cost_usd),
        "token_delta": (right.total_tokens_in + right.total_tokens_out)
        - (left.total_tokens_in + left.total_tokens_out),
        "started_delta_seconds": int((_to_utc(right.started_at) - _to_utc(left.started_at)).total_seconds()),
        "spans": _compare_spans(left_spans, right_spans),
    }
    return {
        "left": TraceOut.model_validate(left).model_dump(),
        "right": TraceOut.model_validate(right).model_dump(),
        "diff": diff,
    }

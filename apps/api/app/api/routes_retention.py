"""Opt-in trace retention: JWT owners only, and nothing is deleted by these requests."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import get_current_user
from app.domain.services.audit_service import record_audit
from app.domain.services.membership_service import owner_lock
from app.domain.services.trace_retention_service import retention_cutoff
from app.models import Project, Trace, User, utcnow
from app.ownership import project_access
from app.schemas import TraceRetentionIn, TraceRetentionOut, TraceRetentionPreviewIn, TraceRetentionPreviewOut

router = APIRouter(prefix="/v1/projects/{project_id}/trace-retention", tags=["trace-retention"])

# What an expired trace leaves behind, or why it can outlive the period.
EXCLUDED_SCOPES = [
    "dataset_copies", "experiment_results", "audit_logs", "exports", "backups",
    "traces_cited_as_evidence", "unfinished_replays",
]


def _state(days: int | None) -> dict:
    as_of = utcnow()
    return {"as_of": as_of, "cutoff": retention_cutoff(as_of, days) if days is not None else None}


@router.post("/preview", response_model=TraceRetentionPreviewOut)
def preview_trace_retention(
    payload: TraceRetentionPreviewIn,
    project: Project = Depends(project_access(None, "destructive")),
    db: Session = Depends(get_db),
) -> dict:
    """Forecast: traces arrive, expire and get busy between this count and the cleanup."""
    state = _state(payload.days)
    eligible = 0
    if state["cutoff"] is not None:
        eligible = db.query(Trace.id).filter(Trace.project_id == project.id, Trace.created_at <= state["cutoff"]).count()
    return {**state, "current_days": project.trace_retention_days, "proposed_days": payload.days,
            "eligible_traces": eligible, "excluded_scopes": EXCLUDED_SCOPES}


@router.put("", response_model=TraceRetentionOut)
def put_trace_retention(
    payload: TraceRetentionIn,
    project: Project = Depends(project_access(None, "destructive")),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    project_id, organization_id, user_id = project.id, project.organization_id, user.id
    # Waits for the trace being purged, at most; the cleanup reads this row again before each delete. Project comes
    # before organization, as in every audited write: owner_lock never waits, so it cannot deadlock while holding it.
    db.query(Project.id).filter(Project.id == project_id).with_for_update(key_share=True).one()
    with owner_lock(db, organization_id, user_id):
        project = db.query(Project).filter(Project.id == project_id).populate_existing().one()
        current = project.trace_retention_days
        if current != payload.expected_current_days:
            raise HTTPException(status_code=409, detail="retention_changed")
        deletes_more = payload.days is not None and (current is None or payload.days < current)
        if deletes_more and not payload.confirm_historical_deletion:
            raise HTTPException(status_code=409, detail="retention_confirmation_required")
        if payload.days != current:
            project.trace_retention_days = payload.days
            record_audit(db, "trace_retention.updated", organization_id=organization_id, actor_user_id=user_id,
                         target_type="project", target_id=project_id, payload={"from": current, "to": payload.days})
        db.commit()
    return {**_state(payload.days), "current_days": payload.days}

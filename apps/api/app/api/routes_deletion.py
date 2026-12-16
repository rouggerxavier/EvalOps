"""Irreversible deletion of a project or organization: personal JWT of an owner only, executed by the worker."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.schemas_deletion_preview import DeletionOut, DeletionRequest
from app.db import get_db
from app.deps import get_current_user
from app.domain.services import deletion_service
from app.models import DeletionJob, User

router = APIRouter(prefix="/v1", tags=["deletion"])


def _out(job: DeletionJob) -> dict:
    return {"deletion_id": job.id, "scope": job.scope, "target_id": job.target_id, "status": job.status, "reason": job.reason,
            "deleted_rows": job.deleted_rows, "requested_at": job.created_at, "completed_at": job.completed_at}


@router.post("/projects/{project_id}/deletion", status_code=202, response_model=DeletionOut)
def delete_project(project_id: str, payload: DeletionRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _out(deletion_service.request_deletion(db, "project", project_id, user.id, payload.confirm_slug))


@router.post("/organizations/{org_id}/deletion", status_code=202, response_model=DeletionOut)
def delete_organization(org_id: str, payload: DeletionRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _out(deletion_service.request_deletion(db, "organization", org_id, user.id, payload.confirm_slug))


@router.get("/deletions/{deletion_id}", response_model=DeletionOut)
def get_deletion(deletion_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    job = db.get(DeletionJob, deletion_id)
    if job is None or not deletion_service.can_see(db, job, user.id):
        raise HTTPException(status_code=404, detail="not_found")
    return _out(job)

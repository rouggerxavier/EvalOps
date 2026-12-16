"""Nothing new is written to a project or organization once its deletion was accepted (D3).

A request authorized just before the acceptance could otherwise commit content after the purge has
passed, where nobody would ever see or delete it. FOR KEY SHARE conflicts only with the FOR UPDATE the
acceptance takes: either this transaction commits first, and the purge finds its rows, or it sees the
closed target here and is refused with the same 404 a later request gets.
"""
from contextlib import contextmanager

from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.orm import Session

ALLOWED = "writes_to_closed_targets"


@contextmanager
def writes_to_closed_targets(db: Session):
    """For the deletion itself, and for work holding a trace's execution lock: the purge waits for that lock."""
    previous = db.info.get(ALLOWED, False)
    db.info[ALLOWED] = True
    try:
        yield
    finally:
        db.info[ALLOWED] = previous


def _closed(session: Session, model, ids: set[str]) -> set[str]:
    if not ids:
        return set()
    rows = session.execute(
        select(model.id, model.archived_at).where(model.id.in_(ids)).order_by(model.id)
        .with_for_update(read=True, key_share=True)
    )
    return {row.id for row in rows if row.archived_at is not None}


@event.listens_for(Session, "before_flush")
def refuse_writes_to_closed_targets(session: Session, _flush_context, _instances) -> None:
    from app import models as m

    allowed = session.info.get(ALLOWED, False)
    notifications = [row for row in session.new if isinstance(row, m.Notification)]
    projects: set[str] = set()
    organizations: set[str] = set()
    if not allowed:
        for row in session.new:
            if isinstance(row, (m.Notification, m.UsageCounter)):
                continue
            row_projects = {getattr(row, "project_id", None)}
            if isinstance(row, m.AuditLog) and row.target_type != "orgbudget":  # that one belongs to the organization
                row_projects |= {(row.payload or {}).get("project_id"), row.target_id if row.target_type == "project" else None}
            row_projects.discard(None)
            projects |= row_projects
            if not row_projects:
                # A closed organization has only closed projects. Locking it for every trace would refuse membership
                # changes (FOR UPDATE NOWAIT) while anything is being ingested.
                organizations.add(getattr(row, "organization_id", None))
        projects |= {row.id for row in session.dirty if isinstance(row, m.Project) and session.is_modified(row)}
    projects.discard(None)
    organizations.discard(None)
    with session.no_autoflush:
        # Project before organization, like the acceptance.
        closed = _closed(session, m.Project, projects | {row.project_id for row in notifications})
        closed_organizations = _closed(session, m.Organization, organizations)
    if closed & projects or closed_organizations:
        raise HTTPException(status_code=404, detail="not_found")
    for row in notifications:
        # Quota warnings go to every project of the organization: one being deleted must not fail the others.
        if row.project_id in closed:
            session.expunge(row)

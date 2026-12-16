"""Authentication routes: register, login, logout, session info.

Implements a minimal MVP password-based auth flow on top of the existing
JWT bearer system. On register, a default organization and project are
created so the user lands directly in a usable workspace.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import get_current_user
from app.domain.services.rate_limit_service import (
    check_login_rate_limit,
    check_password_change_rate_limit,
    record_login_failure,
    reset_login_failures,
)
from app.models import AuditLog, Membership, Organization, PasswordReset, Project, RevokedToken, User
from app.security import (
    create_session_token,
    decode_access_token,
    hash_password,
    new_id,
    verify_password,
)

router = APIRouter(prefix="/v1/auth", tags=["auth"])


SLUG_RE = re.compile(r"[^a-z0-9-]+")


def _slugify(value: str) -> str:
    base = re.sub(r"\s+", "-", value.strip().lower())
    base = SLUG_RE.sub("", base)
    base = re.sub(r"-+", "-", base).strip("-")
    return base[:48] or "workspace"


def _unique_slug(db: Session, *, kind: str, base: str, org_id: str | None = None) -> str:
    candidate = base
    suffix = 2
    while True:
        if kind == "org":
            taken = db.query(Organization).filter(Organization.slug == candidate).first()
        else:
            taken = (
                db.query(Project)
                .filter(Project.organization_id == org_id, Project.slug == candidate)
                .first()
            )
        if taken is None:
            return candidate
        candidate = f"{base}-{suffix}"
        suffix += 1


def _client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _audit_failed_login(db: Session, email: str, ip: str, reason: str) -> None:
    """G-16: record a minimal audit row for every failed credential check."""
    db.add(
        AuditLog(
            id=new_id("aud"),
            organization_id=None,
            actor_user_id=None,
            action="auth.failed_login",
            target_type="user",
            target_id=None,
            payload={"email": email, "ip": ip, "reason": reason},
        )
    )
    db.commit()


EMAIL_RE_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320, pattern=EMAIL_RE_PATTERN)
    name: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=8, max_length=256)
    org_name: str | None = Field(default=None, max_length=255)
    project_name: str | None = Field(default=None, max_length=255)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320, pattern=EMAIL_RE_PATTERN)
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


class WorkspaceOut(BaseModel):
    org_id: str
    org_slug: str
    org_name: str
    project_id: str
    project_slug: str
    project_name: str


class AuthResponse(BaseModel):
    token: str
    user: dict
    workspace: WorkspaceOut | None = None


def _user_dict(user: User) -> dict:
    return {"id": user.id, "email": user.email, "name": user.name}


def _default_workspace_for_user(db: Session, user: User) -> WorkspaceOut | None:
    # The oldest membership that still has an active project: deleting one project must not lock the user out of the rest.
    row = (
        db.query(Organization, Project)
        .join(Membership, Membership.organization_id == Organization.id)
        .join(Project, Project.organization_id == Organization.id)
        .filter(Membership.user_id == user.id, Organization.archived_at.is_(None), Project.archived_at.is_(None))
        .order_by(Membership.created_at, Project.created_at)
        .first()
    )
    if row is None:
        return None
    org, project = row
    return WorkspaceOut(
        org_id=org.id,
        org_slug=org.slug,
        org_name=org.name,
        project_id=project.id,
        project_slug=project.slug,
        project_name=project.name,
    )


@router.post("/register", status_code=status.HTTP_201_CREATED, response_model=AuthResponse)
def register(payload: RegisterRequest, db: Session = Depends(get_db)) -> AuthResponse:
    email = payload.email.lower().strip()
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="email_taken")

    user = User(
        id=new_id("usr"),
        email=email,
        name=payload.name.strip(),
        password_hash=hash_password(payload.password),
    )
    db.add(user)

    org_display = (payload.org_name or f"{user.name}'s Workspace").strip()
    org_slug = _unique_slug(db, kind="org", base=_slugify(org_display))
    org = Organization(id=new_id("org"), name=org_display, slug=org_slug)
    db.add(org)
    db.flush()

    db.add(Membership(user_id=user.id, organization_id=org.id, role="owner"))

    project_display = (payload.project_name or "Default project").strip()
    project_slug = _unique_slug(
        db, kind="project", base=_slugify(project_display), org_id=org.id
    )
    project = Project(
        id=new_id("prj"),
        organization_id=org.id,
        name=project_display,
        slug=project_slug,
        description=None,
    )
    db.add(project)
    db.commit()
    db.refresh(user)
    db.refresh(org)
    db.refresh(project)

    token = create_session_token(
        sub=user.id, email=user.email, name=user.name, credential_version=user.credential_version
    )
    workspace = WorkspaceOut(
        org_id=org.id,
        org_slug=org.slug,
        org_name=org.name,
        project_id=project.id,
        project_slug=project.slug,
        project_name=project.name,
    )
    return AuthResponse(token=token, user=_user_dict(user), workspace=workspace)


@router.post("/login", response_model=AuthResponse)
def login(
    payload: LoginRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> AuthResponse:
    email = payload.email.lower().strip()
    ip = _client_ip(request)

    retry_after = check_login_rate_limit(email, ip)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="too_many_attempts",
            headers={"Retry-After": str(retry_after)},
        )

    user = db.query(User).filter(User.email == email).first()
    if user is None or not user.password_hash or not verify_password(payload.password, user.password_hash):
        record_login_failure(email, ip)
        _audit_failed_login(db, email, ip, "invalid_credentials")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid_credentials")

    reset_login_failures(email, ip)
    token = create_session_token(
        sub=user.id, email=user.email, name=user.name, credential_version=user.credential_version
    )
    workspace = _default_workspace_for_user(db, user)
    return AuthResponse(token=token, user=_user_dict(user), workspace=workspace)


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
def change_password(
    payload: ChangePasswordRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    retry_after = check_password_change_rate_limit(user.id)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="too_many_attempts",
            headers={"Retry-After": str(retry_after)},
        )

    expected_version = user.credential_version
    # Refresh the identity-map entry after acquiring the lock: another session may have changed it.
    locked_user = db.query(User).filter(User.id == user.id).populate_existing().with_for_update().one()
    if locked_user.credential_version != expected_version:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="unauthorized")
    if not locked_user.password_hash or not verify_password(payload.current_password, locked_user.password_hash):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid_credentials")

    # The version predicate also prevents lost updates on SQLite, which ignores FOR UPDATE.
    result = db.execute(
        update(User).where(User.id == locked_user.id, User.credential_version == expected_version).values(
            password_hash=hash_password(payload.new_password), credential_version=expected_version + 1,
        )
    )
    if result.rowcount != 1:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="unauthorized")
    db.execute(delete(PasswordReset).where(PasswordReset.user_id == locked_user.id))
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> Response:
    """G-15: idempotent server-side revoke of the current JWT.

    Behaviour:
      * No / malformed Authorization header → 204 (no-op).
      * Token cannot be decoded → 204 (already useless).
      * Token has no ``jti`` (issued before Phase 2 rollout) → 204; token
        will continue to work until its natural ``exp``. Document.
      * Token has ``jti`` → insert into ``revoked_tokens``; subsequent
        ``get_current_user`` calls reject it. Re-logout is a no-op.
    """
    if not authorization or not authorization.startswith("Bearer "):
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    token = authorization.removeprefix("Bearer ").strip()
    try:
        claims = decode_access_token(token)
    except Exception:  # noqa: BLE001
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    jti = claims.get("jti")
    exp = claims.get("exp")
    if not jti or not exp:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    if db.get(RevokedToken, jti) is None:
        try:
            db.add(
                RevokedToken(
                    jti=jti,
                    expires_at=datetime.fromtimestamp(int(exp), tz=timezone.utc),
                )
            )
            db.commit()
        except IntegrityError:
            db.rollback()

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/session", response_model=AuthResponse)
def session(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> AuthResponse:
    workspace = _default_workspace_for_user(db, user)
    return AuthResponse(token="", user=_user_dict(user), workspace=workspace)


class ForgotPasswordRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320, pattern=EMAIL_RE_PATTERN)


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]{43}$")
    new_password: str = Field(min_length=8, max_length=256)


def _recovery_unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="recovery_unavailable")


@router.post("/forgot-password", status_code=202)
async def forgot_password(payload: ForgotPasswordRequest, request: Request, db: Session = Depends(get_db)) -> Response:
    from app.config import recovery_mail_config
    from app.domain.services.password_recovery import prepare_request
    from app.domain.services.rate_limit_service import check_recovery_rate_limits

    pool = getattr(request.app.state, "arq_pool", None)
    if recovery_mail_config() is None or pool is None:
        raise _recovery_unavailable()
    email = payload.email.strip().lower()
    try:
        # Global dependencies are checked before lookup, regardless of account existence.
        await pool.ping()
        retry, account_allowed = check_recovery_rate_limits(email, _client_ip(request))
    except Exception:
        raise _recovery_unavailable() from None
    if retry is not None:
        raise HTTPException(status_code=429, detail="too_many_attempts", headers={"Retry-After": str(retry)})
    if account_allowed:
        now = datetime.now(timezone.utc)
        request_id = new_id("pwr")
        user = db.query(User).filter(User.email == email).first()
        user_id, version = new_id("usr"), 0
        if user is not None and user.password_hash:
            user_id = user.id
            version = prepare_request(db, user.id, request_id, now)
        try:
            await pool.enqueue_job("send_password_reset_job", user_id, version, request_id, now.isoformat(),
                                   _job_id=request_id, _expires=1800)
        except Exception:
            raise _recovery_unavailable() from None
    return Response(status_code=202)


@router.post("/reset-password", status_code=204)
def reset_password(payload: ResetPasswordRequest, request: Request, db: Session = Depends(get_db)) -> Response:
    from app.config import recovery_mail_config
    from app.domain.services.password_recovery import consume_reset
    from app.domain.services.rate_limit_service import check_recovery_rate_limits

    if recovery_mail_config() is None:
        raise _recovery_unavailable()
    try:
        retry, _ = check_recovery_rate_limits(None, _client_ip(request))
    except Exception:
        raise _recovery_unavailable() from None
    if retry is not None:
        raise HTTPException(status_code=429, detail="too_many_attempts", headers={"Retry-After": str(retry)})
    if not consume_reset(db, payload.token, payload.new_password):
        raise HTTPException(status_code=400, detail="invalid_reset")
    return Response(status_code=204)

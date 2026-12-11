"""Admin API: session auth, users CRUD, read-only runs/queue."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select, tuple_, update
from sqlalchemy.orm import selectinload

from app.adapters.github import GitHubAppClient, GitHubError
from app.api.admin_auth import ADMIN_SESSION_COOKIE, AdminPrincipal, AdminPrincipalDep, require_admin_role
from app.api.deps import SessionDep, get_redis
from app.api.v1.admin_schemas import (
    AdminCommentCleanupRequest,
    AdminFindingDetail,
    AdminFindingItem,
    AdminFindingListResponse,
    AdminFindingReconcileRequest,
    AdminFindingSuppressRequest,
    AdminFindingUnsuppressRequest,
    AdminLoginRequest,
    AdminMeResponse,
    AdminOpenFindings,
    AdminPasswordResetRequest,
    AdminPatSpaceItem,
    AdminQueueResponse,
    AdminRepoDetailResponse,
    AdminRepoFindingItem,
    AdminRepoItem,
    AdminRepoListResponse,
    AdminRepoPRItem,
    AdminRepositorySpaceListResponse,
    AdminRunItem,
    AdminRunListResponse,
    AdminSpaceItem,
    AdminSpaceListResponse,
    AdminUserCreateRequest,
    AdminUserListResponse,
    AdminUserPublic,
    AdminUserUpdateRequest,
)
from app.config import get_settings
from app.metrics import ops_snapshot
from app.models import LEGACY_OWNER_ID, AdminUser, Finding, PullRequest, Repository, ReviewRun
from app.owners.context import OwnerContext
from app.owners.registry import get_owner_registry
from app.services.admin_passwords import (
    MIN_ADMIN_PASSWORD_LENGTH,
    ahash_password,
    averify_password,
    password_too_short,
)
from app.services.admin_repository_cache import RepositoryCache, invalidate_repository_cache, signal_repository_change
from app.services.admin_root_crypto import get_root_credentials
from app.services.admin_sessions import (
    check_and_bump_rate_limit,
    create_session,
    destroy_session,
)
from app.services.admin_user_ops import (
    AdminLoginConflictError,
    LastActiveAdminError,
    create_admin_user,
    reset_password_atomic,
    update_user_atomic,
)
from app.services.finding_status import FINDING_STATUS_OPEN, SUPPRESSED_FINDING_STATUSES

router = APIRouter()
logger = logging.getLogger(__name__)

ADMIN_PREFIX = "/api/v1/admin"
_NO_STORE_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def mount_admin_api(app: FastAPI) -> None:
    """Mount the admin router; every response under the prefix (errors included) is no-store."""
    app.include_router(router, prefix=ADMIN_PREFIX, tags=["admin"])

    @app.middleware("http")
    async def _admin_no_store(request: Request, call_next):  # noqa: ANN001, ANN202
        response = await call_next(request)
        if request.url.path == ADMIN_PREFIX or request.url.path.startswith(ADMIN_PREFIX + "/"):
            response.headers.update(_NO_STORE_HEADERS)
        return response


_MAX_LIMIT = 100
_DEFAULT_LIMIT = 50
_PRESENCE_CONCURRENCY = 8
_APP_SPACE_ENUMERATION_TIMEOUT = 10.0
_PAT_REPOSITORY_PAGE_TIMEOUT = 10.0
_GENERIC_AUTH_ERROR = "invalid credentials"
_DUMMY_HASH = "$argon2id$v=19$m=65536,t=3,p=4$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
_RATE_LIMIT_ERROR = "too many attempts"


def _secure_eq(left: str, right: str) -> bool:
    """Length-safe compare for secrets.compare_digest (raises on length mismatch)."""
    if len(left) != len(right):
        return False
    return secrets.compare_digest(left, right)


def ensure_json_content_type(request: Request) -> None:
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        raise HTTPException(status_code=415, detail="application/json required")


JsonContentType = Annotated[None, Depends(ensure_json_content_type)]


def _client_ip(request: Request) -> str:
    """Peer address as seen by uvicorn (use --proxy-headers behind a trusted reverse proxy)."""
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _set_session_cookie(response: Response, token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        key=ADMIN_SESSION_COOKIE,
        value=token,
        max_age=settings.admin_session_ttl_seconds,
        httponly=True,
        samesite="strict",
        secure=settings.admin_cookie_secure,
        path="/",
    )


def _clear_session_cookie(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(
        key=ADMIN_SESSION_COOKIE,
        path="/",
        httponly=True,
        samesite="strict",
        secure=settings.admin_cookie_secure,
    )


def _user_public(user: AdminUser) -> AdminUserPublic:
    return AdminUserPublic(
        id=user.id,
        login=user.login,
        role=user.role,  # type: ignore[arg-type]
        is_active=user.is_active,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


def _to_run_item(run: ReviewRun) -> AdminRunItem:
    pr = run.pull_request
    repo = pr.repository if pr is not None else None
    return AdminRunItem(
        id=run.id,
        owner_id=run.owner_id,
        repository=repo.full_name if repo is not None else "",
        pull_request_number=pr.number if pr is not None else 0,
        head_sha=run.head_sha or "",
        status=run.status,
        trigger=run.trigger,
        created_at=run.created_at,
        updated_at=run.updated_at,
        comment_url=run.comment_url,
        has_sensitive_content=run.has_sensitive_content,
        error_code=run.error_code,
        skip_reason=run.skip_reason,
        comment_cleaned_by=run.comment_cleaned_by,
        comment_cleaned_at=run.comment_cleaned_at,
        comment_cleanup_reason=run.comment_cleanup_reason,
    )


@router.post("/login")
async def login(
    request: Request,
    session: SessionDep,
    _: JsonContentType,
    body: AdminLoginRequest,
) -> Response:
    """Authenticate root (env) or DB user; set HttpOnly session cookie."""
    redis = request.app.state.redis
    settings = get_settings()

    allowed = await check_and_bump_rate_limit(
        redis,
        login=body.login,
        ip=_client_ip(request),
        per_login=settings.admin_login_rate_limit_per_login,
        per_ip=settings.admin_login_rate_limit_per_ip,
        window_seconds=settings.admin_login_rate_window_seconds,
    )
    if not allowed:
        raise HTTPException(status_code=429, detail=_RATE_LIMIT_ERROR)

    login_name = body.login.strip()
    password = body.password
    authenticated_kind: str | None = None
    role = "admin"
    user_id: str | None = None
    session_version: int | None = None
    root_fingerprint: str | None = None
    db_user: AdminUser | None = None

    # Every attempt (root included) does the same work: one DB lookup, then one argon2 verify.
    found = (await session.execute(select(AdminUser).where(AdminUser.login == login_name))).scalar_one_or_none()
    root = get_root_credentials()
    is_root = root is not None and _secure_eq(login_name, root.login)
    if is_root:
        # Root takes precedence over a same-named DB row (startup also rejects that collision).
        pw_hash = root.password_hash
    else:
        db_user = found
        pw_hash = db_user.password_hash if db_user is not None else _DUMMY_HASH
    ok = await averify_password(pw_hash, password)

    if is_root:
        if ok:
            authenticated_kind = "root"
            role = "admin"
            user_id = None
            root_fingerprint = root.fingerprint
    else:
        if db_user is not None and db_user.is_active and ok and db_user.role in ("admin", "viewer"):
            authenticated_kind = "user"
            role = db_user.role
            user_id = str(db_user.id)
            session_version = int(db_user.session_version)

    if authenticated_kind is None:
        raise HTTPException(status_code=401, detail=_GENERIC_AUTH_ERROR)

    if authenticated_kind == "user" and db_user is not None:
        db_user.last_login_at = datetime.now(UTC)
        await session.commit()

    sess = await create_session(
        redis,
        kind=authenticated_kind,  # type: ignore[arg-type]
        role=role,  # type: ignore[arg-type]
        login=login_name if authenticated_kind == "root" else (db_user.login if db_user else login_name),
        user_id=user_id,
        ttl_seconds=settings.admin_session_ttl_seconds,
        session_version=session_version,
        root_fingerprint=root_fingerprint,
    )
    response = JSONResponse({"ok": True, "role": role, "kind": authenticated_kind})
    _set_session_cookie(response, sess.token)
    return response


@router.post("/logout")
async def logout(
    request: Request,
    _: JsonContentType,
    principal: AdminPrincipalDep,
) -> Response:
    redis = request.app.state.redis
    await destroy_session(redis, principal.session_token)
    response = JSONResponse({"ok": True})
    _clear_session_cookie(response)
    return response


@router.get("/me", response_model=AdminMeResponse)
async def me(principal: AdminPrincipalDep) -> AdminMeResponse:
    return AdminMeResponse(
        login=principal.login, role=principal.role, kind=principal.kind, session_ref=_admin_session_ref(principal)
    )


def _admin_session_ref(principal: AdminPrincipal) -> str:
    return sha256(f"admin-ui:{principal.session_token}".encode()).hexdigest()


def _admin_only(principal: AdminPrincipal) -> AdminPrincipal:
    return require_admin_role(principal)


@router.get("/users", response_model=AdminUserListResponse)
async def list_users(
    session: SessionDep,
    principal: AdminPrincipalDep,
) -> AdminUserListResponse:
    _admin_only(principal)
    rows = (await session.execute(select(AdminUser).order_by(AdminUser.created_at.asc()))).scalars().all()
    return AdminUserListResponse(items=[_user_public(u) for u in rows])


@router.post("/users", response_model=AdminUserPublic, status_code=201)
async def create_user(
    request: Request,
    session: SessionDep,
    principal: AdminPrincipalDep,
    _: JsonContentType,
    body: AdminUserCreateRequest,
) -> AdminUserPublic:
    _admin_only(principal)
    settings = get_settings()

    login_name = body.login.strip()
    if not login_name:
        raise HTTPException(status_code=422, detail="login is required")
    root_login = (settings.admin_root_login or "").strip()
    if root_login and _secure_eq(login_name, root_login):
        raise HTTPException(status_code=409, detail="login conflicts with admin root")
    if password_too_short(body.password):
        raise HTTPException(
            status_code=422,
            detail=f"password must be at least {MIN_ADMIN_PASSWORD_LENGTH} characters",
        )
    existing = (await session.execute(select(AdminUser.id).where(AdminUser.login == login_name))).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="login already exists")

    user = AdminUser(
        id=uuid.uuid4(),
        login=login_name,
        password_hash=await ahash_password(body.password),
        role=body.role,
        is_active=True,
        session_version=0,
    )
    try:
        await create_admin_user(session, user)
    except AdminLoginConflictError:
        raise HTTPException(status_code=409, detail="login already exists") from None
    return _user_public(user)


@router.patch("/users/{user_id}", response_model=AdminUserPublic)
async def update_user(
    user_id: uuid.UUID,
    session: SessionDep,
    principal: AdminPrincipalDep,
    _: JsonContentType,
    body: AdminUserUpdateRequest,
) -> AdminUserPublic:
    _admin_only(principal)

    user = (await session.execute(select(AdminUser).where(AdminUser.id == user_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")

    new_role = None
    new_active = None
    bump = False
    if body.role is not None and body.role != user.role:
        new_role = body.role
        bump = True
    if body.is_active is not None and body.is_active != user.is_active:
        new_active = body.is_active
        if not body.is_active:
            bump = True

    if new_role is None and new_active is None:
        return _user_public(user)

    rootless = not (get_settings().admin_root_login or "").strip()
    try:
        updated = await update_user_atomic(
            session,
            user_id=user_id,
            role=new_role,
            is_active=new_active,
            bump_session=bump,
            protect_last_admin=rootless,
        )
    except LastActiveAdminError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="cannot demote or deactivate the last active admin") from None
    await session.commit()
    if updated is None:
        raise HTTPException(status_code=404, detail="user not found")
    return _user_public(updated)


@router.post("/users/{user_id}/reset-password", response_model=AdminUserPublic)
async def reset_password(
    user_id: uuid.UUID,
    session: SessionDep,
    principal: AdminPrincipalDep,
    _: JsonContentType,
    body: AdminPasswordResetRequest,
) -> AdminUserPublic:
    _admin_only(principal)
    if password_too_short(body.password):
        raise HTTPException(
            status_code=422,
            detail=f"password must be at least {MIN_ADMIN_PASSWORD_LENGTH} characters",
        )
    updated = await reset_password_atomic(
        session,
        user_id=user_id,
        password_hash=await ahash_password(body.password),
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="user not found")
    await session.commit()
    return _user_public(updated)


@router.get("/runs", response_model=AdminRunListResponse)
async def list_runs(
    session: SessionDep,
    _: AdminPrincipalDep,
    owner_id: Annotated[str | None, Query()] = None,
    repo: Annotated[str | None, Query(description="Repository full_name")] = None,
    status: Annotated[str | None, Query()] = None,
    sensitive: Annotated[bool | None, Query(description="has_sensitive_content")] = None,
    cleaned: Annotated[bool | None, Query(description="comment cleaned by an admin")] = None,
    limit: Annotated[int, Query(ge=1, le=_MAX_LIMIT)] = _DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AdminRunListResponse:
    owner = (owner_id or "").strip() or None
    repo_name = (repo or "").strip() or None
    st = (status or "").strip() or None
    filters: list[Any] = []
    if owner:
        filters.append(ReviewRun.owner_id == owner)
    if st:
        filters.append(ReviewRun.status == st)
    if repo_name:
        filters.append(Repository.full_name == repo_name)
    if sensitive is not None:
        filters.append(
            ReviewRun.has_sensitive_content.is_(True) if sensitive else ReviewRun.has_sensitive_content.isnot(True)
        )
    if cleaned is not None:
        filters.append(ReviewRun.comment_cleaned_at.isnot(None) if cleaned else ReviewRun.comment_cleaned_at.is_(None))

    base = (
        select(ReviewRun)
        .join(PullRequest, ReviewRun.pull_request_id == PullRequest.id)
        .join(Repository, PullRequest.repository_id == Repository.id)
        .options(selectinload(ReviewRun.pull_request).selectinload(PullRequest.repository))
    )
    if filters:
        base = base.where(*filters)

    count_q = (
        select(func.count())
        .select_from(ReviewRun)
        .join(PullRequest, ReviewRun.pull_request_id == PullRequest.id)
        .join(Repository, PullRequest.repository_id == Repository.id)
    )
    if filters:
        count_q = count_q.where(*filters)
    total = int((await session.execute(count_q)).scalar_one())
    rows = (
        (await session.execute(base.order_by(ReviewRun.created_at.desc()).limit(limit).offset(offset))).scalars().all()
    )
    return AdminRunListResponse(
        items=[_to_run_item(run) for run in rows],
        limit=limit,
        offset=offset,
        count=total,
    )


@router.get("/runs/{review_run_id}", response_model=AdminRunItem)
async def get_run(
    review_run_id: uuid.UUID,
    session: SessionDep,
    _: AdminPrincipalDep,
    owner_id: Annotated[str | None, Query()] = None,
) -> AdminRunItem:
    run = (
        await session.execute(
            select(ReviewRun)
            .options(selectinload(ReviewRun.pull_request).selectinload(PullRequest.repository))
            .where(ReviewRun.id == review_run_id)
        )
    ).scalar_one_or_none()
    if run is None:
        raise HTTPException(status_code=404, detail="review run not found")
    owner = (owner_id or "").strip()
    if owner and run.owner_id != owner:
        raise HTTPException(status_code=404, detail="review run not found")
    return _to_run_item(run)


_FINDING_NOT_FOUND = "finding not found"


def _finding_fields(finding: Finding) -> dict[str, Any]:
    pr = finding.pull_request
    repo = pr.repository if pr is not None else None
    return {
        "id": finding.id,
        "owner_id": finding.owner_id,
        "repository": repo.full_name if repo is not None else "",
        "pull_request_number": pr.number if pr is not None else 0,
        "stable_id": finding.stable_id,
        "severity": finding.severity,
        "category": finding.category,
        "path": finding.path,
        "line": finding.line,
        "title": finding.title,
        "current_status": finding.current_status,
        "first_seen_run_id": finding.first_seen_run_id,
        "last_seen_run_id": finding.last_seen_run_id,
        "status_changed_by": finding.status_changed_by,
        "status_changed_at": finding.status_changed_at,
        "status_reason": finding.status_reason,
        "created_at": finding.created_at,
        "updated_at": finding.updated_at,
    }


def _finding_detail(finding: Finding) -> AdminFindingDetail:
    return AdminFindingDetail(
        **_finding_fields(finding),
        scenario=finding.scenario,
        evidence=finding.evidence,
        recommendation=finding.recommendation,
    )


async def _load_finding(session: Any, finding_id: uuid.UUID) -> Finding | None:
    return (
        await session.execute(
            select(Finding)
            .options(selectinload(Finding.pull_request).selectinload(PullRequest.repository))
            .where(Finding.id == finding_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def _finding_page_cursor(direction: str, created_at: datetime, finding_id: uuid.UUID) -> str:
    return f"{direction}|{created_at.isoformat()}|{finding_id}"


@router.get("/findings", response_model=AdminFindingListResponse, response_model_exclude_unset=True)
async def list_findings(
    session: SessionDep,
    _: AdminPrincipalDep,
    owner_id: Annotated[str | None, Query()] = None,
    repo: Annotated[str | None, Query(description="Repository full_name")] = None,
    pr: Annotated[int | None, Query(ge=1, le=2_147_483_647, description="Pull request number")] = None,
    status: Annotated[list[str] | None, Query()] = None,
    severity: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=_MAX_LIMIT)] = _DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    cursor: Annotated[str | None, Query(max_length=96, description="Empty to start cursor pagination")] = None,
) -> AdminFindingListResponse:
    backward = False
    inclusive = False
    boundary = None
    if cursor is not None and offset:
        raise HTTPException(status_code=422, detail="invalid finding cursor")
    if cursor:
        try:
            direction, created_at, finding_id = cursor.split("|")
            timestamp = datetime.fromisoformat(created_at)
            if direction not in ("next", "previous", "next_inclusive", "previous_inclusive"):
                raise ValueError
            if timestamp.tzinfo is None:
                raise ValueError
            boundary = (timestamp.astimezone(UTC), uuid.UUID(finding_id))
            backward = direction.startswith("previous")
            inclusive = direction.endswith("_inclusive")
        except (ValueError, OverflowError):
            raise HTTPException(status_code=422, detail="invalid finding cursor") from None

    filters: list[Any] = []
    if (owner_id or "").strip():
        filters.append(Finding.owner_id == owner_id.strip())
    if (repo or "").strip():
        filters.append(Repository.full_name == repo.strip())
    if pr is not None:
        filters.append(PullRequest.number == pr)
    statuses = [s.strip() for s in (status or []) if s.strip()]
    if statuses:
        filters.append(Finding.current_status.in_(statuses))
    if (severity or "").strip():
        filters.append(Finding.severity == severity.strip())

    joined = (
        select(Finding)
        .join(PullRequest, Finding.pull_request_id == PullRequest.id)
        .join(Repository, PullRequest.repository_id == Repository.id)
    )
    count_q = (
        select(func.count())
        .select_from(Finding)
        .join(PullRequest, Finding.pull_request_id == PullRequest.id)
        .join(Repository, PullRequest.repository_id == Repository.id)
    )
    if filters:
        joined = joined.where(*filters)
        count_q = count_q.where(*filters)
    total = int((await session.execute(count_q)).scalar_one())
    matching = joined
    joined = joined.options(selectinload(Finding.pull_request).selectinload(PullRequest.repository))
    if cursor is None:
        rows = (
            (await session.execute(joined.order_by(Finding.updated_at.desc(), Finding.id).limit(limit).offset(offset)))
            .scalars()
            .all()
        )
        return AdminFindingListResponse(
            items=[AdminFindingItem(**_finding_fields(f)) for f in rows], limit=limit, offset=offset, count=total
        )

    sort_key = tuple_(Finding.created_at, Finding.id)
    if boundary is not None:
        if backward:
            joined = joined.where(sort_key >= boundary if inclusive else sort_key > boundary)
        else:
            joined = joined.where(sort_key <= boundary if inclusive else sort_key < boundary)
    if backward:
        joined = joined.order_by(Finding.created_at, Finding.id)
    else:
        joined = joined.order_by(Finding.created_at.desc(), Finding.id.desc())
    rows = (await session.execute(joined.limit(limit + 1).offset(offset))).scalars().all()
    has_more = len(rows) > limit
    page = list(rows[:limit])
    if backward:
        page.reverse()
    previous_cursor = None
    next_cursor = None
    if page:
        first, last = page[0], page[-1]
        first_key = (first.created_at, first.id)
        last_key = (last.created_at, last.id)
        has_previous = has_more if backward else False
        has_next = has_more if not backward else False
        if backward:
            has_next = bool(await session.scalar(select(matching.where(sort_key < last_key).exists())))
        elif boundary is not None or offset > 0:
            has_previous = bool(await session.scalar(select(matching.where(sort_key > first_key).exists())))
        if has_previous:
            previous_cursor = _finding_page_cursor("previous", *first_key)
        if has_next:
            next_cursor = _finding_page_cursor("next", *last_key)
    elif boundary is not None and total:
        # An empty traversal can return across its original edge even if that row still exists.
        if backward:
            next_cursor = _finding_page_cursor("next_inclusive", *boundary)
        else:
            previous_cursor = _finding_page_cursor("previous_inclusive", *boundary)
    return AdminFindingListResponse(
        items=[AdminFindingItem(**_finding_fields(f)) for f in page],
        limit=limit,
        offset=offset,
        count=total,
        previous_cursor=previous_cursor,
        next_cursor=next_cursor,
    )


@router.get("/findings/{finding_id}", response_model=AdminFindingDetail)
async def get_finding(
    finding_id: uuid.UUID,
    session: SessionDep,
    _: AdminPrincipalDep,
    owner_id: Annotated[str | None, Query()] = None,
) -> AdminFindingDetail:
    finding = await _load_finding(session, finding_id)
    owner = (owner_id or "").strip()
    if finding is None or (owner and finding.owner_id != owner):
        raise HTTPException(status_code=404, detail=_FINDING_NOT_FOUND)
    return _finding_detail(finding)


async def _finish_finding_update(session: Any, finding_id: uuid.UUID) -> AdminFindingDetail:
    # Read the response while the update still holds the row lock.
    finding = await _load_finding(session, finding_id)
    if finding is None:
        await session.rollback()
        raise HTTPException(status_code=404, detail=_FINDING_NOT_FOUND)
    detail = _finding_detail(finding)
    await session.commit()
    return detail


def _require_finding_editor(principal: AdminPrincipal, expected_session_ref: str | None) -> None:
    if expected_session_ref is not None and not _secure_eq(expected_session_ref, _admin_session_ref(principal)):
        raise HTTPException(status_code=412, detail="admin session changed")
    _admin_only(principal)


@router.post("/findings/{finding_id}/reconcile", response_model=AdminFindingDetail)
async def reconcile_finding(
    finding_id: uuid.UUID,
    session: SessionDep,
    _: JsonContentType,
    principal: AdminPrincipalDep,
    body: AdminFindingReconcileRequest,
) -> AdminFindingDetail:
    _require_finding_editor(principal, body.expected_session_ref)
    # A delayed save and reconciliation compete for the same version. If reconciliation
    # wins, it retires that version without changing the decision or its audit fields.
    await session.execute(
        update(Finding)
        .where(Finding.id == finding_id, Finding.updated_at == body.expected_updated_at)
        .values(updated_at=func.greatest(func.clock_timestamp(), Finding.updated_at + timedelta(microseconds=1)))
    )
    return await _finish_finding_update(session, finding_id)


@router.post("/findings/{finding_id}/suppress", response_model=AdminFindingDetail)
async def suppress_finding(
    finding_id: uuid.UUID,
    session: SessionDep,
    _: JsonContentType,
    principal: AdminPrincipalDep,
    body: AdminFindingSuppressRequest,
) -> AdminFindingDetail:
    _require_finding_editor(principal, body.expected_session_ref)
    # Single UPDATE; a review run already in flight may still overwrite it (documented residual risk).
    stmt = update(Finding).where(Finding.id == finding_id)
    if body.expected_updated_at is not None:
        stmt = stmt.where(Finding.updated_at == body.expected_updated_at)
    changed = (
        await session.execute(
            stmt.values(
                current_status=body.status,
                status_changed_by=principal.login,
                status_changed_at=func.now(),
                status_reason=(body.reason or "").strip() or None,
            ).returning(Finding.id)
        )
    ).scalar_one_or_none()
    if changed is None:
        await session.rollback()
        if await _load_finding(session, finding_id) is None:
            raise HTTPException(status_code=404, detail=_FINDING_NOT_FOUND)
        raise HTTPException(status_code=409, detail="finding changed")
    return await _finish_finding_update(session, finding_id)


@router.post("/findings/{finding_id}/unsuppress", response_model=AdminFindingDetail)
async def unsuppress_finding(
    finding_id: uuid.UUID,
    session: SessionDep,
    _: JsonContentType,
    principal: AdminPrincipalDep,
    body: AdminFindingUnsuppressRequest,
) -> AdminFindingDetail:
    _require_finding_editor(principal, body.expected_session_ref)
    stmt = update(Finding).where(
        Finding.id == finding_id, Finding.current_status.in_(sorted(SUPPRESSED_FINDING_STATUSES))
    )
    if body.expected_updated_at is not None:
        stmt = stmt.where(Finding.updated_at == body.expected_updated_at)
    changed = (
        await session.execute(
            stmt.values(
                current_status=FINDING_STATUS_OPEN,
                status_changed_by=principal.login,
                status_changed_at=func.now(),
                status_reason=None,
            ).returning(Finding.id)
        )
    ).scalar_one_or_none()
    if changed is None:
        await session.rollback()
        exists = await _load_finding(session, finding_id)
        if exists is None:
            raise HTTPException(status_code=404, detail=_FINDING_NOT_FOUND)
        if body.expected_updated_at is not None and exists.updated_at != body.expected_updated_at:
            raise HTTPException(status_code=409, detail="finding changed")
        raise HTTPException(status_code=409, detail="finding is not suppressed")
    return await _finish_finding_update(session, finding_id)


_COMMENT_PATH_RE = re.compile(r"/([^/]+)/([^/]+)/(?:pull|issues)/(\d+)")
_COMMENT_FRAGMENT_RE = re.compile(r"issuecomment-(\d+)")


def _comment_id_for_repo(url: str, full_name: str, number: int) -> int | None:
    """Comment id if ``url`` is a github.com comment URL of ``full_name``, else None."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:  # malformed authority, e.g. unmatched IPv6 bracket
        return None
    path = _COMMENT_PATH_RE.fullmatch(parts.path)
    frag = _COMMENT_FRAGMENT_RE.fullmatch(parts.fragment)
    if parts.scheme != "https" or host != "github.com" or path is None or frag is None:
        return None
    if f"{path.group(1)}/{path.group(2)}".lower() != full_name.lower() or int(path.group(3)) != number:
        return None
    return int(frag.group(1))


def _github_for_owner(owner_id: str) -> GitHubAppClient | None:
    ctx = get_owner_registry().get(owner_id)
    if ctx is None:
        return None
    return GitHubAppClient.from_credentials(ctx.github, owner_id=owner_id)


async def _load_run(session: Any, review_run_id: uuid.UUID) -> ReviewRun | None:
    return (
        await session.execute(
            select(ReviewRun)
            .options(selectinload(ReviewRun.pull_request).selectinload(PullRequest.repository))
            .where(ReviewRun.id == review_run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


@router.post("/runs/{review_run_id}/cleanup-comment", response_model=AdminRunItem)
async def cleanup_run_comment(
    review_run_id: uuid.UUID,
    session: SessionDep,
    _: JsonContentType,
    principal: AdminPrincipalDep,
    body: AdminCommentCleanupRequest,
) -> AdminRunItem:
    """Delete the run's published review comment on GitHub (manual cleanup, no re-publish block)."""
    _admin_only(principal)
    run = await _load_run(session, review_run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="review run not found")
    if run.comment_cleaned_at is not None:
        return _to_run_item(run)  # idempotent repeat: no GitHub call
    if not run.comment_url or run.has_sensitive_content is not True:
        raise HTTPException(status_code=409, detail="run has no sensitive comment to clean up")
    repo = run.pull_request.repository if run.pull_request is not None else None
    comment_id = (
        _comment_id_for_repo(run.comment_url, repo.full_name, run.pull_request.number) if repo is not None else None
    )
    if comment_id is None:
        raise HTTPException(status_code=409, detail="comment url not recognized")
    github = _github_for_owner(run.owner_id)
    if github is None:
        raise HTTPException(status_code=409, detail="owner_not_configured")
    owner, name = repo.full_name.split("/", 1)
    try:
        await github.delete_issue_comment(owner, name, comment_id)
    except GitHubError as exc:
        if exc.status_code != 404:  # 404 = already deleted on GitHub: treat as done
            logger.warning("Admin comment cleanup failed for run %s: HTTP %s", run.id, exc.status_code)
            raise HTTPException(status_code=502, detail="github delete failed") from None
    # One comment can be shared by several runs of the PR (sticky): mark them all.
    await session.execute(
        update(ReviewRun)
        .where(
            ReviewRun.pull_request_id == run.pull_request_id,
            ReviewRun.comment_url == run.comment_url,
            ReviewRun.comment_cleaned_at.is_(None),
        )
        .values(
            comment_cleaned_by=principal.login,
            comment_cleaned_at=func.now(),
            comment_cleanup_reason=(body.reason or "").strip() or None,
        )
    )
    await session.commit()
    refreshed = await _load_run(session, review_run_id)
    return _to_run_item(refreshed or run)


@router.get("/queue", response_model=AdminQueueResponse)
async def get_queue(
    request: Request,
    _: AdminPrincipalDep,
    owner_id: Annotated[str | None, Query()] = None,
) -> AdminQueueResponse:
    snap = await ops_snapshot(
        request.app.state.session_factory,
        request.app.state.redis,
        owner_id=owner_id,
    )
    snap["queue_jobs_global"] = snap.pop("queue_jobs")
    return AdminQueueResponse.model_validate(snap)


@dataclass
class _InstallationInfo:
    """Installation info with owning context for multi-owner support."""

    id: int
    login: str
    acc_type: str
    owner_id: str


class _EnumerationError(Exception):
    """The installation list is incomplete."""

    def __init__(
        self, message: str, *, installations: list[_InstallationInfo] | None = None, timed_out: bool = False
    ) -> None:
        super().__init__(message)
        self.installations = installations or []
        self.timed_out = timed_out


async def _app_installations(redis: Redis, owner_id: str, ctx: OwnerContext) -> list[_InstallationInfo]:
    gh_client = GitHubAppClient.from_credentials(ctx.github, owner_id=owner_id)
    cache = RepositoryCache(redis, ctx.github, owner_id)
    try:
        response = await cache.fetch(("installations",), gh_client.list_app_installations)
    except GitHubError as exc:
        raise _EnumerationError(
            f"Failed to enumerate installations for app {ctx.github.app_id} (owner {owner_id})"
        ) from exc

    installations = []
    for item in response:
        account = item.get("account") or {}
        if login := account.get("login"):
            acc_type = account.get("type")
            installations.append(
                _InstallationInfo(
                    id=item["id"],
                    login=login,
                    acc_type=acc_type if acc_type in ("User", "Organization") else "User",
                    owner_id=owner_id,
                )
            )
    return installations


async def _enumerate_all_installations(
    redis: Redis, *, timeout: float | None = None, installation_id: int | None = None, partial: bool = False
) -> tuple[list[_InstallationInfo], dict[int, str]]:
    """Discover Apps independently, returning early when the requested installation is found."""
    apps: dict[int, tuple[str, OwnerContext]] = {}
    for owner_id, ctx in get_owner_registry().owners.items():
        if ctx.github.kind == "app" and ctx.github.app_id:
            apps.setdefault(ctx.github.app_id, (owner_id, ctx))

    tasks = [asyncio.create_task(_app_installations(redis, owner_id, ctx)) for owner_id, ctx in apps.values()]
    timed_out = False
    try:
        async with asyncio.timeout(timeout):
            for completed in asyncio.as_completed(tasks):
                try:
                    installations = await completed
                except _EnumerationError:
                    if installation_id is None and not partial:
                        raise
                    continue
                if installation_id is not None:
                    for inst in installations:
                        if inst.id == installation_id:
                            return [inst], {inst.id: inst.owner_id}
    except TimeoutError:
        timed_out = True
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)

    installations_by_id: dict[int, _InstallationInfo] = {}
    error = "GitHub App installation enumeration timed out" if timed_out else None
    for result in results:
        if isinstance(result, _EnumerationError):
            error = error or str(result)
        elif isinstance(result, asyncio.CancelledError) and timed_out:
            continue
        elif isinstance(result, BaseException):
            raise result
        else:
            for inst in result:
                installations_by_id.setdefault(inst.id, inst)
    installations = list(installations_by_id.values())
    if error:
        raise _EnumerationError(error, installations=installations, timed_out=timed_out)
    return installations, {inst.id: inst.owner_id for inst in installations}


def _has_app_backed_owners() -> bool:
    """Check if any owner has App credentials configured."""
    registry = get_owner_registry()
    for ctx in registry.owners.values():
        if ctx.github.kind == "app" and ctx.github.app_id:
            return True
    return False


def _app_spaces(installations: list[_InstallationInfo]) -> list[AdminSpaceItem]:
    return [AdminSpaceItem(id=inst.id, login=inst.login, type=inst.acc_type) for inst in installations]


@router.get("/spaces", response_model=AdminSpaceListResponse)
async def list_spaces(
    request: Request,
    _: AdminPrincipalDep,
) -> AdminSpaceListResponse:
    """List GitHub installations accessible to the bot across all App-backed owners."""
    if not get_owner_registry().owners:
        raise HTTPException(status_code=503, detail="no owner configured")
    if not _has_app_backed_owners():
        raise HTTPException(status_code=503, detail="no app-backed owners configured")
    try:
        installations, _ = await _enumerate_all_installations(get_redis(request))
    except _EnumerationError as exc:
        logger.warning("Failed to enumerate installations: %s", exc)
        raise HTTPException(status_code=502, detail="github api error") from None
    return AdminSpaceListResponse(items=_app_spaces(installations))


@router.get("/repository-spaces", response_model=AdminRepositorySpaceListResponse, response_model_exclude_none=True)
async def list_repository_spaces(
    request: Request,
    _: AdminPrincipalDep,
    wait_for_apps: bool = False,
    installation_id: Annotated[int | None, Query(ge=1)] = None,
) -> AdminRepositorySpaceListResponse:
    """List GitHub installations and configured PAT owners."""
    registry = get_owner_registry()
    if not registry.owners:
        raise HTTPException(status_code=503, detail="no owner configured")

    pat_spaces = [
        AdminPatSpaceItem(id=f"pat:{owner_id}", login=owner_id, type="PAT")
        for owner_id, ctx in registry.owners.items()
        if ctx.github.kind == "pat"
    ]
    if not _has_app_backed_owners():
        return AdminRepositorySpaceListResponse(items=pat_spaces)

    try:
        installations, _ = await _enumerate_all_installations(
            get_redis(request),
            timeout=_APP_SPACE_ENUMERATION_TIMEOUT
            if pat_spaces and not wait_for_apps and installation_id is None
            else None,
            installation_id=installation_id,
            partial=bool(pat_spaces),
        )
    except _EnumerationError as exc:
        logger.warning("Failed to enumerate installations: %s", exc)
        if not pat_spaces:
            raise HTTPException(status_code=502, detail="github api error") from None
        warning = (
            "Some GitHub App spaces are temporarily unavailable."
            if exc.installations
            else "GitHub App spaces are temporarily unavailable."
        )
        return AdminRepositorySpaceListResponse(
            items=[*_app_spaces(exc.installations), *pat_spaces],
            warning=warning,
            app_lookup_pending=True if exc.timed_out and not wait_for_apps else None,
        )
    return AdminRepositorySpaceListResponse(items=[*_app_spaces(installations), *pat_spaces])


@router.post("/repository-spaces/refresh", status_code=204)
async def refresh_repository_spaces(request: Request, principal: AdminPrincipalDep, _: JsonContentType) -> Response:
    _admin_only(principal)
    try:
        await invalidate_repository_cache(get_redis(request))
    except (RedisError, TimeoutError):
        raise HTTPException(status_code=503, detail="repository cache unavailable") from None
    return Response(status_code=204)


def _owner_id_filter_set(owner_id: str) -> set[str]:
    """Build the set of owner_ids to filter by, including legacy 'default' when applicable.

    When the resolved owner is the legacy default alias, rows stored with owner_id='default'
    should also be included (they belong to that owner).
    """
    owner_ids = {owner_id}
    registry = get_owner_registry()
    legacy_default = registry.legacy_default_alias()
    if legacy_default is not None and owner_id == legacy_default:
        owner_ids.add(LEGACY_OWNER_ID)
    return owner_ids


async def _get_open_findings_by_severity(
    session: Any,
    full_name: str,
    owner_id: str | None = None,
) -> AdminOpenFindings:
    """Count open findings grouped by severity for a repository.

    Args:
        owner_id: If provided, scope findings to this owner only (for multi-owner scenarios).
            Uses Finding.owner_id and includes legacy 'default' rows when applicable.
    """
    query = (
        select(Finding.severity, func.count(Finding.id))
        .join(PullRequest, Finding.pull_request_id == PullRequest.id)
        .join(Repository, PullRequest.repository_id == Repository.id)
        .where(Repository.full_name == full_name, Finding.current_status == FINDING_STATUS_OPEN)
    )
    if owner_id is not None:
        owner_ids = _owner_id_filter_set(owner_id)
        query = query.where(Finding.owner_id.in_(owner_ids))
    query = query.group_by(Finding.severity)
    result = await session.execute(query)
    counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
    for severity, count in result.all():
        if severity in counts:
            counts[severity] = count
    return AdminOpenFindings(**counts)


async def _get_last_run_at(session: Any, full_name: str, owner_id: str | None = None) -> Any:
    """Get the most recent run timestamp for a repository.

    Args:
        owner_id: If provided, scope runs to this owner only (for multi-owner scenarios).
            Uses ReviewRun.owner_id and includes legacy 'default' rows when applicable.
    """
    query = (
        select(func.max(ReviewRun.created_at))
        .join(PullRequest, ReviewRun.pull_request_id == PullRequest.id)
        .join(Repository, PullRequest.repository_id == Repository.id)
        .where(Repository.full_name == full_name)
    )
    if owner_id is not None:
        owner_ids = _owner_id_filter_set(owner_id)
        query = query.where(ReviewRun.owner_id.in_(owner_ids))
    result = await session.execute(query)
    return result.scalar_one_or_none()


def _repository_access_denied(error: GitHubError) -> bool:
    if error.status_code == 404:
        return True
    return error.status_code == 403 and "resource not accessible by " in str(error).lower()


async def _open_pull_presence(
    client: GitHubAppClient, cache: RepositoryCache, full_names: list[str], *, deadline: float | None = None
) -> tuple[dict[str, bool | None], set[str]]:
    """Whether each repository has an open pull request. One REST call per name, no later pages."""
    semaphore = asyncio.Semaphore(_PRESENCE_CONCURRENCY)
    presence: dict[str, bool | None] = {}
    denied: set[str] = set()

    async def probe(full_name: str) -> None:
        owner, repo = full_name.split("/", 1)
        async with semaphore:
            try:
                presence[full_name] = await cache.fetch(
                    ("has-open-pull",), lambda: client.has_open_pull(owner, repo), repository=full_name
                )
            except GitHubError as exc:
                if _repository_access_denied(exc):
                    denied.add(full_name)
                    return
                logger.warning("open PR presence probe failed for %s", full_name)
                presence[full_name] = None

    try:
        async with asyncio.timeout_at(deadline):
            await asyncio.gather(*(probe(full_name) for full_name in full_names))
    except TimeoutError:
        if deadline is None:
            raise
        logger.warning(
            "Open PR presence probes timed out after %d of %d repositories",
            len(presence) + len(denied),
            len(full_names),
        )
    return presence, denied


async def _open_pull_counts(
    client: GitHubAppClient, cache: RepositoryCache, full_names: list[str]
) -> tuple[dict[str, int | None], set[str]]:
    """Exact open-pull counts. One full listing per repository, for the unpaged contract."""
    semaphore = asyncio.Semaphore(_PRESENCE_CONCURRENCY)
    counts: dict[str, int | None] = {}
    denied: set[str] = set()

    async def fetch(full_name: str) -> None:
        owner, repo = full_name.split("/", 1)

        async def count() -> int:
            return len(await client.list_open_pulls(owner, repo))

        async with semaphore:
            try:
                counts[full_name] = await cache.fetch(("open-pull-count",), count, repository=full_name)
            except GitHubError as exc:
                if _repository_access_denied(exc):
                    denied.add(full_name)
                    return
                logger.warning("open PR count failed for %s", full_name)
                counts[full_name] = None

    await asyncio.gather(*(fetch(full_name) for full_name in full_names))
    return counts, denied


@router.get("/spaces/{installation_id}/repos", response_model=AdminRepoListResponse)
async def list_space_repos(
    installation_id: int,
    request: Request,
    session: SessionDep,
    _: AdminPrincipalDep,
    hide_empty_prs: Annotated[bool, Query()] = True,
    limit: Annotated[int | None, Query(ge=1, le=_MAX_LIMIT)] = None,
    offset: Annotated[int | None, Query(ge=0)] = None,
) -> AdminRepoListResponse:
    """List repositories in a GitHub App installation."""
    return await _list_space_repositories(
        get_redis(request), session, hide_empty_prs, limit, offset, installation_id=installation_id
    )


@router.get("/repository-spaces/{space_id}/repos", response_model=AdminRepoListResponse)
async def list_pat_space_repos(
    space_id: str,
    request: Request,
    session: SessionDep,
    _: AdminPrincipalDep,
    hide_empty_prs: Annotated[bool, Query()] = True,
    limit: Annotated[int, Query(ge=1, le=_MAX_LIMIT)] = _DEFAULT_LIMIT,
    offset: Annotated[int | None, Query(ge=0)] = None,
) -> AdminRepoListResponse:
    """List repositories in a PAT space such as pat:example."""
    if not space_id.startswith("pat:"):
        raise HTTPException(status_code=422, detail="invalid PAT space ID")
    return await _list_space_repositories(
        get_redis(request), session, hide_empty_prs, limit, offset, pat_owner_id=space_id.removeprefix("pat:")
    )


async def _list_space_repositories(
    redis: Redis,
    session: SessionDep,
    hide_empty_prs: bool,
    limit: int | None,
    offset: int | None,
    *,
    installation_id: int | None = None,
    pat_owner_id: str | None = None,
) -> AdminRepoListResponse:
    registry = get_owner_registry()
    if not registry.owners:
        raise HTTPException(status_code=503, detail="no owner configured")

    if pat_owner_id is not None:
        space_owner_id = pat_owner_id
        space_owner_ctx = registry.get(space_owner_id)
        if space_owner_ctx is None or space_owner_ctx.github.kind != "pat":
            raise HTTPException(status_code=404, detail="space not found")
    else:
        assert installation_id is not None
        if not _has_app_backed_owners():
            raise HTTPException(status_code=503, detail="no app-backed owners configured")
        try:
            _, installation_to_owner = await _enumerate_all_installations(redis, installation_id=installation_id)
        except _EnumerationError as exc:
            logger.warning("Failed to enumerate installations: %s", exc)
            raise HTTPException(status_code=502, detail="github api error") from None
        space_owner_id = installation_to_owner.get(installation_id)
        if space_owner_id is None:
            raise HTTPException(status_code=404, detail="space not found")
        space_owner_ctx = registry.get(space_owner_id)
        if space_owner_ctx is None:
            raise HTTPException(status_code=503, detail="owner not configured")

    gh_client = GitHubAppClient.from_credentials(
        space_owner_ctx.github, owner_id=space_owner_id, installation_id=installation_id
    )
    cache = RepositoryCache(redis, space_owner_ctx.github, space_owner_id, installation_id)
    if limit is None:
        if offset not in (None, 0):
            raise HTTPException(status_code=422, detail="limit is required when offset is set")
    else:
        offset = 0 if offset is None else offset
        if offset % limit != 0:
            raise HTTPException(status_code=422, detail="offset must be a multiple of limit")

    deadline = asyncio.get_running_loop().time() + _PAT_REPOSITORY_PAGE_TIMEOUT if pat_owner_id is not None else None
    try:
        if limit is None:
            assert installation_id is not None
            repos = await cache.fetch(("repositories",), lambda: gh_client.list_installation_repos(installation_id))
            has_next = False
            total_count: int | None = len(repos)
            response_limit = len(repos)
            response_offset = 0
        else:
            page = (offset // limit) + 1
            if installation_id is None:
                async with asyncio.timeout_at(deadline):
                    repos, has_next, total_count = await cache.fetch(
                        ("repositories", page, limit), lambda: gh_client.list_pat_repos_page(page=page, per_page=limit)
                    )
            else:
                repos, has_next, total_count = await cache.fetch(
                    ("repositories", page, limit),
                    lambda: gh_client.list_installation_repos_page(installation_id, page=page, per_page=limit),
                )
            response_limit = limit
            response_offset = offset
    except TimeoutError:
        logger.warning("PAT repository page timed out for %s", pat_owner_id)
        raise HTTPException(status_code=502, detail="github api error") from None
    except GitHubError as exc:
        logger.warning("Failed to list repos for space %s: %s", installation_id or f"pat:{pat_owner_id}", exc)
        raise HTTPException(status_code=502, detail="github api error") from None

    candidates: list[tuple[str, str]] = []
    for repo_data in repos:
        full_name = repo_data.get("full_name") or ""
        if not full_name or "/" not in full_name:
            continue

        route = registry.resolve(full_name, installation_id=installation_id, explicit_owner=pat_owner_id)
        if route.rejected():
            continue
        candidates.append((full_name, route.owner_id))

    names = [full_name for full_name, _owner_id in candidates]
    if limit is None:
        counts, denied = await _open_pull_counts(gh_client, cache, names)
        presence = {name: (None if count is None else count > 0) for name, count in counts.items()}
    else:
        counts = {}
        presence, denied = await _open_pull_presence(gh_client, cache, names, deadline=deadline)

    items: list[AdminRepoItem] = []
    for full_name, owner_id in candidates:
        if full_name in denied:
            continue
        has_open = presence.get(full_name)
        open_pr_count = counts.get(full_name) if limit is None else (0 if has_open is False else None)
        if hide_empty_prs and has_open is False:
            continue

        open_findings = await _get_open_findings_by_severity(session, full_name, owner_id)
        last_run_at = await _get_last_run_at(session, full_name, owner_id)

        items.append(
            AdminRepoItem(
                full_name=full_name,
                open_pr_count=open_pr_count,
                has_open_prs=has_open,
                open_findings=open_findings,
                last_run_at=last_run_at,
            )
        )

    return AdminRepoListResponse(
        items=items,
        limit=response_limit,
        offset=response_offset,
        has_next=has_next,
        total_count=total_count,
    )


async def _open_finding_page_offset(
    session: Any,
    *,
    full_name: str,
    owner_ids: set[str],
    finding_id: uuid.UUID,
    limit: int,
) -> int | None:
    """Return the findings-page offset for an open finding, or None if it is absent."""
    ranked = (
        select(
            Finding.id,
            func.row_number()
            .over(order_by=[Finding.severity.asc(), Finding.created_at.desc(), Finding.id.asc()])
            .label("rn"),
        )
        .join(PullRequest, Finding.pull_request_id == PullRequest.id)
        .join(Repository, PullRequest.repository_id == Repository.id)
        .where(
            Repository.full_name == full_name,
            Finding.owner_id.in_(owner_ids),
            Finding.current_status == FINDING_STATUS_OPEN,
        )
        .subquery()
    )
    rank = (await session.execute(select(ranked.c.rn).where(ranked.c.id == finding_id))).scalar_one_or_none()
    if rank is None:
        return None
    return ((int(rank) - 1) // limit) * limit


@router.get("/repos/{owner}/{repo}", response_model=AdminRepoDetailResponse)
async def get_repo_detail(
    owner: str,
    repo: str,
    request: Request,
    session: SessionDep,
    _: AdminPrincipalDep,
    installation_id: Annotated[int | None, Query(description="GitHub installation ID for routing")] = None,
    pat_owner_id: Annotated[str | None, Query(min_length=1, description="Configured PAT owner")] = None,
    limit: Annotated[int, Query(ge=1, le=_MAX_LIMIT)] = _DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
    finding_id: Annotated[uuid.UUID | None, Query(description="Open finding to locate; overrides offset")] = None,
    pr_limit: Annotated[int | None, Query(ge=1, le=_MAX_LIMIT)] = None,
    pr_offset: Annotated[int | None, Query(ge=0)] = None,
) -> AdminRepoDetailResponse:
    """Get detailed repository info: open PRs and open findings.

    Omitting pr_limit returns every open pull request. Passing pr_limit returns that one page.

    Args:
        installation_id: Optional GitHub installation ID for routing repos via installation claims.
        pat_owner_id: Optional configured PAT owner used to route the repository.
        finding_id: If set, return the page that contains this open finding (or offset 0 if absent).
    """
    full_name = f"{owner}/{repo}"
    registry = get_owner_registry()
    if installation_id is not None and pat_owner_id is not None:
        raise HTTPException(status_code=422, detail="choose one repository space")
    route = registry.resolve(full_name, installation_id=installation_id, explicit_owner=pat_owner_id)
    if route.rejected():
        raise HTTPException(status_code=404, detail="repository not found or not accessible")

    owner_ctx = registry.get(route.owner_id)
    if owner_ctx is None:
        raise HTTPException(status_code=404, detail="owner not configured")
    if pat_owner_id is not None and owner_ctx.github.kind != "pat":
        raise HTTPException(status_code=404, detail="space not found")

    if installation_id is not None:
        try:
            installations, _ = await _enumerate_all_installations(get_redis(request), installation_id=installation_id)
        except _EnumerationError as exc:
            logger.warning("Failed to enumerate installations: %s", exc)
            raise HTTPException(status_code=502, detail="github api error") from None

        inst_info: _InstallationInfo | None = None
        for inst in installations:
            if inst.id == installation_id:
                inst_info = inst
                break

        if inst_info is None:
            raise HTTPException(status_code=404, detail="installation not found")

        inst_owner_ctx = registry.get(inst_info.owner_id)
        if inst_owner_ctx is None:
            raise HTTPException(status_code=503, detail="installation owner not configured")

        gh_client = GitHubAppClient.from_credentials(
            inst_owner_ctx.github, owner_id=inst_info.owner_id, installation_id=installation_id
        )
    else:
        gh_client = GitHubAppClient.from_credentials(owner_ctx.github, owner_id=route.owner_id)

    if pr_limit is None:
        if pr_offset not in (None, 0):
            raise HTTPException(status_code=422, detail="pr_limit is required when pr_offset is set")
    else:
        pr_offset = 0 if pr_offset is None else pr_offset
        if pr_offset % pr_limit != 0:
            raise HTTPException(status_code=422, detail="pr_offset must be a multiple of pr_limit")

    try:
        if pr_limit is None:
            open_prs_data = await gh_client.list_open_pulls(owner, repo)
            open_prs_has_next = False
            open_prs_count: int | None = len(open_prs_data)
            response_pr_limit = len(open_prs_data)
            response_pr_offset = 0
        else:
            page = (pr_offset // pr_limit) + 1
            open_prs_data, open_prs_has_next = await gh_client.list_open_pulls_page(
                owner, repo, page=page, per_page=pr_limit
            )
            open_prs_count = None
            response_pr_limit = pr_limit
            response_pr_offset = pr_offset
    except GitHubError as exc:
        if _repository_access_denied(exc):
            # The list may have cached a successful probe before the detail request was denied.
            await signal_repository_change(get_redis(request), full_name)
            raise HTTPException(status_code=404, detail="repository not found or not accessible") from None
        logger.warning("Failed to list open PRs for %s: %s", full_name, exc)
        raise HTTPException(status_code=502, detail="github api error") from None

    open_pr_numbers = {pr.get("number") for pr in open_prs_data if pr.get("number") is not None}

    owner_ids = _owner_id_filter_set(route.owner_id)

    if finding_id is not None:
        located = await _open_finding_page_offset(
            session,
            full_name=full_name,
            owner_ids=owner_ids,
            finding_id=finding_id,
            limit=limit,
        )
        offset = located if located is not None else 0

    row_num = (
        func.row_number()
        .over(
            partition_by=ReviewRun.pull_request_id,
            order_by=[ReviewRun.created_at.desc(), ReviewRun.id.desc()],
        )
        .label("rn")
    )

    ranked_runs = (
        select(ReviewRun.pull_request_id, ReviewRun.status, row_num).where(ReviewRun.owner_id.in_(owner_ids)).subquery()
    )

    pr_statuses: dict[Any, Any] = {}
    if open_pr_numbers:
        last_run_status_q = (
            select(PullRequest.number, ranked_runs.c.status)
            .join(Repository, PullRequest.repository_id == Repository.id)
            .join(ranked_runs, ranked_runs.c.pull_request_id == PullRequest.id)
            .where(
                Repository.full_name == full_name,
                PullRequest.number.in_(open_pr_numbers),
                ranked_runs.c.rn == 1,
            )
        )
        result = await session.execute(last_run_status_q)
        pr_statuses = {row[0]: row[1] for row in result.all()}

    open_prs: list[AdminRepoPRItem] = []
    for pr_data in open_prs_data:
        number = pr_data.get("number")
        if number is None:
            continue
        head_sha = pr_data.get("head", {}).get("sha") or ""
        open_prs.append(
            AdminRepoPRItem(
                number=number,
                title=pr_data.get("title") or "",
                head_sha_short=head_sha[:7] if head_sha else "",
                last_run_status=pr_statuses.get(number),
            )
        )

    count_q = (
        select(func.count())
        .select_from(Finding)
        .join(PullRequest, Finding.pull_request_id == PullRequest.id)
        .join(Repository, PullRequest.repository_id == Repository.id)
        .where(
            Repository.full_name == full_name,
            Finding.owner_id.in_(owner_ids),
            Finding.current_status == FINDING_STATUS_OPEN,
        )
    )
    total_findings = int((await session.execute(count_q)).scalar_one())

    findings_q = (
        select(Finding)
        .join(PullRequest, Finding.pull_request_id == PullRequest.id)
        .join(Repository, PullRequest.repository_id == Repository.id)
        .where(
            Repository.full_name == full_name,
            Finding.owner_id.in_(owner_ids),
            Finding.current_status == FINDING_STATUS_OPEN,
        )
        .order_by(Finding.severity, Finding.created_at.desc(), Finding.id)
        .limit(limit)
        .offset(offset)
    )
    findings_result = await session.execute(findings_q)
    findings_rows = findings_result.scalars().all()

    pr_id_to_number: dict[Any, int] = {}
    pr_ids = {f.pull_request_id for f in findings_rows}
    if pr_ids:
        pr_q = select(PullRequest.id, PullRequest.number).where(PullRequest.id.in_(pr_ids))
        pr_result = await session.execute(pr_q)
        pr_id_to_number = {row[0]: row[1] for row in pr_result.all()}

    open_findings: list[AdminRepoFindingItem] = []
    for finding in findings_rows:
        open_findings.append(
            AdminRepoFindingItem(
                id=finding.id,
                owner_id=finding.owner_id,
                stable_id=finding.stable_id,
                severity=finding.severity,
                title=finding.title,
                path=finding.path,
                line=finding.line,
                pull_request_number=pr_id_to_number.get(finding.pull_request_id, 0),
            )
        )

    return AdminRepoDetailResponse(
        full_name=full_name,
        open_prs=open_prs,
        open_prs_count=open_prs_count,
        open_prs_has_next=open_prs_has_next,
        pr_limit=response_pr_limit,
        pr_offset=response_pr_offset,
        open_findings=open_findings,
        open_findings_count=total_findings,
        limit=limit,
        offset=offset,
    )

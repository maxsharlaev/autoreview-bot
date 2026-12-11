from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from arq.connections import ArqRedis
from fastapi import APIRouter, Header, HTTPException, Request
from redis.exceptions import RedisError

from app.api.deps import SessionDep, get_redis
from app.config import get_app_config, get_settings
from app.metrics import record_routing
from app.owners.registry import (
    REJECT_OWNER_REPO_CONFLICT,
    REJECT_REPO_NOT_ALLOWED,
    REJECT_UNKNOWN_OWNER,
    get_owner_registry,
)
from app.security.webhook import verify_github_signature, verify_github_signature_multi
from app.security.webhook_config import (
    get_normalized_secret,
    get_owner_webhook_secrets,
    is_legacy_single_owner_mode,
    is_webhook_enabled,
    is_webhook_secret_valid,
)
from app.services.constants import HANDLED_ACTIONS, SKIP_DRAFT, SKIP_FORK, SKIP_REPO
from app.services.progress_status import report_webhook_skip, reporter_for_owner
from app.services.repository_catalog import SYNC_JOB, enqueue_repository_pr_event
from app.services.review_enqueue import QueueBusyError, queue_review
from app.services.visibility import repository_visibility

logger = logging.getLogger(__name__)

router = APIRouter()


def _full_name(payload: dict[str, Any]) -> str | None:
    repo = payload.get("repository") or {}
    name = repo.get("full_name")
    if name:
        return str(name)
    owner = (repo.get("owner") or {}).get("login")
    repo_name = repo.get("name")
    if owner and repo_name:
        return f"{owner}/{repo_name}"
    return None


async def _schedule_catalog_update(request: Request, event: str | None, payload: dict[str, Any]) -> None:
    if event not in {"pull_request", "repository", "installation", "installation_repositories"}:
        return
    if not get_settings().admin_api_enabled:
        return
    try:
        async with asyncio.timeout(0.25):
            redis = get_redis(request)
            if event == "pull_request":
                if payload.get("action") in ("opened", "reopened", "closed", "synchronize", "edited"):
                    repository = payload.get("repository")
                    full_name = repository.get("full_name") if isinstance(repository, dict) else None
                    if isinstance(full_name, str):
                        await enqueue_repository_pr_event(redis, full_name)
            else:
                await redis.enqueue_job(SYNC_JOB, _job_id=f"catalog-access:{int(time.time()) // 60}")
    except (RedisError, TimeoutError):
        logger.warning("Could not schedule repository catalog update")


def classify_pull_request_event(
    event: str | None,
    payload: dict[str, Any],
    *,
    override_label: str | None = None,
) -> dict[str, Any] | None:
    """Return a skip response dict, or None if the event should be queued.

    Args:
        event: GitHub event type (from X-GitHub-Event header)
        payload: Webhook payload
        override_label: Size guard override label (from owner's config)
    """
    if event in {None, "ping"}:
        return {"status": "ok", "event": event or "unknown"}
    if event != "pull_request":
        return {"status": "skipped", "reason": "ignored_event"}
    action = payload.get("action")
    if action not in HANDLED_ACTIONS:
        return {"status": "skipped", "reason": "ignored_action"}
    if action == "labeled":
        label = (payload.get("label") or {}).get("name") or ""
        check_label = override_label or get_app_config().size_guard.override_label
        if label.casefold() != check_label.casefold():
            return {"status": "skipped", "reason": "ignored_label"}
    # Note: repo_allowed check is now done after routing to use owner's allowlist
    pr_payload = payload.get("pull_request") or {}
    if pr_payload.get("draft") and action != "ready_for_review":
        return {"status": "skipped", "reason": SKIP_DRAFT}
    head = pr_payload.get("head") or {}
    base = pr_payload.get("base") or {}
    head_repo = head.get("repo") or {}
    base_repo = base.get("repo") or {}
    is_fork = bool(head_repo.get("fork")) or head_repo.get("full_name") != base_repo.get("full_name")
    if is_fork:
        return {"status": "skipped", "reason": SKIP_FORK}
    return None


async def _queue_or_busy(*args, **kwargs):
    """queue_review; a busy per-PR lock answers 503 so GitHub records a failed delivery (redeliverable)."""
    try:
        return await queue_review(*args, **kwargs)
    except QueueBusyError as exc:
        raise HTTPException(status_code=503, detail={"code": "pr_queue_busy"}, headers={"Retry-After": "5"}) from exc


def _reporter(ctx):
    try:
        return reporter_for_owner(ctx)
    except Exception:
        logger.exception("progress status reporter unavailable (ignored)")
        return None


async def _report_classified_skip(ctx, full_name: str, payload: dict[str, Any], skipped: dict[str, Any]) -> None:
    if skipped.get("reason") in {SKIP_DRAFT, SKIP_FORK}:
        await report_webhook_skip(ctx, full_name, payload.get("pull_request") or {}, skipped["reason"])


def _get_installation_id(payload: dict[str, Any]) -> int | None:
    """Extract installation.id from webhook payload."""
    installation = payload.get("installation") or {}
    inst_id = installation.get("id")
    return int(inst_id) if inst_id else None


@router.post("/pull-request", status_code=202)
async def pull_request_webhook(
    request: Request,
    session: SessionDep,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
) -> dict[str, Any]:
    """Handle webhook from GitHub (multi-owner: verifies against all valid secrets)."""
    if not is_webhook_enabled():
        # Legacy Mode A: use original error message for backward compatibility
        if is_legacy_single_owner_mode():
            raise HTTPException(
                status_code=503,
                detail="webhook endpoint disabled: GITHUB_WEBHOOK_SECRET not configured",
            )
        raise HTTPException(
            status_code=503,
            detail="webhook endpoint disabled: no valid webhook secrets configured",
        )

    body = await request.body()

    # Multi-owner: verify against all owner secrets (constant-time, no early exit)
    owner_secrets = get_owner_webhook_secrets()
    matched_owners: set[str] = set()

    if owner_secrets:
        matched_owners = verify_github_signature_multi(
            secrets=owner_secrets,
            body=body,
            header=x_hub_signature_256,
        )
    else:
        # Fallback to legacy single-secret mode
        if verify_github_signature(
            secret=get_normalized_secret(),
            body=body,
            header=x_hub_signature_256,
        ):
            matched_owners = {"default"}

    if not matched_owners:
        raise HTTPException(status_code=401, detail="invalid signature")

    payload = await request.json() if body else {}
    await _schedule_catalog_update(request, x_github_event, payload)

    # Early return for ping events (202 for Mode A backward compatibility)
    if x_github_event in {None, "ping"}:
        return {"status": "ok", "event": x_github_event or "unknown"}

    # Check for non-PR events before routing (ignored_event for Mode A compatibility)
    if x_github_event != "pull_request":
        return {"status": "skipped", "reason": "ignored_event"}

    # Mode A parity: check action eligibility before full_name/routing
    # This ensures ignored_action is returned even when repository is missing
    action = payload.get("action")
    if action not in HANDLED_ACTIONS:
        return {"status": "skipped", "reason": "ignored_action"}

    registry = get_owner_registry()

    # Mode A parity: check label before routing/allowlist
    # A label that is no owner's override label is ignored before checking the repo; the
    # routed owner's own label is checked again in classify_pull_request_event below.
    if action == "labeled":
        label = (payload.get("label") or {}).get("name") or ""
        known_labels = registry.override_labels() or {get_app_config().size_guard.override_label.casefold()}
        if label.casefold() not in known_labels:
            return {"status": "skipped", "reason": "ignored_label"}

    full_name = _full_name(payload)
    if not full_name:
        return {"status": "skipped", "reason": SKIP_REPO}

    installation_id = _get_installation_id(payload)

    # Route to owner
    route_result = registry.resolve(full_name, installation_id=installation_id)

    if route_result.rejected():
        logger.info(
            "webhook routing rejected repo=%s reason=%s",
            full_name,
            route_result.reason,
        )
        record_routing(owner="", reason=route_result.reason, rejected=True)
        if route_result.reason == REJECT_UNKNOWN_OWNER:
            return {"status": "skipped", "reason": "unknown_owner"}
        if route_result.reason == REJECT_REPO_NOT_ALLOWED:
            # Report only when exactly one owner signed the delivery: that owner's credentials post it.
            if len(matched_owners) == 1:
                signer = registry.get(next(iter(matched_owners)))
                await report_webhook_skip(signer, full_name, payload.get("pull_request") or {}, SKIP_REPO)
            return {"status": "skipped", "reason": SKIP_REPO}
        return {"status": "skipped", "reason": route_result.reason}

    owner_id = route_result.owner_id

    # Check if the resolved owner's secret was among the matched ones
    if owner_id not in matched_owners:
        logger.warning(
            "webhook owner_signature_mismatch repo=%s resolved_owner=%s matched_owners=%s",
            full_name,
            owner_id,
            matched_owners,
        )
        record_routing(owner=owner_id, reason="owner_signature_mismatch", rejected=True)
        raise HTTPException(status_code=403, detail="owner_signature_mismatch")

    record_routing(owner=owner_id, reason=route_result.reason, rejected=False)
    logger.info(
        "webhook routed repo=%s owner=%s reason=%s",
        full_name,
        owner_id,
        route_result.reason,
    )

    # Get owner context for config
    ctx = registry.get(owner_id)
    if ctx is None:
        return {"status": "skipped", "reason": "owner_not_configured"}

    # Classify with owner's config
    skipped = classify_pull_request_event(
        x_github_event,
        payload,
        override_label=ctx.config.size_guard.override_label,
    )
    if skipped is not None:
        await _report_classified_skip(ctx, full_name, payload, skipped)
        return skipped

    pr_payload = payload.get("pull_request") or {}
    head = pr_payload.get("head") or {}
    base = pr_payload.get("base") or {}
    number = int(pr_payload["number"])
    head_sha = head.get("sha") or ""
    base_sha = base.get("sha") or ""
    redis: ArqRedis = get_redis(request)
    run = await _queue_or_busy(
        session,
        redis,
        full_name=full_name,
        number=number,
        pr_payload=pr_payload,
        head_sha=head_sha,
        base_sha=base_sha,
        is_fork=False,
        trigger="webhook",
        force=payload.get("action") == "labeled",
        repository_visibility=repository_visibility(payload.get("repository")),
        owner_id=owner_id,
        installation_id=installation_id,
        route_reason=route_result.reason,
        progress=_reporter(ctx),
    )
    return {
        "status": run.status,
        "review_run_id": str(run.id),
        "owner": owner_id,
    }


@router.post("/pull-request/{owner_id}", status_code=202)
async def pull_request_webhook_for_owner(
    owner_id: str,
    request: Request,
    session: SessionDep,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
) -> dict[str, Any]:
    """Handle webhook for a specific owner (verifies against that owner's secret only)."""
    registry = get_owner_registry()

    # Get owner context (case-insensitive, alias-aware lookup)
    ctx = registry.get(owner_id)
    if ctx is None:
        if registry.is_disabled(owner_id):
            # Disabled owner: answer owner_disabled only to callers holding its webhook secret,
            # so unsigned requests can't probe owner state. No valid secret -> always 401.
            body = await request.body()
            secret = registry.disabled_owner_webhook_secret(owner_id) or ""
            secret_valid, _ = is_webhook_secret_valid(secret)
            if not secret_valid or not verify_github_signature(secret=secret, body=body, header=x_hub_signature_256):
                raise HTTPException(status_code=401, detail="invalid signature")
            return {"status": "skipped", "reason": "owner_disabled"}
        raise HTTPException(status_code=404, detail="unknown_owner")

    if not ctx.webhook_enabled():
        raise HTTPException(
            status_code=503,
            detail=f"webhook endpoint disabled: no valid webhook secret for owner '{owner_id}'",
        )

    body = await request.body()

    # Verify against this owner's secret only
    if not verify_github_signature(
        secret=ctx.webhook_secret or "",
        body=body,
        header=x_hub_signature_256,
    ):
        raise HTTPException(status_code=401, detail="invalid signature")

    payload = await request.json() if body else {}
    await _schedule_catalog_update(request, x_github_event, payload)

    # Early return for ping events (202 for Mode A backward compatibility)
    if x_github_event in {None, "ping"}:
        return {"status": "ok", "event": x_github_event or "unknown"}

    # Check for non-PR events before routing (ignored_event)
    if x_github_event != "pull_request":
        return {"status": "skipped", "reason": "ignored_event"}

    # Mode A parity: check action eligibility before full_name/routing
    action = payload.get("action")
    if action not in HANDLED_ACTIONS:
        return {"status": "skipped", "reason": "ignored_action"}

    # Mode A parity: check label before routing/allowlist
    # For labeled events with non-override labels, return ignored_label before checking repo
    if action == "labeled":
        label = (payload.get("label") or {}).get("name") or ""
        override_label = ctx.config.size_guard.override_label
        if label.casefold() != override_label.casefold():
            return {"status": "skipped", "reason": "ignored_label"}

    full_name = _full_name(payload)
    if not full_name:
        return {"status": "skipped", "reason": SKIP_REPO}

    installation_id = _get_installation_id(payload)

    # Canonicalize owner_id (resolve alias and case)
    canonical_owner_id = registry.canonicalize(owner_id)
    if canonical_owner_id is None:
        raise HTTPException(status_code=404, detail="unknown_owner")

    # Route with explicit canonical owner
    route_result = registry.resolve(full_name, installation_id=installation_id, explicit_owner=canonical_owner_id)

    if route_result.rejected():
        logger.info(
            "webhook routing rejected repo=%s owner=%s reason=%s",
            full_name,
            canonical_owner_id,
            route_result.reason,
        )
        record_routing(owner=canonical_owner_id, reason=route_result.reason, rejected=True)
        if route_result.reason == REJECT_OWNER_REPO_CONFLICT:
            raise HTTPException(status_code=409, detail="owner_repo_conflict")
        if route_result.reason == REJECT_REPO_NOT_ALLOWED:
            await report_webhook_skip(ctx, full_name, payload.get("pull_request") or {}, SKIP_REPO)
            return {"status": "skipped", "reason": SKIP_REPO}
        return {"status": "skipped", "reason": route_result.reason}

    record_routing(owner=canonical_owner_id, reason=route_result.reason, rejected=False)
    logger.info(
        "webhook routed repo=%s owner=%s reason=%s",
        full_name,
        canonical_owner_id,
        route_result.reason,
    )

    # Classify with owner's config
    skipped = classify_pull_request_event(
        x_github_event,
        payload,
        override_label=ctx.config.size_guard.override_label,
    )
    if skipped is not None:
        await _report_classified_skip(ctx, full_name, payload, skipped)
        return skipped

    pr_payload = payload.get("pull_request") or {}
    head = pr_payload.get("head") or {}
    base = pr_payload.get("base") or {}
    number = int(pr_payload["number"])
    head_sha = head.get("sha") or ""
    base_sha = base.get("sha") or ""
    redis: ArqRedis = get_redis(request)
    run = await _queue_or_busy(
        session,
        redis,
        full_name=full_name,
        number=number,
        pr_payload=pr_payload,
        head_sha=head_sha,
        base_sha=base_sha,
        is_fork=False,
        trigger="webhook",
        force=payload.get("action") == "labeled",
        repository_visibility=repository_visibility(payload.get("repository")),
        owner_id=canonical_owner_id,
        installation_id=installation_id,
        route_reason=route_result.reason,
        progress=_reporter(ctx),
    )
    return {
        "status": run.status,
        "review_run_id": str(run.id),
        "owner": canonical_owner_id,
    }

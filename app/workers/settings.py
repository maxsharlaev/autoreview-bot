from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime

from arq.cron import cron
from arq.worker import func

from app.adapters.slack import SlackClient
from app.config import get_app_config, get_settings
from app.db import create_engine, create_session_factory
from app.logging_setup import configure_logging
from app.metrics import WORKER_JOBS_IN_PROGRESS, WORKER_UP, record_review_finished, start_worker_metrics_server
from app.models import ReviewRun
from app.queue import redis_settings
from app.services.constants import INTERNAL_ERROR, REVIEW_TIMEOUT
from app.services.container_runner_env import ensure_container_runner_env
from app.services.digest import run_digest
from app.services.job_deadline import JobDeadline
from app.services.orchestrator import run_review
from app.services.repository_catalog import (
    PR_RECONCILE_MINUTES,
    enqueue_pr_reconciliation,
    sync_repository_catalog,
    sync_repository_pull_requests,
    sync_space_membership,
    sync_space_pull_requests,
)

logger = logging.getLogger(__name__)


def parse_cron(expr: str) -> dict[str, set[int]]:
    parts = (expr or "0 * * * *").split()
    if len(parts) != 5:
        return {"minute": {0}}
    minute, hour, *_rest = parts
    kwargs: dict[str, set[int]] = {}
    if minute.isdigit():
        kwargs["minute"] = {int(minute)}
    else:
        kwargs["minute"] = {0}
    if hour.isdigit():
        kwargs["hour"] = {int(hour)}
    return kwargs


async def startup(ctx: dict) -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    try:
        cfg = get_app_config()
        ensure_container_runner_env(
            runner_backend=cfg.codex.runner_backend,
            timeout_seconds=cfg.codex.timeout_seconds,
            worker_job_timeout=settings.worker_job_timeout,
        )
    except RuntimeError as exc:
        logger.error("%s", exc)
        raise SystemExit(1) from exc
    _load_owner_config()
    start_worker_metrics_server(settings.metrics_port)
    engine = create_engine()
    ctx["engine"] = engine
    ctx["session_factory"] = create_session_factory(engine)
    logger.info("worker ready max_jobs=%s job_timeout=%ss", settings.worker_max_jobs, settings.worker_job_timeout)


def _load_owner_config() -> None:
    """Validate the owner config like API startup: a config error stops the worker (exit 1).

    Missing legacy credentials are not an error (mode A without credentials builds an
    empty registry). Also emits the legacy 'default' binding warning once per worker start.
    """
    from app.owners.registry import OwnerConfigError, get_owner_registry, warn_if_legacy_default_unbound

    try:
        registry = get_owner_registry()
    except OwnerConfigError as exc:
        logger.error("Owner configuration error: %s", exc)
        raise SystemExit(1) from exc
    warn_if_legacy_default_unbound(registry, logger)


async def shutdown(ctx: dict) -> None:
    WORKER_UP.set(0)
    engine = ctx.get("engine")
    if engine is not None:
        await engine.dispose()


async def review_pull_request(ctx: dict, review_run_id: str) -> str:
    factory = ctx["session_factory"]
    run_id = uuid.UUID(review_run_id)
    logger.info("job start review_run_id=%s", review_run_id)
    WORKER_JOBS_IN_PROGRESS.inc()
    try:
        async with factory() as session:
            try:
                # Wall-clock budget for this ARQ job (retry + extras share one deadline).
                deadline = JobDeadline.from_worker_job_timeout(get_settings().worker_job_timeout)
                run = await run_review(session, run_id, deadline=deadline)
                logger.info("job done review_run_id=%s status=%s", review_run_id, run.status)
                return run.status
            except Exception:
                logger.exception("review_pull_request crashed for %s", review_run_id)
                await session.rollback()
                run = await session.get(ReviewRun, run_id)
                if run is not None and run.status in {"pending", "running"}:
                    run.status = "failed"
                    run.error_code = INTERNAL_ERROR
                    await session.commit()
                    record_review_finished(
                        status="failed",
                        error_code=INTERNAL_ERROR,
                        trigger=run.trigger,
                        duration_ms=run.duration_ms,
                    )
                raise
            except asyncio.CancelledError:
                # arq cancels the job on job_timeout; the progress status was finalized in run_review.
                logger.warning("review_pull_request timed out for %s", review_run_id)
                await _mark_timed_out(factory, run_id)
                raise
    finally:
        WORKER_JOBS_IN_PROGRESS.dec()


async def _mark_timed_out(factory, run_id: uuid.UUID) -> None:
    try:
        async with factory() as session:
            run = await session.get(ReviewRun, run_id)
            if run is not None and run.status in {"pending", "running"}:
                run.status = "failed"
                run.error_code = REVIEW_TIMEOUT
                await session.commit()
                record_review_finished(
                    status="failed", error_code=REVIEW_TIMEOUT, trigger=run.trigger, duration_ms=run.duration_ms
                )
    except Exception:
        logger.exception("could not mark review run %s as timed out", run_id)


async def cleanup_progress_status(ctx: dict) -> int:
    """Mark progress statuses left queued or in progress after a worker crash as timed out."""
    from app.owners.registry import get_owner_registry
    from app.services.progress_status import cleanup_stale

    async with ctx["session_factory"]() as session:
        cleaned = await cleanup_stale(session, get_owner_registry(), get_settings().worker_job_timeout)
    if cleaned:
        logger.info("progress status cleanup marked %s stale run(s) as timed out", cleaned)
    return cleaned


async def digest_open_prs(ctx: dict) -> str:
    config = get_app_config()
    if not config.schedule.review_digest.enabled:
        return "disabled"

    from app.owners.registry import get_owner_registry

    registry = get_owner_registry()
    # features.digest_enabled is per owner (effective config); the schedule stays global.
    digest_owners = [
        (owner_id, owner_ctx)
        for owner_id, owner_ctx in registry.owners.items()
        if owner_ctx.config.features.digest_enabled
    ]
    if registry.owners and not digest_owners:
        return "disabled"
    if not registry.owners and not config.features.digest_enabled:
        return "disabled"
    factory = ctx["session_factory"]

    # Run digest for each owner with their own credentials
    digest_ids: list[str] = []
    for owner_id, owner_ctx in digest_owners:
        try:
            from app.adapters.github import GitHubAppClient

            github = GitHubAppClient.from_credentials(owner_ctx.github, owner_id=owner_id)
        except Exception:
            logger.exception("GitHub client unavailable for digest refresh, owner=%s", owner_id)
            continue

        # Get owner's specific allowed_repos (None for legacy owner means use global config)
        owner_allowed_repos = registry.get_allowed_repos_for_owner(owner_id)
        if owner_allowed_repos is None:
            # Legacy default owner: use global config's allowed_repos
            owner_allowed_repos = list(config.github.allowed_repos)

        # Each owner posts only with its own Slack binding; no binding -> never posts.
        slack = (
            SlackClient.from_binding(owner_ctx.slack, owner_ctx.config)
            if owner_ctx.slack
            else SlackClient.disabled(owner_ctx.config)
        )

        async with factory() as session:
            digest = await run_digest(
                session,
                config=owner_ctx.config,
                slack=slack,
                github=github,
                owner_id=owner_id,
                allowed_repos=owner_allowed_repos,
                legacy_default_owner=registry.legacy_default_alias(),
            )
            digest_ids.append(str(digest.id))

    return ",".join(digest_ids) if digest_ids else "no_owners"


def _digest_enabled_for_any_owner(config) -> bool:
    """True if some active owner has features.digest_enabled in its effective config."""
    from app.owners.registry import get_owner_registry

    # No fallback on errors: an invalid owner config must fail the worker, not silently
    # decide whether the digest cron is registered.
    registry = get_owner_registry()
    if not registry.owners:
        return config.features.digest_enabled
    return any(owner_ctx.config.features.digest_enabled for owner_ctx in registry.owners.values())


def _cron_jobs() -> list:
    config = get_app_config()
    jobs = [cron(cleanup_progress_status, minute=set(range(0, 60, 10)))]
    if config.schedule.review_digest.enabled and _digest_enabled_for_any_owner(config):
        jobs.append(cron(digest_open_prs, **parse_cron(config.schedule.review_digest.cron)))
    if get_settings().admin_api_enabled:
        jobs.append(cron(scheduled_repository_catalog_sync, minute=set(range(60)), run_at_startup=True))
        jobs.append(cron(enqueue_pr_reconciliation, minute=set(range(0, 60, PR_RECONCILE_MINUTES)), second=15))
    return jobs


async def scheduled_repository_catalog_sync(ctx: dict) -> None:
    interval = get_app_config().schedule.repository_sync_interval_minutes
    minute = int(datetime.now(UTC).timestamp()) // 60
    if minute % interval == 0:
        await sync_repository_catalog(ctx)


class WorkerSettings:
    functions = [
        review_pull_request,
        digest_open_prs,
        cleanup_progress_status,
        func(sync_repository_catalog, max_tries=30),
        func(sync_space_membership, max_tries=30, keep_result=0),
        sync_repository_pull_requests,
        func(sync_space_pull_requests, max_tries=30, keep_result=0),
    ]
    cron_jobs = _cron_jobs()
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = redis_settings()
    max_jobs = get_settings().worker_max_jobs
    job_timeout = get_settings().worker_job_timeout
    # Superseded runs are aborted (cancelled) by the API; the run is already marked cancelled in
    # the DB, and the worker's finalization never overwrites a closed status.
    allow_abort_jobs = True

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.v1 import api_router
from app.config import get_app_config, get_settings
from app.db import create_engine, create_session_factory
from app.logging_setup import configure_logging
from app.metrics import note_model_proxy_expected
from app.owners.registry import OwnerConfigError, OwnerRegistry, warn_if_legacy_default_unbound
from app.queue import create_redis_pool
from app.security.webhook_config import (
    WEBHOOK_SECRET_MIN_LENGTH,
    is_webhook_secret_valid,
    set_multi_owner_webhook_config,
    set_webhook_config,
)
from app.services.admin_config import (
    AdminApiConfigError,
    assert_admin_bootstrap_possible,
    assert_root_login_not_in_db,
    log_admin_root_status,
    validate_admin_env,
    warm_admin_root_caches,
)

logger = logging.getLogger(__name__)


def _validate_startup_config() -> None:
    """Validate configuration at startup. Logs warnings for missing optional config."""
    settings = get_settings()
    app_config = get_app_config()

    # Build and validate owner registry (M1: validates config, logs warnings)
    try:
        registry = OwnerRegistry.build(settings, app_config)
        for warning in registry.warnings:
            logger.warning("Owner config: %s", warning)
        warn_if_legacy_default_unbound(registry, logger)

        owner_ids = list(registry.owners.keys())
        if not owner_ids:
            logger.info("Owner registry: legacy mode, no GitHub credentials")
        elif len(owner_ids) == 1 and owner_ids[0] == "default":
            logger.info("Owner registry: legacy single-owner mode (owner=default)")
        else:
            logger.info(
                "Owner registry: %d owner(s) configured, default=%s",
                len(owner_ids),
                registry.default_owner_id,
            )
        try:
            validate_admin_env(settings)
            log_admin_root_status(settings)
        except AdminApiConfigError as admin_exc:
            logger.error("Admin API configuration error: %s", admin_exc)
            raise SystemExit(1) from admin_exc
    except OwnerConfigError as exc:
        logger.error("Owner configuration error: %s", exc)
        raise SystemExit(1) from exc

    # Multi-owner webhook configuration
    set_multi_owner_webhook_config(registry)

    # Check if any owner has a valid webhook secret
    webhook_secrets = registry.webhook_secrets()
    if not webhook_secrets:
        # No valid secrets - check legacy config for backward compatibility
        valid, reason = is_webhook_secret_valid(settings.github_webhook_secret)
        if not valid:
            set_webhook_config(enabled=False, secret="")
            logger.warning(
                "%s. Webhook endpoint (POST /api/v1/pull-request) is disabled. "
                "To enable, set GITHUB_WEBHOOK_SECRET to a random value of at least %d characters "
                "(e.g. openssl rand -hex 32). The /api/v1/reviews endpoint remains available.",
                reason,
                WEBHOOK_SECRET_MIN_LENGTH,
            )
        else:
            set_webhook_config(enabled=True, secret=settings.github_webhook_secret)

    if webhook_secrets and not app_config.github.allowed_repos:
        logger.warning(
            "github.allowed_repos is empty: webhook accepts requests from any repository. "
            "Configure an explicit allowlist for production use."
        )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging(get_settings().log_level, get_settings().log_format)
    _validate_startup_config()
    # Same gauge as the worker so model-proxy scrape-loss still pages when the
    # worker target is gone but the API scrape remains (AR51-040).
    note_model_proxy_expected(get_app_config().codex.runner_backend)
    engine = create_engine()
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)
    settings = get_settings()
    if settings.admin_api_enabled is True:
        try:
            await assert_root_login_not_in_db(app.state.session_factory, settings)
            await assert_admin_bootstrap_possible(app.state.session_factory, settings)
            await warm_admin_root_caches(settings)
        except AdminApiConfigError as admin_exc:
            logger.error("Admin API configuration error: %s", admin_exc)
            raise SystemExit(1) from admin_exc
    app.state.redis = await create_redis_pool()
    logger.info("api ready")
    yield
    await app.state.redis.aclose()
    await engine.dispose()


def create_app() -> FastAPI:
    application = FastAPI(title="Open PR Review", version="0.1.0", lifespan=lifespan)
    application.include_router(api_router)
    settings = get_settings()
    if settings.admin_api_enabled is True:
        from app.api.v1 import admin as admin_api

        admin_api.mount_admin_api(application)
        logger.info("Admin API mounted at /api/v1/admin")
    if settings.admin_ui_enabled is True:
        # validate_admin_env already rejects UI without API; keep the mount gated the same way.
        if settings.admin_api_enabled is not True:
            raise RuntimeError(
                "ADMIN_UI_ENABLED=true requires ADMIN_API_ENABLED=true "
                "(control UI login and session calls use /api/v1/admin)"
            )
        from app.api.admin_ui import mount_admin_ui

        mount_admin_ui(application, settings)
    return application


app = create_app()

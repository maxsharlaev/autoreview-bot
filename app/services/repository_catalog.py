"""Sync GitHub repository spaces and the PR metadata used by the admin pages."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from hashlib import sha256
from itertools import count
from typing import Any, Literal

from arq import Retry
from arq.connections import ArqRedis
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.github import GitHubAppClient, GitHubError
from app.models import RepositoryCatalogEntry, RepositorySpace
from app.owners.context import OwnerContext
from app.owners.registry import OwnerRegistry, get_owner_registry

logger = logging.getLogger(__name__)
SYNC_JOB = "sync_repository_catalog"
SPACE_SYNC_JOB = "sync_space_membership"
PR_SPACE_SYNC_JOB = "sync_space_pull_requests"
PR_REPO_SYNC_JOB = "sync_repository_pull_requests"
PR_RECONCILE_MINUTES = 5
REFRESH_JOB_PREFIX = "repository-catalog:"
_SYNC_LOCK = 622708512103101
_DISCOVERY_TIMEOUT_SECONDS = 30
_PR_SYNC_TIMEOUT_SECONDS = 30
_PR_EVENT_BATCH_SECONDS = 10
_REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
CatalogSyncResult = Literal["complete", "partial", "failed"]


async def _repository_names(client: GitHubAppClient, installation_id: int | None) -> set[str]:
    names = set()
    for page in count(1):
        if installation_id is None:
            rows, more, _ = await client.list_pat_repos_page(page=page, per_page=100)
        else:
            rows, more, _ = await client.list_installation_repos_page(installation_id, page=page, per_page=100)
        for row in rows:
            name = row.get("full_name") if isinstance(row, dict) else None
            if not isinstance(name, str) or not _REPO_NAME.fullmatch(name) or {".", ".."}.intersection(name.split("/")):
                raise GitHubError("Invalid repository name in catalog")
            names.add(name)
        if not more:
            return names
    raise AssertionError("Unreachable pagination")


async def _open_pulls(
    client: GitHubAppClient, full_name: str, semaphore: asyncio.Semaphore
) -> tuple[list[dict[str, Any]] | None, bool]:
    async with semaphore:
        try:
            rows = await client.list_open_pulls(*full_name.split("/", 1))
        except GitHubError as error:
            # A token can retain repository metadata access while losing PR permission.
            denied = error.status_code == 404 or (
                error.status_code == 403 and "resource not accessible by " in str(error).lower()
            )
            return None, denied
    return [
        {
            "number": row["number"],
            "title": row.get("title") or "",
            "head": {"sha": (row.get("head") or {}).get("sha") or ""},
        }
        for row in rows
    ], True


async def _deactivate_spaces(session: AsyncSession, space_ids: list[str]) -> None:
    await session.execute(
        update(RepositoryCatalogEntry)
        .where(RepositoryCatalogEntry.space_id.in_(space_ids), RepositoryCatalogEntry.active.is_(True))
        .values(active=False, open_pr_count=None, open_prs=None)
    )


async def _sync_space_membership(
    session: AsyncSession, registry: OwnerRegistry, space: RepositorySpace, context: OwnerContext
) -> CatalogSyncResult:
    installation_id = None if space.kind == "PAT" else int(space.id)
    client = GitHubAppClient.from_credentials(context.github, owner_id=space.owner_id, installation_id=installation_id)
    try:
        async with asyncio.timeout(_DISCOVERY_TIMEOUT_SECONDS):
            names = await _repository_names(client, installation_id)
    except TimeoutError:
        logger.warning("Repository catalog listing timed out for space %s", space.id)
        return "failed"
    except GitHubError as error:
        if installation_id is None and error.status_code == 401:
            # A rejected PAT no longer grants access to any repository in its space.
            await _deactivate_spaces(session, [space.id])
            space.synced_at = None
            return "partial"
        logger.warning("Repository catalog listing failed for space %s (HTTP %s)", space.id, error.status_code)
        return "failed"

    routes = {
        name: route.owner_id
        for name in names
        if not (
            route := registry.resolve(
                name,
                installation_id=installation_id,
                explicit_owner=space.owner_id if installation_id is None else None,
            )
        ).rejected()
    }
    entries = {
        entry.full_name: entry
        for entry in await session.scalars(
            select(RepositoryCatalogEntry).where(RepositoryCatalogEntry.space_id == space.id)
        )
    }
    for name, entry in entries.items():
        if name not in routes:
            entry.active = False
            entry.open_pr_count = None
            entry.open_prs = None

    for name, owner_id in routes.items():
        entry = entries.get(name)
        if entry is None:
            entry = RepositoryCatalogEntry(space_id=space.id, full_name=name)
            session.add(entry)
        entry.owner_id = owner_id
        entry.active = True
    space.synced_at = datetime.now(UTC)
    return "complete"


async def _try_space_lock(session: AsyncSession, space_id: str) -> bool:
    return bool(
        await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:space_id, :seed))"),
            {"space_id": space_id, "seed": _SYNC_LOCK},
        )
    )


async def sync_space_membership(ctx: dict, space_id: str) -> CatalogSyncResult:
    registry = get_owner_registry()
    async with ctx["session_factory"]() as session, session.begin():
        if not await _try_space_lock(session, space_id):
            raise Retry(defer=10)
        space = await session.get(RepositorySpace, space_id)
        if space is None or not space.active:
            return "failed"
        owner = registry.get(space.owner_id)
        if owner is None or registry.is_disabled(space.owner_id):
            return "failed"
        return await _sync_space_membership(session, registry, space, owner)


async def _sync_space_pulls(
    session: AsyncSession, registry: OwnerRegistry, space: RepositorySpace, *, repository: str | None = None
) -> CatalogSyncResult:
    owner = registry.get(space.owner_id)
    if owner is None or registry.is_disabled(space.owner_id):
        return "failed"

    installation_id = None if space.kind == "PAT" else int(space.id)
    query = (
        select(RepositoryCatalogEntry.full_name, RepositoryCatalogEntry.owner_id)
        .where(RepositoryCatalogEntry.space_id == space.id, RepositoryCatalogEntry.active.is_(True))
        .order_by(RepositoryCatalogEntry.full_name)
    )
    if repository is not None:
        query = query.where(func.lower(RepositoryCatalogEntry.full_name) == repository.lower())

    names = []
    for name, owner_id in await session.execute(query):
        route = registry.resolve(
            name, installation_id=installation_id, explicit_owner=space.owner_id if installation_id is None else None
        )
        if not route.rejected() and route.owner_id == owner_id:
            names.append(name)

    client = GitHubAppClient.from_credentials(owner.github, owner_id=space.owner_id, installation_id=installation_id)
    semaphore = asyncio.Semaphore(6)
    results: dict[str, list[dict[str, Any]] | None] = {}

    async def fetch(name: str) -> None:
        snapshot, authoritative = await _open_pulls(client, name, semaphore)
        if authoritative:
            results[name] = snapshot

    try:
        async with asyncio.timeout(_PR_SYNC_TIMEOUT_SECONDS):
            await asyncio.gather(*(fetch(name) for name in names))
    except TimeoutError:
        logger.warning("Repository catalog PR sync timed out for space %s", space.id)

    # A completed denial clears its snapshot even if a different repository timed out.
    for name, snapshot in results.items():
        await session.execute(
            update(RepositoryCatalogEntry)
            .where(
                RepositoryCatalogEntry.space_id == space.id,
                RepositoryCatalogEntry.full_name == name,
                RepositoryCatalogEntry.active.is_(True),
                select(RepositorySpace.id)
                .where(RepositorySpace.id == space.id, RepositorySpace.active.is_(True))
                .exists(),
            )
            .values(open_prs=snapshot, open_pr_count=len(snapshot) if snapshot is not None else None)
        )
    return "complete" if len(results) == len(names) else "partial"


async def enqueue_repository_pr_event(redis: ArqRedis, repository: str) -> None:
    if not _REPO_NAME.fullmatch(repository) or {".", ".."}.intersection(repository.split("/")):
        return
    name = repository.lower()
    bucket = int(datetime.now(UTC).timestamp()) // _PR_EVENT_BATCH_SECONDS
    await redis.enqueue_job(
        PR_REPO_SYNC_JOB,
        name,
        _job_id=f"catalog-pr:{sha256(name.encode()).hexdigest()}:{bucket}",
        _defer_until=datetime.fromtimestamp((bucket + 1) * _PR_EVENT_BATCH_SECONDS, UTC),
    )


async def enqueue_pr_reconciliation(ctx: dict) -> None:
    async with ctx["session_factory"]() as session:
        space_ids = await session.scalars(select(RepositorySpace.id).where(RepositorySpace.active.is_(True)))
        for space_id in space_ids:
            await ctx["redis"].enqueue_job(PR_SPACE_SYNC_JOB, space_id, _job_id=f"catalog-pr-sweep:{space_id}")


async def sync_space_pull_requests(ctx: dict, space_id: str, repository: str | None = None) -> None:
    async with ctx["session_factory"]() as session, session.begin():
        if not await _try_space_lock(session, space_id):
            raise Retry(defer=10)
        space = await session.get(RepositorySpace, space_id)
        if space is not None and space.active:
            await _sync_space_pulls(session, get_owner_registry(), space, repository=repository)


async def sync_repository_pull_requests(ctx: dict, repository: str) -> None:
    async with ctx["session_factory"]() as session:
        space_ids = list(
            await session.scalars(
                select(RepositoryCatalogEntry.space_id)
                .join(RepositorySpace, RepositoryCatalogEntry.space_id == RepositorySpace.id)
                .where(
                    RepositoryCatalogEntry.active.is_(True),
                    RepositorySpace.active.is_(True),
                    func.lower(RepositoryCatalogEntry.full_name) == repository.lower(),
                )
                .distinct()
            )
        )
    for space_id in space_ids:
        bucket = int(datetime.now(UTC).timestamp()) // _PR_EVENT_BATCH_SECONDS
        await ctx["redis"].enqueue_job(
            PR_SPACE_SYNC_JOB, space_id, repository, _job_id=f"catalog-pr-space:{space_id}:{repository}:{bucket}"
        )


async def _discover_spaces(
    session: AsyncSession, owners: dict[str, OwnerContext], *, discover_apps: bool
) -> tuple[list[RepositorySpace], bool]:
    apps = {}
    for owner_id, owner in owners.items():
        if owner.github.kind == "app" and owner.github.app_id:
            apps.setdefault(owner.github.app_id, owner_id)

    spaces = {space.id: space for space in await session.scalars(select(RepositorySpace))}
    for space in spaces.values():
        if space.app_id is not None:
            space.active = space.active and space.app_id in apps
        else:
            owner = owners.get(space.owner_id)
            space.active = bool(owner and owner.github.kind == "pat")

    for owner_id, owner in owners.items():
        if owner.github.kind == "pat":
            space_id = f"pat:{owner_id}"
            if space_id not in spaces:
                space = RepositorySpace(id=space_id, owner_id=owner_id, login=owner_id, kind="PAT", active=True)
                spaces[space_id] = space
                session.add(space)

    complete = True
    for app_id, owner_id in apps.items() if discover_apps else ():
        try:
            client = GitHubAppClient.from_credentials(owners[owner_id].github, owner_id=owner_id)
            async with asyncio.timeout(_DISCOVERY_TIMEOUT_SECONDS):
                installations = await client.list_app_installations()
        except (GitHubError, TimeoutError):
            logger.warning("Repository catalog App discovery failed for %s", owner_id)
            complete = False
            continue
        active_ids = {str(item["id"]) for item in installations}
        for space in spaces.values():
            if space.app_id == app_id and space.id not in active_ids:
                space.active = False
        for item in installations:
            account = item.get("account") or {}
            space_id = str(item["id"])
            space = spaces.get(space_id)
            if space is None:
                space = RepositorySpace(id=space_id)
                spaces[space_id] = space
                session.add(space)
            space.owner_id = owner_id
            space.login = account.get("login") or space_id
            space.kind = "Organization" if account.get("type") == "Organization" else "User"
            space.app_id = app_id
            space.active = not item.get("suspended_at")

    inactive = [space.id for space in spaces.values() if not space.active]
    if inactive:
        for space_id in inactive:
            spaces[space_id].synced_at = None
        await _deactivate_spaces(session, inactive)
    return [space for space in spaces.values() if space.active and space.owner_id in owners], complete


async def sync_repository_catalog(ctx: dict, space_ids: list[str] | None = None) -> CatalogSyncResult | None:
    """Keep the job lock separate from transactions that update the catalog."""
    registry = get_owner_registry()
    owners = {key: value for key, value in registry.owners.items() if not registry.is_disabled(key)}
    sessions = ctx["session_factory"]
    chosen = set(space_ids or [])
    async with sessions() as guard, guard.begin():
        locked = await guard.scalar(text("SELECT pg_try_advisory_xact_lock(:lock)"), {"lock": _SYNC_LOCK})
        if not locked:
            if space_ids is not None:
                raise Retry(defer=10)
            return None

        async with sessions() as session, session.begin():
            spaces, complete = await _discover_spaces(
                session, owners, discover_apps=not chosen or any(not key.startswith("pat:") for key in chosen)
            )
        targets = [space.id for space in spaces if not chosen or space.id in chosen]
        if not targets:
            return "failed"
        if space_ids is None:
            for space_id in targets:
                await ctx["redis"].enqueue_job(SPACE_SYNC_JOB, space_id, _job_id=f"catalog-space:{space_id}")
            return "complete" if complete else "partial"
        complete = complete and (not chosen or chosen == set(targets))
        updated = 0
        for space_id in targets:
            synced = await sync_space_membership(ctx, space_id)
            if synced == "complete":
                async with sessions() as session, session.begin():
                    if not await _try_space_lock(session, space_id):
                        raise Retry(defer=10)
                    space = await session.get(RepositorySpace, space_id)
                    assert space is not None
                    synced = await _sync_space_pulls(session, registry, space)
            complete = complete and synced == "complete"
            updated += int(synced != "failed")
        if complete:
            return "complete"
        return "partial" if updated else "failed"

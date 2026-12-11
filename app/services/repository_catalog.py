"""Sync GitHub repository spaces and the PR metadata used by the admin pages."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from itertools import count
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.github import GitHubAppClient, GitHubError
from app.models import RepositoryCatalogEntry, RepositorySpace
from app.owners.context import OwnerContext
from app.owners.registry import OwnerRegistry, get_owner_registry

logger = logging.getLogger(__name__)
SYNC_JOB = "sync_repository_catalog"
REFRESH_JOB_PREFIX = "repository-catalog:"
_SYNC_LOCK = 622708512103101
_REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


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


async def _sync_space(
    session: AsyncSession, registry: OwnerRegistry, space: RepositorySpace, context: OwnerContext
) -> bool:
    installation_id = None if space.kind == "PAT" else int(space.id)
    client = GitHubAppClient.from_credentials(context.github, owner_id=space.owner_id, installation_id=installation_id)
    try:
        names = await _repository_names(client, installation_id)
    except GitHubError as error:
        if installation_id is None and error.status_code == 401:
            # A rejected PAT no longer grants access to any repository in its space.
            await _deactivate_spaces(session, [space.id])
            space.synced_at = None
        logger.warning("Repository catalog listing failed for space %s (HTTP %s)", space.id, error.status_code)
        return False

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

    semaphore = asyncio.Semaphore(6)
    pulls = await asyncio.gather(*(_open_pulls(client, name, semaphore) for name in routes))
    complete = True
    for (name, owner_id), (snapshot, authoritative) in zip(routes.items(), pulls, strict=True):
        entry = entries.get(name)
        if entry is None:
            entry = RepositoryCatalogEntry(space_id=space.id, full_name=name)
            session.add(entry)
        entry.owner_id = owner_id
        entry.active = True
        if authoritative:
            entry.open_prs = snapshot
            entry.open_pr_count = len(snapshot) if snapshot is not None else None
        complete = complete and authoritative
    if complete:
        space.synced_at = datetime.now(UTC)
    else:
        logger.warning("Repository catalog has incomplete PR data for space %s", space.id)
    return complete


async def sync_repository_catalog(ctx: dict, space_ids: list[str] | None = None) -> bool:
    """A complete GitHub listing is required before entries are marked inactive."""
    registry = get_owner_registry()
    owners = {key: value for key, value in registry.owners.items() if not registry.is_disabled(key)}
    apps = {}
    for owner_id, owner in owners.items():
        if owner.github.kind == "app" and owner.github.app_id:
            apps.setdefault(owner.github.app_id, owner_id)

    async with ctx["session_factory"]() as session, session.begin():
        if space_ids is None:
            locked = await session.scalar(text("SELECT pg_try_advisory_xact_lock(:lock)"), {"lock": _SYNC_LOCK})
            if not locked:
                return True
        else:
            await session.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": _SYNC_LOCK})
        spaces = {space.id: space for space in await session.scalars(select(RepositorySpace))}
        chosen = None if not space_ids else set(space_ids)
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
        for app_id, owner_id in apps.items():
            try:
                client = GitHubAppClient.from_credentials(owners[owner_id].github, owner_id=owner_id)
                installations = await client.list_app_installations()
            except GitHubError as error:
                logger.warning("Repository catalog App discovery failed for %s (HTTP %s)", owner_id, error.status_code)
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

        for space in spaces.values():
            if space.active and (chosen is None or space.id in chosen):
                owner = owners.get(space.owner_id)
                if owner is not None:
                    space_complete = await _sync_space(session, registry, space, owner)
                    complete = complete and space_complete
        return complete

"""Repository catalog API, scheduled snapshots and administrator refresh."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from app.adapters.github import GitHubError
from app.api import admin_auth
from app.api.v1 import admin
from app.config import AppConfig, RoutingYaml
from app.models import RepositoryCatalogEntry, RepositorySpace
from app.owners.context import GitHubCredentials, OwnerContext
from app.owners.registry import OwnerRegistry
from app.services import repository_catalog as catalog
from arq import Retry
from fastapi import FastAPI
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests.test_admin_guards_db import _asyncpg_url, _skip_reason, _upgrade_head

_skip = _skip_reason()


@pytest.fixture
async def factory():
    _upgrade_head()
    engine = create_async_engine(_asyncpg_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions.begin() as session:
            await session.execute(delete(RepositorySpace))
        yield sessions
    finally:
        await engine.dispose()


@pytest.fixture
def registry(monkeypatch):
    registry = OwnerRegistry(
        owners={
            "personal": OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test"), AppConfig()),
            "bot": OwnerContext(
                "bot", False, GitHubCredentials(kind="app", app_id=91, private_key_pem="test"), AppConfig()
            ),
        },
        aliases={},
        default_owner_id="personal",
        routing=RoutingYaml(),
        warnings=[],
        installation_claims={9: "bot", 10: "bot"},
    )
    monkeypatch.setattr(catalog, "get_owner_registry", lambda: registry)
    monkeypatch.setattr(admin, "get_owner_registry", lambda: registry)
    return registry


def _app(sessions=None, *, role="admin") -> FastAPI:
    api = FastAPI()
    api.state.session_factory = sessions
    api.state.redis = SimpleNamespace(enqueue_job=AsyncMock())
    api.dependency_overrides[admin_auth.require_admin_principal] = lambda: admin_auth.AdminPrincipal(
        kind="user", role=role, login="tester", user_id=None, session_token="session"
    )
    admin.mount_admin_api(api)
    return api


@pytest.mark.postgres
@pytest.mark.skipif(bool(_skip), reason=_skip or "")
async def test_sync_and_read_catalog_without_github(factory, registry) -> None:
    installations = [{"id": 9, "account": {"login": "acme", "type": "Organization"}}]
    repo_a = {"full_name": "acme/shared"}
    repo_b = {"full_name": "acme/other"}
    repo_c = {"full_name": "acme/no-pulls"}
    repo_d = {"full_name": "acme/no-permission"}
    pulls = [{"number": 1, "title": "First", "head": {"sha": "123456789"}}, {"number": 2, "title": "Second"}]
    app = SimpleNamespace(
        list_app_installations=AsyncMock(return_value=installations),
        list_installation_repos_page=AsyncMock(return_value=([repo_a], False, 1)),
        list_open_pulls=AsyncMock(return_value=pulls),
    )
    pat = SimpleNamespace(
        list_pat_repos_page=AsyncMock(side_effect=[([repo_a, repo_c], True, None), ([repo_b, repo_d], False, None)]),
        list_open_pulls=AsyncMock(side_effect=lambda _owner, repo: pulls if repo in {"shared", "other"} else []),
    )
    registry.exact_claims["acme/other"] = "personal"
    registry.exact_claims["acme/no-permission"] = "personal"
    repo_pulls = pat.list_open_pulls.side_effect

    async def pat_pulls(owner: str, repo: str):
        if repo == "no-permission":
            raise GitHubError("Resource not accessible by personal access token", status_code=403)
        return repo_pulls(owner, repo)

    pat.list_open_pulls.side_effect = pat_pulls
    with patch.object(
        catalog.GitHubAppClient,
        "from_credentials",
        side_effect=lambda credentials, **_: app if credentials.kind == "app" else pat,
    ):
        redis = SimpleNamespace(enqueue_job=AsyncMock())
        ctx = {"session_factory": factory, "redis": redis}
        assert await catalog.sync_repository_catalog(ctx) == "complete"
        assert {call.args for call in redis.enqueue_job.await_args_list} == {
            (catalog.SPACE_SYNC_JOB, "9"),
            (catalog.SPACE_SYNC_JOB, "pat:personal"),
        }
        assert await catalog.sync_space_membership(ctx, "9") == "complete"
        assert await catalog.sync_space_membership(ctx, "pat:personal") == "complete"
        app.list_open_pulls.assert_not_awaited()
        pat.list_open_pulls.assert_not_awaited()
        redis.enqueue_job.reset_mock()
        await catalog.enqueue_pr_reconciliation(ctx)
        assert {call.args for call in redis.enqueue_job.await_args_list} == {
            (catalog.PR_SPACE_SYNC_JOB, "9"),
            (catalog.PR_SPACE_SYNC_JOB, "pat:personal"),
        }
        await catalog.sync_space_pull_requests(ctx, "9")
        await catalog.sync_space_pull_requests(ctx, "pat:personal")
        redis.enqueue_job.reset_mock()
        await catalog.sync_repository_pull_requests(ctx, "Acme/OTHER")
        assert redis.enqueue_job.await_args.args == (catalog.PR_SPACE_SYNC_JOB, "pat:personal", "Acme/OTHER")
        assert redis.enqueue_job.await_count == 1
        pat.list_open_pulls.reset_mock()
        await catalog.sync_space_pull_requests(ctx, "pat:personal", "Acme/OTHER")
        pat.list_open_pulls.assert_awaited_once_with("acme", "other")

    api = _app(factory)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        with patch.object(
            catalog.GitHubAppClient, "from_credentials", side_effect=AssertionError("live GitHub request")
        ):
            spaces = await client.get("/api/v1/admin/repository-spaces")
            assert [(row["id"], bool(row["synced_at"])) for row in spaces.json()["items"]] == [
                (9, True),
                ("pat:personal", True),
            ]
            first = await client.get("/api/v1/admin/repositories?limit=2")
            assert first.status_code == 200
            assert [(row["full_name"], row["space_id"]) for row in first.json()["items"]] == [
                ("acme/no-permission", "pat:personal"),
                ("acme/other", "pat:personal"),
            ]
            assert first.json()["total_count"] == 4
            assert first.json()["items"][0]["has_open_prs"] is None
            selected = await client.get("/api/v1/admin/repositories?space=9&space=pat:personal&offset=2&limit=2")
            assert [row["space_id"] for row in selected.json()["items"]] == [9, "pat:personal"]
            legacy = await client.get("/api/v1/admin/spaces/9/repos")
            assert legacy.json()["items"][0]["open_pr_count"] == 2
            detail = await client.get("/api/v1/admin/repos/acme/shared?installation_id=9&pr_limit=1&pr_offset=1")
            assert detail.status_code == 200, detail.text
            assert detail.json()["open_prs"][0]["title"] == "Second"
            assert detail.json()["open_prs_count"] == 2
            limited = await client.get("/api/v1/admin/repos/acme/no-permission?pat_owner_id=personal")
            assert limited.status_code == 200
            assert limited.json()["prs_available"] is False
            unscoped = await client.get("/api/v1/admin/repos/acme/other")
            assert unscoped.status_code == 200
            assert unscoped.json()["space_id"] == "pat:personal"
            async with factory.begin() as session:
                space = await session.get(RepositorySpace, "9")
                space.login = "Zulu"
                session.add(RepositorySpace(id="10", owner_id="bot", login="Alpha", kind="Organization", app_id=91))
            legacy_link = await client.get("/api/v1/admin/repos/acme/shared")
            assert legacy_link.status_code == 200
            assert legacy_link.json()["space_id"] == "pat:personal"
            async with factory.begin() as session:
                repo = await session.get(RepositoryCatalogEntry, ("pat:personal", "acme/shared"))
                repo.active = False
            app_link = await client.get("/api/v1/admin/repos/acme/shared")
            assert app_link.status_code == 200
            assert app_link.json()["space_id"] == 9


@pytest.mark.postgres
@pytest.mark.skipif(bool(_skip), reason=_skip or "")
async def test_only_complete_scan_changes_memberships(factory, registry) -> None:
    snapshot = [{"number": 4, "title": "Cached"}]
    pat = SimpleNamespace(
        list_pat_repos_page=AsyncMock(return_value=([{"full_name": "acme/repo"}], False, None)),
        list_open_pulls=AsyncMock(return_value=snapshot),
    )
    registry.owners.pop("bot")
    with patch.object(catalog.GitHubAppClient, "from_credentials", return_value=pat):
        ctx = {"session_factory": factory}
        assert await catalog.sync_repository_catalog(ctx, []) == "complete"
        pat.list_pat_repos_page.side_effect = [([], True, None), GitHubError("rate limit", status_code=403)]
        assert await catalog.sync_space_membership(ctx, "pat:personal") == "failed"
        async with factory() as session:
            entry = await session.scalar(select(RepositoryCatalogEntry))
            assert entry.active and entry.open_pr_count == 1
        pat.list_pat_repos_page.side_effect = None
        pat.list_pat_repos_page.return_value = ([], False, None)
        assert await catalog.sync_repository_catalog(ctx, []) == "complete"
        async with factory() as session:
            entry = await session.scalar(select(RepositoryCatalogEntry))
            assert not entry.active and entry.open_prs is None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(factory)), base_url="http://test"
        ) as client:
            response = await client.get("/api/v1/admin/repos/acme/repo?pat_owner_id=personal")
            assert response.status_code == 404
        pat.list_pat_repos_page.return_value = ([{"full_name": "acme/repo"}], False, None)
        assert await catalog.sync_repository_catalog(ctx, []) == "complete"
        async with factory() as session:
            entry = await session.scalar(select(RepositoryCatalogEntry))
            assert entry.active and entry.open_pr_count == 1
        pat.list_pat_repos_page.side_effect = GitHubError("Bad credentials", status_code=401)
        assert await catalog.sync_space_membership(ctx, "pat:personal") == "partial"
        async with factory() as session:
            entry = await session.scalar(select(RepositoryCatalogEntry))
            assert not entry.active and entry.open_prs is None


@pytest.mark.postgres
@pytest.mark.skipif(bool(_skip), reason=_skip or "")
async def test_refresh_reports_missing_spaces_and_defers_when_catalog_is_locked(factory, registry) -> None:
    registry.owners.pop("bot")
    pat = SimpleNamespace(list_pat_repos_page=AsyncMock(return_value=([], False, None)))
    ctx = {"session_factory": factory}
    with patch.object(catalog.GitHubAppClient, "from_credentials", return_value=pat):
        assert await catalog.sync_repository_catalog(ctx, ["999"]) == "failed"
        pat.list_pat_repos_page.assert_not_awaited()
        assert await catalog.sync_repository_catalog(ctx, ["999", "pat:personal"]) == "partial"
        async with factory.begin() as holder:
            await holder.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": catalog._SYNC_LOCK})
            with pytest.raises(Retry):
                await asyncio.wait_for(catalog.sync_repository_catalog(ctx, []), timeout=1)
            assert await asyncio.wait_for(catalog.sync_repository_catalog(ctx), timeout=1) is None


@pytest.mark.postgres
@pytest.mark.skipif(bool(_skip), reason=_skip or "")
async def test_slow_pr_sync_keeps_memberships_and_other_space_updates(factory, registry, monkeypatch) -> None:
    registry.owners.pop("bot")
    registry.owners["second"] = OwnerContext("second", False, GitHubCredentials(kind="pat", token="other"), AppConfig())
    async with factory.begin() as session:
        session.add(RepositorySpace(id="pat:second", owner_id="second", login="second", kind="PAT"))
        await session.flush()
        session.add_all(
            [
                RepositoryCatalogEntry(
                    space_id="pat:second",
                    full_name="acme/revoked",
                    owner_id="second",
                    open_pr_count=1,
                    open_prs=[{"number": 1}],
                ),
                RepositoryCatalogEntry(
                    space_id="pat:second",
                    full_name="acme/denied",
                    owner_id="second",
                    open_pr_count=1,
                    open_prs=[{"number": 2}],
                ),
            ]
        )

    async def stall_or_deny(_owner, repo):
        if repo == "denied":
            raise GitHubError("Resource not accessible by personal access token", status_code=403)
        await asyncio.sleep(20)

    healthy = SimpleNamespace(
        list_pat_repos_page=AsyncMock(return_value=([{"full_name": "acme/healthy"}], False, None)),
        list_open_pulls=AsyncMock(return_value=[{"number": 7, "title": "Healthy PR"}]),
    )
    slow = SimpleNamespace(
        list_pat_repos_page=AsyncMock(
            return_value=([{"full_name": "acme/slow"}, {"full_name": "acme/denied"}], False, None)
        ),
        list_open_pulls=AsyncMock(side_effect=stall_or_deny),
    )
    monkeypatch.setattr(catalog, "_PR_SYNC_TIMEOUT_SECONDS", 0.03)
    with patch.object(
        catalog.GitHubAppClient,
        "from_credentials",
        side_effect=lambda _, owner_id, **__: slow if owner_id == "second" else healthy,
    ):
        assert await catalog.sync_repository_catalog({"session_factory": factory}, []) == "partial"
    async with factory() as session:
        rows = {row.full_name: row for row in await session.scalars(select(RepositoryCatalogEntry))}
        assert rows["acme/healthy"].open_pr_count == 1
        assert rows["acme/slow"].active and rows["acme/slow"].open_prs is None
        assert not rows["acme/revoked"].active
        assert rows["acme/denied"].active and rows["acme/denied"].open_prs is None


@pytest.mark.parametrize(("role", "expected"), [("viewer", 403), ("admin", 202)])
async def test_refresh_is_queued_for_admin_only(role, expected, registry) -> None:
    api = _app(role=role)
    url = "/api/v1/admin/repository-spaces/refresh"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        response = await client.post(url, json={"space_ids": ["pat:personal"]})
        assert response.status_code == expected
        if role == "viewer":
            api.state.redis.enqueue_job.assert_not_awaited()
            assert (await client.get(f"{url}/{uuid4()}")).status_code == 403
        else:
            job_id = response.json()["id"]
            api.state.redis.enqueue_job.assert_awaited_once_with(
                catalog.SYNC_JOB, ["pat:personal"], _job_id=f"{catalog.REFRESH_JOB_PREFIX}{job_id}"
            )
            with patch.object(
                admin.Job, "result_info", AsyncMock(return_value=SimpleNamespace(success=True, result="complete"))
            ):
                assert (await client.get(f"{url}/{job_id}")).json()["status"] == "complete"

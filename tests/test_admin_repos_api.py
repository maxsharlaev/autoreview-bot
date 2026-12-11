"""Admin API: spaces (installations) and repos endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from app.api.v1 import admin as admin_api
from app.api.v1 import pull_request as webhook_api
from app.api.v1.admin import _InstallationInfo
from app.api.v1.admin_schemas import AdminOpenFindings
from app.config import AppConfig, RoutingYaml, Settings, get_settings
from app.owners.context import GitHubCredentials, OwnerContext
from app.owners.registry import OwnerRegistry
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.test_admin_api import (
    ROOT_LOGIN,
    ROOT_PASSWORD,
    FakeRedis,
    FakeResult,
    FakeSession,
    _settings,
)


def _clear_settings_cache() -> None:
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    _clear_settings_cache()
    yield
    _clear_settings_cache()


@pytest.fixture(scope="module")
def _root_creds():  # noqa: ANN202
    from app.services import admin_root_crypto

    creds = admin_root_crypto.load_root_credentials(ROOT_LOGIN, ROOT_PASSWORD)
    yield creds
    admin_root_crypto.clear_root_credentials()


@pytest.fixture(autouse=True)
def _startup_root(_root_creds, monkeypatch):  # noqa: ANN001, ANN202
    from app.services import admin_root_crypto

    monkeypatch.setattr(admin_root_crypto, "_root", _root_creds)


def _app(session: FakeSession, redis: FakeRedis) -> FastAPI:
    application = FastAPI()
    admin_api.mount_admin_api(application)
    application.state.session_factory = lambda: SimpleNamespace(
        __aenter__=AsyncMock(return_value=session),
        __aexit__=AsyncMock(return_value=None),
    )
    application.state.redis = redis

    async def session_override() -> AsyncIterator[FakeSession]:
        yield session

    from app.api.deps import get_session

    application.dependency_overrides[get_session] = session_override
    return application


def _client(session: FakeSession, redis: FakeRedis, settings: Settings | None = None) -> TestClient:
    return TestClient(_app(session, redis))


def _login_as_root(client: TestClient) -> None:
    r = client.post(
        "/api/v1/admin/login",
        headers={"Content-Type": "application/json"},
        json={"login": ROOT_LOGIN, "password": ROOT_PASSWORD},
    )
    assert r.status_code == 200


class FakeOwnerContext:
    def __init__(self, owner_id: str = "default", app_id: int = 12345) -> None:
        self.id = owner_id
        self.github = SimpleNamespace(
            kind="app",
            app_id=app_id,
            private_key_pem="-----BEGIN RSA PRIVATE KEY-----\ntest\n-----END RSA PRIVATE KEY-----",
            installation_id=0,
            token=None,
        )
        self.is_default = True


class FakeOwnerRegistry:
    def __init__(self, owners: dict[str, Any] | None = None) -> None:
        self.owners = {"default": FakeOwnerContext()} if owners is None else owners
        self._default = next(iter(self.owners.values()), None) if self.owners else None

    def get(self, owner_id: str) -> Any:
        return self.owners.get(owner_id)

    def get_default(self) -> Any:
        return self._default

    def resolve(self, full_name: str, installation_id: int | None = None, explicit_owner: str | None = None) -> Any:
        return SimpleNamespace(owner_id="default", reason="default_fallback", rejected=lambda: False)

    def legacy_default_alias(self) -> str | None:
        return None


def _make_installations(
    items: list[tuple[int, str, str, str]],
) -> tuple[list[_InstallationInfo], dict[int, str]]:
    """Create installation info for testing.

    Args:
        items: List of (id, login, type, owner_id) tuples
    """
    installations = [_InstallationInfo(id=item[0], login=item[1], acc_type=item[2], owner_id=item[3]) for item in items]
    installation_to_owner = {inst.id: inst.owner_id for inst in installations}
    return installations, installation_to_owner


def test_spaces_requires_auth() -> None:
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()
    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
    ):
        client = _client(session, redis, settings)
        resp = client.get("/api/v1/admin/spaces")
        assert resp.status_code == 401


def test_installation_repositories_keep_the_legacy_openapi_parameter() -> None:
    schema = _app(FakeSession(), FakeRedis()).openapi()
    operation = schema["paths"]["/api/v1/admin/spaces/{installation_id}/repos"]["get"]
    assert operation["operationId"] == "list_space_repos_api_v1_admin_spaces__installation_id__repos_get"
    path_parameters = [parameter for parameter in operation["parameters"] if parameter["in"] == "path"]
    assert [
        (parameter["name"], parameter["schema"]["type"], parameter["required"]) for parameter in path_parameters
    ] == [("installation_id", "integer", True)]


def test_spaces_lists_installations() -> None:
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    installations, inst_map = _make_installations(
        [
            (1001, "acme-corp", "Organization", "default"),
            (1002, "user123", "User", "default"),
        ]
    )
    registry = FakeOwnerRegistry()

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["items"]) == 2
        assert data["items"][0]["id"] == 1001
        assert data["items"][0]["login"] == "acme-corp"
        assert data["items"][0]["type"] == "Organization"
        assert data["items"][1]["login"] == "user123"
        assert data["items"][1]["type"] == "User"


def test_spaces_no_owner_configured() -> None:
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    empty_registry = FakeOwnerRegistry(owners={})

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=empty_registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=([], {}))),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces")
        assert resp.status_code == 503
        assert "no owner configured" in resp.json()["detail"]


def test_pat_space_lists_allowed_repos_and_opens_details() -> None:
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    config = AppConfig()
    config.github.allowed_repos = ["acme/*"]
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), config)
    other = OwnerContext("other", False, GitHubCredentials(kind="pat", token="another-pat"), AppConfig())
    registry = OwnerRegistry(
        owners={pat.id: pat, other.id: other},
        aliases={},
        default_owner_id=pat.id,
        routing=RoutingYaml(),
        warnings=[],
        exact_claims={"acme/claimed": other.id},
    )

    gh = SimpleNamespace(
        list_pat_repos_page=AsyncMock(
            return_value=(
                [{"full_name": name} for name in ("acme/allowed", "acme/claimed", "outside/repo")],
                True,
                None,
            )
        ),
        has_open_pull=AsyncMock(return_value=True),
        list_open_pulls_page=AsyncMock(return_value=([], False)),
    )

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api, "_enumerate_all_installations", AsyncMock()) as enumerate_installations,
        patch.object(admin_api.GitHubAppClient, "from_credentials", return_value=gh) as from_credentials,
        patch.object(
            admin_api, "_get_open_findings_by_severity", AsyncMock(return_value=AdminOpenFindings())
        ) as get_findings,
        patch.object(admin_api, "_get_last_run_at", AsyncMock(return_value=None)),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        response = client.get("/api/v1/admin/repository-spaces")
        assert response.status_code == 200
        assert response.json() == {
            "items": [
                {"id": "pat:personal", "login": "personal", "type": "PAT"},
                {"id": "pat:other", "login": "other", "type": "PAT"},
            ],
        }

        response = client.get("/api/v1/admin/repository-spaces/pat%3Apersonal/repos?limit=50&offset=50")
        assert response.status_code == 200
        assert [item["full_name"] for item in response.json()["items"]] == ["acme/allowed"]
        assert response.json()["has_next"] is True
        gh.list_pat_repos_page.assert_awaited_once_with(page=2, per_page=50)
        gh.has_open_pull.assert_awaited_once_with("acme", "allowed")
        get_findings.assert_awaited_once_with(session, "acme/allowed", pat.id)
        from_credentials.assert_called_once_with(pat.github, owner_id=pat.id, installation_id=None)

        from_credentials.reset_mock()
        with patch.object(session, "execute", AsyncMock(return_value=FakeResult(scalar=0))):
            response = client.get("/api/v1/admin/repos/acme/allowed?pat_owner_id=personal&pr_limit=50")
        assert response.status_code == 200
        assert response.json()["full_name"] == "acme/allowed"
        gh.list_open_pulls_page.assert_awaited_once_with("acme", "allowed", page=1, per_page=50)
        from_credentials.assert_called_once_with(pat.github, owner_id=pat.id)

        assert client.get("/api/v1/admin/repos/acme/claimed?pat_owner_id=personal").status_code == 404
        assert client.get("/api/v1/admin/repos/outside/repo?pat_owner_id=personal").status_code == 404
        assert client.get("/api/v1/admin/repos/acme/allowed?pat_owner_id=personal&installation_id=7").status_code == 422
        assert client.get("/api/v1/admin/repository-spaces/pat:missing/repos").status_code == 404
        assert from_credentials.call_count == 1
        enumerate_installations.assert_not_awaited()


@pytest.mark.parametrize("query", ["", "?limit=50"])
@pytest.mark.parametrize(
    "github_response",
    [
        pytest.param(httpx.Response(200, text="<html>Proxy error</html>"), id="html"),
        pytest.param(httpx.Response(200, json=[{"full_name": 123}]), id="invalid-full-name"),
        pytest.param(httpx.Response(200, json=[{"full_name": "acme/project/extra"}]), id="extra-component"),
        pytest.param(httpx.Response(200, json=[{"full_name": "acme/"}]), id="empty-repository"),
        pytest.param(httpx.Response(200, json=[{"full_name": "/project"}]), id="empty-owner"),
        pytest.param(httpx.Response(200, json=[{"full_name": "acme/.."}]), id="dot-path-component"),
        pytest.param(httpx.Response(200, json=[{"full_name": "acme/project?query"}]), id="url-delimiter"),
    ],
)
def test_pat_space_returns_bad_gateway_for_malformed_repo_list(github_response: httpx.Response, query: str) -> None:
    settings = _settings()
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({pat.id: pat})

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api.GitHubAppClient, "_request", AsyncMock(return_value=github_response)) as request,
        patch.object(admin_api, "_get_open_findings_by_severity", AsyncMock(return_value=AdminOpenFindings())),
        patch.object(admin_api, "_get_last_run_at", AsyncMock(return_value=None)),
    ):
        client = _client(FakeSession(), FakeRedis(), settings)
        _login_as_root(client)
        response = client.get(f"/api/v1/admin/repository-spaces/pat%3Apersonal/repos{query}")

    assert response.status_code == 502, response.json()
    assert response.json() == {"detail": "github api error"}
    request.assert_awaited_once()
    assert request.call_args.args[1].endswith("/user/repos")


@pytest.mark.parametrize("query", ["", "&limit=50"])
@pytest.mark.parametrize(
    "failed_probe",
    [
        pytest.param(httpx.Response(200, text="<html>Proxy error</html>"), id="html"),
        pytest.param(httpx.Response(200, json=[{"number": "invalid"}]), id="invalid-pull"),
    ],
)
def test_pat_space_keeps_repos_with_unknown_open_pull_status(failed_probe: httpx.Response, query: str) -> None:
    settings = _settings()
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({pat.id: pat})

    async def github_request(_method: str, url: str, **_kwargs: object) -> httpx.Response:
        if url.endswith("/user/repos"):
            return httpx.Response(200, json=[{"full_name": "acme/healthy"}, {"full_name": "acme/unknown"}])
        if url.endswith("/repos/acme/unknown/pulls"):
            return failed_probe
        assert url.endswith("/repos/acme/healthy/pulls")
        return httpx.Response(200, json=[{"number": 42}])

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api.GitHubAppClient, "_request", AsyncMock(side_effect=github_request)),
        patch.object(admin_api, "_get_open_findings_by_severity", AsyncMock(return_value=AdminOpenFindings())),
        patch.object(admin_api, "_get_last_run_at", AsyncMock(return_value=None)),
    ):
        client = _client(FakeSession(), FakeRedis(), settings)
        _login_as_root(client)
        response = client.get(f"/api/v1/admin/repository-spaces/pat%3Apersonal/repos?hide_empty_prs=true{query}")

    assert response.status_code == 200
    assert [(item["full_name"], item["has_open_prs"], item["open_pr_count"]) for item in response.json()["items"]] == [
        ("acme/healthy", True, None),
        ("acme/unknown", None, None),
    ]


def test_pat_repo_page_keeps_completed_probes_when_a_probe_stalls() -> None:
    settings = _settings()
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({pat.id: pat})
    cancelled = False

    async def github_request(_method: str, url: str, **_kwargs: object) -> httpx.Response:
        nonlocal cancelled
        if url.endswith("/user/repos"):
            return httpx.Response(200, json=[{"full_name": "acme/healthy"}, {"full_name": "acme/slow"}])
        if url.endswith("/repos/acme/slow/pulls"):
            try:
                await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                cancelled = True
                raise
        return httpx.Response(200, json=[{"number": 42}])

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api, "_PAT_REPOSITORY_PAGE_TIMEOUT", 0.05),
        patch.object(admin_api.GitHubAppClient, "_request", AsyncMock(side_effect=github_request)),
        patch.object(admin_api, "_get_open_findings_by_severity", AsyncMock(return_value=AdminOpenFindings())),
        patch.object(admin_api, "_get_last_run_at", AsyncMock(return_value=None)),
    ):
        client = _client(FakeSession(), FakeRedis(), settings)
        _login_as_root(client)
        response = client.get("/api/v1/admin/repository-spaces/pat%3Apersonal/repos")

    assert response.status_code == 200
    assert [(item["full_name"], item["has_open_prs"]) for item in response.json()["items"]] == [
        ("acme/healthy", True),
        ("acme/slow", None),
    ]
    assert cancelled


def test_repository_cache_reuses_github_data_until_a_signal_or_manual_refresh() -> None:
    settings = _settings()
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({pat.id: pat})
    redis = FakeRedis()
    repo_list = "/api/v1/admin/repository-spaces/pat%3Apersonal/repos"
    secret = "test-repository-webhook-secret"
    body = json.dumps({"action": "closed", "repository": {"full_name": "ACME/first"}}).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    upstream_paths = []
    first_open = True

    async def github_request(_method: str, url: str, **_kwargs: object) -> httpx.Response:
        path = url.removeprefix("https://api.github.com")
        upstream_paths.append(path)
        if path == "/user/repos":
            return httpx.Response(200, json=[{"full_name": "acme/first"}, {"full_name": "acme/second"}])
        return httpx.Response(200, json=[{"number": 42}] if path.endswith("/second/pulls") or first_open else [])

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api.GitHubAppClient, "_request", AsyncMock(side_effect=github_request)),
        patch.object(admin_api, "_get_open_findings_by_severity", AsyncMock(return_value=AdminOpenFindings())),
        patch.object(admin_api, "_get_last_run_at", AsyncMock(return_value=None)),
        patch.object(webhook_api, "is_webhook_enabled", return_value=True),
        patch.object(webhook_api, "get_owner_webhook_secrets", return_value={}),
        patch.object(webhook_api, "get_normalized_secret", return_value=secret),
    ):
        app = _app(FakeSession(), redis)
        app.include_router(webhook_api.router)
        with TestClient(app) as client:
            assert client.post("/api/v1/admin/repository-spaces/refresh", json={}).status_code == 401
            _login_as_root(client)
            original = client.get(repo_list)
            assert original.status_code == 200
            assert len(original.json()["items"]) == 2
            initial_paths = upstream_paths.copy()
            assert initial_paths == ["/user/repos", "/repos/acme/first/pulls", "/repos/acme/second/pulls"]
            assert client.get(repo_list).json() == original.json()
            assert upstream_paths == initial_paths

            first_open = False
            event = client.post(
                "/pull-request",
                content=body,
                headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": "sha256=invalid"},
            )
            assert event.status_code == 401
            assert client.get(repo_list).json() == original.json()
            assert upstream_paths == initial_paths
            event = client.post(
                "/pull-request",
                content=body,
                headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": signature},
            )
            assert event.json() == {"status": "skipped", "reason": "ignored_action"}
            assert [item["full_name"] for item in client.get(repo_list).json()["items"]] == ["acme/second"]
            assert upstream_paths == [*initial_paths, "/repos/acme/first/pulls"]

            assert client.post("/api/v1/admin/repository-spaces/refresh", json={}).status_code == 204
            assert client.get(repo_list).status_code == 200
            assert upstream_paths[-3:] == initial_paths
            assert len(upstream_paths) == 7


@pytest.mark.asyncio
async def test_repository_signal_returns_when_redis_cache_write_stalls() -> None:
    from app.services import admin_repository_cache as cache

    cancelled = False

    async def stalled_write(*_args, **_kwargs):
        nonlocal cancelled
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled = True
            raise

    with patch.object(cache, "_CACHE_OPERATION_TIMEOUT", 0.01):
        await asyncio.wait_for(
            cache.signal_repository_change(SimpleNamespace(set=stalled_write), "acme/repo"), timeout=0.5
        )
    assert cancelled


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get", "set"])
async def test_repository_cache_returns_github_data_when_redis_stalls(operation: str) -> None:
    from app.services import admin_repository_cache as cache

    redis = FakeRedis()
    credentials = GitHubCredentials(kind="pat", token="test-pat")
    github_page = [{"full_name": "acme/repo"}]
    load = AsyncMock(return_value=github_page)
    cancelled = False

    async def stalled_operation(*_args, **_kwargs):
        nonlocal cancelled
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled = True
            raise

    with patch.object(cache, "_CACHE_OPERATION_TIMEOUT", 0.01), patch.object(redis, operation, stalled_operation):
        result = await asyncio.wait_for(
            cache.RepositoryCache(redis, credentials, "personal").fetch(("repositories",), load), timeout=0.5
        )
    assert result == github_page
    assert cancelled
    load.assert_awaited_once()


@pytest.mark.asyncio
async def test_legacy_repo_counts_cache_only_the_exact_count() -> None:
    from app.services.admin_repository_cache import RepositoryCache

    redis = FakeRedis()
    cache = RepositoryCache(redis, GitHubCredentials(kind="pat", token="test-pat"), "personal")
    list_pulls = AsyncMock(return_value=[{"number": 1, "title": "PR metadata"}, {"number": 2}])
    github = SimpleNamespace(list_open_pulls=list_pulls)

    for _ in range(2):
        assert await admin_api._open_pull_counts(github, cache, ["acme/repo"]) == ({"acme/repo": 2}, set())

    list_pulls.assert_awaited_once_with("acme", "repo")
    assert [json.loads(value) for key, value in redis.store.items() if ":data:" in key] == [2]


@pytest.mark.parametrize("query", ["", "&pr_limit=50"])
def test_repo_detail_checks_github_access_on_each_request(query: str) -> None:
    settings = _settings()
    pat = OwnerContext("default", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({pat.id: pat})
    session = FakeSession()
    redis = FakeRedis()
    pulls = [{"number": 1, "title": "Private PR", "head": {"sha": "abcdef0"}}]
    upstream = AsyncMock(return_value=httpx.Response(200, json=pulls))
    query_result = FakeResult(scalar=0)
    query_result.all = list
    url = f"/api/v1/admin/repos/acme/repo?pat_owner_id=default{query}"

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api.GitHubAppClient, "_request", upstream),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        with patch.object(session, "execute", AsyncMock(return_value=query_result)):
            assert client.get(url).json()["open_prs"][0]["title"] == "Private PR"
            upstream.side_effect = admin_api.GitHubError("access revoked", status_code=403)
            assert client.get(url).status_code == 502

    assert upstream.await_count == 2
    assert not any(":data:" in key for key in redis.store)


@pytest.mark.parametrize(
    ("status", "message", "detail_status", "listed"),
    [
        (404, "Not Found", 404, False),
        (403, "Resource not accessible by personal access token", 404, False),
        (403, "API rate limit exceeded", 502, True),
    ],
)
def test_repo_list_after_github_refuses_detail(status: int, message: str, detail_status: int, listed: bool) -> None:
    settings = _settings()
    pat = OwnerContext("default", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({pat.id: pat})
    access_error = None

    async def github_request(_method: str, url: str, **_kwargs: object) -> httpx.Response:
        if url.endswith("/user/repos"):
            return httpx.Response(200, json=[{"full_name": "acme/repo"}])
        assert url.endswith("/repos/acme/repo/pulls")
        if access_error is not None:
            raise access_error
        return httpx.Response(200, json=[{"number": 42}])

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api.GitHubAppClient, "_request", AsyncMock(side_effect=github_request)) as upstream,
        patch.object(
            admin_api, "_get_open_findings_by_severity", AsyncMock(return_value=AdminOpenFindings())
        ) as load_findings,
        patch.object(admin_api, "_get_last_run_at", AsyncMock(return_value=None)),
    ):
        client = _client(FakeSession(), FakeRedis(), settings)
        _login_as_root(client)
        list_url = "/api/v1/admin/repository-spaces/pat%3Adefault/repos?hide_empty_prs=false"
        assert [item["full_name"] for item in client.get(list_url).json()["items"]] == ["acme/repo"]

        access_error = admin_api.GitHubError(message, status_code=status)
        assert client.get("/api/v1/admin/repos/acme/repo?pat_owner_id=default").status_code == detail_status
        response = client.get(list_url)
        assert response.status_code == 200
        assert [item["full_name"] for item in response.json()["items"]] == (["acme/repo"] if listed else [])
        assert load_findings.await_count == (2 if listed else 1)

    assert sum(call.args[1].endswith("/user/repos") for call in upstream.await_args_list) == 1


def test_pat_repo_list_without_limit_fetches_only_one_page_and_probes_presence() -> None:
    settings = _settings()
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({pat.id: pat})
    requests = []

    async def github_request(_method: str, url: str, *, params: dict, **_kwargs: object) -> httpx.Response:
        requests.append((url, params))
        if url.endswith("/user/repos"):
            headers = {"link": '<https://api.github.com/user/repos?page=2>; rel="next"'} if params["page"] == 1 else {}
            return httpx.Response(200, json=[{"full_name": f"acme/repo-{params['page']}"}], headers=headers)
        return httpx.Response(200, json=[{"number": 42}])

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api.GitHubAppClient, "_request", AsyncMock(side_effect=github_request)),
        patch.object(admin_api, "_get_open_findings_by_severity", AsyncMock(return_value=AdminOpenFindings())),
        patch.object(admin_api, "_get_last_run_at", AsyncMock(return_value=None)),
    ):
        client = _client(FakeSession(), FakeRedis(), settings)
        _login_as_root(client)
        response = client.get("/api/v1/admin/repository-spaces/pat%3Apersonal/repos")

    assert response.status_code == 200
    assert [(params["page"], params["per_page"]) for _, params in requests] == [(1, 50), (1, 1)]
    assert response.json()["has_next"] is True
    assert [item["full_name"] for item in response.json()["items"]] == ["acme/repo-1"]


@pytest.mark.parametrize("app_available", [True, False])
def test_mixed_spaces_keep_pat_available(app_available: bool) -> None:
    settings = _settings()
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({"personal": pat, "app-owner": FakeOwnerContext("app-owner")})
    installations = _make_installations([(7, "acme", "Organization", "app-owner")])
    app_error = admin_api._EnumerationError("unavailable")
    enumerate_installations = AsyncMock(return_value=installations, side_effect=None if app_available else app_error)

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api, "_enumerate_all_installations", enumerate_installations),
    ):
        client = _client(FakeSession(), FakeRedis(), settings)
        _login_as_root(client)
        legacy = client.get("/api/v1/admin/spaces")
        if app_available:
            assert legacy.status_code == 200
            assert legacy.json() == {"items": [{"id": 7, "login": "acme", "type": "Organization"}]}
        else:
            assert legacy.status_code == 502
            assert legacy.json() == {"detail": "github api error"}
        response = client.get("/api/v1/admin/repository-spaces")

    assert response.status_code == 200
    pat_item = {"id": "pat:personal", "login": "personal", "type": "PAT"}
    if app_available:
        assert response.json() == {"items": [{"id": 7, "login": "acme", "type": "Organization"}, pat_item]}
    else:
        assert response.json() == {"items": [pat_item], "warning": "GitHub App spaces are temporarily unavailable."}


def test_mixed_spaces_keep_pat_available_when_app_enumeration_times_out() -> None:
    settings = _settings()
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({pat.id: pat, "app-owner": FakeOwnerContext("app-owner")})
    cancelled = False

    async def slow_enumeration(_client) -> list[dict]:
        nonlocal cancelled
        try:
            await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            cancelled = True
            raise
        return [{"id": 7, "account": {"login": "acme", "type": "Organization"}}]

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api, "_APP_SPACE_ENUMERATION_TIMEOUT", 0.01),
        patch.object(admin_api.GitHubAppClient, "list_app_installations", slow_enumeration),
    ):
        client = _client(FakeSession(), FakeRedis(), settings)
        _login_as_root(client)
        response = client.get("/api/v1/admin/repository-spaces")

    assert response.status_code == 200
    assert response.json() == {
        "items": [{"id": "pat:personal", "login": "personal", "type": "PAT"}],
        "warning": "GitHub App spaces are temporarily unavailable.",
        "app_lookup_pending": True,
    }
    assert cancelled


@pytest.mark.parametrize("slow_first", [False, True])
def test_slow_app_does_not_hide_working_installation_or_block_its_repositories(slow_first: bool) -> None:
    settings = _settings()
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    apps = [("fast", FakeOwnerContext("fast", app_id=1001)), ("slow", FakeOwnerContext("slow", app_id=1002))]
    if slow_first:
        apps.reverse()
    registry = FakeOwnerRegistry(dict([*apps, (pat.id, pat)]))
    slow_cancellations = 0

    async def list_installations(client) -> list[dict]:
        nonlocal slow_cancellations
        if client.owner_id == "slow":
            try:
                await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                slow_cancellations += 1
                raise
            return [{"id": 8, "account": {"login": "slow", "type": "Organization"}}]
        return [{"id": 7, "account": {"login": "acme", "type": "Organization"}}]

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(registry, "resolve", return_value=SimpleNamespace(owner_id="fast", rejected=lambda: False)),
        patch.object(admin_api, "_APP_SPACE_ENUMERATION_TIMEOUT", 0.05),
        patch.object(admin_api.GitHubAppClient, "list_app_installations", list_installations),
        patch.object(admin_api.GitHubAppClient, "list_installation_repos_page", AsyncMock(return_value=([], False, 0))),
        patch.object(admin_api.GitHubAppClient, "list_open_pulls_page", AsyncMock(return_value=([], False))),
    ):
        session = FakeSession()
        client = _client(session, FakeRedis(), settings)
        _login_as_root(client)
        spaces = client.get("/api/v1/admin/repository-spaces")
        repos = client.get("/api/v1/admin/spaces/7/repos?limit=50")
        with patch.object(session, "execute", AsyncMock(return_value=FakeResult(scalar=0))):
            detail = client.get("/api/v1/admin/repos/acme/repo?installation_id=7&pr_limit=50")
        selected = client.get("/api/v1/admin/repository-spaces?installation_id=8")
        slow_repos = client.get("/api/v1/admin/spaces/8/repos?limit=50")
        complete_spaces = client.get("/api/v1/admin/repository-spaces?wait_for_apps=true")

    assert spaces.status_code == 200
    assert [item["id"] for item in spaces.json()["items"]] == [7, "pat:personal"]
    assert spaces.json()["warning"] == "Some GitHub App spaces are temporarily unavailable."
    assert spaces.json()["app_lookup_pending"] is True
    assert repos.status_code == 200
    assert detail.status_code == 200
    assert [item["id"] for item in selected.json()["items"]] == [8, "pat:personal"]
    assert slow_repos.status_code == 200
    assert {item["id"] for item in complete_spaces.json()["items"]} == {7, 8, "pat:personal"}
    assert slow_cancellations == 3


def test_mixed_spaces_keep_pat_available_with_a_malformed_app_key() -> None:
    settings = _settings()
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({"personal": pat, "app-owner": FakeOwnerContext("app-owner")})

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api.GitHubAppClient, "_request", AsyncMock()) as github_request,
    ):
        client = _client(FakeSession(), FakeRedis(), settings)
        _login_as_root(client)
        response = client.get("/api/v1/admin/repository-spaces")

    github_request.assert_not_awaited()
    assert response.status_code == 200
    assert response.json() == {
        "items": [{"id": "pat:personal", "login": "personal", "type": "PAT"}],
        "warning": "GitHub App spaces are temporarily unavailable.",
    }


@pytest.mark.parametrize(
    "app_response",
    [
        pytest.param(httpx.Response(200, text="<html>Proxy error</html>"), id="html"),
        pytest.param(httpx.Response(200, json={}), id="not-a-list"),
        pytest.param(httpx.Response(200, json=["invalid"]), id="not-an-installation"),
        pytest.param(httpx.Response(200, json=[{"id": "invalid", "account": {"login": "acme"}}]), id="invalid-id"),
        pytest.param(httpx.Response(200, json=[{"id": 7, "account": "acme"}]), id="invalid-account"),
        pytest.param(httpx.Response(200, json=[{"id": 7, "account": {"login": []}}]), id="invalid-login"),
    ],
)
def test_mixed_spaces_keep_pat_available_with_a_malformed_app_response(app_response: httpx.Response) -> None:
    settings = _settings()
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({"personal": pat, "app-owner": FakeOwnerContext("app-owner")})

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api.GitHubAppClient, "_jwt", return_value="test-app-jwt"),
        patch.object(admin_api.GitHubAppClient, "_request", AsyncMock(return_value=app_response)),
    ):
        client = _client(FakeSession(), FakeRedis(), settings)
        _login_as_root(client)
        response = client.get("/api/v1/admin/repository-spaces")

    assert response.status_code == 200
    assert response.json() == {
        "items": [{"id": "pat:personal", "login": "personal", "type": "PAT"}],
        "warning": "GitHub App spaces are temporarily unavailable.",
    }


def test_mixed_spaces_keep_pat_available_when_app_response_cannot_be_decoded() -> None:
    settings = _settings()
    pat = OwnerContext("personal", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({"personal": pat, "app-owner": FakeOwnerContext("app-owner")})

    def github_response(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/app/installations"
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=httpx.ByteStream(b"This body is not gzip"),
        )

    async_client = httpx.AsyncClient
    transport = httpx.MockTransport(github_response)
    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api.GitHubAppClient, "_jwt", return_value="test-app-jwt"),
        patch(
            "app.adapters.github.httpx.AsyncClient",
            side_effect=lambda **kwargs: async_client(transport=transport, **kwargs),
        ),
    ):
        client = _client(FakeSession(), FakeRedis(), settings)
        _login_as_root(client)
        response = client.get("/api/v1/admin/repository-spaces")

    assert response.status_code == 200
    assert response.json() == {
        "items": [{"id": "pat:personal", "login": "personal", "type": "PAT"}],
        "warning": "GitHub App spaces are temporarily unavailable.",
    }


def test_space_repos_not_found() -> None:
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    installations, inst_map = _make_installations(
        [
            (1001, "acme-corp", "Organization", "default"),
        ]
    )
    registry = FakeOwnerRegistry()

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces/9999/repos")
        assert resp.status_code == 404
        assert "space not found" in resp.json()["detail"]


def test_repo_detail_requires_auth() -> None:
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()
    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
    ):
        client = _client(session, redis, settings)
        resp = client.get("/api/v1/admin/repos/acme/repo")
        assert resp.status_code == 401


def test_repo_detail_not_accessible() -> None:
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    class RejectingRegistry(FakeOwnerRegistry):
        def resolve(self, full_name: str, installation_id: int | None = None, explicit_owner: str | None = None) -> Any:
            return SimpleNamespace(owner_id="", reason="unknown_owner", rejected=lambda: True)

    registry = RejectingRegistry()

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/repos/acme/repo")
        assert resp.status_code == 404
        assert "not found or not accessible" in resp.json()["detail"]


def test_viewer_can_read_spaces() -> None:
    """Viewers have read-only access to spaces endpoints."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    installations, inst_map = _make_installations(
        [
            (1001, "acme-corp", "Organization", "default"),
        ]
    )
    registry = FakeOwnerRegistry()

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces")
        assert resp.status_code == 200


def test_spaces_multi_owner_different_apps() -> None:
    """Test that installations from multiple App-backed owners are all listed."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    installations, inst_map = _make_installations(
        [
            (1001, "acme-corp", "Organization", "owner-a"),
            (1002, "beta-inc", "Organization", "owner-b"),
            (1003, "user123", "User", "owner-a"),
        ]
    )
    registry = FakeOwnerRegistry(
        owners={
            "owner-a": FakeOwnerContext("owner-a", app_id=11111),
            "owner-b": FakeOwnerContext("owner-b", app_id=22222),
        }
    )

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["items"]) == 3
        logins = {item["login"] for item in data["items"]}
        assert logins == {"acme-corp", "beta-inc", "user123"}


def test_spaces_dedupes_shared_app() -> None:
    """Test that installations are deduped when owners share the same App."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    installations, inst_map = _make_installations(
        [
            (1001, "acme-corp", "Organization", "owner-a"),
        ]
    )
    registry = FakeOwnerRegistry(
        owners={
            "owner-a": FakeOwnerContext("owner-a", app_id=12345),
            "owner-b": FakeOwnerContext("owner-b", app_id=12345),
        }
    )

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["items"]) == 1
        assert data["items"][0]["login"] == "acme-corp"


def test_space_repos_uses_correct_owner_client() -> None:
    """Test that repos are listed using the space's installation ID for PR listing."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    installations, inst_map = _make_installations(
        [
            (1001, "acme-corp", "Organization", "owner-a"),
            (2002, "beta-inc", "Organization", "owner-b"),
        ]
    )
    registry = FakeOwnerRegistry(
        owners={
            "owner-a": FakeOwnerContext("owner-a", app_id=11111),
            "owner-b": FakeOwnerContext("owner-b", app_id=22222),
        }
    )

    from app.adapters.github import GitHubAppClient

    captured_installation_ids: list[int | None] = []

    @classmethod
    def tracking_from_credentials(cls, credentials, owner_id="default", installation_id=None, **kwargs):
        captured_installation_ids.append(installation_id)
        return AsyncMock(list_installation_repos=AsyncMock(return_value=[]))

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
        patch.object(GitHubAppClient, "from_credentials", tracking_from_credentials),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces/2002/repos")
        assert resp.status_code == 200
        assert 2002 in captured_installation_ids


def test_spaces_duplicate_login_different_apps() -> None:
    """AR-008: Two Apps installed on the same org should be disambiguated by installation ID."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    installations, inst_map = _make_installations(
        [
            (1001, "acme-corp", "Organization", "owner-a"),
            (2001, "acme-corp", "Organization", "owner-b"),
        ]
    )
    registry = FakeOwnerRegistry(
        owners={
            "owner-a": FakeOwnerContext("owner-a", app_id=11111),
            "owner-b": FakeOwnerContext("owner-b", app_id=22222),
        }
    )

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["items"]) == 2
        ids = [item["id"] for item in data["items"]]
        assert 1001 in ids
        assert 2001 in ids


def test_spaces_enumeration_error_returns_502() -> None:
    """AR-010: GitHub API errors during enumeration return 502."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    from app.api.v1.admin import _EnumerationError

    registry = FakeOwnerRegistry()
    enum_error = _EnumerationError("test error")

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(side_effect=enum_error)),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces")
        assert resp.status_code == 502
        assert "github api error" in resp.json()["detail"]


def test_space_repos_enumeration_error_returns_502() -> None:
    """AR-010: GitHub API errors during enumeration in space repos endpoint return 502."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    from app.api.v1.admin import _EnumerationError

    registry = FakeOwnerRegistry()
    enum_error = _EnumerationError("test error")

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(side_effect=enum_error)),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces/1001/repos")
        assert resp.status_code == 502
        assert "github api error" in resp.json()["detail"]


def test_repo_detail_uses_installation_id_override() -> None:
    """AR-012: Repo detail with installation_id should pass it to from_credentials()."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    installations, inst_map = _make_installations(
        [
            (2002, "acme-corp", "Organization", "default"),
        ]
    )

    registry = FakeOwnerRegistry()

    from app.adapters.github import GitHubAppClient, GitHubError

    captured_installation_ids: list[int | None] = []

    async def raise_502(*args, **kwargs):
        raise GitHubError("test - captured installation_id", status_code=502)

    @classmethod
    def tracking_from_credentials(cls, credentials, owner_id="default", installation_id=None, **kwargs):
        captured_installation_ids.append(installation_id)
        mock_client = AsyncMock()
        mock_client.list_open_pulls = raise_502
        return mock_client

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
        patch.object(GitHubAppClient, "from_credentials", tracking_from_credentials),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/repos/acme/repo?installation_id=2002")
        assert resp.status_code == 502
        assert 2002 in captured_installation_ids


def test_space_repos_uses_space_client_for_pr_listing() -> None:
    """AR-009: PR listing should use the space's client, not the routed owner's."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    installations, inst_map = _make_installations(
        [
            (2002, "beta-inc", "Organization", "owner-b"),
        ]
    )

    class RoutingToOwnerARegistry(FakeOwnerRegistry):
        def resolve(self, full_name: str, installation_id: int | None = None, explicit_owner: str | None = None) -> Any:
            return SimpleNamespace(owner_id="owner-a", reason="explicit", rejected=lambda: False)

    registry = RoutingToOwnerARegistry(
        owners={
            "owner-a": FakeOwnerContext("owner-a", app_id=11111),
            "owner-b": FakeOwnerContext("owner-b", app_id=22222),
        }
    )

    from app.adapters.github import GitHubAppClient
    from app.api.v1 import admin as admin_module
    from app.api.v1.admin_schemas import AdminOpenFindings

    created_clients: list[tuple[str, int | None]] = []

    @classmethod
    def tracking_from_credentials(cls, credentials, owner_id="default", installation_id=None, **kwargs):
        created_clients.append((owner_id, installation_id))
        mock_client = AsyncMock()
        mock_client.list_installation_repos = AsyncMock(return_value=[{"full_name": "beta-inc/repo1", "name": "repo1"}])
        mock_client.list_open_pulls = AsyncMock(return_value=[{"number": 1}])
        return mock_client

    async def mock_get_open_findings_by_severity(
        sess: Any, full_name: str, owner_id: str | None = None
    ) -> AdminOpenFindings:
        return AdminOpenFindings(P0=0, P1=0, P2=0, P3=0)

    async def mock_get_last_run_at(sess: Any, full_name: str, owner_id: str | None = None) -> Any:
        return None

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
        patch.object(GitHubAppClient, "from_credentials", tracking_from_credentials),
        patch.object(admin_module, "_get_open_findings_by_severity", mock_get_open_findings_by_severity),
        patch.object(admin_module, "_get_last_run_at", mock_get_last_run_at),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces/2002/repos?hide_empty_prs=false")
        assert resp.status_code == 200

        assert len(created_clients) == 1
        owner_id, inst_id = created_clients[0]
        assert owner_id == "owner-b"
        assert inst_id == 2002


def test_repo_detail_cross_app_uses_installation_owner() -> None:
    """AR-013: Repo detail with installation_id from different App should use that App's client."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    installations, inst_map = _make_installations(
        [
            (1001, "acme-corp", "Organization", "owner-a"),
            (2002, "acme-corp", "Organization", "owner-b"),
        ]
    )

    class RoutingToOwnerARegistry(FakeOwnerRegistry):
        def resolve(self, full_name: str, installation_id: int | None = None, explicit_owner: str | None = None) -> Any:
            return SimpleNamespace(owner_id="owner-a", reason="explicit", rejected=lambda: False)

    registry = RoutingToOwnerARegistry(
        owners={
            "owner-a": FakeOwnerContext("owner-a", app_id=11111),
            "owner-b": FakeOwnerContext("owner-b", app_id=22222),
        }
    )

    from app.adapters.github import GitHubAppClient, GitHubError

    captured_calls: list[tuple[str, int | None]] = []

    async def raise_502(*args, **kwargs):
        raise GitHubError("test - captured", status_code=502)

    @classmethod
    def tracking_from_credentials(cls, credentials, owner_id="default", installation_id=None, **kwargs):
        captured_calls.append((owner_id, installation_id))
        mock_client = AsyncMock()
        mock_client.list_open_pulls = raise_502
        return mock_client

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
        patch.object(GitHubAppClient, "from_credentials", tracking_from_credentials),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/repos/acme-corp/repo?installation_id=2002")
        assert resp.status_code == 502

        assert len(captured_calls) == 1
        owner_id, inst_id = captured_calls[0]
        assert owner_id == "owner-b"
        assert inst_id == 2002


def test_spaces_empty_installations_returns_empty_list() -> None:
    """AR-015: Valid Apps with no installations should return empty list, not 503."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    registry = FakeOwnerRegistry()

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=([], {}))),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces")
        assert resp.status_code == 200
        data = resp.json()
        assert data["items"] == []


def test_space_repos_scopes_findings_to_owner() -> None:
    """AR-014: Findings should be scoped to the resolved owner, not just full_name."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()

    installations, inst_map = _make_installations(
        [
            (2002, "beta-inc", "Organization", "owner-b"),
        ]
    )

    class OwnerBRegistry(FakeOwnerRegistry):
        def resolve(self, full_name: str, installation_id: int | None = None, explicit_owner: str | None = None) -> Any:
            return SimpleNamespace(owner_id="owner-b", reason="explicit", rejected=lambda: False)

    registry = OwnerBRegistry(
        owners={
            "owner-b": FakeOwnerContext("owner-b", app_id=22222),
        }
    )

    from app.adapters.github import GitHubAppClient
    from app.api.v1 import admin as admin_module
    from app.api.v1.admin_schemas import AdminOpenFindings

    passed_owner_ids: list[str | None] = []

    @classmethod
    def mock_from_credentials(cls, credentials, owner_id="default", installation_id=None, **kwargs):
        mock_client = AsyncMock()
        mock_client.list_installation_repos = AsyncMock(return_value=[{"full_name": "beta-inc/repo1", "name": "repo1"}])
        mock_client.list_open_pulls = AsyncMock(return_value=[{"number": 1}])
        return mock_client

    async def tracking_get_open_findings(sess: Any, full_name: str, owner_id: str | None = None) -> AdminOpenFindings:
        passed_owner_ids.append(owner_id)
        return AdminOpenFindings(P0=0, P1=0, P2=0, P3=0)

    async def tracking_get_last_run_at(sess: Any, full_name: str, owner_id: str | None = None) -> Any:
        passed_owner_ids.append(owner_id)
        return None

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
        patch.object(GitHubAppClient, "from_credentials", mock_from_credentials),
        patch.object(admin_module, "_get_open_findings_by_severity", tracking_get_open_findings),
        patch.object(admin_module, "_get_last_run_at", tracking_get_last_run_at),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces/2002/repos?hide_empty_prs=false")
        assert resp.status_code == 200

        assert "owner-b" in passed_owner_ids


def test_owner_id_filter_set_includes_legacy_default() -> None:
    """AR-014: _owner_id_filter_set includes legacy 'default' when owner is legacy_default_alias."""
    from app.api.v1.admin import _owner_id_filter_set

    class LegacyDefaultRegistry(FakeOwnerRegistry):
        def legacy_default_alias(self) -> str | None:
            return "owner-a"

    registry = LegacyDefaultRegistry(
        owners={
            "owner-a": FakeOwnerContext("owner-a", app_id=11111),
        }
    )

    with patch("app.api.v1.admin.get_owner_registry", return_value=registry):
        owner_ids = _owner_id_filter_set("owner-a")
        assert owner_ids == {"owner-a", "default"}

        owner_ids_other = _owner_id_filter_set("owner-b")
        assert owner_ids_other == {"owner-b"}


def test_owner_id_filter_set_no_legacy_alias() -> None:
    """AR-014: _owner_id_filter_set returns only owner_id when no legacy_default_alias."""
    from app.api.v1.admin import _owner_id_filter_set

    class NoLegacyAliasRegistry(FakeOwnerRegistry):
        def legacy_default_alias(self) -> str | None:
            return None

    registry = NoLegacyAliasRegistry(
        owners={
            "owner-a": FakeOwnerContext("owner-a", app_id=11111),
        }
    )

    with patch("app.api.v1.admin.get_owner_registry", return_value=registry):
        owner_ids = _owner_id_filter_set("owner-a")
        assert owner_ids == {"owner-a"}


def test_repo_detail_finding_id_resolves_offset_in_one_github_call() -> None:
    """AR-49-007: locating a finding uses one GitHub PR list and a DB rank, not page scans."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()
    registry = FakeOwnerRegistry()
    finding_id = uuid4()

    original_execute = session.execute

    async def execute_with_rank(stmt, *args, **kwargs):  # noqa: ANN001
        sql = session._compiled(stmt).lower()
        finding_token = str(finding_id).replace("-", "")
        if "row_number" in sql and (str(finding_id) in sql or finding_token in sql):
            return FakeResult(scalar=51)
        if "count(" in sql:
            return FakeResult(scalar=0)
        result = await original_execute(stmt, *args, **kwargs)
        if not hasattr(result, "all"):
            result.all = lambda: []  # type: ignore[method-assign]
        return result

    session.execute = execute_with_rank  # type: ignore[method-assign]

    from app.adapters.github import GitHubAppClient

    list_open_pulls = AsyncMock(return_value=[{"number": 1, "title": "t", "head": {"sha": "abc1234"}}])

    @classmethod
    def from_credentials(cls, credentials, owner_id="default", installation_id=None, **kwargs):
        mock_client = AsyncMock()
        mock_client.list_open_pulls = list_open_pulls
        mock_client.list_open_pulls_page = AsyncMock(side_effect=AssertionError("unpaged detail fetched one page"))
        return mock_client

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch.object(GitHubAppClient, "from_credentials", from_credentials),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get(f"/api/v1/admin/repos/acme/repo?finding_id={finding_id}&limit=50")
        assert resp.status_code == 200
        body = resp.json()
        assert body["offset"] == 50
        assert body["open_prs_count"] == 1
        assert body["open_prs_has_next"] is False
        list_open_pulls.assert_awaited_once_with("acme", "repo")


def test_space_repos_probes_only_the_requested_page() -> None:
    """Overview asks whether each repo on this page has an open PR, and never lists pulls."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()
    installations, inst_map = _make_installations([(1001, "acme-corp", "Organization", "default")])
    registry = FakeOwnerRegistry()

    from app.adapters.github import GitHubAppClient, GitHubError
    from app.api.v1 import admin as admin_module
    from app.api.v1.admin_schemas import AdminOpenFindings

    page = [
        {"full_name": "acme/with-prs"},
        {"full_name": "acme/empty"},
        {"full_name": "acme/unknown"},
    ]
    listed = AsyncMock(return_value=(page, True, 1000))

    async def presence(owner: str, repo: str) -> bool:
        if repo == "empty":
            return False
        if repo == "unknown":
            raise GitHubError("down", status_code=502)
        return True

    probed = AsyncMock(side_effect=presence)

    @classmethod
    def from_credentials(cls, credentials, owner_id="default", installation_id=None, **kwargs):
        mock_client = AsyncMock()
        mock_client.list_installation_repos_page = listed
        mock_client.has_open_pull = probed
        mock_client.list_open_pulls = AsyncMock(side_effect=AssertionError("overview listed pulls"))
        return mock_client

    async def findings(sess: Any, full_name: str, owner_id: str | None = None) -> AdminOpenFindings:
        return AdminOpenFindings()

    async def last_run(sess: Any, full_name: str, owner_id: str | None = None) -> Any:
        return None

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
        patch.object(GitHubAppClient, "from_credentials", from_credentials),
        patch.object(admin_module, "_get_open_findings_by_severity", findings),
        patch.object(admin_module, "_get_last_run_at", last_run),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces/1001/repos?limit=50&offset=50")
        assert resp.status_code == 200
        body = resp.json()
        by_name = {item["full_name"]: item for item in body["items"]}
        assert set(by_name) == {"acme/with-prs", "acme/unknown"}
        assert by_name["acme/with-prs"]["open_pr_count"] is None
        assert by_name["acme/with-prs"]["has_open_prs"] is True
        assert by_name["acme/unknown"]["open_pr_count"] is None
        assert by_name["acme/unknown"]["has_open_prs"] is None
        assert body["has_next"] is True
        assert body["total_count"] == 1000
        assert body["offset"] == 50
        listed.assert_awaited_once_with(1001, page=2, per_page=50)
        assert probed.await_count == 3


def test_space_repos_without_limit_returns_the_whole_installation() -> None:
    """Omitting pagination returns every repository, including those past the first 50."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()
    installations, inst_map = _make_installations([(1001, "acme-corp", "Organization", "default")])
    registry = FakeOwnerRegistry()

    from app.adapters.github import GitHubAppClient
    from app.api.v1 import admin as admin_module
    from app.api.v1.admin_schemas import AdminOpenFindings

    repos = [{"full_name": f"acme/repo-{index}"} for index in range(51)]
    listed = AsyncMock(return_value=repos)

    @classmethod
    def from_credentials(cls, credentials, owner_id="default", installation_id=None, **kwargs):
        mock_client = AsyncMock()
        mock_client.list_installation_repos = listed
        mock_client.list_open_pulls = AsyncMock(return_value=[{"number": 7}])
        mock_client.list_installation_repos_page = AsyncMock(
            side_effect=AssertionError("unpaged request fetched one page")
        )
        mock_client.has_open_pull = AsyncMock(side_effect=AssertionError("unpaged request only probed presence"))
        return mock_client

    async def findings(sess: Any, full_name: str, owner_id: str | None = None) -> AdminOpenFindings:
        return AdminOpenFindings()

    async def last_run(sess: Any, full_name: str, owner_id: str | None = None) -> Any:
        return None

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch("app.api.v1.admin._enumerate_all_installations", AsyncMock(return_value=(installations, inst_map))),
        patch.object(GitHubAppClient, "from_credentials", from_credentials),
        patch.object(admin_module, "_get_open_findings_by_severity", findings),
        patch.object(admin_module, "_get_last_run_at", last_run),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/spaces/1001/repos")
        assert resp.status_code == 200
        body = resp.json()
        names = [item["full_name"] for item in body["items"]]
        assert names == [f"acme/repo-{index}" for index in range(51)]
        assert body["has_next"] is False
        assert body["total_count"] == 51
        assert body["items"][0]["open_pr_count"] == 1
        assert body["items"][0]["has_open_prs"] is True
        listed.assert_awaited_once_with(1001)


@pytest.mark.parametrize("query", ["", "&pr_limit=50"])
@pytest.mark.parametrize(
    "metadata",
    [
        pytest.param({"head": None}, id="null-head"),
        pytest.param({"head": {"sha": 123}}, id="invalid-sha"),
        pytest.param({"title": 123}, id="invalid-title"),
    ],
)
def test_pat_repo_detail_returns_bad_gateway_for_malformed_pull_metadata(metadata: dict, query: str) -> None:
    settings = _settings()
    pat = OwnerContext("default", True, GitHubCredentials(kind="pat", token="test-pat"), AppConfig())
    registry = FakeOwnerRegistry({pat.id: pat})
    session = FakeSession()
    github_response = httpx.Response(200, json=[{"number": 42, **metadata}])

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch.object(admin_api, "get_settings", return_value=settings),
        patch.object(admin_api, "get_owner_registry", return_value=registry),
        patch.object(admin_api.GitHubAppClient, "_request", AsyncMock(return_value=github_response)) as request,
    ):
        client = _client(session, FakeRedis(), settings)
        _login_as_root(client)
        query_result = SimpleNamespace(all=lambda: [], scalar_one=lambda: 0, scalars=lambda: SimpleNamespace(all=list))
        with patch.object(session, "execute", AsyncMock(return_value=query_result)):
            response = client.get(f"/api/v1/admin/repos/acme/repo?pat_owner_id=default{query}")

    request.assert_awaited_once()
    assert request.call_args.args[1].endswith("/repos/acme/repo/pulls")
    assert response.status_code == 502
    assert response.json() == {"detail": "github api error"}


def test_repo_detail_lists_one_pull_page() -> None:
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()
    registry = FakeOwnerRegistry()
    original_execute = session.execute

    async def execute(stmt, *args, **kwargs):  # noqa: ANN001
        sql = session._compiled(stmt).lower()
        if "count(" in sql:
            return FakeResult(scalar=0)
        result = await original_execute(stmt, *args, **kwargs)
        if not hasattr(result, "all"):
            result.all = lambda: []  # type: ignore[method-assign]
        return result

    session.execute = execute  # type: ignore[method-assign]

    from app.adapters.github import GitHubAppClient

    page = AsyncMock(return_value=([{"number": 8, "title": "Later", "head": {"sha": "abcdef0"}}], True))

    @classmethod
    def from_credentials(cls, credentials, owner_id="default", installation_id=None, **kwargs):
        mock_client = AsyncMock()
        mock_client.list_open_pulls_page = page
        mock_client.list_open_pulls = AsyncMock(side_effect=AssertionError("detail listed every pull"))
        return mock_client

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch.object(GitHubAppClient, "from_credentials", from_credentials),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/repos/acme/repo?pr_limit=50&pr_offset=50")
        assert resp.status_code == 200
        body = resp.json()
        assert body["pr_offset"] == 50
        assert body["pr_limit"] == 50
        assert body["open_prs_count"] is None
        assert body["open_prs_has_next"] is True
        assert [item["number"] for item in body["open_prs"]] == [8]
        page.assert_awaited_once_with("acme", "repo", page=2, per_page=50)


def test_repo_detail_without_pr_limit_returns_every_pull() -> None:
    """Omitting PR pagination returns every open pull, including those past the first 50."""
    session = FakeSession()
    redis = FakeRedis()
    settings = _settings()
    registry = FakeOwnerRegistry()
    original_execute = session.execute

    async def execute(stmt, *args, **kwargs):  # noqa: ANN001
        sql = session._compiled(stmt).lower()
        if "count(" in sql:
            return FakeResult(scalar=0)
        result = await original_execute(stmt, *args, **kwargs)
        if not hasattr(result, "all"):
            result.all = lambda: []  # type: ignore[method-assign]
        return result

    session.execute = execute  # type: ignore[method-assign]

    from app.adapters.github import GitHubAppClient

    pulls = [{"number": index + 1, "title": f"Pull {index + 1}", "head": {"sha": "abcdef0"}} for index in range(51)]
    listed = AsyncMock(return_value=pulls)

    @classmethod
    def from_credentials(cls, credentials, owner_id="default", installation_id=None, **kwargs):
        mock_client = AsyncMock()
        mock_client.list_open_pulls = listed
        mock_client.list_open_pulls_page = AsyncMock(side_effect=AssertionError("unpaged detail fetched one page"))
        return mock_client

    with (
        patch("app.api.admin_auth.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_settings", return_value=settings),
        patch("app.api.v1.admin.get_owner_registry", return_value=registry),
        patch.object(GitHubAppClient, "from_credentials", from_credentials),
    ):
        client = _client(session, redis, settings)
        _login_as_root(client)
        resp = client.get("/api/v1/admin/repos/acme/repo")
        assert resp.status_code == 200
        body = resp.json()
        assert [item["number"] for item in body["open_prs"]] == list(range(1, 52))
        assert body["open_prs_count"] == 51
        assert body["open_prs_has_next"] is False
        assert body["pr_offset"] == 0
        listed.assert_awaited_once_with("acme", "repo")

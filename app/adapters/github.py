"""GitHub REST adapter (App installation token or fine-grained PAT)."""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from app.config import Settings, get_settings
from app.services.visibility import Visibility, repository_visibility

if TYPE_CHECKING:
    from app.owners.context import GitHubCredentials

logger = logging.getLogger(__name__)

API = "https://api.github.com"
MARKER = "<!-- open-pr-review -->"

# Module-level caches keyed by (app_id, installation_id) for multi-owner support
_INSTALLATION_TOKEN_CACHE: dict[tuple[int, int], tuple[str, float]] = {}  # (token, expires_at)
# (app_id, full_name) -> (installation_id, cached_at)
_INSTALLATION_ID_CACHE: dict[tuple[int, str], tuple[int, float]] = {}
_COMMENT_AUTHOR_LOGINS: dict[str, str] = {}

# Installation ID cache TTL in seconds (1 hour)
_INSTALLATION_ID_CACHE_TTL = 3600


def _clear_caches() -> None:
    """Clear all module-level caches (for testing)."""
    _INSTALLATION_TOKEN_CACHE.clear()
    _INSTALLATION_ID_CACHE.clear()
    _COMMENT_AUTHOR_LOGINS.clear()


def _comment_url(response: httpx.Response) -> str | None:
    try:
        url = response.json().get("html_url")
    except Exception:
        return None
    return str(url) if url else None


class GitHubError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _open_pulls_batch(response: httpx.Response, owner: str, repo: str) -> list[dict[str, Any]]:
    try:
        batch = response.json()
    except ValueError:
        raise GitHubError(f"GET pulls -> invalid JSON body for {owner}/{repo}") from None
    if not isinstance(batch, list) or any(
        not isinstance(pull, dict) or type(pull.get("number")) is not int or pull["number"] < 1 for pull in batch
    ):
        raise GitHubError(f"GET pulls -> unexpected body for {owner}/{repo}")
    for pull in batch:
        head = pull.get("head", {})
        title = pull.get("title")
        if not isinstance(head, dict):
            raise GitHubError(f"GET pulls -> invalid head for {owner}/{repo}")
        sha = head.get("sha")
        if (sha is not None and not isinstance(sha, str)) or (title is not None and not isinstance(title, str)):
            raise GitHubError(f"GET pulls -> invalid pull metadata for {owner}/{repo}")
    return batch


@dataclass
class PullRequestInfo:
    number: int
    title: str
    body: str
    html_url: str
    author: str
    assignee: str | None
    state: str
    draft: bool
    is_fork: bool
    base_sha: str
    head_sha: str
    head_ref: str
    base_ref: str
    owner: str
    repo: str
    full_name: str
    commits_count: int = 0
    additions: int = 0
    deletions: int = 0
    changed_files: int = 0
    labels: tuple[str, ...] = ()
    visibility: Visibility | None = None


@dataclass
class ChangedFile:
    path: str
    status: str
    patch: str
    additions: int
    deletions: int


@dataclass
class GitHubAppClient:
    """GitHub API client supporting both App and PAT authentication.

    Can be constructed in two ways:
    1. Legacy: GitHubAppClient() or GitHubAppClient(settings) - uses global settings
    2. Owner context: GitHubAppClient.from_credentials(credentials, owner_id) - uses owner credentials

    The module-level caches are keyed by (app_id, installation_id) to support multi-owner.
    """

    settings: Settings | None = field(default=None)
    previous_comment_authors: tuple[str, ...] = ()
    owner_id: str = "default"

    # Per-owner credentials (if provided, override settings)
    _credentials: GitHubCredentials | None = field(default=None, repr=False)

    # Instance-level cache for backward compatibility
    _token: str | None = field(default=None, repr=False)
    _token_expires: float = field(default=0.0, repr=False)
    _installation_id: int = field(default=0, repr=False)

    def __post_init__(self) -> None:
        # Legacy mode: load settings if not provided and no credentials
        if self.settings is None and self._credentials is None:
            self.settings = get_settings()

    @classmethod
    def from_credentials(
        cls,
        credentials: GitHubCredentials,
        owner_id: str = "default",
        previous_comment_authors: tuple[str, ...] = (),
        installation_id: int | None = None,
    ) -> GitHubAppClient:
        """Create a client from owner credentials.

        Does NOT read global settings - uses only the credential values.

        Args:
            installation_id: Override the credentials' installation_id. Use this when
                you need to target a specific installation that differs from the
                owner's configured installation.
        """
        return cls(
            settings=None,  # Owner clients don't use settings
            previous_comment_authors=previous_comment_authors,
            owner_id=owner_id,
            _credentials=credentials,
            _installation_id=installation_id if installation_id is not None else credentials.installation_id,
        )

    def _personal_token(self) -> str:
        if self._credentials is not None:
            if self._credentials.kind == "pat":
                return self._credentials.token or ""
            return ""
        if self.settings is None:
            return ""
        return (self.settings.github_token or "").strip()

    def _app_id(self) -> int:
        if self._credentials is not None:
            return self._credentials.app_id or 0
        if self.settings is None:
            return 0
        return self.settings.github_app_id

    def _private_key_pem(self) -> str:
        if self._credentials is not None:
            return self._credentials.private_key_pem or ""
        if self.settings is None:
            return ""
        return self.settings.github_private_key_pem()

    def _jwt(self) -> str:
        now = int(time.time())
        payload = {"iat": now - 60, "exp": now + 540, "iss": str(self._app_id())}
        try:
            key = load_pem_private_key(self._private_key_pem().encode(), password=None)
            if not isinstance(key, RSAPrivateKey):
                raise ValueError("Expected an RSA private key")
            return jwt.encode(payload, key, algorithm="RS256")
        except (jwt.InvalidKeyError, TypeError, ValueError, UnsupportedAlgorithm):
            raise GitHubError("Invalid GitHub App private key") from None

    async def _request(
        self,
        method: str,
        url: str,
        *,
        token: str | None = None,
        json: dict | None = None,
        params: dict | None = None,
        accept: str = "application/vnd.github+json",
        _evict_on_401: bool = False,
    ) -> httpx.Response:
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "open-pr-review",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.request(method, url, headers=headers, json=json, params=params)
        except (httpx.TransportError, httpx.DecodingError) as exc:
            # Message has no headers/body: never leaks the token.
            raise GitHubError(f"{method} {url} -> transport error: {type(exc).__name__}") from None
        if response.status_code >= 400:
            # On 401, evict the token that was used (if requested)
            if response.status_code == 401 and _evict_on_401 and token:
                app_id = self._app_id()
                if self._installation_id:
                    _INSTALLATION_TOKEN_CACHE.pop((app_id, self._installation_id), None)
                self._token = None
                self._token_expires = 0.0
            raise GitHubError(
                f"{method} {url} -> {response.status_code}: {response.text[:500]}", status_code=response.status_code
            )
        return response

    async def resolve_installation_id(self, owner: str, repo: str) -> int:
        if self._installation_id:
            return self._installation_id

        # Check if credentials specify a fixed installation_id
        if self._credentials is not None and self._credentials.installation_id:
            self._installation_id = self._credentials.installation_id
            return self._installation_id

        # Check legacy settings ONLY when not using owner credentials.
        # Owner clients with installation_id=0 must always look up their own installation,
        # never inherit the global setting (which belongs to the legacy/default owner).
        if self._credentials is None and self.settings:
            configured = self.settings.github_installation_id
            if configured:
                self._installation_id = configured
                return configured

        # Check module-level cache by (app_id, full_name) with TTL
        app_id = self._app_id()
        full_name = f"{owner}/{repo}"
        cache_key = (app_id, full_name)
        if cache_key in _INSTALLATION_ID_CACHE:
            installation_id, cached_at = _INSTALLATION_ID_CACHE[cache_key]
            if time.time() < cached_at + _INSTALLATION_ID_CACHE_TTL:
                self._installation_id = installation_id
                return self._installation_id
            # TTL expired, remove from cache
            _INSTALLATION_ID_CACHE.pop(cache_key, None)

        # Fetch from GitHub API
        # Note: Don't retry on 404 - there's nothing to evict when the installation doesn't exist
        response = await self._request(
            "GET",
            f"{API}/repos/{owner}/{repo}/installation",
            token=self._jwt(),
        )
        installation_id = int(response.json()["id"])
        self._installation_id = installation_id
        _INSTALLATION_ID_CACHE[cache_key] = (installation_id, time.time())
        return self._installation_id

    async def installation_token(self, owner: str, repo: str) -> str:
        pat = self._personal_token()
        if pat:
            return pat

        app_id = self._app_id()
        private_key = self._private_key_pem()
        if not app_id or not private_key.strip():
            raise GitHubError("GitHub credentials missing: set GITHUB_TOKEN (PAT) or GitHub App id + private key")

        installation_id = await self.resolve_installation_id(owner, repo)
        cache_key = (app_id, installation_id)

        # Check module-level cache first
        if cache_key in _INSTALLATION_TOKEN_CACHE:
            token, expires_at = _INSTALLATION_TOKEN_CACHE[cache_key]
            if time.time() < expires_at - 60:
                return token

        # Check instance cache for backward compatibility
        if self._token and time.time() < self._token_expires - 60:
            return self._token

        response = await self._request(
            "POST",
            f"{API}/app/installations/{installation_id}/access_tokens",
            token=self._jwt(),
        )
        data = response.json()
        token = data["token"]
        expires_at = time.time() + 3500

        # Store in both caches
        _INSTALLATION_TOKEN_CACHE[cache_key] = (token, expires_at)
        self._token = token
        self._token_expires = expires_at

        return token

    async def get_pull_request(self, owner: str, repo: str, number: int) -> PullRequestInfo:
        token = await self.installation_token(owner, repo)
        data = (
            await self._request("GET", f"{API}/repos/{owner}/{repo}/pulls/{number}", token=token, _evict_on_401=True)
        ).json()
        head_repo = data.get("head", {}).get("repo") or {}
        base_repo = data.get("base", {}).get("repo") or {}
        is_fork = bool(head_repo.get("fork")) or head_repo.get("full_name") != base_repo.get("full_name")
        assignee = None
        if data.get("assignee"):
            assignee = data["assignee"].get("login")
        elif data.get("assignees"):
            assignee = data["assignees"][0].get("login")
        return PullRequestInfo(
            number=data["number"],
            title=data.get("title") or "",
            body=data.get("body") or "",
            html_url=data.get("html_url") or "",
            author=(data.get("user") or {}).get("login") or "",
            assignee=assignee,
            state=data.get("state") or "open",
            draft=bool(data.get("draft")),
            is_fork=is_fork,
            base_sha=data.get("base", {}).get("sha") or "",
            head_sha=data.get("head", {}).get("sha") or "",
            head_ref=data.get("head", {}).get("ref") or "",
            base_ref=data.get("base", {}).get("ref") or "",
            owner=owner,
            repo=repo,
            full_name=f"{owner}/{repo}",
            commits_count=int(data.get("commits") or 0),
            additions=int(data.get("additions") or 0),
            deletions=int(data.get("deletions") or 0),
            changed_files=int(data.get("changed_files") or 0),
            labels=tuple(str(item.get("name") or "") for item in data.get("labels") or []),
            visibility=repository_visibility(base_repo),
        )

    async def list_files(self, owner: str, repo: str, number: int) -> list[ChangedFile]:
        token = await self.installation_token(owner, repo)
        files: list[ChangedFile] = []
        page = 1
        while True:
            response = await self._request(
                "GET",
                f"{API}/repos/{owner}/{repo}/pulls/{number}/files",
                token=token,
                params={"per_page": 100, "page": page},
                _evict_on_401=True,
            )
            batch = response.json()
            if not batch:
                break
            for item in batch:
                files.append(
                    ChangedFile(
                        path=item.get("filename") or "",
                        status=item.get("status") or "modified",
                        patch=item.get("patch") or "",
                        additions=int(item.get("additions") or 0),
                        deletions=int(item.get("deletions") or 0),
                    )
                )
            if len(batch) < 100:
                break
            page += 1
        return files

    async def list_pull_commit_messages(self, owner: str, repo: str, number: int) -> list[str]:
        token = await self.installation_token(owner, repo)
        messages: list[str] = []
        page = 1
        while page <= 3 and len(messages) < 250:
            response = await self._request(
                "GET",
                f"{API}/repos/{owner}/{repo}/pulls/{number}/commits",
                token=token,
                params={"per_page": 100, "page": page},
                _evict_on_401=True,
            )
            batch = response.json()
            messages.extend(
                str((item.get("commit") or {}).get("message") or "") for item in batch[: 250 - len(messages)]
            )
            if len(batch) < 100 or len(messages) >= 250:
                break
            page += 1
        return messages

    async def get_default_pr_template(self, owner: str, repo: str, base_ref: str) -> str | None:
        token = await self.installation_token(owner, repo)
        for directory in (".github/", "", "docs/"):
            for filename in ("pull_request_template.md", "PULL_REQUEST_TEMPLATE.md"):
                path = directory + filename
                try:
                    response = await self._request(
                        "GET",
                        f"{API}/repos/{owner}/{repo}/contents/{path}",
                        token=token,
                        params={"ref": base_ref},
                        _evict_on_401=True,
                    )
                except GitHubError as exc:
                    if exc.status_code == 404:
                        continue
                    raise
                data = response.json()
                if data.get("encoding") == "base64":
                    return base64.b64decode(data.get("content") or "").decode("utf-8")
        return None

    async def get_matching_pr_template(self, owner: str, repo: str, base_ref: str, body: str) -> str | None:
        normalized_body = body.replace("\r\n", "\n").strip()
        default = await self.get_default_pr_template(owner, repo, base_ref)
        if default is not None and default.replace("\r\n", "\n").strip() == normalized_body:
            return default
        token = await self.installation_token(owner, repo)
        for directory in (".github/PULL_REQUEST_TEMPLATE", ".github/pull_request_template"):
            try:
                response = await self._request(
                    "GET",
                    f"{API}/repos/{owner}/{repo}/contents/{directory}",
                    token=token,
                    params={"ref": base_ref},
                    _evict_on_401=True,
                )
            except GitHubError as exc:
                if exc.status_code == 404:
                    continue
                raise
            entries = response.json()
            if not isinstance(entries, list):
                continue
            for entry in entries[:30]:
                if entry.get("type") != "file" or not str(entry.get("name") or "").lower().endswith(".md"):
                    continue
                file_response = await self._request(
                    "GET",
                    f"{API}/repos/{owner}/{repo}/contents/{entry['path']}",
                    token=token,
                    params={"ref": base_ref},
                    _evict_on_401=True,
                )
                data = file_response.json()
                if data.get("encoding") != "base64":
                    continue
                template = base64.b64decode(data.get("content") or "").decode("utf-8")
                if template.replace("\r\n", "\n").strip() == normalized_body:
                    return template
        return None

    async def update_pull_request_body(self, owner: str, repo: str, number: int, body: str) -> None:
        token = await self.installation_token(owner, repo)
        await self._request(
            "PATCH", f"{API}/repos/{owner}/{repo}/pulls/{number}", token=token, json={"body": body}, _evict_on_401=True
        )

    async def update_pull_request_title(self, owner: str, repo: str, number: int, title: str) -> None:
        token = await self.installation_token(owner, repo)
        await self._request(
            "PATCH",
            f"{API}/repos/{owner}/{repo}/pulls/{number}",
            token=token,
            json={"title": title},
            _evict_on_401=True,
        )

    async def collaborator_permission(self, owner: str, repo: str, username: str) -> str:
        token = await self.installation_token(owner, repo)
        try:
            response = await self._request(
                "GET",
                f"{API}/repos/{owner}/{repo}/collaborators/{username}/permission",
                token=token,
                _evict_on_401=True,
            )
        except GitHubError:
            return "none"
        return (response.json().get("permission") or "none").lower()

    async def comment_author_login(self, token: str) -> str:
        personal = bool(self._personal_token())
        app_id = self._app_id()

        # Cache key includes owner_id to support per-owner author identification
        if personal:
            cache_key = f"pat:{hashlib.sha256(token.encode()).hexdigest()}"
        else:
            cache_key = f"app:{app_id}:{self.owner_id}"

        if cached := _COMMENT_AUTHOR_LOGINS.get(cache_key):
            return cached
        if personal:
            data = (await self._request("GET", f"{API}/user", token=token)).json()
            login = str(data.get("login") or "")
        else:
            data = (await self._request("GET", f"{API}/app", token=self._jwt())).json()
            slug = str(data.get("slug") or "")
            login = f"{slug}[bot]" if slug else ""
        if not login:
            raise GitHubError("Could not identify GitHub comment author")
        _COMMENT_AUTHOR_LOGINS[cache_key] = login
        return login

    async def upsert_sticky_comment(
        self,
        owner: str,
        repo: str,
        number: int,
        body: str,
        *,
        marker: str = MARKER,
        can_replace: Callable[[str], bool] | None = None,
    ) -> str | None:
        """Create or update the bot's sticky comment and return its URL (None when left unchanged)."""
        token = await self.installation_token(owner, repo)
        try:
            author_login = (await self.comment_author_login(token)).casefold()
        except Exception as exc:
            logger.warning("Could not verify sticky comment author; using marker lookup: %s", exc)
            author_login = None
        trusted_logins = {login.casefold() for login in self.previous_comment_authors if login.strip()}
        if author_login is not None:
            trusted_logins.add(author_login)
        page = 1
        comment_id: int | None = None
        while True:
            response = await self._request(
                "GET",
                f"{API}/repos/{owner}/{repo}/issues/{number}/comments",
                token=token,
                params={"per_page": 100, "page": page},
                _evict_on_401=True,
            )
            batch = response.json()
            if not batch:
                break
            for comment in batch:
                comment_login = str((comment.get("user") or {}).get("login") or "").casefold()
                if author_login is not None and comment_login not in trusted_logins:
                    continue
                if marker in (comment.get("body") or ""):
                    if can_replace is not None and not can_replace(comment.get("body") or ""):
                        logger.info("Sticky comment was edited; leaving it unchanged")
                        return None
                    comment_id = int(comment["id"])
                    break
            if comment_id or len(batch) < 100:
                break
            page += 1
        payload = {"body": body}
        if comment_id:
            response = await self._request(
                "PATCH",
                f"{API}/repos/{owner}/{repo}/issues/comments/{comment_id}",
                token=token,
                json=payload,
                _evict_on_401=True,
            )
            return _comment_url(response)
        response = await self._request(
            "POST",
            f"{API}/repos/{owner}/{repo}/issues/{number}/comments",
            token=token,
            json=payload,
            _evict_on_401=True,
        )
        return _comment_url(response)

    async def create_check_run(self, owner: str, repo: str, payload: dict[str, Any]) -> int:
        token = await self.installation_token(owner, repo)
        response = await self._request(
            "POST", f"{API}/repos/{owner}/{repo}/check-runs", token=token, json=payload, _evict_on_401=True
        )
        return int(response.json()["id"])

    async def update_check_run(self, owner: str, repo: str, check_run_id: int, payload: dict[str, Any]) -> None:
        token = await self.installation_token(owner, repo)
        await self._request(
            "PATCH",
            f"{API}/repos/{owner}/{repo}/check-runs/{check_run_id}",
            token=token,
            json=payload,
            _evict_on_401=True,
        )

    async def create_commit_status(self, owner: str, repo: str, sha: str, payload: dict[str, Any]) -> None:
        token = await self.installation_token(owner, repo)
        await self._request(
            "POST", f"{API}/repos/{owner}/{repo}/statuses/{sha}", token=token, json=payload, _evict_on_401=True
        )

    async def add_issue_reaction(self, owner: str, repo: str, number: int, content: str) -> int:
        token = await self.installation_token(owner, repo)
        response = await self._request(
            "POST",
            f"{API}/repos/{owner}/{repo}/issues/{number}/reactions",
            token=token,
            json={"content": content},
            _evict_on_401=True,
        )
        return int(response.json()["id"])

    async def delete_issue_comment(self, owner: str, repo: str, comment_id: int) -> None:
        token = await self.installation_token(owner, repo)
        await self._request(
            "DELETE",
            f"{API}/repos/{owner}/{repo}/issues/comments/{comment_id}",
            token=token,
            _evict_on_401=True,
        )

    async def delete_issue_reaction(self, owner: str, repo: str, number: int, reaction_id: int) -> None:
        token = await self.installation_token(owner, repo)
        await self._request(
            "DELETE",
            f"{API}/repos/{owner}/{repo}/issues/{number}/reactions/{reaction_id}",
            token=token,
            _evict_on_401=True,
        )

    async def list_open_pulls(self, owner: str, repo: str) -> list[dict[str, Any]]:
        token = await self.installation_token(owner, repo)
        pulls: list[dict[str, Any]] = []
        page = 1
        while True:
            response = await self._request(
                "GET",
                f"{API}/repos/{owner}/{repo}/pulls",
                token=token,
                params={"state": "open", "per_page": 100, "page": page},
                _evict_on_401=True,
            )
            batch = _open_pulls_batch(response, owner, repo)
            pulls.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return pulls

    async def list_open_pulls_page(
        self, owner: str, repo: str, *, page: int, per_page: int
    ) -> tuple[list[dict[str, Any]], bool]:
        """One page of open pull requests and whether GitHub linked a next page."""
        token = await self.installation_token(owner, repo)
        response = await self._request(
            "GET",
            f"{API}/repos/{owner}/{repo}/pulls",
            token=token,
            params={"state": "open", "per_page": per_page, "page": page},
            _evict_on_401=True,
        )
        batch = _open_pulls_batch(response, owner, repo)
        link = response.headers.get("link") or ""
        return batch, 'rel="next"' in link

    async def has_open_pull(self, owner: str, repo: str) -> bool:
        """True when the repository has at least one open pull request. One REST call."""
        token = await self.installation_token(owner, repo)
        response = await self._request(
            "GET",
            f"{API}/repos/{owner}/{repo}/pulls",
            token=token,
            params={"state": "open", "per_page": 1, "page": 1},
            _evict_on_401=True,
        )
        return bool(_open_pulls_batch(response, owner, repo))

    async def list_app_installations(self) -> list[dict[str, Any]]:
        """List all installations accessible to the authenticated GitHub App.

        Returns a list of installation objects with account info (login, type).
        Requires App authentication (not PAT).
        """
        if self._personal_token():
            raise GitHubError("list_app_installations requires GitHub App authentication, not PAT")
        installations: list[dict[str, Any]] = []
        page = 1
        while True:
            response = await self._request(
                "GET",
                f"{API}/app/installations",
                token=self._jwt(),
                params={"per_page": 100, "page": page},
            )
            try:
                batch = response.json()
            except ValueError:
                raise GitHubError("GET app/installations -> invalid JSON body") from None
            if not isinstance(batch, list):
                raise GitHubError("GET app/installations -> expected a list")
            for installation in batch:
                if not isinstance(installation, dict):
                    raise GitHubError("GET app/installations -> invalid installation")
                installation_id = installation.get("id")
                if type(installation_id) is not int or installation_id < 1:
                    raise GitHubError("GET app/installations -> invalid installation ID")
                account = installation.get("account")
                if account is not None and (
                    not isinstance(account, dict)
                    or any(
                        account.get(field) is not None and not isinstance(account[field], str)
                        for field in ("login", "type")
                    )
                ):
                    raise GitHubError("GET app/installations -> invalid installation account")
            installations.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return installations

    async def _installation_access_token(self, installation_id: int) -> str:
        app_id = self._app_id()
        private_key = self._private_key_pem()
        if not app_id or not private_key.strip():
            raise GitHubError("list_installation_repos requires GitHub App authentication")

        cache_key = (app_id, installation_id)
        if cache_key in _INSTALLATION_TOKEN_CACHE:
            token, expires_at = _INSTALLATION_TOKEN_CACHE[cache_key]
            if time.time() < expires_at - 60:
                return token

        response = await self._request(
            "POST",
            f"{API}/app/installations/{installation_id}/access_tokens",
            token=self._jwt(),
        )
        data = response.json()
        token = data["token"]
        _INSTALLATION_TOKEN_CACHE[cache_key] = (token, time.time() + 3500)
        return token

    async def list_pat_repos_page(self, *, page: int, per_page: int) -> tuple[list[dict[str, Any]], bool, None]:
        """List one page of repositories accessible to this personal token."""
        token = self._personal_token()
        if not token:
            raise GitHubError("list_pat_repos_page requires personal token authentication")
        response = await self._request(
            "GET",
            f"{API}/user/repos",
            token=token,
            params={"per_page": per_page, "page": page, "sort": "full_name", "direction": "asc"},
        )
        try:
            repos = response.json()
        except ValueError:
            raise GitHubError("GET user/repos -> invalid JSON body") from None
        if not isinstance(repos, list):
            raise GitHubError("GET user/repos -> unexpected body")
        for repo in repos:
            full_name = repo.get("full_name") if isinstance(repo, dict) else None
            if not isinstance(full_name, str):
                raise GitHubError("GET user/repos -> invalid repository name")
            owner, _, name = full_name.partition("/")
            if any(part in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in (owner, name)):
                raise GitHubError("GET user/repos -> invalid repository name")
        return repos, "next" in response.links, None

    async def list_pat_repos(self) -> list[dict[str, Any]]:
        repos: list[dict[str, Any]] = []
        page = 1
        while True:
            batch, has_next, _ = await self.list_pat_repos_page(page=page, per_page=100)
            repos.extend(batch)
            if not batch or not has_next:
                return repos
            page += 1

    async def list_installation_repos_page(
        self, installation_id: int, *, page: int, per_page: int
    ) -> tuple[list[dict[str, Any]], bool, int | None]:
        """One page of installation repositories, whether another page exists, and total_count."""
        token = await self._installation_access_token(installation_id)
        try:
            response = await self._request(
                "GET",
                f"{API}/installation/repositories",
                token=token,
                params={"per_page": per_page, "page": page},
            )
        except GitHubError as exc:
            if exc.status_code == 401:
                _INSTALLATION_TOKEN_CACHE.pop((self._app_id(), installation_id), None)
            raise
        data = response.json()
        batch = data.get("repositories", [])
        if not isinstance(batch, list):
            raise GitHubError(f"GET installation/repositories -> unexpected body for {installation_id}")
        total = data.get("total_count")
        total_count = total if isinstance(total, int) and not isinstance(total, bool) else None
        link = response.headers.get("link") or ""
        # A full page without a Link header is not another page when total_count
        # already ends on this one (exactly 50 repos, per_page 50).
        if total_count is not None:
            has_next = page * per_page < total_count
        else:
            has_next = 'rel="next"' in link or (not link and len(batch) == per_page)
        return batch, has_next, total_count

    async def list_installation_repos(self, installation_id: int) -> list[dict[str, Any]]:
        """List repositories accessible to a specific installation.

        Returns repository objects with full_name, visibility, etc.
        """
        repos: list[dict[str, Any]] = []
        page = 1
        while True:
            batch, has_next, _total = await self.list_installation_repos_page(installation_id, page=page, per_page=100)
            if not batch:
                break
            repos.extend(batch)
            if not has_next:
                break
            page += 1
        return repos

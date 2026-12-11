"""Short-lived GitHub data cache for the Repositories screen."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.owners.context import GitHubCredentials

logger = logging.getLogger(__name__)

_PREFIX = "admin:repository-cache:v1"
_GLOBAL_GENERATION = f"{_PREFIX}:generation"
_CACHE_TTL = 60
_REPOSITORY_GENERATION_TTL = 600
_CACHE_OPERATION_TIMEOUT = 0.25


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def _repository_generation(repository: str) -> str:
    return f"{_PREFIX}:repository:{_digest(repository.casefold())}"


async def invalidate_repository_cache(redis: Redis, repository: str | None = None) -> None:
    async with asyncio.timeout(_CACHE_OPERATION_TIMEOUT):
        if repository is None:
            await redis.set(_GLOBAL_GENERATION, uuid4().hex)
        else:
            await redis.set(_repository_generation(repository), uuid4().hex, ex=_REPOSITORY_GENERATION_TTL)


async def signal_repository_change(redis: Redis, repository: str | None = None) -> None:
    """Keep webhook and review processing available if Redis rejects a cache update."""
    try:
        await invalidate_repository_cache(redis, repository)
    except (RedisError, TimeoutError):
        logger.warning("Could not invalidate admin repository cache")


class RepositoryCache:
    def __init__(
        self, redis: Redis, credentials: GitHubCredentials, owner_id: str, installation_id: int | None = None
    ) -> None:
        self._redis = redis
        self._scope = _digest(
            (
                owner_id,
                credentials.kind,
                credentials.app_id,
                installation_id if installation_id is not None else credentials.installation_id,
                credentials.token,
                credentials.private_key_pem,
            )
        )

    async def _generation(self, key: str) -> str:
        value = await self._redis.get(key)
        if isinstance(value, bytes):
            return value.decode()
        return value or ""

    async def fetch[T](self, parts: tuple, load: Callable[[], Awaitable[T]], *, repository: str | None = None) -> T:
        repo_key = _repository_generation(repository) if repository is not None else None
        try:
            # Take the generation before loading. A concurrent refresh makes any late write unreachable.
            async with asyncio.timeout(_CACHE_OPERATION_TIMEOUT):
                generation = await self._generation(_GLOBAL_GENERATION)
                repo_generation = await self._generation(repo_key) if repo_key is not None else ""
                key = f"{_PREFIX}:data:{_digest((self._scope, generation, repo_key, repo_generation, parts))}"
                cached = await self._redis.get(key)
        except (RedisError, TimeoutError):
            return await load()
        if cached is not None:
            try:
                return json.loads(cached)
            except ValueError:
                pass

        result = await load()
        try:
            async with asyncio.timeout(_CACHE_OPERATION_TIMEOUT):
                await self._redis.set(key, json.dumps(result, separators=(",", ":")), ex=_CACHE_TTL)
        except (RedisError, TimeoutError):
            logger.warning("Could not write admin repository cache")
        return result

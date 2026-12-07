"""FastAPI entrypoint for the model-API egress proxy (M3)."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.logging_setup import configure_logging
from app.model_proxy import metrics
from app.model_proxy.auth import require_issuer_auth, resolve_job_bearer
from app.model_proxy.providers import build_provider
from app.model_proxy.proxy import (
    BufferedProviderResponse,
    LocalProxyRejection,
    _track_settlement,
    allowlist_check,
    drain_settlements,
    forward_responses,
    read_bounded_body,
)
from app.model_proxy.settings import ProxySettings, validate_settings
from app.model_proxy.tokens import TokenPersistError, TokenStore, open_job_store
from app.model_proxy.upstream_client import close_upstream_clients, lease_app_client, open_upstream_client

logger = logging.getLogger(__name__)

_LOCAL_CHECKPOINT_INTERVAL = 0.05
_ADMISSION_POLL_INTERVAL = 0.01


async def _flush_local_outcomes(store: TokenStore) -> None:
    # Batch best-effort metadata writes without queueing on the admission gate.
    while True:
        await asyncio.sleep(_LOCAL_CHECKPOINT_INTERVAL)
        if not await asyncio.to_thread(store.try_local_checkpoint):
            return


class IssueTokenRequest(BaseModel):
    timeout_seconds: int = Field(ge=1, le=86400)
    owner_id: str = Field(default="", max_length=128)


class IssueTokenResponse(BaseModel):
    job_id: str
    token: str
    expires_in: int
    owner_id: str


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Uvicorn only configures its own loggers; application INFO (banner + outcomes)
    # must be wired before the first startup line or Compose logs stay silent.
    configure_logging(os.environ.get("LOG_LEVEL", "INFO"), os.environ.get("LOG_FORMAT"))
    if not os.environ.get("OPEN_PR_REVIEW_SERVICE"):
        os.environ["OPEN_PR_REVIEW_SERVICE"] = "model-proxy"
    metrics.init_attempt_metrics()
    settings = validate_settings()
    with open_job_store(settings) as store:
        provider = build_provider(settings)
        client = open_upstream_client()
        app.state.settings = settings
        app.state.store = store
        app.state.provider = provider
        app.state.http = client
        app.state.http_lock = asyncio.Lock()
        build = os.environ.get("OPEN_PR_REVIEW_BUILD") or os.environ.get("GIT_COMMIT") or "unknown"
        logger.info(
            "model_proxy starting provider=%s upstream_host=%s max_review=%s build=%s",
            settings.provider,
            settings.upstream_host,
            settings.max_review_timeout_seconds,
            build,
        )
        try:
            yield
        finally:
            try:
                await close_upstream_clients()
            finally:
                await drain_settlements()


app = FastAPI(title="autoreview-bot model-proxy", version="0.1.0", lifespan=lifespan)


def _settings(request: Request) -> ProxySettings:
    return request.app.state.settings


def _store(request: Request) -> TokenStore:
    return request.app.state.store


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/metrics")
def prometheus_metrics() -> Response:
    payload, content_type = metrics.metrics_payload()
    return Response(content=payload, media_type=content_type)


@app.post("/internal/jobs/{job_id}/token", response_model=IssueTokenResponse)
def issue_token(
    job_id: str,
    body: IssueTokenRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> IssueTokenResponse | Response:
    settings = _settings(request)
    try:
        require_issuer_auth(settings, authorization)
    except HTTPException:
        metrics.AUTH_FAIL.labels(kind="issuer").inc()
        metrics.TOKEN_ISSUE.labels(result="auth_fail").inc()
        raise
    try:
        settings.upstream_key_for_owner(body.owner_id)
    except KeyError as exc:
        metrics.TOKEN_ISSUE.labels(result="no_upstream_key").inc()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    try:
        issued = _store(request).issue(
            job_id=job_id,
            timeout_seconds=body.timeout_seconds,
            owner_id=body.owner_id,
        )
    except ValueError as exc:
        metrics.TOKEN_ISSUE.labels(result="invalid").inc()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except TokenPersistError:
        metrics.TOKEN_ISSUE.labels(result="persist_failed").inc()
        return Response(
            status_code=503,
            content='{"error":"persist_failed"}',
            media_type="application/json",
        )
    metrics.TOKEN_ISSUE.labels(result="ok").inc()
    metrics.ACTIVE_JOBS.set(_store(request).active_job_count())
    return IssueTokenResponse(
        job_id=issued.job_id,
        token=issued.token,
        expires_in=issued.expires_in,
        owner_id=issued.owner_id,
    )


@app.get("/internal/jobs/{job_id}/outcome")
def job_outcome(
    job_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    include_attempts: bool = False,
) -> dict[str, str | dict[str, str]]:
    """Trusted per-attempt result for the launcher. Job bearer only; no body."""
    from app.model_proxy.auth import resolve_job_bearer

    try:
        rec = resolve_job_bearer(_store(request), authorization)
    except HTTPException:
        metrics.AUTH_FAIL.labels(kind="job").inc()
        raise
    if rec.job_id != job_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown job")
    result, attempts, request_ids = _store(request).job_results(rec)
    outcome: dict[str, str | dict[str, str]] = {"result": result}
    if include_attempts:
        outcome.update(attempts=attempts, request_ids=request_ids)
        if rec.quota_retry_stopped and rec.quota_stop_request_id:
            outcome["quota_stop_request_id"] = rec.quota_stop_request_id
    return outcome


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def catch_all(full_path: str, request: Request) -> Response:
    """Public surface for review containers: only POST /v1/responses is allowed."""
    deny = allowlist_check(request)
    if deny:
        metrics.ALLOWLIST_DENY.labels(reason=deny).inc()
        metrics.REQUESTS.labels(result="allowlist_deny").inc()
        return Response(status_code=403, content='{"error":"forbidden"}', media_type="application/json")

    settings = _settings(request)
    store = _store(request)
    loop = asyncio.get_running_loop()
    ingress_deadline = loop.time() + settings.upstream_timeout_seconds
    try:
        async with asyncio.timeout_at(ingress_deadline):
            rec = await asyncio.to_thread(resolve_job_bearer, store, request.headers.get("authorization"))
    except TimeoutError:
        metrics.REQUESTS.labels(result="persist_failed").inc()
        return LocalProxyRejection(503, "persist_failed")
    except HTTPException:
        metrics.AUTH_FAIL.labels(kind="job").inc()
        metrics.REQUESTS.labels(result="auth_fail").inc()
        raise

    quota_stop_id = store.quota_stop_id(rec)
    if quota_stop_id is not None:
        # The correlation was saved with the quota decision. A retry does
        # not spend allowance, contact the provider, or change the snapshot.
        return Response(status_code=400, headers={"x-request-id": quota_stop_id} if quota_stop_id else None)

    attempt_id = store.open_attempt(rec)
    ingress_deadline = min(ingress_deadline, loop.time() + max(0.0, rec.expires_at - time.time()))

    def _local_result(result: str) -> None:
        if store.record_result(rec, result, attempt=attempt_id) and store.request_local_checkpoint():
            _track_settlement(asyncio.create_task(_flush_local_outcomes(store)))

    def _storage_timeout() -> LocalProxyRejection:
        result = "persist_failed" if store.still_valid(rec) else "expired"
        metrics.REQUESTS.labels(result=result).inc()
        _local_result(result)
        return LocalProxyRejection(503 if result == "persist_failed" else 401, result)

    cl_raw = request.headers.get("content-length")
    if cl_raw is not None and cl_raw.strip() != "":
        try:
            if int(cl_raw) > settings.max_body_bytes:
                metrics.REQUESTS.labels(result="body_too_large").inc()
                _local_result("body_too_large")
                return Response(
                    status_code=413,
                    content='{"error":"body_too_large"}',
                    media_type="application/json",
                )
        except ValueError:
            pass

    async def _admit() -> str | None:
        while True:
            ready, error = store.prepare_admission(rec)
            if error:
                return error
            if ready:
                break
            await asyncio.sleep(_ADMISSION_POLL_INTERVAL)

        # The reservation bounds executor work. The worker takes the storage lock.
        # If its caller leaves, the reaper owns any successful late admission.
        keep_slot: asyncio.Future[bool] = loop.create_future()
        admission = asyncio.create_task(asyncio.to_thread(store.commit_admission, rec))

        async def _reap_unclaimed() -> None:
            err = await admission
            if err is None and not await keep_slot:
                await asyncio.to_thread(store.end_request, rec, refund_request=True)

        reap = asyncio.create_task(_reap_unclaimed())
        _track_settlement(reap)
        try:
            limit_err = await asyncio.shield(admission)
        except asyncio.CancelledError:
            keep_slot.set_result(False)
            with suppress(asyncio.CancelledError, TimeoutError):
                async with asyncio.timeout_at(ingress_deadline):
                    await asyncio.shield(reap)
            raise
        except BaseException:
            keep_slot.set_result(False)
            raise
        keep_slot.set_result(limit_err is None)
        return limit_err

    try:
        async with asyncio.timeout_at(ingress_deadline):
            limit_err = await _admit()
    except TimeoutError:
        return _storage_timeout()
    if limit_err:
        metrics.REQUESTS.labels(result=limit_err).inc()
        _local_result(limit_err)
        if limit_err == "persist_failed":
            code = 503
        elif limit_err in {"request_limit", "byte_limit", "concurrency_limit"}:
            code = 429
        else:
            code = 401
        return Response(
            status_code=code,
            content=f'{{"error":"{limit_err}"}}',
            media_type="application/json",
        )

    # ARB32-008: single ownership via finally. Slot stays held until either
    # (a) we transfer to the streaming response, which releases even if its body
    # generator never starts, or
    # (b) this finally runs after a non-stream return / error / cancellation.
    slot_held = True
    refund_request = True
    buffered: BufferedProviderResponse | None = None
    upload_commit: asyncio.Task[str | None] | None = None

    async def _refund_unforwarded_request() -> None:
        try:
            if upload_commit is not None:
                await upload_commit
        finally:
            # The uploaded bytes were received, even when the caller timed
            # out. Keep any committed byte charge and refund only the request.
            await asyncio.to_thread(store.end_request, rec, refund_request=True)

    try:
        body, err = await read_bounded_body(
            request,
            settings.max_body_bytes,
            idle_timeout=settings.stream_idle_timeout_seconds,
            overall_timeout=max(0.0, ingress_deadline - loop.time()),
            rec=rec,
            store=store,
        )
        if err is not None:
            _local_result(err.result)
            return err
        assert body is not None

        upload_commit = asyncio.create_task(asyncio.to_thread(store.record_bytes_in, rec, len(body)))
        try:
            async with asyncio.timeout_at(ingress_deadline):
                byte_err = await asyncio.shield(upload_commit)
        except TimeoutError:
            return _storage_timeout()
        upload_commit = None
        if byte_err:
            metrics.REQUESTS.labels(result=byte_err).inc()
            _local_result(byte_err)
            if byte_err == "persist_failed":
                code = 503
            elif byte_err == "byte_limit":
                code = 429
            else:
                code = 401
            return Response(
                status_code=code,
                content=f'{{"error":"{byte_err}"}}',
                media_type="application/json",
            )

        try:
            upstream_key = settings.upstream_key_for_owner(rec.owner_id)
        except KeyError as exc:
            metrics.REQUESTS.labels(result="no_upstream_key").inc()
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="upstream key missing",
            ) from exc

        logger.info(
            "model_proxy forward job_id=%s owner_id=%s body_len=%s",
            rec.job_id,
            rec.owner_id or "-",
            len(body),
        )
        # Committed to upstream: do not refund request count on release.
        refund_request = False
        lease = await lease_app_client(request.app)
        try:
            resp = await forward_responses(
                request=request,
                body=body,
                settings=settings,
                provider=request.app.state.provider,
                store=store,
                rec=rec,
                upstream_api_key=upstream_key,
                client=lease.client,
                lease=lease,
                attempt_id=attempt_id,
            )
            # Transfer ownership only after a successful return. The streaming
            # response releases the slot; non-stream leaves ownership here.
            if isinstance(resp, StreamingResponse):
                slot_held = False
            elif isinstance(resp, BufferedProviderResponse):
                buffered = resp
            return resp
        finally:
            if not lease.owned_by_stream:
                try:
                    await lease.release()
                except BaseException:
                    if buffered is not None:
                        _track_settlement(asyncio.create_task(buffered.discard()))
                    raise
    finally:
        if slot_held:
            try:
                if refund_request:
                    refund = asyncio.create_task(_refund_unforwarded_request())
                    _track_settlement(refund)
                    with suppress(TimeoutError):
                        async with asyncio.timeout_at(ingress_deadline):
                            await asyncio.shield(refund)
                else:
                    store.end_request(rec)
            except BaseException:
                if buffered is not None:
                    _track_settlement(asyncio.create_task(buffered.discard()))
                raise
            metrics.ACTIVE_JOBS.set(store.active_job_count())

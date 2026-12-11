"""Tests for M3 model-proxy service (tokens, allowlist, limits, streaming)."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send


@pytest.fixture()
def proxy_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    env = {
        "PROXY_ISSUER_TOKEN": "test-issuer-token-32chars-ok!!",
        "OPENAI_API_KEY": "sk-test-upstream-default-key",
        "PROXY_OWNER_ACME_OPENAI_API_KEY": "sk-test-upstream-acme-key",
        "OPR_MAX_REVIEW_TIMEOUT_SECONDS": "600",
        "PROXY_TOKEN_GRACE_SECONDS": "30",
        "PROXY_TOKEN_FIRST_USE_TTL_SECONDS": "120",
        "PROXY_MAX_BODY_BYTES": "4096",
        "PROXY_MAX_REQUESTS_PER_JOB": "3",
        "PROXY_MAX_BYTES_PER_JOB": "20000",
        "PROXY_MAX_CONCURRENT_PER_JOB": "2",
        "PROXY_STREAM_IDLE_TIMEOUT_SECONDS": "5",
        "PROXY_UPSTREAM_TIMEOUT_SECONDS": "5",
        "PROXY_UPSTREAM_HOST": "api.openai.com",
        "PROXY_PROVIDER": "openai",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return env


@pytest.fixture()
def proxy_client(proxy_env: dict[str, str], monkeypatch: pytest.MonkeyPatch):
    # Import after env is set so lifespan validate_settings sees it.
    from app.model_proxy.main import app

    with TestClient(app) as client:
        yield client


def _issuer_headers(token: str = "test-issuer-token-32chars-ok!!") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_healthz(proxy_client: TestClient) -> None:
    r = proxy_client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_next_request_uses_a_fresh_socket_when_keepalive_would_stall(
    proxy_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.model_proxy.main import app

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    closed = asyncio.Event()
    connections = 0
    finished = 0

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections, finished
        connections += 1
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\n{}")
            await writer.drain()
            # The upstream leaves the socket open but ignores requests that reuse it.
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            finished += 1
            if finished == 2:
                closed.set()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server, app.router.lifespan_context(app):
        for _ in range(2):
            response = await app.state.http.get(f"http://127.0.0.1:{port}/v1/responses", timeout=2)
            assert response.status_code == 200
    assert connections == 2
    await asyncio.wait_for(closed.wait(), timeout=2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "disconnect_at",
    [
        "http.response.start",
        "http.response.body",
        "http.disconnect",
        "upstream_read",
        "upstream_eof",
        "direct_cancel",
        "direct_cancel_during_close",
    ],
)
async def test_sse_disconnect_releases_the_upstream_connection(
    proxy_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, disconnect_at: str
) -> None:
    from app.model_proxy import proxy
    from app.model_proxy.main import app

    connections = 0
    disconnects = 4 if disconnect_at == "upstream_read" else 1
    disconnected: asyncio.Queue[None] = asyncio.Queue()
    reading_upstream = asyncio.Event()
    sent_body = asyncio.Event()
    joining = asyncio.Event()
    finish_join = asyncio.Event()
    send_error = OSError("downstream disconnected")

    if disconnect_at == "direct_cancel":
        wait_invalidated = proxy._wait_invalidated

        async def hold_first_join(rec: proxy.JobTokenRecord, wait: float) -> bool:
            try:
                return await wait_invalidated(rec, wait)
            finally:
                if connections == 1 and not joining.is_set():
                    joining.set()
                    await finish_join.wait()

        monkeypatch.setattr(proxy, "_wait_invalidated", hold_first_join)

    if disconnect_at in {"direct_cancel_during_close", "upstream_eof"}:
        from httpcore._async.http11 import AsyncHTTP11Connection

        response_closed = AsyncHTTP11Connection._response_closed

        async def hold_first_close(connection: AsyncHTTP11Connection) -> None:
            if connections == 1:
                # Pause before the connection state lock is acquired during close.
                if disconnect_at == "upstream_eof":
                    assert sent_body.is_set()
                    reading_upstream.set()
                    await asyncio.sleep(0.02)
                else:
                    joining.set()
                    await finish_join.wait()
            await response_closed(connection)

        monkeypatch.setattr(AsyncHTTP11Connection, "_response_closed", hold_first_close)

    if disconnect_at == "upstream_read":
        from httpcore._backends.anyio import AnyIOStream

        read = AnyIOStream.read
        close = AnyIOStream.aclose

        async def signal_read(stream: AnyIOStream, max_bytes: int, timeout: float | None = None) -> bytes:
            if sent_body.is_set():
                reading_upstream.set()
            return await read(stream, max_bytes, timeout)

        async def close_after_checkpoint(stream: AnyIOStream) -> None:
            # TLS shutdown can yield while a cancelled body read closes its socket.
            if reading_upstream.is_set():
                await asyncio.sleep(0.02)
            await close(stream)

        monkeypatch.setattr(AnyIOStream, "read", signal_read)
        monkeypatch.setattr(AnyIOStream, "aclose", close_after_checkpoint)

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        interrupted = connections <= disconnects
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\na\r\ndata: {}\n\n\r\n"
            )
            if not interrupted or disconnect_at == "upstream_eof":
                writer.write(b"0\r\n\r\n")
            await writer.drain()
            if interrupted:
                # Bound fixture shutdown even if the proxy leaks the client socket.
                with suppress(TimeoutError):
                    await asyncio.wait_for(reader.read(), timeout=5)
                    disconnected.put_nowait(None)
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv("PROXY_UPSTREAM_HOST", f"127.0.0.1:{port}")
    monkeypatch.setenv("PROXY_UPSTREAM_SCHEME", "http")
    monkeypatch.setenv(
        "PROXY_UPSTREAM_TIMEOUT_SECONDS", "12" if disconnect_at in {"upstream_read", "upstream_eof"} else "0.5"
    )
    monkeypatch.setenv("PROXY_MAX_REQUESTS_PER_JOB", str(disconnects + 1))

    async def disconnect(scope: Scope, receive: Receive, send: Send) -> None:
        disconnect_event = disconnect_at in {"http.disconnect", "upstream_read", "upstream_eof"}
        scope["asgi"]["spec_version"] = "2.3" if disconnect_event else "2.4"
        headers_started = asyncio.Event()
        request_complete = False

        async def receive_until_disconnect() -> Message:
            nonlocal request_complete
            if request_complete:
                await (headers_started if disconnect_at == "http.disconnect" else reading_upstream).wait()
                return {"type": "http.disconnect"}
            message = await receive()
            request_complete = not message.get("more_body", False)
            return message

        async def disconnecting_send(message: Message) -> None:
            if disconnect_at == "http.disconnect" and message["type"] == "http.response.start":
                headers_started.set()
                await asyncio.Event().wait()
            body_chunk = message["type"] == "http.response.body" and message.get("more_body")
            if disconnect_at in {"upstream_read", "upstream_eof"} and body_chunk:
                sent_body.set()
            if message["type"] == disconnect_at or (
                disconnect_at == "direct_cancel_during_close" and message["type"] == "http.response.start"
            ):
                raise send_error
            await send(message)

        await app(scope, receive_until_disconnect if disconnect_event else receive, disconnecting_send)
        if headers_started.is_set() or sent_body.is_set():
            # Complete the test transport's response after the simulated socket closes.
            if not sent_body.is_set():
                await send({"type": "http.response.start", "status": 499, "headers": []})
            await send({"type": "http.response.body", "body": b""})

    async with (
        server,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            trust_env=False, limits=httpx.Limits(max_connections=1, max_keepalive_connections=0)
        ) as upstream,
    ):
        app.state.http = upstream
        store = app.state.store
        issued = store.issue(job_id="sse-disconnect", timeout_seconds=60)
        rec = store.resolve(issued.token)
        assert rec is not None
        headers = {"Authorization": f"Bearer {issued.token}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=disconnect), base_url="http://test") as client:
            for _ in range(disconnects):
                sent_body.clear()
                reading_upstream.clear()
                if disconnect_at in {"http.disconnect", "upstream_read", "upstream_eof"}:
                    response = await client.post("/v1/responses", headers=headers, json={"model": "test"})
                    assert response.status_code == (499 if disconnect_at == "http.disconnect" else 200), response.text
                elif disconnect_at in {"direct_cancel", "direct_cancel_during_close"}:
                    request = asyncio.create_task(client.post("/v1/responses", headers=headers, json={"model": "test"}))
                    try:
                        await asyncio.wait_for(joining.wait(), timeout=2)
                    finally:
                        request.cancel()
                        await asyncio.sleep(0)
                        request.cancel()
                        finish_join.set()
                        with pytest.raises(asyncio.CancelledError):
                            await request
                else:
                    with pytest.raises((ClientDisconnect, OSError, ExceptionGroup)) as error:
                        await client.post("/v1/responses", headers=headers, json={"model": "test"})
                    if isinstance(error.value, ExceptionGroup):
                        matched, unexpected = error.value.split(lambda exc: exc is send_error)
                        assert matched is not None and unexpected is None
                    elif isinstance(error.value, OSError):
                        assert error.value is send_error
        sent_body.clear()
        reading_upstream.clear()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/v1/responses", headers=headers, json={"model": "test"})
        assert response.status_code == 200, response.text
        assert response.text == "data: {}\n\n"
        assert rec.active_streams == 0
        assert connections == disconnects + 1
        for _ in range(disconnects):
            await asyncio.wait_for(disconnected.get(), timeout=1)


@pytest.mark.asyncio
async def test_cleanup_error_preserves_direct_cancellation() -> None:
    from app.model_proxy.proxy import _await_cleanup

    finish_close = asyncio.Event()

    async def fail_close() -> None:
        await finish_close.wait()
        raise OSError("upstream close failed")

    close = asyncio.create_task(fail_close())
    waiter = asyncio.create_task(_await_cleanup(close))
    await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.sleep(0)
    finish_close.set()

    with pytest.raises(asyncio.CancelledError):
        await waiter


@pytest.mark.asyncio
async def test_byte_limit_releases_upstream_before_terminal_send(
    proxy_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.model_proxy.main import app

    body = b'{"model":"test"}'
    chunk = b"data: {}\n\n"
    terminal_send = asyncio.Event()
    finish_send = asyncio.Event()
    upstream_closed = asyncio.Event()

    class UpstreamStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield chunk
            yield chunk
            await asyncio.Future()

        async def aclose(self) -> None:
            upstream_closed.set()

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=UpstreamStream())

    async def pause_terminal(scope: Scope, receive: Receive, send: Send) -> None:
        async def paused_send(message: Message) -> None:
            if message["type"] == "http.response.body" and not message.get("more_body"):
                terminal_send.set()
                await finish_send.wait()
            await send(message)

        await app(scope, receive, paused_send)

    monkeypatch.setenv("PROXY_MAX_BYTES_PER_JOB", str(len(body) + len(chunk)))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as upstream,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=pause_terminal), base_url="http://test") as client,
    ):
        app.state.http = upstream
        issued = app.state.store.issue(job_id="sse-terminal-send", timeout_seconds=60)
        headers = {"Authorization": f"Bearer {issued.token}", "Content-Type": "application/json"}
        request = asyncio.create_task(client.post("/v1/responses", headers=headers, content=body))
        try:
            await asyncio.wait_for(terminal_send.wait(), timeout=2)
            assert upstream_closed.is_set()
        finally:
            finish_send.set()
            response = await request
        assert response.status_code == 200
        assert response.content == chunk


def test_issue_token_returns_first_use_ttl(proxy_client: TestClient) -> None:
    jid = "a" * 32
    r = proxy_client.post(
        f"/internal/jobs/{jid}/token",
        headers=_issuer_headers(),
        json={"timeout_seconds": 120, "owner_id": "ACME"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["job_id"] == jid
    assert body["token"].startswith("opr_job_")
    assert body["expires_in"] == 120  # PROXY_TOKEN_FIRST_USE_TTL_SECONDS default
    assert body["owner_id"] == "ACME"


def test_issue_requires_issuer_auth(proxy_client: TestClient) -> None:
    r = proxy_client.post(
        f"/internal/jobs/{'b' * 32}/token",
        json={"timeout_seconds": 10},
    )
    assert r.status_code == 401


def test_issue_rejects_timeout_above_max(proxy_client: TestClient) -> None:
    r = proxy_client.post(
        f"/internal/jobs/{'c' * 32}/token",
        headers=_issuer_headers(),
        json={"timeout_seconds": 601},
    )
    assert r.status_code == 400


def test_token_ttl_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROXY_ISSUER_TOKEN", "test-issuer-token-32chars-ok!!")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-upstream-default-key")
    monkeypatch.setenv("PROXY_TOKEN_GRACE_SECONDS", "0")
    monkeypatch.setenv("PROXY_TOKEN_FIRST_USE_TTL_SECONDS", "1")
    monkeypatch.setenv("OPR_MAX_REVIEW_TIMEOUT_SECONDS", "600")
    from app.model_proxy.main import app

    with TestClient(app) as client:
        jid = "d" * 32
        r = client.post(
            f"/internal/jobs/{jid}/token",
            headers=_issuer_headers(),
            json={"timeout_seconds": 1},
        )
        assert r.status_code == 200
        assert r.json()["expires_in"] == 1  # unused lifetime = first-use TTL
        token = r.json()["token"]
        time.sleep(1.2)
        fr = client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            content=b'{"model":"x","stream":false}',
        )
        assert fr.status_code == 401


def test_allowlist_rejects_get_and_websocket(proxy_client: TestClient) -> None:
    jid = "e" * 32
    tok = proxy_client.post(
        f"/internal/jobs/{jid}/token",
        headers=_issuer_headers(),
        json={"timeout_seconds": 60},
    ).json()["token"]
    r = proxy_client.get("/v1/responses", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403
    r2 = proxy_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        content=b"{}",
    )
    assert r2.status_code == 403
    r3 = proxy_client.post(
        "/v1/responses",
        headers={
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
            "Upgrade": "websocket",
            "Connection": "Upgrade",
        },
        content=b'{"model":"x"}',
    )
    assert r3.status_code == 403


def test_body_size_limit(proxy_client: TestClient) -> None:
    jid = "f" * 32
    tok = proxy_client.post(
        f"/internal/jobs/{jid}/token",
        headers=_issuer_headers(),
        json={"timeout_seconds": 60},
    ).json()["token"]
    big = b"x" * 5000
    r = proxy_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        content=big,
    )
    assert r.status_code == 413


def test_streaming_passthrough(proxy_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mock upstream SSE and assert bytes are streamed through."""
    import app.model_proxy.main as main_mod

    jid = "g" * 32
    with TestClient(main_mod.app) as client:
        tok = client.post(
            f"/internal/jobs/{jid}/token",
            headers=_issuer_headers(),
            json={"timeout_seconds": 60, "owner_id": "ACME"},
        ).json()["token"]

        sse = (
            b'event: response.created\ndata: {"type":"response.created"}\n\n'
            b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hi"}\n\n'
            b'event: response.completed\ndata: {"type":"response.completed"}\n\n'
        )

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "POST"
            assert str(request.url) == "https://api.openai.com/v1/responses"
            assert request.headers.get("Authorization") == "Bearer sk-test-upstream-acme-key"
            # Client job token must not be forwarded.
            assert "opr_job_" not in (request.headers.get("Authorization") or "")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse,
            )

        transport = httpx.MockTransport(handler)
        # Replace app http client
        old = client.app.state.http
        client.app.state.http = httpx.AsyncClient(transport=transport)
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                content=b'{"model":"gpt-4.1-mini","stream":true,"input":[]}',
            ) as resp:
                assert resp.status_code == 200
                assert "text/event-stream" in resp.headers.get("content-type", "")
                data = b"".join(resp.iter_bytes())
            assert b"response.output_text.delta" in data
            assert b"hi" in data
        finally:
            # AsyncClient close
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_invalidated_token_cannot_call(proxy_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    jid = "h" * 32
    tok = proxy_client.post(
        f"/internal/jobs/{jid}/token",
        headers=_issuer_headers(),
        json={"timeout_seconds": 60},
    ).json()["token"]
    store = proxy_client.app.state.store
    with store._lock:
        h = store._by_job.get(jid)
        rec = store._by_hash.get(h) if h else None
        if rec is not None:
            store._drop_record(rec)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("upstream must not be called")

    transport = httpx.MockTransport(handler)
    old = proxy_client.app.state.http
    proxy_client.app.state.http = httpx.AsyncClient(transport=transport)
    try:
        r = proxy_client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            content=b'{"model":"x"}',
        )
        assert r.status_code == 401
    finally:
        import anyio

        anyio.run(proxy_client.app.state.http.aclose)
        proxy_client.app.state.http = old


def test_logs_omit_secrets_and_bodies(proxy_client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    jid = "i" * 32
    with caplog.at_level(logging.INFO, logger="app.model_proxy.tokens"):
        r = proxy_client.post(
            f"/internal/jobs/{jid}/token",
            headers=_issuer_headers(),
            json={"timeout_seconds": 60},
        )
    token = r.json()["token"]
    joined = " ".join(rec.message for rec in caplog.records)
    assert "sk-test" not in joined
    assert token not in joined
    assert "opr_job_" not in joined


def test_request_limit(proxy_client: TestClient) -> None:
    jid = "j" * 32
    tok = proxy_client.post(
        f"/internal/jobs/{jid}/token",
        headers=_issuer_headers(),
        json={"timeout_seconds": 60},
    ).json()["token"]

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"id": "ok", "status": "completed"})

    transport = httpx.MockTransport(handler)
    old = proxy_client.app.state.http
    proxy_client.app.state.http = httpx.AsyncClient(transport=transport)
    try:
        for _ in range(3):
            r = proxy_client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                content=b'{"model":"x"}',
            )
            assert r.status_code == 200
        r4 = proxy_client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            content=b'{"model":"x"}',
        )
        assert r4.status_code == 429
        assert calls["n"] == 3
    finally:
        import anyio

        anyio.run(proxy_client.app.state.http.aclose)
        proxy_client.app.state.http = old


def test_metrics_endpoint(proxy_client: TestClient) -> None:
    r = proxy_client.get("/metrics")
    assert r.status_code == 200
    assert "model_proxy" in r.text or r.headers["content-type"].startswith("text/plain")


def test_startup_fails_without_issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROXY_ISSUER_TOKEN", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    from app.model_proxy.settings import validate_settings

    with pytest.raises(RuntimeError, match="PROXY_ISSUER_TOKEN"):
        validate_settings()

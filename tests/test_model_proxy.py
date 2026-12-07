"""Tests for M3 model-proxy service (tokens, allowlist, limits, streaming)."""

from __future__ import annotations

import asyncio
import logging
import time

import httpx
import pytest
from fastapi.testclient import TestClient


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
@pytest.mark.parametrize("phase", ["before_headers", "after_headers", "during_body", "during_revocation"])
async def test_buffered_response_is_not_sent_after_token_expiry(proxy_env: dict[str, str], phase: str) -> None:
    from app.model_proxy.main import app

    provider_body = b'{"id":"resp-test","status":"completed"}'
    sent_bodies: list[bytes] = []
    body_blocked = False

    async def upstream(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=provider_body, headers={"content-type": "application/json"})

    async def check_at_response_boundary(scope, receive, send):
        async def observe(message):
            nonlocal body_blocked
            if message["type"] == "http.response.body":
                if phase in {"during_body", "during_revocation"}:
                    body_blocked = True
                    if phase == "during_revocation":
                        store.issue(job_id=issued.job_id, timeout_seconds=60)
                    await asyncio.Event().wait()
                sent_bodies.append(message.get("body", b""))
            await send(message)
            if message["type"] == "http.response.start":
                if phase == "after_headers":
                    record.expires_at = 0
                elif phase == "during_body":
                    record.expires_at = time.time() + 0.2

        await app(scope, receive, observe)

    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as mock:
        original_client = app.state.http
        app.state.http = mock
        try:
            store = app.state.store
            issued = store.issue(job_id="response-authorization", timeout_seconds=60)
            record = store.resolve(issued.token)
            assert record is not None
            if phase == "before_headers":
                end_request = store.end_request

                def expire_after_request(*args, **kwargs):
                    end_request(*args, **kwargs)
                    record.expires_at = 0

                store.end_request = expire_after_request
            transport = httpx.ASGITransport(app=check_at_response_boundary)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                headers = {"Authorization": f"Bearer {issued.token}"}
                if phase == "before_headers":
                    response = await client.post("/v1/responses", headers=headers, json={"model": "test"})
                    assert response.status_code == 401
                    assert response.json() == {"error": "expired"}
                else:
                    with pytest.raises(ConnectionAbortedError):
                        await asyncio.wait_for(
                            client.post("/v1/responses", headers=headers, json={"model": "test"}), timeout=3
                        )
                    assert not sent_bodies
            assert body_blocked == (phase in {"during_body", "during_revocation"})
            assert provider_body not in sent_bodies
        finally:
            app.state.http = original_client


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

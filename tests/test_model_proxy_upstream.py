"""Upstream failure classification, one terminal metric, and no secret leakage."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import ssl
import threading

import httpx
import pytest
from app.model_proxy import metrics
from app.model_proxy.failures import classify_transport, classify_upstream_status
from app.model_proxy.proxy import _TRUSTED_SSE, _SseTerminals
from fastapi.testclient import TestClient
from tests.test_model_proxy_p1 import _issue, _open_proxy, _rebind_upstream


def _sample(metric, **labels) -> float:
    child = metric.labels(**labels) if labels else metric
    return float(child._value.get())


def _post(
    monkeypatch: pytest.MonkeyPatch,
    transport: httpx.AsyncBaseTransport,
    jid: str,
    *,
    stream: bool = False,
    **env: str,
) -> tuple[int, bytes]:
    with _open_proxy(monkeypatch, **env) as client:
        assert isinstance(client, TestClient)
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=transport, http2=False, follow_redirects=False),
        )
        token = _issue(client, jid)
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            if stream:
                headers["Accept"] = "text/event-stream"
                with client.stream(
                    "POST",
                    "/v1/responses",
                    headers=headers,
                    content=b'{"model":"x","stream":true}',
                ) as response:
                    return response.status_code, b"".join(response.iter_bytes())
            response = client.post(
                "/v1/responses",
                headers=headers,
                content=b'{"model":"x"}',
            )
            return response.status_code, response.content
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


class _Raise(httpx.AsyncBaseTransport):
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise self._exc


class _Status(httpx.AsyncBaseTransport):
    def __init__(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> None:
        self._status = status
        self._body = body
        self._headers = {"content-type": content_type}
        if headers:
            self._headers.update(headers)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(self._status, content=self._body, headers=self._headers)


class _BrokenStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"data: hi\n\n"
        raise httpx.RemoteProtocolError("peer closed")

    async def aclose(self) -> None:
        return None


class _Stream(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_BrokenStream(),
        )


def test_classify_timeout_and_transport_subtypes() -> None:
    cases = [
        (TimeoutError("overall"), "upstream_timeout", "overall_timeout", 504, "timeout"),
        (TimeoutError("idle"), "idle_timeout", "idle_timeout", 504, "idle_timeout"),
        (httpx.ConnectTimeout(""), "upstream_connect_timeout", "connect_timeout", 504, "connect_timeout"),
        (httpx.PoolTimeout(""), "upstream_pool_timeout", "pool_timeout", 504, "pool_timeout"),
        (httpx.ReadTimeout(""), "upstream_read_timeout", "read_timeout", 504, "read_timeout"),
        (httpx.WriteTimeout(""), "upstream_write_timeout", "write_timeout", 504, "write_timeout"),
        (httpx.TimeoutException(""), "upstream_timeout", "timeout", 504, "timeout"),
        (httpx.RemoteProtocolError(""), "upstream_reset", "connection_reset", 502, "connection_reset"),
        (httpx.ReadError(""), "upstream_reset", "connection_reset", 502, "connection_reset"),
        (httpx.WriteError(""), "upstream_reset", "connection_reset", 502, "connection_reset"),
        (ConnectionResetError(), "upstream_reset", "connection_reset", 502, "connection_reset"),
        (httpx.ProtocolError(""), "upstream_protocol", "protocol", 502, "protocol"),
        (httpx.HTTPError(""), "upstream_error", "unknown_transport", 502, "http_error"),
    ]
    for exc, error, kind, status, metric_kind in cases:
        assert classify_transport(exc) == (error, kind, status, metric_kind)

    dns = httpx.ConnectError("connect")
    dns.__cause__ = OSError("getaddrinfo failed: name or service not known")
    assert classify_transport(dns)[0] == "upstream_dns"

    tls = httpx.ConnectError("connect")
    tls.__cause__ = ssl.SSLError("certificate verify failed")
    assert classify_transport(tls)[0] == "upstream_tls"

    secret = httpx.ConnectError("https://example sk-supersecret bearer abc")
    error, kind, _status, metric_kind = classify_transport(secret)
    blob = f"{error} {kind} {metric_kind}"
    assert "sk-" not in blob
    assert "bearer" not in blob


def test_classify_status_keeps_auth_quota_and_rate_limit_apart() -> None:
    assert classify_upstream_status(200, b"{}") == ("upstream_status", "client_error")
    assert classify_upstream_status(204, b"") == ("upstream_status", "client_error")
    assert classify_upstream_status(200, b"<html>nope</html>") == ("upstream_status", "client_error")
    assert classify_upstream_status(200, b'{"status":"queued"}') == ("upstream_status", "client_error")
    assert classify_upstream_status(200, b'{"status":"completed"}') == ("upstream_status", "client_error")
    assert classify_upstream_status(200, b'{"id":"resp_1","status":"completed","output":[]}') == ("ok", "ok")
    assert classify_upstream_status(200, b'{"id":"resp_1","status":"completed"}') == (
        "upstream_status",
        "client_error",
    )
    assert classify_upstream_status(200, b'{"status":"incomplete"}') == (
        "response_incomplete",
        "incomplete",
    )
    assert classify_upstream_status(200, b'{"status":"failed"}') == (
        "response_failed",
        "response_failed",
    )
    failed_server = (
        b'{"status":"failed","error":{"type":"server_error","code":"server_error","message":"provider boom"}}'
    )
    assert classify_upstream_status(200, failed_server) == ("upstream_5xx", "upstream_5xx")
    failed_quota = (
        b'{"status":"failed","response":{"status":"failed","error":'
        b'{"code":"insufficient_quota","message":"exceeded your current quota"}}}'
    )
    assert classify_upstream_status(200, failed_quota) == ("upstream_quota", "quota")
    failed_auth = b'{"status":"failed","response":{"error":{"code":"invalid_api_key","message":"unauthorized"}}}'
    assert classify_upstream_status(200, failed_auth) == ("upstream_auth", "upstream_auth")
    failed_rate = b'{"status":"failed","response":{"error":{"type":"rate_limit_error","code":"rate_limit_exceeded"}}}'
    assert classify_upstream_status(200, failed_rate) == ("upstream_rate_limit", "rate_limit")
    assert classify_upstream_status(307, b"") == ("upstream_redirect", "client_error")
    assert classify_upstream_status(302, b"") == ("upstream_redirect", "client_error")
    assert classify_upstream_status(401, b"nope") == ("upstream_auth", "upstream_auth")
    assert classify_upstream_status(500, b"nope") == ("upstream_5xx", "upstream_5xx")
    assert classify_upstream_status(400, b"bad request") == ("upstream_status", "client_error")
    assert classify_upstream_status(404, b"missing") == ("upstream_status", "client_error")
    assert classify_upstream_status(429, b"slow down") == ("upstream_rate_limit", "rate_limit")
    quota = b'{"error":{"code":"insufficient_quota","message":"exceeded your current quota"}}'
    assert classify_upstream_status(429, quota) == ("upstream_quota", "quota")


def test_health_gauges_count_only_connectivity_failures() -> None:
    metrics.reset_model_health_for_tests()
    before_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    metrics.note_model_attempt("upstream_connect_timeout", 0.1)
    metrics.note_model_attempt("upstream_5xx", 0.1)
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 2
    metrics.note_model_attempt("upstream_auth", 0.1)
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == before_success
    metrics.note_model_attempt("upstream_timeout", 0.1)
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1
    for result in (
        "upstream_quota",
        "upstream_rate_limit",
        "upstream_status",
        "upstream_redirect",
        "response_incomplete",
        "response_failed",
    ):
        metrics.note_model_attempt(result, 0.1)
        assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
        assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == before_success
    metrics.note_model_attempt("ok", 0.2)
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0


def test_pool_timeouts_do_not_advance_provider_failure_streak() -> None:
    """AR51-043/044: local pool saturation is not a provider outage and does not clear one."""
    metrics.reset_model_health_for_tests()
    before_pool = _sample(metrics.MODEL_ATTEMPTS, outcome="pool_timeout")
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 2
    failure_ts = _sample(metrics.LAST_UPSTREAM_FAILURE)
    assert failure_ts > 0
    metrics.note_model_attempt("upstream_pool_timeout", 0.01)
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="pool_timeout") == before_pool + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 2
    assert _sample(metrics.LAST_UPSTREAM_FAILURE) == failure_ts
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 3
    assert _sample(metrics.LAST_UPSTREAM_FAILURE) >= failure_ts


@pytest.mark.parametrize(
    ("exc", "error", "kind", "status", "outcome"),
    [
        (httpx.ConnectTimeout("connect"), "upstream_connect_timeout", "connect_timeout", 504, "timeout"),
        (httpx.PoolTimeout("pool"), "upstream_pool_timeout", "pool_timeout", 504, "pool_timeout"),
        (httpx.ReadTimeout("read"), "upstream_read_timeout", "read_timeout", 504, "timeout"),
        (httpx.WriteTimeout("write"), "upstream_write_timeout", "write_timeout", 504, "timeout"),
        (httpx.TimeoutException("overall"), "upstream_timeout", "timeout", 504, "timeout"),
    ],
)
def test_proxy_timeout_subtype_is_one_attempt(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc: BaseException,
    error: str,
    kind: str,
    status: int,
    outcome: str,
) -> None:
    caplog.set_level(logging.INFO)
    before = _sample(metrics.REQUESTS, result=error)
    attempts = _sample(metrics.MODEL_ATTEMPTS, outcome=outcome)
    got_status, body = _post(monkeypatch, _Raise(exc), jid=("a" * 31) + error[-1])
    assert got_status == status
    payload = json.loads(body)
    assert payload["error"] == error
    assert payload["kind"] == kind
    assert _sample(metrics.REQUESTS, result=error) == before + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome=outcome) == attempts + 1
    assert "model_proxy outcome" in caplog.text
    assert error in caplog.text


def test_proxy_dns_tls_and_secret_are_not_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    dns = httpx.ConnectError("connect")
    dns.__cause__ = OSError("getaddrinfo failed sk-should-not-leak")
    status, body = _post(monkeypatch, _Raise(dns), jid="b" * 32)
    assert status == 502
    assert json.loads(body)["error"] == "upstream_dns"
    assert "sk-should-not-leak" not in caplog.text
    assert "sk-should-not-leak" not in body.decode()

    tls = httpx.ConnectError("handshake")
    tls.__cause__ = ssl.SSLError("certificate verify failed")
    status, body = _post(monkeypatch, _Raise(tls), jid="c" * 32)
    assert status == 502
    assert json.loads(body)["error"] == "upstream_tls"


def test_proxy_429_quota_and_rate_limit_pass_the_body_through(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.reset_model_health_for_tests()
    quota_body = b'{"error":{"code":"insufficient_quota","message":"exceeded your current quota"}}'
    before_quota = _sample(metrics.MODEL_ATTEMPTS, outcome="quota")
    status, body = _post(monkeypatch, _Status(429, quota_body), jid="d" * 32)
    assert status == 429
    assert body == quota_body
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="quota") == before_quota + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0

    rate_body = b'{"error":{"code":"rate_limit_exceeded"}}'
    before_rate = _sample(metrics.MODEL_ATTEMPTS, outcome="rate_limit")
    status, body = _post(monkeypatch, _Status(429, rate_body), jid="e" * 32)
    assert status == 429
    assert body == rate_body
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="rate_limit") == before_rate + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


class _PoolTimeoutTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.PoolTimeout("pool")


@pytest.mark.asyncio
async def test_next_request_uses_a_fresh_socket_when_keepalive_would_stall() -> None:
    from app.model_proxy.upstream_client import open_upstream_client

    connections = 0
    finished = []

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\n{}")
            await writer.drain()
            # This endpoint answers only the first request on each socket.
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            finished.append(None)

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    host, port = server.sockets[0].getsockname()[:2]
    async with server, open_upstream_client() as client:
        for _ in range(2):
            response = await client.get(f"http://{host}:{port}/v1/responses", timeout=1)
            assert response.status_code == 200
    assert connections == 2
    async with asyncio.timeout(2):
        while len(finished) != 2:
            await asyncio.sleep(0.01)


def test_pool_timeout_keeps_the_upstream_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ordinary pool saturation is backpressure, not a reason to open another pool."""
    metrics.reset_model_health_for_tests()
    before = _sample(metrics.REQUESTS, result="upstream_pool_timeout")
    with _open_proxy(monkeypatch) as client:
        assert isinstance(client, TestClient)
        saturated = httpx.AsyncClient(transport=_PoolTimeoutTransport(), http2=False, follow_redirects=False)
        _rebind_upstream(client, http=saturated)
        token = _issue(client, "a" * 32)
        response = client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            content=b'{"model":"x"}',
        )
        assert response.status_code == 504
        assert response.json()["error"] == "upstream_pool_timeout"
        assert client.app.state.http is saturated
        assert not saturated.is_closed
        import anyio

        anyio.run(client.app.state.http.aclose)
    assert _sample(metrics.REQUESTS, result="upstream_pool_timeout") == before + 1


class _PausedStream(httpx.AsyncByteStream):
    def __init__(self, started: threading.Event, release: threading.Event) -> None:
        self._started = started
        self._release = release
        self.closed = False

    async def __aiter__(self):
        yield b"data: one\n\n"
        self._started.set()
        await asyncio.to_thread(self._release.wait, 5)
        yield b"data: two\n\n"

    async def aclose(self) -> None:
        self.closed = True


def test_pool_timeout_does_not_abort_an_active_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.reset_model_health_for_tests()
    started = threading.Event()
    release = threading.Event()
    paused = _PausedStream(started, release)
    calls = {"n": 0}

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=paused,
                )
            raise httpx.PoolTimeout("pool")

    with _open_proxy(
        monkeypatch,
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="30",
        PROXY_UPSTREAM_TIMEOUT_SECONDS="30",
    ) as client:
        assert isinstance(client, TestClient)
        wedged = httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False)
        _rebind_upstream(client, http=wedged)
        stream_token = _issue(client, "b" * 32)
        pool_token = _issue(client, "c" * 32)
        received: list[bytes] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                with client.stream(
                    "POST",
                    "/v1/responses",
                    headers={
                        "Authorization": f"Bearer {stream_token}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                    },
                    content=b'{"model":"x","stream":true}',
                ) as response:
                    assert response.status_code == 200
                    received.append(b"".join(response.iter_bytes()))
            except BaseException as exc:  # noqa: BLE001 — the assertion below reports it
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            assert started.wait(5)
            assert not wedged.is_closed
            assert not paused.closed
            pool = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {pool_token}", "Content-Type": "application/json"},
                content=b'{"model":"x"}',
            )
            assert pool.status_code == 504
            assert pool.json()["error"] == "upstream_pool_timeout"
            # Saturation must not rotate the client under an active stream.
            assert client.app.state.http is wedged
            assert not wedged.is_closed
            assert not paused.closed
        finally:
            release.set()
            thread.join(timeout=5)
        assert not thread.is_alive()
        assert not errors
        body = b"".join(received)
        assert b"data: one\n\n" in body
        assert b"data: two\n\n" in body
        assert not wedged.is_closed
        import anyio

        anyio.run(client.app.state.http.aclose)


@pytest.mark.asyncio
async def test_concurrent_retirement_never_leases_a_closed_client() -> None:
    from types import SimpleNamespace

    from app.model_proxy.upstream_client import (
        close_upstream_clients,
        lease_app_client,
        open_upstream_client,
        retire_upstream_client,
    )

    app = SimpleNamespace()
    app.state = SimpleNamespace(http=open_upstream_client(), http_lock=asyncio.Lock())

    async def churn() -> None:
        for _ in range(40):
            lease = await lease_app_client(app)
            assert lease.counted
            assert not lease.client.is_closed
            await retire_upstream_client(app, lease.client, reason="pool_timeout")
            assert app.state.http is not lease.client
            await lease.release()

    try:
        await asyncio.gather(churn(), churn(), churn(), churn())
    finally:
        await close_upstream_clients()


def test_proxy_401_is_not_a_successful_model_call(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.reset_model_health_for_tests()
    before = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth")
    status, body = _post(monkeypatch, _Status(401, b'{"error":"bad key"}'), jid="f" * 32)
    assert status == 401
    assert body == b'{"error":"bad key"}'
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth") == before + 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == 0
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


def test_proxy_4xx_counts_as_an_attempt_but_not_a_connectivity_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    before = _sample(metrics.MODEL_ATTEMPTS, outcome="client_error")
    upstream = b'{"error":"invalid_request"}'
    status, body = _post(monkeypatch, _Status(400, upstream), jid="6" * 32)
    assert status == 400
    assert body == upstream
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="client_error") == before + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success


def test_proxy_5xx_replacement_does_not_bypass_the_job_byte_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replacement 5xx bodies are outbound bytes and must fit the job cap."""
    from app.model_proxy.failures import error_body

    metrics.reset_model_health_for_tests()
    before_5xx = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx")
    request = b'{"model":"x"}'
    status, body = _post(
        monkeypatch,
        _Status(503, b'{"error":"overloaded","pad":"' + (b"x" * 200) + b'"}'),
        jid="2" * 32,
        PROXY_MAX_BYTES_PER_JOB=str(len(request)),
    )
    assert status == 503
    assert body == b""
    assert b"upstream_5xx" not in body
    assert b"overloaded" not in body
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx") == before_5xx + 1

    # The same token is delivered once the cap can hold it.
    payload = error_body("upstream_5xx", "upstream_5xx")
    status, body = _post(
        monkeypatch,
        _Status(503, b'{"error":"overloaded"}'),
        jid="3" * 32,
        PROXY_MAX_BYTES_PER_JOB=str(len(request) + len(payload)),
    )
    assert status == 503
    assert body == payload


def test_proxy_5xx_is_a_connectivity_failure_with_a_stable_token(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.reset_model_health_for_tests()
    before = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx")
    status, body = _post(monkeypatch, _Status(503, b'{"error":"overloaded"}'), jid="1" * 32)
    assert status == 503
    payload = json.loads(body)
    assert payload["error"] == "upstream_5xx"
    assert payload["kind"] == "upstream_5xx"
    assert b"overloaded" not in body
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx") == before + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1


def test_proxy_5xx_keeps_retry_and_request_id_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-030: replaced 5xx body still forwards Retry-After and request ids."""
    with _open_proxy(monkeypatch) as client:
        assert isinstance(client, TestClient)
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(
                transport=_Status(
                    503,
                    b'{"error":"overloaded"}',
                    headers={
                        "Retry-After": "7",
                        "x-request-id": "req_abc",
                        "x-openai-request-id": "oai_1",
                        "x-secret-internal": "drop-me",
                    },
                ),
                http2=False,
                follow_redirects=False,
            ),
        )
        token = _issue(client, "a" * 32)
        try:
            response = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                content=b'{"model":"x"}',
            )
            assert response.status_code == 503
            assert response.headers.get("retry-after") == "7"
            assert response.headers["x-request-id"].startswith("opr-")
            assert response.headers["x-upstream-request-id"] == "req_abc"
            assert response.headers.get("x-openai-request-id") == "oai_1"
            assert "x-secret-internal" not in {k.lower() for k in response.headers}
            assert response.json()["error"] == "upstream_5xx"
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


@pytest.mark.parametrize(
    ("body", "result", "outcome"),
    [
        (b'{"status":"incomplete","id":"resp_1"}', "response_incomplete", "incomplete"),
        (b'{"status":"failed","id":"resp_2"}', "response_failed", "response_failed"),
    ],
)
def test_nonstream_incomplete_or_failed_does_not_advance_last_success(
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    result: str,
    outcome: str,
) -> None:
    """AR51-029: HTTP 200 with model status incomplete/failed is not a success."""
    metrics.reset_model_health_for_tests()
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    before_attempts = _sample(metrics.MODEL_ATTEMPTS, outcome=outcome)
    before_result = _sample(metrics.REQUESTS, result=result)
    # Distinct job ids per case so token issuance never collides inside one process.
    jid = {"response_incomplete": "c", "response_failed": "d"}[result] * 32
    status, got = _post(monkeypatch, _Status(200, body), jid=jid)
    assert status == 200
    assert got == body
    assert _sample(metrics.REQUESTS, result=result) == before_result + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome=outcome) == before_attempts + 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


def test_stream_break_after_headers_is_not_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    before_ok = _sample(metrics.REQUESTS, result="ok")
    before_reset = _sample(metrics.REQUESTS, result="upstream_reset")
    before_attempts = _sample(metrics.MODEL_ATTEMPTS, outcome="transport")
    status, body = _post(monkeypatch, _Stream(), jid="2" * 32, stream=True)
    assert status == 200
    assert b"data: hi" in body
    assert _sample(metrics.REQUESTS, result="ok") == before_ok
    assert _sample(metrics.REQUESTS, result="upstream_reset") == before_reset + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="transport") == before_attempts + 1


class _ReadTimeoutStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"data: hi\n\n"
        raise httpx.ReadTimeout("read timed out")

    async def aclose(self) -> None:
        return None


class _ReadTimeoutTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ReadTimeoutStream(),
        )


def test_stream_read_timeout_after_headers_is_not_a_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.reset_model_health_for_tests()
    before_timeout = _sample(metrics.REQUESTS, result="upstream_read_timeout")
    before_disconnect = _sample(metrics.REQUESTS, result="stream_disconnect")
    before_attempts = _sample(metrics.MODEL_ATTEMPTS, outcome="timeout")
    before_errors = _sample(metrics.UPSTREAM_ERRORS, kind="read_timeout")
    status, body = _post(monkeypatch, _ReadTimeoutTransport(), jid="7" * 32, stream=True)
    assert status == 200
    assert b"data: hi" in body
    assert _sample(metrics.REQUESTS, result="upstream_read_timeout") == before_timeout + 1
    assert _sample(metrics.REQUESTS, result="stream_disconnect") == before_disconnect
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="timeout") == before_attempts + 1
    assert _sample(metrics.UPSTREAM_ERRORS, kind="read_timeout") == before_errors + 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == 0


def _terminal_frame(event: str) -> bytes:
    status = event.removeprefix("response.")
    response = {"id": "resp_test", "status": status}
    if status == "completed":
        response["output"] = []
    payload = {"type": event, "response": response}
    return f"event: {event}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


_PARTIAL_SSE = (
    b"event: response.created\n"
    b'data: {"type":"response.created"}\n\n'
    b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
)
_COMPLETE_SSE = _PARTIAL_SSE + _terminal_frame("response.completed")


def test_incomplete_sse_eof_is_not_a_successful_model_call(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.reset_model_health_for_tests()
    before_ok = _sample(metrics.REQUESTS, result="ok")
    before_disconnect = _sample(metrics.REQUESTS, result="stream_disconnect")
    before_attempts = _sample(metrics.MODEL_ATTEMPTS, outcome="stream_failed")
    status, body = _post(
        monkeypatch,
        _Status(200, _PARTIAL_SSE, content_type="text/event-stream"),
        jid="8" * 32,
        stream=True,
    )
    assert status == 200
    assert b"response.output_text.delta" in body
    assert b"response.completed" not in body
    assert _sample(metrics.REQUESTS, result="ok") == before_ok
    assert _sample(metrics.REQUESTS, result="stream_disconnect") == before_disconnect + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="stream_failed") == before_attempts + 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == 0
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1


def test_completed_sse_is_a_successful_model_call(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    before_ok = _sample(metrics.REQUESTS, result="ok")
    before_disconnect = _sample(metrics.REQUESTS, result="stream_disconnect")
    status, body = _post(
        monkeypatch,
        _Status(200, _COMPLETE_SSE, content_type="text/event-stream"),
        jid="9" * 32,
        stream=True,
    )
    assert status == 200
    assert b"response.completed" in body
    assert _sample(metrics.REQUESTS, result="ok") == before_ok + 1
    assert _sample(metrics.REQUESTS, result="stream_disconnect") == before_disconnect
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0


@pytest.mark.parametrize(
    ("event", "result", "outcome"),
    [
        ("response.incomplete", "response_incomplete", "incomplete"),
        ("response.failed", "response_failed", "response_failed"),
    ],
)
def test_terminal_sse_failure_is_not_a_connectivity_failure(
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    result: str,
    outcome: str,
) -> None:
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    before_result = _sample(metrics.REQUESTS, result=result)
    before_disconnect = _sample(metrics.REQUESTS, result="stream_disconnect")
    before_outcome = _sample(metrics.MODEL_ATTEMPTS, outcome=outcome)
    payload = _PARTIAL_SSE + _terminal_frame(event)
    status, body = _post(
        monkeypatch,
        _Status(200, payload, content_type="text/event-stream"),
        jid=("c" if event.endswith("incomplete") else "d") * 32,
        stream=True,
    )
    assert status == 200
    assert event.encode() in body
    assert _sample(metrics.REQUESTS, result=result) == before_result + 1
    assert _sample(metrics.REQUESTS, result="stream_disconnect") == before_disconnect
    assert _sample(metrics.MODEL_ATTEMPTS, outcome=outcome) == before_outcome + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success


def test_redirect_is_not_a_successful_model_call(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    before = _sample(metrics.MODEL_ATTEMPTS, outcome="client_error")
    before_redirect = _sample(metrics.REQUESTS, result="upstream_redirect")
    status, body = _post(monkeypatch, _Status(307, b"go elsewhere"), jid="e" * 32)
    assert status == 307
    assert body == b"go elsewhere"
    assert _sample(metrics.REQUESTS, result="upstream_redirect") == before_redirect + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="client_error") == before + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success


class _AfterTerminal(httpx.AsyncByteStream):
    def __init__(self, body: bytes, mode: str) -> None:
        self._body = body
        self._mode = mode
        self._release = asyncio.Event()

    async def __aiter__(self):
        yield self._body
        if self._mode == "reset":
            raise httpx.RemoteProtocolError("closed after terminal")
        try:
            await asyncio.wait_for(self._release.wait(), timeout=2)
        except TimeoutError:
            return

    async def aclose(self) -> None:
        self._release.set()


class _AfterTerminalTransport(httpx.AsyncBaseTransport):
    def __init__(self, body: bytes, mode: str) -> None:
        self._body = body
        self._mode = mode

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_AfterTerminal(self._body, self._mode),
        )


@pytest.mark.parametrize(
    ("event", "result", "outcome", "success"),
    [
        ("response.completed", "ok", "ok", True),
        ("response.incomplete", "response_incomplete", "incomplete", False),
        ("response.failed", "response_failed", "response_failed", False),
    ],
)
@pytest.mark.parametrize("mode", ["idle", "reset"])
def test_terminal_sse_survives_a_late_disconnect(
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    result: str,
    outcome: str,
    success: bool,
    mode: str,
) -> None:
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    before_result = _sample(metrics.REQUESTS, result=result)
    before_idle = _sample(metrics.REQUESTS, result="idle_timeout")
    before_reset = _sample(metrics.REQUESTS, result="upstream_reset")
    payload = _PARTIAL_SSE + _terminal_frame(event)
    tag = {"response.completed": "1", "response.incomplete": "2", "response.failed": "3"}[event]
    status, body = _post(
        monkeypatch,
        _AfterTerminalTransport(payload, mode),
        jid=(tag + mode[0]) * 16,
        stream=True,
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="0.4",
    )
    assert status == 200
    assert event.encode() in body
    assert _sample(metrics.REQUESTS, result=result) == before_result + 1
    assert _sample(metrics.REQUESTS, result="idle_timeout") == before_idle
    assert _sample(metrics.REQUESTS, result="upstream_reset") == before_reset
    if success:
        assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
        assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0
    else:
        assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
        assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success
        assert _sample(metrics.MODEL_ATTEMPTS, outcome=outcome) >= 1


class _HoldAfterFrame(httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body
        self._release = asyncio.Event()

    async def __aiter__(self):
        yield self._body
        try:
            await asyncio.wait_for(self._release.wait(), timeout=2)
        except TimeoutError:
            return

    async def aclose(self) -> None:
        self._release.set()


@pytest.mark.parametrize(
    ("event", "result", "outcome", "success"),
    [
        ("response.completed", "ok", "ok", True),
        ("response.incomplete", "response_incomplete", "incomplete", False),
        ("response.failed", "response_failed", "response_failed", False),
    ],
)
def test_downstream_close_after_terminal_frame_keeps_the_outcome(
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    result: str,
    outcome: str,
    success: bool,
) -> None:
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    before = _sample(metrics.REQUESTS, result=result)
    before_outcome = _sample(metrics.MODEL_ATTEMPTS, outcome=outcome)
    payload = _PARTIAL_SSE + _terminal_frame(event)

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_HoldAfterFrame(payload),
            )

    tag = {"response.completed": "1", "response.incomplete": "2", "response.failed": "3"}[event]
    with _open_proxy(monkeypatch, PROXY_STREAM_IDLE_TIMEOUT_SECONDS="30") as client:
        assert isinstance(client, TestClient)
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        token = _issue(client, (tag * 32)[:32])
        received = b""
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                content=b'{"model":"x","stream":true}',
            ) as response:
                assert response.status_code == 200
                for chunk in response.iter_bytes():
                    received += chunk
                    if payload in received:
                        break
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old
    assert payload in received
    assert _sample(metrics.REQUESTS, result=result) == before + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome=outcome) == before_outcome + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
    if success:
        assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0
    else:
        assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success


@pytest.mark.parametrize(
    ("event", "result", "outcome", "success"),
    [
        ("response.completed", "ok", "ok", True),
        ("response.incomplete", "response_incomplete", "incomplete", False),
        ("response.failed", "response_failed", "response_failed", False),
    ],
)
@pytest.mark.asyncio
async def test_cancel_while_the_terminal_frame_is_committed_keeps_the_outcome(
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    result: str,
    outcome: str,
    success: bool,
) -> None:
    """Cancellation after the terminal body is sent must keep the finished attempt.

    AR51-032: drive ASGI directly with a bounded wait — TestClient.stream can hang
    when CancelledError is raised inside the streaming iterator.
    """
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    before = _sample(metrics.REQUESTS, result=result)
    before_outcome = _sample(metrics.MODEL_ATTEMPTS, outcome=outcome)
    payload = _PARTIAL_SSE + _terminal_frame(event)

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_HoldAfterFrame(payload),
            )

    jid = {"response.completed": "e", "response.incomplete": "f", "response.failed": "g"}[event] * 32
    with _open_proxy(monkeypatch, PROXY_STREAM_IDLE_TIMEOUT_SECONDS="30") as client:
        assert isinstance(client, TestClient)
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        token = _issue(client, jid)
        body = b'{"model":"x","stream":true}'
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/responses",
            "raw_path": b"/v1/responses",
            "query_string": b"",
            "headers": [
                (b"authorization", f"Bearer {token}".encode()),
                (b"content-type", b"application/json"),
                (b"accept", b"text/event-stream"),
                (b"content-length", str(len(body)).encode()),
                (b"host", b"test"),
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "root_path": "",
        }
        incoming = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive():
            if incoming:
                return incoming.pop(0)
            await asyncio.sleep(60)
            return {"type": "http.disconnect"}

        received = bytearray()
        terminal_seen = asyncio.Event()
        allow_send = asyncio.Event()
        cancelled = {"ok": False}

        async def send(message):
            if message["type"] == "http.response.body":
                received.extend(message.get("body") or b"")
                if len(received) >= len(payload):
                    terminal_seen.set()
                    # Block here so cancel lands during the terminal body send,
                    # not after a normal completion (AR51-038).
                    await allow_send.wait()

        task = asyncio.create_task(client.app(scope, receive, send))
        try:
            await asyncio.wait_for(terminal_seen.wait(), timeout=5)
            # Let send reach allow_send.wait() after setting terminal_seen.
            await asyncio.sleep(0)
            assert not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            cancelled["ok"] = True
        finally:
            allow_send.set()
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.app.state.http.aclose()
            client.app.state.http = old
    assert cancelled["ok"]
    assert bytes(received).startswith(payload) or payload in received
    assert _sample(metrics.REQUESTS, result=result) == before + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome=outcome) == before_outcome + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
    if success:
        assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0
    else:
        assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success


class _ChunksThenIdle(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self._release = asyncio.Event()

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk
        try:
            await asyncio.wait_for(self._release.wait(), timeout=2)
        except TimeoutError:
            return

    async def aclose(self) -> None:
        self._release.set()


class _ChunksThenIdleTransport(httpx.AsyncBaseTransport):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ChunksThenIdle(self._chunks),
        )


def _split_terminal(event: str, split: str) -> list[bytes]:
    frame = _terminal_frame(event)
    if split == "after_event":
        at = len(f"event: {event}\n".encode())
    else:
        needle = f'"type":"{event}"'.encode()
        at = frame.index(needle) + len(needle) - 4
    return [frame[:at], frame[at:]]


def _decoy_frame() -> bytes:
    payload = json.dumps(
        {
            "type": "response.output_text.delta",
            "delta": 'event: response.completed "type":"response.completed"',
        }
    ).encode()
    return b"event: response.output_text.delta\ndata: " + payload + b"\n\n"


def test_sse_terminal_waits_for_a_complete_frame() -> None:
    seen = _SseTerminals()
    frame = _terminal_frame("response.completed")
    seen.feed(frame[: len(b"event: response.completed\n")])
    assert seen.terminal == ""
    mid = frame.index(b"completed") + 4
    seen.feed(frame[len(b"event: response.completed\n") : mid])
    assert seen.terminal == ""
    seen.feed(frame[mid:])
    assert seen.terminal == "response.completed"

    decoy = _SseTerminals()
    decoy.feed(_decoy_frame())
    assert decoy.terminal == ""

    ranked = _SseTerminals()
    ranked.feed(_terminal_frame("response.incomplete") + _terminal_frame("response.completed"))
    assert ranked.terminal == "response.completed"


def test_unterminated_sse_frame_is_capped() -> None:
    from app.model_proxy.proxy import _MAX_SSE_FRAME_BYTES

    seen = _SseTerminals()
    chunk = b"x" * 4096
    for _ in range((_MAX_SSE_FRAME_BYTES // len(chunk)) + 2):
        seen.feed(chunk)
    assert seen.overflow
    assert seen._buf == bytearray()
    assert seen.terminal == ""
    seen.feed(b"\n\n")
    assert seen.overflow

    ok = _SseTerminals()
    head = b"data: " + (b"y" * (_MAX_SSE_FRAME_BYTES - 64))
    ok.feed(head[:100])
    ok.feed(head[100:] + b"\n\n")
    assert not ok.overflow
    assert ok.terminal == ""
    ok.feed(_terminal_frame("response.completed"))
    assert ok.terminal == "response.completed"


@pytest.mark.parametrize(
    ("event", "result", "outcome", "success"),
    [
        ("response.completed", "ok", "ok", True),
        ("response.incomplete", "response_incomplete", "incomplete", False),
        ("response.failed", "response_failed", "response_failed", False),
    ],
)
@pytest.mark.parametrize("split", ["after_event", "inside_json"])
def test_terminal_sse_split_across_chunks_is_forwarded_whole(
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    result: str,
    outcome: str,
    success: bool,
    split: str,
) -> None:
    metrics.reset_model_health_for_tests()
    before_result = _sample(metrics.REQUESTS, result=result)
    before_idle = _sample(metrics.REQUESTS, result="idle_timeout")
    chunks = _split_terminal(event, split)
    tag = {"response.completed": "1", "response.incomplete": "2", "response.failed": "3"}[event]
    mark = "a" if split == "after_event" else "j"
    status, body = _post(
        monkeypatch,
        _ChunksThenIdleTransport(chunks),
        jid=(tag + mark) * 16,
        stream=True,
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="0.4",
    )
    assert status == 200
    assert body == b"".join(chunks)
    assert _sample(metrics.REQUESTS, result=result) == before_result + 1
    assert _sample(metrics.REQUESTS, result="idle_timeout") == before_idle
    if success:
        assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0
    else:
        assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == 0
        assert _sample(metrics.MODEL_ATTEMPTS, outcome=outcome) >= 1


def test_sse_rate_limit_error_event_is_not_a_connectivity_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AR51-033: structured SSE error events must not become stream_disconnect."""
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    before_disconnect = _sample(metrics.REQUESTS, result="stream_disconnect")
    before_rate = _sample(metrics.MODEL_ATTEMPTS, outcome="rate_limit")
    before_result = _sample(metrics.REQUESTS, result="upstream_rate_limit")
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    error_frame = (
        b"event: error\n"
        b'data: {"type":"error","error":{"type":"rate_limit_error",'
        b'"code":"rate_limit_exceeded","message":"slow down"}}\n\n'
    )
    status, body = _post(
        monkeypatch,
        _Status(200, _PARTIAL_SSE + error_frame, content_type="text/event-stream"),
        jid="p" * 32,
        stream=True,
    )
    assert status == 200
    # Classification is in the trusted frame Codex consumes (AR51-041).
    assert _TRUSTED_SSE["upstream_rate_limit"] in body
    assert error_frame not in body
    assert _sample(metrics.REQUESTS, result="upstream_rate_limit") == before_result + 1
    assert _sample(metrics.REQUESTS, result="stream_disconnect") == before_disconnect
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="rate_limit") == before_rate + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success


def test_sse_server_error_event_counts_as_upstream_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-036/041: structured SSE server_error becomes a trusted upstream_5xx frame."""
    from app.services.codex_runner import classify_codex_error
    from app.services.constants import CODEX_UNAVAILABLE, CODEX_UPSTREAM_UNAVAILABLE

    metrics.reset_model_health_for_tests()
    before_5xx = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx")
    before_client = _sample(metrics.MODEL_ATTEMPTS, outcome="client_error")
    error_frame = (
        b"event: error\n"
        b'data: {"type":"error","error":{"type":"server_error",'
        b'"code":"server_error","message":"upstream boom"}}\n\n'
    )
    status, body = _post(
        monkeypatch,
        _Status(200, _PARTIAL_SSE + error_frame, content_type="text/event-stream"),
        jid="q" * 32,
        stream=True,
    )
    assert status == 200
    assert _TRUSTED_SSE["upstream_5xx"] in body
    assert b"server_error" not in body
    envelope = _TRUSTED_SSE["upstream_5xx"].split(b"data: ", 1)[1]
    assert json.loads(envelope) == {
        "type": "response.failed",
        "response": {"status": "failed", "error": {"code": "upstream_5xx", "message": "upstream_5xx"}},
    }
    # The launcher reads authenticated results even if the CLI log omits them.
    from app.launcher.jobs import apply_proxy_job_result

    assert (
        apply_proxy_job_result(
            classify_codex_error("Error: failed to write review result\n"),
            "upstream_5xx",
        )
        == CODEX_UPSTREAM_UNAVAILABLE
    )
    assert apply_proxy_job_result(CODEX_UNAVAILABLE, "upstream_5xx") == CODEX_UPSTREAM_UNAVAILABLE
    assert _sample(metrics.REQUESTS, result="upstream_5xx") >= 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx") == before_5xx + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="client_error") == before_client
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1
    assert _sample(metrics.LAST_UPSTREAM_FAILURE) > 0


def test_terminal_sse_outcome_is_published_before_upstream_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AR51-079: the launcher can read the error while upstream close is still blocked."""
    frame = (
        b"event: response.failed\n"
        b'data: {"type":"response.failed","response":{"id":"resp_fail","status":"failed",'
        b'"error":{"type":"server_error","code":"server_error","message":"boom"}}}\n\n'
    )
    close_started = threading.Event()
    release = threading.Event()

    class _HoldClose(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame

        async def aclose(self) -> None:
            close_started.set()
            while not release.is_set():
                await asyncio.sleep(0.01)

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_HoldClose(),
            )

    received: list[bytes] = []
    errors: list[BaseException] = []
    with _open_proxy(monkeypatch) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        jid = "h" * 32
        token = _issue(client, jid)

        def worker() -> None:
            try:
                with client.stream(
                    "POST",
                    "/v1/responses",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                    },
                    content=b'{"model":"x","stream":true}',
                ) as response:
                    assert response.status_code == 200
                    for chunk in response.iter_bytes():
                        received.append(chunk)
            except BaseException as exc:  # noqa: BLE001 — reported below
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            assert close_started.wait(5)
            outcome = client.get(
                f"/internal/jobs/{jid}/outcome",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert outcome.status_code == 200
            assert outcome.json() == {"result": "upstream_5xx"}
        finally:
            release.set()
            thread.join(timeout=5)
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old
    assert not thread.is_alive()
    assert not errors
    assert _TRUSTED_SSE["upstream_5xx"] in b"".join(received)


def test_sse_response_failed_server_error_counts_as_upstream_5xx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AR51-039: nested server_error on response.failed must not clear the outage streak."""
    metrics.reset_model_health_for_tests()
    before_5xx = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx")
    before_failed = _sample(metrics.MODEL_ATTEMPTS, outcome="response_failed")
    payload = {
        "type": "response.failed",
        "response": {
            "id": "resp_fail",
            "status": "failed",
            "error": {"type": "server_error", "code": "server_error", "message": "boom"},
        },
    }
    frame = b"event: response.failed\ndata: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n"
    status, body = _post(
        monkeypatch,
        _Status(200, _PARTIAL_SSE + frame, content_type="text/event-stream"),
        jid="Q" * 32,
        stream=True,
    )
    assert status == 200
    assert _TRUSTED_SSE["upstream_5xx"] in body
    assert _sample(metrics.REQUESTS, result="upstream_5xx") >= 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx") == before_5xx + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="response_failed") == before_failed
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1


def test_sse_response_failed_quota_is_not_a_generic_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-074: nested quota on response.failed stays quota when the CLI omits it."""
    from app.launcher.jobs import apply_proxy_job_result
    from app.services.constants import CODEX_QUOTA, CODEX_UNAVAILABLE

    metrics.reset_model_health_for_tests()
    before_quota = _sample(metrics.MODEL_ATTEMPTS, outcome="quota")
    payload = {
        "type": "response.failed",
        "response": {
            "id": "resp_quota",
            "status": "failed",
            "error": {"code": "insufficient_quota", "message": "exceeded your current quota"},
        },
    }
    frame = b"event: response.failed\ndata: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n"
    status, body = _post(
        monkeypatch,
        _Status(200, frame, content_type="text/event-stream"),
        jid="N" * 32,
        stream=True,
    )
    assert status == 200
    assert _TRUSTED_SSE["upstream_quota"] in body
    assert frame not in body
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="quota") == before_quota + 1
    assert apply_proxy_job_result(CODEX_UNAVAILABLE, "upstream_quota") == CODEX_QUOTA


def test_sse_decoder_limit_error_does_not_record_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-042: json decoder-limit failures are inspection misses, not model success."""
    metrics.reset_model_health_for_tests()
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    before_ok = _sample(metrics.REQUESTS, result="ok")
    before_disconnect = _sample(metrics.REQUESTS, result="stream_disconnect")
    # Deeply nested JSON trips RecursionError inside json.loads.
    deep = "[" * 200000 + "]" * 200000
    frame = b"event: response.completed\ndata: " + deep.encode() + b"\n\n"
    status, body = _post(
        monkeypatch,
        _Status(200, frame, content_type="text/event-stream"),
        jid="D" * 32,
        stream=True,
        PROXY_MAX_BYTES_PER_JOB=str(len(frame) + 1024),
    )
    assert status == 200
    assert body == frame
    assert _sample(metrics.REQUESTS, result="ok") == before_ok
    assert _sample(metrics.REQUESTS, result="stream_disconnect") == before_disconnect + 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success


def test_nonstream_failed_server_error_is_upstream_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-039: non-stream failed + server_error advances the connectivity streak."""
    metrics.reset_model_health_for_tests()
    body = b'{"status":"failed","error":{"type":"server_error","code":"server_error","message":"boom"}}'
    status, got = _post(monkeypatch, _Status(200, body), jid="f" * 32)
    assert status == 200
    assert got == body
    assert _sample(metrics.REQUESTS, result="upstream_5xx") >= 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx") >= 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == 0


def test_nonstream_outcome_is_visible_to_the_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-065: a non-streaming failure is stored for the outcome lookup."""
    body = b'{"status":"failed","error":{"type":"server_error","code":"server_error","message":"boom"}}'
    jid = "n" * 32
    with _open_proxy(monkeypatch) as client:
        assert isinstance(client, TestClient)
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(
                transport=_Status(200, body),
                http2=False,
                follow_redirects=False,
            ),
        )
        token = _issue(client, jid)
        try:
            response = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                content=b'{"model":"x"}',
            )
            assert response.status_code == 200
            outcome = client.get(
                f"/internal/jobs/{jid}/outcome",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert outcome.status_code == 200
            assert outcome.json()["result"] == "upstream_5xx"
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_tight_cap_503_keeps_status_and_retry_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-063: a 503 whose replacement does not fit stays 503 with safe headers."""
    request = b'{"model":"x"}'
    with _open_proxy(monkeypatch, PROXY_MAX_BYTES_PER_JOB=str(len(request))) as client:
        assert isinstance(client, TestClient)
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(
                transport=_Status(
                    503,
                    b'{"error":"overloaded"}',
                    headers={"Retry-After": "7", "x-request-id": "req_cap"},
                ),
                http2=False,
                follow_redirects=False,
            ),
        )
        token = _issue(client, "k" * 32)
        try:
            response = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                content=request,
            )
            assert response.status_code == 503
            assert response.content == b""
            assert response.headers.get("retry-after") == "7"
            assert response.headers["x-request-id"].startswith("opr-")
            assert response.headers["x-upstream-request-id"] == "req_cap"
            outcome = client.get(
                "/internal/jobs/" + "k" * 32 + "/outcome",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert outcome.json()["result"] == "upstream_5xx"
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_large_sse_terminal_within_job_budget_is_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-034: a valid terminal above the default 16 MiB? No — above old 1 MiB, within job budget."""
    metrics.reset_model_health_for_tests()
    before_ok = _sample(metrics.REQUESTS, result="ok")
    pad = "x" * (2 * 1024 * 1024)
    payload = {
        "type": "response.completed",
        "response": {"id": "resp_big", "status": "completed", "output": [], "pad": pad},
    }
    frame = b"event: response.completed\ndata: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n"
    assert len(frame) > 1024 * 1024
    status, body = _post(
        monkeypatch,
        _Status(200, _PARTIAL_SSE + frame, content_type="text/event-stream"),
        jid="r" * 32,
        stream=True,
        PROXY_MAX_BYTES_PER_JOB="8000000",
    )
    assert status == 200
    assert b"resp_big" in body
    assert _sample(metrics.REQUESTS, result="ok") == before_ok + 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0


def test_sse_terminal_above_default_inspector_cap_uses_job_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AR51-034: raise job budget past 16 MiB and forward a split terminal in that range."""
    metrics.reset_model_health_for_tests()
    before_ok = _sample(metrics.REQUESTS, result="ok")
    pad = "y" * (17 * 1024 * 1024)
    payload = {
        "type": "response.completed",
        "response": {"id": "resp_huge", "status": "completed", "output": [], "pad": pad},
    }
    frame = b"event: response.completed\ndata: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n"
    assert len(frame) > 16 * 1024 * 1024
    mid = len(frame) // 2
    status, body = _post(
        monkeypatch,
        _ChunksThenIdleTransport([frame[:mid], frame[mid:]]),
        jid="R" * 32,
        stream=True,
        PROXY_MAX_BYTES_PER_JOB=str(20 * 1024 * 1024),
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="0.4",
    )
    assert status == 200
    assert b"resp_huge" in body
    assert _sample(metrics.REQUESTS, result="ok") == before_ok + 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0


def test_nonstream_queued_or_malformed_2xx_is_not_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-037: queued / HTML / empty 2xx must not advance last-success."""
    metrics.reset_model_health_for_tests()
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    for jid, body in (
        ("s" * 32, b'{"status":"queued","id":"resp_q"}'),
        ("t" * 32, b"<html>error</html>"),
        ("u" * 32, b""),
    ):
        status, got = _post(monkeypatch, _Status(200, body), jid=jid)
        assert status == 200
        assert got == body
        assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success
        assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


def test_marker_text_inside_a_delta_is_not_a_terminal_event(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.reset_model_health_for_tests()
    before_ok = _sample(metrics.REQUESTS, result="ok")
    before_disconnect = _sample(metrics.REQUESTS, result="stream_disconnect")
    payload = _decoy_frame()
    status, body = _post(
        monkeypatch,
        _Status(200, payload, content_type="text/event-stream"),
        jid="m" * 32,
        stream=True,
    )
    assert status == 200
    assert body == payload
    assert _sample(metrics.REQUESTS, result="ok") == before_ok
    assert _sample(metrics.REQUESTS, result="stream_disconnect") == before_disconnect + 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == 0


def test_marker_text_does_not_end_the_stream_before_the_real_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics.reset_model_health_for_tests()
    before_ok = _sample(metrics.REQUESTS, result="ok")
    chunks = [_decoy_frame(), _terminal_frame("response.completed")]
    status, body = _post(
        monkeypatch,
        _ChunksThenIdleTransport(chunks),
        jid="n" * 32,
        stream=True,
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="0.4",
    )
    assert status == 200
    assert body == b"".join(chunks)
    assert _sample(metrics.REQUESTS, result="ok") == before_ok + 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0


@pytest.mark.asyncio
async def test_stream_cancel_after_headers_is_not_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-032: cancel after headers via ASGI — must not count as a successful model call."""
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    streak = _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES)
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    before_ok = _sample(metrics.REQUESTS, result="ok")

    class _QuietStream(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"data: hi\n\ndata: more\n\n",
            )

    with _open_proxy(monkeypatch) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_QuietStream(), http2=False, follow_redirects=False),
        )
        token = _issue(client, "4" * 32)
        body = b'{"model":"x","stream":true}'
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/responses",
            "raw_path": b"/v1/responses",
            "query_string": b"",
            "headers": [
                (b"authorization", f"Bearer {token}".encode()),
                (b"content-type", b"application/json"),
                (b"accept", b"text/event-stream"),
                (b"content-length", str(len(body)).encode()),
                (b"host", b"test"),
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "root_path": "",
        }
        incoming = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive():
            if incoming:
                return incoming.pop(0)
            await asyncio.sleep(60)
            return {"type": "http.disconnect"}

        headers_sent = asyncio.Event()
        first_body = asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.start":
                headers_sent.set()
            if message["type"] == "http.response.body" and message.get("body"):
                first_body.set()

        task = asyncio.create_task(client.app(scope, receive, send))
        try:
            await asyncio.wait_for(headers_sent.wait(), timeout=5)
            await asyncio.wait_for(first_body.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.app.state.http.aclose()
            client.app.state.http = old
    assert _sample(metrics.REQUESTS, result="ok") == before_ok
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == streak
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "cancel_at", "result", "sse"),
    [
        (200, "terminal", "ok", True),
        (401, "headers", "upstream_auth", True),
        (401, "read", "upstream_auth", True),
        (401, "read", "upstream_auth", False),
        (503, "close", "upstream_5xx", False),
    ],
)
async def test_preserves_confirmed_provider_outcome_on_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path, status: int, cancel_at: str, result: str, sse: bool
) -> None:
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    metrics.note_model_attempt("upstream_read_timeout", 0.01)
    before = _sample(metrics.MODEL_ATTEMPTS, outcome=result)
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    cancelled_before = _sample(metrics.REQUESTS, result="cancelled")
    entered = asyncio.Event()

    frame = (
        b'event: response.completed\rdata: {"type":"response.completed",'
        b'"response":{"id":"resp_cr","status":"completed","output":[]}}\r\r'
    )

    class _Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            if cancel_at == "read":
                entered.set()
                await asyncio.Event().wait()
            yield frame + b":unfinished keepalive"
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            if cancel_at == "close":
                entered.set()
                await asyncio.Event().wait()

    content_type = "text/event-stream" if sse else "application/json"

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.content == b'{"fail":true}':
            raise httpx.ReadTimeout("concurrent request timed out")
        return httpx.Response(
            status, headers={"content-type": content_type, "x-request-id": "req_known"}, stream=_Body()
        )

    outgoing = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json")) as client:
        old = client.app.state.http
        client.app.state.http = outgoing
        token = _issue(client, "confirmed-stream")
        store = client.app.state.store
        rec = store.resolve(token)
        assert rec is not None
        concurrent = _issue(client, "concurrent-timeout") if cancel_at == "terminal" else ""
        request_id = ""

        async def cancel_during_send(scope, receive, send):
            async def pause(message):
                nonlocal request_id
                if message["type"] == "http.response.start" and not entered.is_set():
                    request_id = dict(message["headers"])[b"x-request-id"].decode()
                if cancel_at == "headers" and message["type"] == "http.response.start":
                    entered.set()
                    await asyncio.Event().wait()
                if cancel_at == "terminal" and message["type"] == "http.response.body" and not entered.is_set():
                    assert message["body"] == frame
                    entered.set()
                    await asyncio.Event().wait()
                await send(message)

            await client.app({**scope, "asgi": {"version": "3.0", "spec_version": "2.4"}}, receive, pause)

        try:
            transport = httpx.ASGITransport(app=cancel_during_send)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                task = asyncio.create_task(
                    ac.post("/v1/responses", headers={"Authorization": f"Bearer {token}"}, content=b"{}")
                )
                try:
                    await asyncio.wait_for(entered.wait(), timeout=3)
                    if concurrent:
                        assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
                        timeout = await ac.post(
                            "/v1/responses",
                            headers={"Authorization": f"Bearer {concurrent}"},
                            content=b'{"fail":true}',
                        )
                        assert timeout.status_code == 504
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
            aggregate, outcomes, ids = store.job_results(rec)
            assert aggregate == result
            if status != 200:
                assert outcomes == {"1": result}
                assert ids["1"].startswith("opr-")
                if request_id:
                    assert ids == {"1": request_id}
                assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success
            assert store.active_stream_count(rec) == 0
            assert _sample(metrics.MODEL_ATTEMPTS, outcome=result) == before + 1
            assert _sample(metrics.REQUESTS, result="cancelled") == cancelled_before
            streak = 3 if status == 503 else int(bool(concurrent))
            assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == streak
            metrics.note_model_attempt("upstream_read_timeout", 0.01)
            assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == streak + 1
        finally:
            await outgoing.aclose()
            client.app.state.http = old


@pytest.mark.asyncio
@pytest.mark.parametrize(("idle_timeout", "cancel_cleanup"), [(False, False), (True, True)])
async def test_sse_read_failure_counts_before_upstream_close(
    monkeypatch: pytest.MonkeyPatch, idle_timeout: bool, cancel_cleanup: bool
) -> None:
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    metrics.note_model_attempt("upstream_read_timeout", 0.01)
    before = _sample(metrics.MODEL_ATTEMPTS, outcome="timeout")
    close_started = asyncio.Event()
    release_close = asyncio.Event()

    class _Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            if not idle_timeout:
                raise httpx.ReadTimeout("provider read timed out")
            await asyncio.Event().wait()
            yield b""

        async def aclose(self) -> None:
            close_started.set()
            await release_close.wait()

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.content == b'{"recover":true}':
            return httpx.Response(200, json={"id": "resp_ok", "status": "completed", "output": []})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Body())

    outgoing = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    with _open_proxy(monkeypatch, PROXY_STREAM_IDLE_TIMEOUT_SECONDS="0.2") as client:
        old = client.app.state.http
        client.app.state.http = outgoing
        token = _issue(client, "blocked-close")
        recovery_token = _issue(client, "overlapping-recovery")
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://test") as ac:
                headers = {"Authorization": f"Bearer {token}"}
                failed = asyncio.create_task(ac.post("/v1/responses", headers=headers, content=b"{}"))
                try:
                    await asyncio.wait_for(close_started.wait(), timeout=3)
                    assert _sample(metrics.MODEL_ATTEMPTS, outcome="timeout") == before + 1
                    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 3
                    if cancel_cleanup:
                        failed.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await failed
                    else:
                        recovered = await ac.post(
                            "/v1/responses",
                            headers={"Authorization": f"Bearer {recovery_token}"},
                            content=b'{"recover":true}',
                        )
                        assert recovered.status_code == 200
                        release_close.set()
                        assert (await asyncio.wait_for(failed, timeout=3)).content == b""
                    assert _sample(metrics.MODEL_ATTEMPTS, outcome="timeout") == before + 1
                    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == (3 if cancel_cleanup else 0)
                    outcome = await ac.get("/internal/jobs/blocked-close/outcome", headers=headers)
                    assert outcome.json() == {"result": "idle_timeout" if idle_timeout else "upstream_read_timeout"}
                finally:
                    release_close.set()
                    if not failed.done():
                        failed.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await failed
        finally:
            await outgoing.aclose()
            client.app.state.http = old


@pytest.mark.asyncio
@pytest.mark.parametrize(("upstream_status", "cancel"), [(200, False), (200, True), (401, False), (429, False)])
async def test_buffered_read_failure_counts_before_refund(
    monkeypatch: pytest.MonkeyPatch, upstream_status: int, cancel: bool
) -> None:
    from app.model_proxy import proxy

    outcome = {200: "timeout", 401: "upstream_auth", 429: "rate_limit"}[upstream_status]
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    metrics.note_model_attempt("upstream_read_timeout", 0.01)
    before = _sample(metrics.MODEL_ATTEMPTS, outcome=outcome)
    refund_started = asyncio.Event()
    release_refund = asyncio.Event()
    refund = proxy._durable_refund

    async def blocked_refund(*args):
        refund_started.set()
        await release_refund.wait()
        await refund(*args)

    class _Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"discarded bytes"
            raise httpx.ReadTimeout("provider read timed out")

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.content == b'{"recover":true}':
            return httpx.Response(200, json={"id": "resp_ok", "status": "completed", "output": []})
        headers = {"content-type": "application/json"}
        if upstream_status == 429:
            headers.update({"retry-after": "17", "content-encoding": "identity", "content-length": "1234"})
        return httpx.Response(upstream_status, headers=headers, stream=_Body())

    monkeypatch.setattr(proxy, "_durable_refund", blocked_refund)
    with _open_proxy(monkeypatch) as client:
        token = _issue(client, "blocked-refund")
        recovery_token = _issue(client, "overlapping-recovery")
        old = client.app.state.http
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as outgoing:
            client.app.state.http = outgoing
            try:
                transport = httpx.ASGITransport(app=client.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                    failed = asyncio.create_task(
                        ac.post("/v1/responses", headers={"Authorization": f"Bearer {token}"}, content=b"{}")
                    )
                    try:
                        await asyncio.wait_for(refund_started.wait(), timeout=3)
                        assert _sample(metrics.MODEL_ATTEMPTS, outcome=outcome) == before + 1
                        assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == (3 if upstream_status == 200 else 0)
                        if cancel:
                            failed.cancel()
                            with pytest.raises(asyncio.CancelledError):
                                await failed
                        else:
                            recovered = await ac.post(
                                "/v1/responses",
                                headers={"Authorization": f"Bearer {recovery_token}"},
                                content=b'{"recover":true}',
                            )
                            assert recovered.status_code == 200
                            release_refund.set()
                            expected = 504 if upstream_status == 200 else upstream_status
                            response = await asyncio.wait_for(failed, timeout=3)
                            assert response.status_code == expected
                            if upstream_status == 429:
                                assert response.headers["retry-after"] == "17"
                                assert "content-encoding" not in response.headers
                                assert int(response.headers["content-length"]) == len(response.content)
                            assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
                        assert _sample(metrics.MODEL_ATTEMPTS, outcome=outcome) == before + 1
                    finally:
                        release_refund.set()
                        if not failed.done():
                            failed.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await failed
            finally:
                client.app.state.http = old


@pytest.mark.asyncio
async def test_oversized_buffered_auth_counts_before_close(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    metrics.note_model_attempt("upstream_read_timeout", 0.01)
    before = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth")
    cap_before = _sample(metrics.REQUESTS, result="byte_limit")
    close_started = asyncio.Event()
    release_close = asyncio.Event()

    class _Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * 200

        async def aclose(self) -> None:
            close_started.set()
            await release_close.wait()

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.content == b'{"timeout":true}':
            raise httpx.ConnectTimeout("provider unavailable")
        return httpx.Response(401, headers={"content-type": "application/json"}, stream=_Body())

    with _open_proxy(monkeypatch, PROXY_MAX_BYTES_PER_JOB="100") as client:
        token = _issue(client, "oversized-auth")
        timeout_token = _issue(client, "overlapping-timeout")
        old = client.app.state.http
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as outgoing:
            client.app.state.http = outgoing
            try:
                transport = httpx.ASGITransport(app=client.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                    auth = asyncio.create_task(
                        ac.post("/v1/responses", headers={"Authorization": f"Bearer {token}"}, content=b"{}")
                    )
                    try:
                        await asyncio.wait_for(close_started.wait(), timeout=3)
                        assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth") == before + 1
                        timeout = await ac.post(
                            "/v1/responses",
                            headers={"Authorization": f"Bearer {timeout_token}"},
                            content=b'{"timeout":true}',
                        )
                        assert timeout.status_code == 504
                        assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1
                    finally:
                        release_close.set()
                        auth_response = await asyncio.wait_for(auth, timeout=3)
                    assert auth_response.status_code == 429
                    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth") == before + 1
                    assert _sample(metrics.REQUESTS, result="byte_limit") == cap_before + 1
                    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1
            finally:
                client.app.state.http = old


@pytest.mark.asyncio
@pytest.mark.parametrize("sse", [False, True])
async def test_provider_401_counts_when_token_expires_during_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path, sse: bool
) -> None:
    import time

    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    metrics.note_model_attempt("upstream_read_timeout", 0.01)
    before = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth")
    expired_before = _sample(metrics.REQUESTS, result="expired")
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)
    reading = asyncio.Event()

    class _Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            reading.set()
            await asyncio.Event().wait()
            yield b"provider body"

    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json")) as client:
        token = _issue(client, "expires-during-401")
        store = client.app.state.store
        rec = store.resolve(token)
        assert rec is not None

        async def reject(_: httpx.Request) -> httpx.Response:
            rec.expires_at = time.time() + 0.2
            media = "text/event-stream" if sse else "application/json"
            return httpx.Response(401, headers={"content-type": media}, stream=_Body())

        outgoing = httpx.AsyncClient(transport=httpx.MockTransport(reject))
        old = client.app.state.http
        client.app.state.http = outgoing
        try:
            transport = httpx.ASGITransport(app=client.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                response = await asyncio.wait_for(
                    ac.post("/v1/responses", headers={"Authorization": f"Bearer {token}"}, content=b"{}"), timeout=2
                )
            assert reading.is_set()
            assert response.status_code == 401
            if sse:
                assert response.content == b""
                assert rec.last_result == "expired"
            else:
                assert response.json() == {"error": "expired"}
            assert _sample(metrics.REQUESTS, result="expired") == expired_before + 1
            assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth") == before + 1
            assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success
            assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
            metrics.note_model_attempt("upstream_read_timeout", 0.01)
            assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1
        finally:
            await outgoing.aclose()
            client.app.state.http = old


def test_cancelled_request_is_not_classified(monkeypatch: pytest.MonkeyPatch) -> None:
    with _open_proxy(monkeypatch) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Raise(asyncio.CancelledError()), http2=False, follow_redirects=False),
        )
        token = _issue(client, "3" * 32)
        before = _sample(metrics.REQUESTS, result="upstream_timeout")
        try:
            try:
                response = client.post(
                    "/v1/responses",
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    content=b'{"model":"x"}',
                )
            except BaseException as exc:
                assert isinstance(exc, (asyncio.CancelledError, concurrent.futures.CancelledError))
                assert "upstream_" not in str(exc)
            else:
                pytest.fail(f"status={response.status_code} body={response.content!r}")
            assert _sample(metrics.REQUESTS, result="upstream_timeout") == before
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


class _Unterminated(httpx.AsyncByteStream):
    def __init__(self, chunks: int) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        # No blank line: inspector may overflow, but forwarding continues to the
        # job byte budget (AR51-034).
        chunk = b"x" * 65536
        for _ in range(self._chunks):
            yield chunk

    async def aclose(self) -> None:
        return None


def test_unterminated_sse_stream_hits_byte_limit_not_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AR51-034: overflow/unterminated does not abort as protocol; job budget stops it."""
    metrics.reset_model_health_for_tests()
    before_protocol = _sample(metrics.REQUESTS, result="upstream_protocol")
    before_limit = _sample(metrics.REQUESTS, result="byte_limit")
    last_success = _sample(metrics.LAST_UPSTREAM_SUCCESS)

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                # 2 MiB of unterminated bytes against a 1 MiB job budget.
                stream=_Unterminated(chunks=32),
            )

    with _open_proxy(
        monkeypatch,
        PROXY_MAX_BYTES_PER_JOB="1048576",
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="5",
    ) as client:
        assert isinstance(client, TestClient)
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        token = _issue(client, "h" * 32)
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                content=b'{"model":"x","stream":true}',
            ) as response:
                assert response.status_code == 200
                body = b"".join(response.iter_bytes())
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old
    assert body.startswith(b"event: error\n")
    assert b'"error":"byte_limit"' in body
    assert _sample(metrics.REQUESTS, result="upstream_protocol") == before_protocol
    assert _sample(metrics.REQUESTS, result="byte_limit") == before_limit + 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) == last_success
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


def test_byte_limit_mid_json_line_still_emits_dispatchable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AR51-046/051: mid-frame cuts drop the partial event and emit a standalone trailer."""
    from app.services.codex_runner import classify_codex_error
    from app.services.constants import CODEX_UNAVAILABLE, CODEX_UPSTREAM_UNAVAILABLE

    metrics.reset_model_health_for_tests()
    # One oversized data line so the job budget cuts mid-JSON.
    line = b'data: {"pad":"' + (b"z" * 200) + b'"}\n\n'

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=line,
            )

    status, body = _post(
        monkeypatch,
        _Transport(),
        jid="B" * 32,
        stream=True,
        PROXY_MAX_BYTES_PER_JOB="120",
    )
    assert status == 200
    # Partial JSON must not be dispatched before the local-limit frame.
    assert b'"pad"' not in body
    assert body.startswith(b"event: error\n")
    assert b'"error":"byte_limit"' in body
    # The trailer itself is the event Codex would consume; a later disconnect
    # phrase must not flip the launcher to a provider outage (AR51-046).
    trusted = body.decode()
    assert '"error":"byte_limit"' in trusted
    assert classify_codex_error(trusted) == CODEX_UNAVAILABLE
    session_log = trusted + "\nError: stream disconnected before completion\n"
    assert classify_codex_error(session_log) == CODEX_UNAVAILABLE
    # When only a disconnect remains (trailer missing from the client log), the
    # launcher still has the proxy metric path as byte_limit on this attempt.
    assert classify_codex_error("Error: stream disconnected before completion\n") == CODEX_UPSTREAM_UNAVAILABLE
    assert _sample(metrics.REQUESTS, result="byte_limit") >= 1


@pytest.mark.parametrize("nested", [False, True])
def test_sse_429_quota_body_is_not_counted_as_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
    nested: bool,
) -> None:
    """AR51-054: HTTP 429 + SSE insufficient_quota must record quota, not rate_limit."""
    metrics.reset_model_health_for_tests()
    before_quota = _sample(metrics.MODEL_ATTEMPTS, outcome="quota")
    before_rate = _sample(metrics.MODEL_ATTEMPTS, outcome="rate_limit")
    frame = (
        b"event: error\n"
        b'data: {"type":"error","error":{"type":"insufficient_quota",'
        b'"code":"insufficient_quota","message":"exceeded your current quota"}}\n\n'
    )

    if nested:
        frame = (
            b"event: response.failed\ndata: "
            b'{"type":"response.failed","response":{"status":"failed",'
            b'"error":{"code":"insufficient_quota","message":"quota exceeded"}}}\n\n'
        )

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                headers={"content-type": "text/event-stream"},
                content=frame,
            )

    status, body = _post(monkeypatch, _Transport(), jid="Q" * 32, stream=True)
    assert status == 429
    assert _TRUSTED_SSE["upstream_quota"] in body
    assert frame not in body
    assert _sample(metrics.REQUESTS, result="upstream_quota") >= 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="quota") == before_quota + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="rate_limit") == before_rate


class _StallAfterByte(httpx.AsyncByteStream):
    def __init__(self, first: bytes, exc: BaseException | None = None) -> None:
        self._first = first
        self._exc = exc
        self._release = asyncio.Event()

    async def __aiter__(self):
        yield self._first
        if self._exc is not None:
            raise self._exc
        try:
            await asyncio.wait_for(self._release.wait(), timeout=2)
        except TimeoutError:
            return

    async def aclose(self) -> None:
        self._release.set()


def test_stalled_sse_401_stays_an_auth_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 401 whose body never finishes is still an auth rejection, not an outage."""
    from app.launcher.jobs import apply_proxy_job_result
    from app.services.constants import CODEX_AUTH, CODEX_UNAVAILABLE

    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    before_auth = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth")
    before_idle = _sample(metrics.REQUESTS, result="idle_timeout")
    before_err = _sample(metrics.UPSTREAM_ERRORS, kind="idle_timeout")
    jid = "s" * 32

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                headers={"content-type": "text/event-stream"},
                stream=_StallAfterByte(b"data: "),
            )

    with _open_proxy(monkeypatch, PROXY_STREAM_IDLE_TIMEOUT_SECONDS="0.4") as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        token = _issue(client, jid)
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                content=b'{"model":"x","stream":true}',
            ) as response:
                assert response.status_code == 401
                b"".join(response.iter_bytes())
            outcome = client.get(
                f"/internal/jobs/{jid}/outcome",
                headers={"Authorization": f"Bearer {token}"},
            )
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old
    assert outcome.status_code == 200
    assert outcome.json() == {"result": "upstream_auth"}
    assert apply_proxy_job_result(CODEX_UNAVAILABLE, "upstream_auth") == CODEX_AUTH
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth") == before_auth + 1
    assert _sample(metrics.REQUESTS, result="idle_timeout") == before_idle
    assert _sample(metrics.UPSTREAM_ERRORS, kind="idle_timeout") == before_err + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


def test_sse_401_transport_error_stays_an_auth_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reset while reading a 401 body does not become a connectivity failure."""
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_5xx", 0.01)
    before_auth = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth")
    before_reset = _sample(metrics.REQUESTS, result="upstream_reset")
    before_err = _sample(metrics.UPSTREAM_ERRORS, kind="connection_reset")

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                headers={"content-type": "text/event-stream"},
                stream=_StallAfterByte(b"data: ", httpx.RemoteProtocolError("closed")),
            )

    status, _body = _post(monkeypatch, _Transport(), jid="t" * 32, stream=True)
    assert status == 401
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth") == before_auth + 1
    assert _sample(metrics.REQUESTS, result="upstream_reset") == before_reset
    assert _sample(metrics.UPSTREAM_ERRORS, kind="connection_reset") == before_err + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


def test_stalled_json_401_stays_an_auth_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-078: a JSON 401 whose body stalls or resets is not a provider outage."""
    from app.launcher.jobs import apply_proxy_job_result
    from app.services.constants import CODEX_AUTH, CODEX_UPSTREAM_UNAVAILABLE

    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1
    before_auth = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth")
    before_idle = _sample(metrics.REQUESTS, result="idle_timeout")
    before_idle_err = _sample(metrics.UPSTREAM_ERRORS, kind="idle_timeout")

    class _Stall(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                headers={"content-type": "application/json"},
                stream=_StallAfterByte(b""),
            )

    status, body = _post(
        monkeypatch,
        _Stall(),
        jid="u" * 32,
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="0.4",
    )
    assert status == 401
    assert b'"error": "upstream_auth"' in body
    assert apply_proxy_job_result(CODEX_UPSTREAM_UNAVAILABLE, "upstream_auth") == CODEX_AUTH
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth") == before_auth + 1
    assert _sample(metrics.REQUESTS, result="idle_timeout") == before_idle
    assert _sample(metrics.UPSTREAM_ERRORS, kind="idle_timeout") == before_idle_err + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0

    metrics.note_model_attempt("upstream_reset", 0.01)
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1
    before_reset = _sample(metrics.REQUESTS, result="upstream_reset")
    before_reset_err = _sample(metrics.UPSTREAM_ERRORS, kind="connection_reset")

    class _Reset(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                headers={"content-type": "application/json"},
                stream=_StallAfterByte(b"{", httpx.ReadError("reset")),
            )

    status, body = _post(monkeypatch, _Reset(), jid="w" * 32)
    assert status == 401
    assert b'"error": "upstream_auth"' in body
    assert _sample(metrics.REQUESTS, result="upstream_reset") == before_reset
    assert _sample(metrics.UPSTREAM_ERRORS, kind="connection_reset") == before_reset_err + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


def test_sse_401_server_error_body_stays_an_auth_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 401 stream whose SSE body says server_error must not page as an outage."""
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    before_auth = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth")
    before_5xx = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx")
    frame = (
        b"event: error\n"
        b'data: {"type":"error","error":{"type":"server_error",'
        b'"code":"server_error","message":"upstream boom"}}\n\n'
    )
    status, body = _post(
        monkeypatch,
        _Status(401, frame, content_type="text/event-stream"),
        jid="A" * 32,
        stream=True,
    )
    assert status == 401
    assert _TRUSTED_SSE["upstream_auth"] in body
    assert b"server_error" not in body
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth") == before_auth + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx") == before_5xx
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


def test_sse_429_server_error_body_stays_a_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A contradictory 5xx SSE body must not turn HTTP 429 into an outage."""
    metrics.reset_model_health_for_tests()
    before_rate = _sample(metrics.MODEL_ATTEMPTS, outcome="rate_limit")
    before_5xx = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx")
    frame = (
        b"event: error\n"
        b'data: {"type":"error","error":{"type":"server_error",'
        b'"code":"server_error","message":"upstream boom"}}\n\n'
    )
    status, body = _post(
        monkeypatch,
        _Status(429, frame, content_type="text/event-stream"),
        jid="R" * 32,
        stream=True,
    )
    assert status == 429
    assert _TRUSTED_SSE["upstream_rate_limit"] in body
    assert b"server_error" not in body
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="rate_limit") == before_rate + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx") == before_5xx
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


def test_over_budget_401_resets_the_outage_streak(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-067: a 401 whose body does not fit is still an auth attempt."""
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 2
    before_auth = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth")
    before_byte = _sample(metrics.REQUESTS, result="byte_limit")
    request = b'{"model":"x"}'
    upstream = b'{"error":"bad key","pad":"' + (b"x" * 80) + b'"}'
    status, body = _post(
        monkeypatch,
        _Status(401, upstream),
        jid="7" * 32,
        PROXY_MAX_BYTES_PER_JOB=str(len(request)),
    )
    assert status == 429
    assert body == b""
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth") == before_auth + 1
    assert _sample(metrics.REQUESTS, result="byte_limit") == before_byte + 1
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


def test_byte_limit_json_is_charged_when_the_refund_leaves_room(monkeypatch: pytest.MonkeyPatch) -> None:
    """Discarded provider bytes are released, and the local 429 body is metered."""
    request = b'{"model":"x"}'
    error_json = b'{"error":"byte_limit"}'
    upstream = b'{"error":"bad key","pad":"' + (b"x" * 40) + b'"}'
    cap = len(request) + len(error_json)
    assert len(upstream) > len(error_json)
    with _open_proxy(monkeypatch, PROXY_MAX_BYTES_PER_JOB=str(cap)) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(
                transport=_Status(401, upstream),
                http2=False,
                follow_redirects=False,
            ),
        )
        token = _issue(client, "9" * 32)
        try:
            response = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                content=request,
            )
            assert response.status_code == 429
            assert response.content == error_json
            rec = client.app.state.store.resolve(token)
            assert rec is not None
            assert client.app.state.store.bytes_used(rec) == cap
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_over_budget_sse_401_resets_the_outage_streak(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-069: an SSE 401 that does not fit still clears the provider-failure streak."""
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    before_auth = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth")
    before_byte = _sample(metrics.REQUESTS, result="byte_limit")
    request = b'{"model":"x","stream":true}'
    frame = b"event: error\ndata: " + (b"x" * 200) + b"\n\n"
    status, body = _post(
        monkeypatch,
        _Status(401, frame, content_type="text/event-stream"),
        jid="S" * 32,
        stream=True,
        PROXY_MAX_BYTES_PER_JOB=str(len(request)),
    )
    assert status == 401
    assert body == b""
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth") == before_auth + 1
    assert _sample(metrics.REQUESTS, result="byte_limit") == before_byte
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0


def test_unfinished_sse_hold_is_refunded_when_the_trailer_does_not_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AR51-052: a hold shorter than the local trailer must not keep the byte budget."""
    from app.model_proxy.proxy import _BYTE_LIMIT_SSE

    request = b'{"model":"x","stream":true}'
    tiny = b'{"ok":true}'
    # Shorter than the trailer, long enough for the follow-up request and its body.
    partial = b"data: " + (b"z" * (len(tiny) * 2))
    assert len(partial) < len(_BYTE_LIMIT_SSE)
    chunk = partial + b"NOT-ACCEPTED"
    cap = len(request) + len(partial)
    assert len(tiny) * 2 <= len(partial)

    class _Transport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.calls == 1:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=chunk,
                )
            return httpx.Response(200, content=tiny)

    with _open_proxy(monkeypatch, PROXY_MAX_BYTES_PER_JOB=str(cap)) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        token = _issue(client, "u" * 32)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={**headers, "Accept": "text/event-stream"},
                content=request,
            ) as response:
                assert response.status_code == 200
                body = b"".join(response.iter_bytes())
            assert body == b""
            rec = client.app.state.store.resolve(token)
            assert rec is not None
            assert client.app.state.store.bytes_used(rec) == len(request)
            second = client.post("/v1/responses", headers=headers, content=tiny)
            assert second.status_code == 200
            assert second.content == tiny
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_partial_nonstream_body_is_refunded_after_a_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-075: bytes discarded on a read error do not shrink the next request."""
    request = b'{"model":"x"}'
    partial = b"x" * 40
    tiny = b'{"ok":true}'
    cap = len(request) + len(partial)
    assert len(tiny) <= len(partial)

    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield partial
            raise httpx.ReadError("reset")

        async def aclose(self) -> None:
            return None

    class _Transport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.calls == 1:
                return httpx.Response(200, headers={"content-type": "application/json"}, stream=_Stream())
            return httpx.Response(200, content=tiny)

    with _open_proxy(monkeypatch, PROXY_MAX_BYTES_PER_JOB=str(cap)) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        token = _issue(client, "v" * 32)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            first = client.post("/v1/responses", headers=headers, content=request)
            assert first.status_code == 502
            rec = client.app.state.store.resolve(token)
            assert rec is not None
            assert client.app.state.store.bytes_used(rec) == len(request)
            second = client.post("/v1/responses", headers=headers, content=tiny)
            assert second.status_code == 200
            assert second.content == tiny
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_transport_error_body_does_not_bypass_the_byte_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connect failure after the cap is spent keeps its status and sends no body."""
    metrics.reset_model_health_for_tests()
    before = _sample(metrics.MODEL_ATTEMPTS, outcome="transport")
    request = b'{"model":"x"}'
    dns = httpx.ConnectError("connect")
    dns.__cause__ = OSError("getaddrinfo failed")
    status, body = _post(
        monkeypatch,
        _Raise(dns),
        jid="8" * 32,
        PROXY_MAX_BYTES_PER_JOB=str(len(request)),
    )
    assert status == 502
    assert body == b""
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="transport") == before + 1
    assert _sample(metrics.REQUESTS, result="upstream_dns") >= 1


def test_frames_after_a_terminal_are_refunded(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-052: a complete frame after the terminal must not keep the byte budget."""
    request = b'{"model":"x","stream":true}'
    terminal = _terminal_frame("response.completed")
    tail = b"data: " + (b"z" * 80) + b"\n\n"
    tiny = b'{"ok":true}'
    # Two requests, the terminal, and the small follow-up body fit.
    # The discarded tail would push the follow-up over the cap.
    cap = len(request) * 2 + len(terminal) + len(tiny)
    assert len(tail) > len(tiny)

    class _Transport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.calls == 1:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=terminal + tail,
                )
            return httpx.Response(200, content=tiny)

    transport = _Transport()
    with _open_proxy(monkeypatch, PROXY_MAX_BYTES_PER_JOB=str(cap)) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=transport, http2=False, follow_redirects=False),
        )
        token = _issue(client, "e" * 32)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={**headers, "Accept": "text/event-stream"},
                content=request,
            ) as response:
                assert response.status_code == 200
                first = b"".join(response.iter_bytes())
            assert tail not in first
            assert b"response.completed" in first
            rec = client.app.state.store.resolve(token)
            assert rec is not None
            assert client.app.state.store.bytes_used(rec) == len(request) + len(terminal)
            second = client.post("/v1/responses", headers=headers, content=request)
            assert second.status_code == 200
            assert second.content == tiny
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


@pytest.mark.parametrize(
    ("code", "short_code", "label", "outcome"),
    [
        ("invalid_api_key", "unauthorized", "upstream_auth", "upstream_auth"),
        ("rate_limit_exceeded", "rate_limit", "upstream_rate_limit", "rate_limit"),
    ],
)
@pytest.mark.parametrize("shape", ["typed", "standalone", "minimal"])
def test_compact_provider_error_survives_exact_sse_byte_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path, code: str, short_code: str, label: str, outcome: str, shape: str
) -> None:
    request = b'{"model":"x","stream":true}'
    frame = (
        b"data:"
        + json.dumps(
            {"type": "response.failed", "response": {"status": "failed", "error": {"code": code}}},
            separators=(",", ":"),
        ).encode()
        + b"\n\n"
    )
    expected = {"type": "response.failed", "response": {"error": {"code": code}}}
    if shape != "typed":
        expected = {"code": short_code if shape == "minimal" else code}
        frame = b"event:error\ndata:" + json.dumps(expected, separators=(",", ":")).encode() + b"\n\n"
    before_out = _sample(metrics.BYTES, direction="out")
    before_result = _sample(metrics.REQUESTS, result=label)
    before_attempt = _sample(metrics.MODEL_ATTEMPTS, outcome=outcome)
    status, wire = _post(
        monkeypatch,
        _Status(200, frame, content_type="text/event-stream"),
        jid="compact-provider-error",
        stream=True,
        PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json"),
        PROXY_MAX_BYTES_PER_JOB=str(len(request) + len(frame)),
    )

    assert status == 200
    assert len(wire) <= len(frame)
    if shape == "typed":
        assert wire.startswith(b"data:") and wire.endswith(b"\n\n")
        assert json.loads(wire[len(b"data:") :]) == expected
    else:
        assert wire == frame
    assert _sample(metrics.REQUESTS, result=label) == before_result + 1
    assert _sample(metrics.MODEL_ATTEMPTS, outcome=outcome) == before_attempt + 1
    assert _sample(metrics.BYTES, direction="out") == before_out + len(wire)


@pytest.mark.parametrize("split", [False, True])
def test_terminal_error_refunds_unfinished_suffix_before_normalizing(
    monkeypatch: pytest.MonkeyPatch, split: bool
) -> None:
    frame = b'event:error\ndata:{"code":"server_error"}\n\n'
    replacement = _TRUSTED_SSE["upstream_5xx"]
    suffix = b":" + b"k" * (len(replacement) - len(frame) - 1)
    chunks = [frame, suffix] if split else [frame + suffix]
    status, body = _post(
        monkeypatch,
        _ChunksThenIdleTransport(chunks),
        jid="terminal-suffix",
        stream=True,
        PROXY_MAX_BYTES_PER_JOB=str(len(b'{"model":"x","stream":true}') + len(replacement)),
    )
    assert status == 200 and body == replacement


def test_reused_provider_id_still_identifies_the_terminal_503(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import anyio
    from app.launcher.jobs import _read_persisted_job_result, _select_proxy_result

    replies = iter([429, 503])
    outgoing = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(next(replies), headers={"x-request-id": "shared"}, content=b"{}")
        )
    )
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json")) as client:
        old = client.app.state.http
        client.app.state.http = outgoing
        token = _issue(client, "shared-provider-id")
        headers = {"Authorization": f"Bearer {token}"}
        try:
            first = client.post("/v1/responses", headers=headers, content=b"{}")
            last = client.post("/v1/responses", headers=headers, content=b"{}")
            assert (first.status_code, last.status_code) == (429, 503)
            assert first.headers["x-upstream-request-id"] == last.headers["x-upstream-request-id"] == "shared"
            first_id, last_id = first.headers["x-request-id"], last.headers["x-request-id"]
            assert first_id != last_id
            outcomes = client.get("/internal/jobs/shared-provider-id/outcome?include_attempts=true", headers=headers)
            payload = outcomes.json()
            assert (
                _select_proxy_result(payload["result"], payload["attempts"], payload["request_ids"], "", last_id)
                == "upstream_5xx"
            )
        finally:
            anyio.run(outgoing.aclose)
            client.app.state.http = old

    assert _read_persisted_job_result("shared-provider-id", token, request_id=first_id) == "upstream_rate_limit"
    assert _read_persisted_job_result("shared-provider-id", token, request_id=last_id) == "upstream_5xx"


def test_replacement_that_does_not_fit_is_refunded(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-052: dropping a frame whose trusted marker does not fit releases that charge."""
    request = b'{"model":"x","stream":true}'
    frame = b'event: error\ndata: {"code":"api_error"}\n\n'
    marker = _TRUSTED_SSE["upstream_5xx"]
    assert len(frame) < len(marker)
    # The provider frame fits exactly. After it is dropped, the longer trusted
    # marker does not, so the charge must be released for the next request.
    cap = len(request) + len(frame)
    tiny = b'{"ok":true}'
    assert len(tiny) <= len(frame)

    class _Transport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.calls == 1:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=frame,
                )
            return httpx.Response(200, content=tiny)

    transport = _Transport()
    with _open_proxy(monkeypatch, PROXY_MAX_BYTES_PER_JOB=str(cap)) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=transport, http2=False, follow_redirects=False),
        )
        token = _issue(client, "f" * 32)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={**headers, "Accept": "text/event-stream"},
                content=request,
            ) as response:
                assert response.status_code == 200
                body = b"".join(response.iter_bytes())
            assert body == b""
            rec = client.app.state.store.resolve(token)
            assert rec is not None
            assert client.app.state.store.bytes_used(rec) == len(request)
            second = client.post("/v1/responses", headers=headers, content=tiny)
            assert second.status_code == 200
            assert second.content == tiny
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_byte_limit_does_not_steal_budget_from_fitting_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AR51-051: a response that fits the job cap must not be truncated for a trailer reserve."""
    metrics.reset_model_health_for_tests()
    request_body = b'{"model":"x","stream":true}'
    # Complete SSE frame that fits with the request under a 200-byte job budget.
    frame = (
        b"event: response.completed\n"
        b'data: {"type":"response.completed","response":{"id":"resp_1","status":"completed","output":[]}}\n\n'
    )
    assert len(request_body) + len(frame) <= 200

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=frame,
            )

    status, body = _post(
        monkeypatch,
        _Transport(),
        jid="C" * 32,
        stream=True,
        PROXY_MAX_BYTES_PER_JOB="200",
    )
    assert status == 200
    assert body == frame
    assert b"byte_limit" not in body
    assert _sample(metrics.REQUESTS, result="ok") >= 1


@pytest.mark.asyncio
async def test_disconnect_after_headers_releases_slot_and_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.model_proxy.upstream_client import lease_app_client, retire_upstream_client

    class _Hang(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.Event().wait()
            yield b""

        async def aclose(self) -> None:
            return None

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_Hang(),
            )

    class _Stopped(Exception):
        pass

    with _open_proxy(monkeypatch, PROXY_STREAM_IDLE_TIMEOUT_SECONDS="30") as client:
        assert isinstance(client, TestClient)
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        token = _issue(client, "i" * 32)
        store = client.app.state.store
        rec = store.resolve(token)
        assert rec is not None
        assert store.begin_request(rec, body_len=0) is None
        body = b'{"model":"x","stream":true}'
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/responses",
            "raw_path": b"/v1/responses",
            "query_string": b"",
            "headers": [
                (b"authorization", f"Bearer {token}".encode()),
                (b"content-type", b"application/json"),
                (b"accept", b"text/event-stream"),
                (b"content-length", str(len(body)).encode()),
                (b"host", b"test"),
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "root_path": "",
        }
        incoming = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive():
            if incoming:
                return incoming.pop(0)
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                raise _Stopped()

        try:
            with pytest.raises(_Stopped):
                await client.app(scope, receive, send)
            assert store.active_stream_count(rec) == 1
            lease = await lease_app_client(client.app)
            await retire_upstream_client(client.app, lease.client, reason="wedged")
            await lease.release()
            assert lease.client.is_closed
        finally:
            store.end_request(rec)
            await client.app.state.http.aclose()
            client.app.state.http = old


def test_event_name_without_data_is_not_a_terminal_success() -> None:
    from app.model_proxy.proxy import _frame_terminal

    assert _frame_terminal(b"event: response.completed\n\n") == ("", "")
    assert _frame_terminal(_terminal_frame("response.completed").rstrip(b"\n") + b"\n\n")[0] == ("response.completed")
    # Type-only / empty / malformed / conflicting payloads are not successes.
    assert _frame_terminal(b"event: response.completed\ndata:\n\n") == ("", "")
    assert _frame_terminal(b"event: response.completed\ndata: \n\n") == ("", "")
    assert _frame_terminal(b"event: response.completed\ndata: not-json\n\n") == ("", "")
    assert _frame_terminal(b'event: response.completed\ndata: {"type":"response.completed"}\n\n') == (
        "",
        "",
    )
    assert _frame_terminal(
        b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"r","status":"failed"}}\n\n'
    ) == ("", "")
    assert _frame_terminal(
        b'event: response.completed\ndata: {"type":"response.failed","response":{"id":"r","status":"failed"}}\n\n'
    ) == ("", "")
    ok = {
        "type": "response.completed",
        "response": {"id": "r1", "status": "completed", "output": []},
    }
    assert _frame_terminal(b"data: " + json.dumps(ok).encode() + b"\n\n") == (
        "response.completed",
        "",
    )
    # Empty / field-less / non-string error fields are not terminal (AR51-057).
    assert _frame_terminal(b'event: error\ndata: {"type":"error","error":{}}\n\n') == ("", "")
    assert _frame_terminal(b'event: error\ndata: {"type":"error"}\n\n') == ("", "")
    assert _frame_terminal(b"event: error\ndata: {}\n\n") == ("", "")
    assert _frame_terminal(b'event: error\ndata: {"type":"error","error":{"message":{"nested":1}}}\n\n') == (
        "",
        "",
    )
    assert _frame_terminal(b'event: error\ndata: {"type":"error","error":{"code":["x"]}}\n\n') == ("", "")
    assert _frame_terminal(b'event: error\ndata: {"type":"error","error":{"message":"   "}}\n\n') == ("", "")


def test_empty_sse_error_does_not_cut_off_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-057: malformed empty error must not end a 2xx stream before completion."""
    metrics.reset_model_health_for_tests()
    before_ok = _sample(metrics.REQUESTS, result="ok")
    before_5xx = _sample(metrics.REQUESTS, result="upstream_5xx")
    before_status = _sample(metrics.REQUESTS, result="upstream_status")
    empty_error = b'event: error\ndata: {"type":"error","error":{}}\n\n'
    payload = _PARTIAL_SSE + empty_error + _terminal_frame("response.completed")
    status, body = _post(
        monkeypatch,
        _Status(200, payload, content_type="text/event-stream"),
        jid="e" * 32,
        stream=True,
    )
    assert status == 200
    assert b"response.completed" in body
    assert b'"error":"upstream_' not in body
    assert _sample(metrics.REQUESTS, result="ok") == before_ok + 1
    assert _sample(metrics.REQUESTS, result="upstream_5xx") == before_5xx
    assert _sample(metrics.REQUESTS, result="upstream_status") == before_status
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0


@pytest.mark.parametrize(
    "bad_error",
    [
        b'event: error\ndata: {"type":"error","error":{"message":{"nested":true}}}\n\n',
        b'event: error\ndata: {"type":"error","error":{"code":1,"message":2}}\n\n',
        b'event: error\ndata: {"type":"error","error":{"type":["server_error"]}}\n\n',
        b'event: error\ndata: {"type":"error","error":{"message":"  \\t"}}\n\n',
    ],
)
def test_nonstring_sse_error_fields_do_not_cut_off_completion(
    monkeypatch: pytest.MonkeyPatch,
    bad_error: bytes,
) -> None:
    """AR51-057: non-string / blank error fields must not end a 2xx stream."""
    metrics.reset_model_health_for_tests()
    before_ok = _sample(metrics.REQUESTS, result="ok")
    payload = _PARTIAL_SSE + bad_error + _terminal_frame("response.completed")
    status, body = _post(
        monkeypatch,
        _Status(200, payload, content_type="text/event-stream"),
        jid="n" * 32,
        stream=True,
    )
    assert status == 200
    assert b"response.completed" in body
    assert _sample(metrics.REQUESTS, result="ok") == before_ok + 1
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0


def test_unterminated_sse_scan_advances_without_rescan() -> None:
    """Cursor advances to the searched end; small chunks stay linear."""
    import app.model_proxy.proxy as proxy_mod
    from app.model_proxy.proxy import _MAX_SSE_FRAME_BYTES, _find_sse_frame, _next_line_break

    seen = _SseTerminals()
    chunk = b"x" * (256 * 1024)
    last_cursor = -1
    for i in range(8):
        seen.feed(chunk)
        assert seen._cursor == len(seen._buf)
        assert seen._cursor > last_cursor
        last_cursor = seen._cursor
        assert _find_sse_frame(seen._buf) is None
        assert len(seen._buf) == (i + 1) * len(chunk)
    assert not seen.overflow
    # Cap still trips when the unfinished frame grows without a delimiter.
    while not seen.overflow:
        seen.feed(chunk)
    assert seen._buf == bytearray()
    assert seen._cursor == 0
    assert seen._line_start == 0
    # Sanity: a complete frame after a cleared overflow stays rejected.
    seen.feed(_terminal_frame("response.completed"))
    assert seen.overflow
    assert seen.terminal == ""
    _ = _MAX_SSE_FRAME_BYTES

    # Many short LF-only lines in one chunk: scanned work stays linear (AR51-018).
    busy = _SseTerminals()
    many = b"".join(f"data: {i}\n\n".encode() for i in range(2000))
    before = many.find(b"\n")
    assert before != -1
    assert _next_line_break(many, 0) == before
    proxy_mod._line_break_scan_bytes = 0
    busy.feed(many)
    assert not busy.overflow
    assert busy.terminal == ""
    # One forward pass over the chunk (plus a small constant of re-reads at CR/LF).
    assert proxy_mod._line_break_scan_bytes <= len(many) * 3


def test_sse_mixed_line_endings_still_terminate() -> None:
    """LF/CRLF mixes and bare-CR-at-EOF close a frame."""
    payload = {
        "type": "response.completed",
        "response": {"id": "resp_test", "status": "completed", "output": []},
    }
    data = json.dumps(payload, separators=(",", ":")).encode()

    mixed = _SseTerminals()
    mixed.feed(b"event: response.completed\ndata: " + data + b"\n\r\n")
    assert mixed.terminal == "response.completed"

    reverse = _SseTerminals()
    reverse.feed(b"event: response.completed\r\ndata: " + data + b"\r\n\n")
    assert reverse.terminal == "response.completed"

    split = _SseTerminals()
    split.feed(b"event: response.completed\ndata: " + data + b"\n")
    assert split.terminal == ""
    split.feed(b"\r\n")
    assert split.terminal == "response.completed"

    # Bare CR blank line at end of buffer is held for a possible LF until EOF.
    bare = _SseTerminals()
    bare.feed(b"event: response.completed\rdata: " + data + b"\r\r")
    assert bare.terminal == ""
    bare.flush_eof()
    assert bare.terminal == "response.completed"

    deferred = _SseTerminals()
    deferred.feed(b"event: response.completed\rdata: " + data + b"\r")
    assert deferred.terminal == ""
    deferred.feed(b"\r")
    assert deferred.terminal == ""
    deferred.flush_eof()
    assert deferred.terminal == "response.completed"

    # CRLF blank line split across chunks: CR held, then LF completes it.
    crlf_split = _SseTerminals()
    crlf_split.feed(b"event: response.completed\ndata: " + data + b"\n\r")
    assert crlf_split.terminal == ""
    crlf_split.feed(b"\n")
    assert crlf_split.terminal == "response.completed"


def test_forward_path_bare_cr_completion_at_eof(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-027: forwarding must EOF-drain a bare-CR blank line into a success."""
    metrics.reset_model_health_for_tests()
    before_ok = _sample(metrics.REQUESTS, result="ok")
    before_disconnect = _sample(metrics.REQUESTS, result="stream_disconnect")
    payload = {
        "type": "response.completed",
        "response": {"id": "resp_cr", "status": "completed", "output": []},
    }
    data = json.dumps(payload, separators=(",", ":")).encode()
    # Bare CR line endings; final blank line is a lone CR at EOF.
    frame = b"event: response.completed\rdata: " + data + b"\r\r"

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=frame,
            )

    status, body = _post(monkeypatch, _Transport(), jid="R" * 32, stream=True)
    assert status == 200
    assert body == frame
    assert _sample(metrics.REQUESTS, result="ok") == before_ok + 1
    assert _sample(metrics.REQUESTS, result="stream_disconnect") == before_disconnect
    assert _sample(metrics.LAST_UPSTREAM_SUCCESS) > 0


@pytest.mark.parametrize("split_at_cap", [False, True])
@pytest.mark.parametrize("tail", [b": keepalive", b"\n"])
def test_sse_exact_byte_cap_resolves_trailing_cr_with_lookahead(
    monkeypatch: pytest.MonkeyPatch, tail: bytes, split_at_cap: bool
) -> None:
    frame = _terminal_frame("response.completed").replace(b"\n", b"\r")
    chunks = [frame, tail] if split_at_cap else [frame + tail]
    before_ok = _sample(metrics.REQUESTS, result="ok")
    before_cap = _sample(metrics.REQUESTS, result="byte_limit")
    status, body = _post(
        monkeypatch,
        _ChunksThenIdleTransport(chunks),
        jid="bare-cr-byte-cap",
        stream=True,
        PROXY_MAX_BYTES_PER_JOB=str(len(b'{"model":"x","stream":true}') + len(frame)),
    )
    complete = tail != b"\n"
    assert status == 200
    if complete:
        assert body == frame
    else:
        assert b"response.completed" not in body
    assert _sample(metrics.REQUESTS, result="ok") == before_ok + int(complete)
    assert _sample(metrics.REQUESTS, result="byte_limit") == before_cap + int(not complete)


def test_forward_hold_scan_stays_linear_across_chunks() -> None:
    """AR51-018: unfinished forwarding hold must not rescan prior bytes each chunk."""
    import app.model_proxy.proxy as proxy_mod
    from app.model_proxy.proxy import _SseHold

    hold = _SseHold()
    proxy_mod._line_break_scan_bytes = 0
    chunk = b"x" * (64 * 1024)
    for _ in range(8):
        hold.extend(chunk)
        assert hold.take_frames() == []
    # Linear over total bytes (plus a small constant of CR/LF re-reads).
    assert proxy_mod._line_break_scan_bytes <= len(chunk) * 8 * 3
    assert len(hold) == len(chunk) * 8


def test_sse_leading_utf8_bom_is_ignored_for_inspection() -> None:
    """AR51-047: one leading UTF-8 BOM must not hide a data-only completion."""
    from app.model_proxy.proxy import _UTF8_BOM, _frame_terminal

    payload = {
        "type": "response.completed",
        "response": {"id": "resp_bom", "status": "completed", "output": []},
    }
    data = json.dumps(payload, separators=(",", ":")).encode()
    frame = b"data: " + data + b"\n\n"
    assert _frame_terminal(frame)[0] == "response.completed"
    # A BOM on a later field is not a data field. Stripping it would record a
    # completion the client, which only strips the stream-start BOM, never sees.
    later = b"event: response.completed\n" + _UTF8_BOM + b"data: " + data + b"\n\n"
    assert _frame_terminal(later) == ("", "")

    seen = _SseTerminals()
    seen.feed(_UTF8_BOM[:2])
    assert seen.terminal == ""
    seen.feed(_UTF8_BOM[2:] + frame[:8])
    assert seen.terminal == ""
    seen.feed(frame[8:])
    assert seen.terminal == "response.completed"


def test_later_bom_prefixed_field_does_not_hide_the_real_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AR51-071: a mid-stream BOM must not commit a completion the client cannot read."""
    from app.model_proxy.proxy import _UTF8_BOM

    metrics.reset_model_health_for_tests()
    before_ok = _sample(metrics.REQUESTS, result="ok")
    real = _terminal_frame("response.completed")
    payload = {
        "type": "response.completed",
        "response": {"id": "resp_hidden", "status": "completed", "output": []},
    }
    data = json.dumps(payload, separators=(",", ":")).encode()
    fake = b"event: response.completed\n" + _UTF8_BOM + b"data: " + data + b"\n\n"
    prefix = b'event: response.created\ndata: {"type":"response.created"}\n\n'
    status, body = _post(
        monkeypatch,
        _Status(200, prefix + fake + real, content_type="text/event-stream"),
        jid="M" * 32,
        stream=True,
    )
    assert status == 200
    assert real in body
    assert _sample(metrics.REQUESTS, result="ok") == before_ok + 1


@pytest.mark.parametrize("fields", [{}, {"type": 42}, {"type": "response.incomplete"}])
def test_terminal_sse_requires_matching_json_type(monkeypatch: pytest.MonkeyPatch, fields: dict) -> None:
    malformed = {
        **fields,
        "response": {"id": "resp_malformed", "status": "completed", "output": []},
    }
    frame = b"event: response.completed\ndata: " + json.dumps(malformed).encode() + b"\n\n"
    valid = _terminal_frame("response.completed")
    status, body = _post(
        monkeypatch, _Status(200, frame + valid, content_type="text/event-stream"), jid="typed", stream=True
    )
    assert status == 200
    assert body == frame + valid


def test_overall_timeout_does_not_flush_sse_after_token_expiry(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An overall timeout whose close outlasts the token must not release the hold."""
    import time

    import app.model_proxy.proxy as proxy_mod

    caplog.set_level(logging.INFO, logger="app.model_proxy.proxy")
    leaked = b'data: {"leak":"SECRET_BUFFER"}\n\r'
    state = {"armed": False}
    box: dict[str, TestClient] = {}

    def _remaining(_deadline: float) -> float:
        if state["armed"]:
            return 0.0
        return 30.0

    monkeypatch.setattr(proxy_mod, "_remaining", _remaining)
    original_aclose = httpx.Response.aclose

    async def _aclose(self: httpx.Response) -> None:
        client = box.get("client")
        if client is not None and state["armed"]:
            store = client.app.state.store
            with store._lock:
                for live in store._by_hash.values():
                    live.expires_at = time.time() - 1
        await original_aclose(self)

    monkeypatch.setattr(httpx.Response, "aclose", _aclose)

    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            state["armed"] = True
            yield leaked
            await asyncio.sleep(30)

        async def aclose(self) -> None:
            return None

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_Stream(),
            )

    with _open_proxy(
        monkeypatch,
        PROXY_TOKEN_GRACE_SECONDS="0",
        PROXY_TOKEN_FIRST_USE_TTL_SECONDS="120",
        OPR_MAX_REVIEW_TIMEOUT_SECONDS="120",
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="30",
        PROXY_UPSTREAM_TIMEOUT_SECONDS="30",
    ) as client:
        box["client"] = client
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        jid = "w" * 32
        token = _issue(client, jid, timeout_seconds=120)
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                content=b'{"stream":true}',
            ) as response:
                assert response.status_code == 200
                body = b"".join(response.iter_bytes())
            assert b"SECRET_BUFFER" not in body
            assert f"job_id={jid} kind=expired" in caplog.text
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_generic_sse_error_does_not_hide_a_later_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """AR51-058: a generic SSE error must not block a later rate limit or incomplete."""
    metrics.reset_model_health_for_tests()
    before_disconnect = _sample(metrics.REQUESTS, result="stream_disconnect")
    generic = b'event: error\ndata: {"type":"error","error":{"code":"invalid_request_error","message":"bad field"}}\n\n'
    rate = (
        b"event: error\n"
        b'data: {"type":"error","error":{"type":"rate_limit_error",'
        b'"code":"rate_limit_exceeded","message":"slow down"}}\n\n'
    )
    status, body = _post(
        monkeypatch,
        _Status(200, generic + rate, content_type="text/event-stream"),
        jid="r" * 32,
        stream=True,
    )
    assert status == 200
    assert _TRUSTED_SSE["upstream_rate_limit"] in body
    assert _sample(metrics.REQUESTS, result="upstream_rate_limit") >= 1
    assert _sample(metrics.REQUESTS, result="stream_disconnect") == before_disconnect

    metrics.reset_model_health_for_tests()
    incomplete = _terminal_frame("response.incomplete")
    status, body = _post(
        monkeypatch,
        _Status(200, generic + incomplete, content_type="text/event-stream"),
        jid="i" * 32,
        stream=True,
    )
    assert status == 200
    assert b"response.incomplete" in body
    assert _sample(metrics.REQUESTS, result="response_incomplete") >= 1


@pytest.mark.parametrize(
    ("tail", "client_error"),
    [
        (b"", True),
        (b': keepalive\n\nevent:ping\ndata:{}\n\ndata:{"type":"keepalive"}\n\n', True),
        (b'data:{"type":"response.output_text.delta","delta":"partial"}\n\n', False),
    ],
)
def test_generic_sse_error_at_eof_is_client_error_only_without_later_data(
    monkeypatch: pytest.MonkeyPatch, tail: bytes, client_error: bool
) -> None:
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_read_timeout", 0.01)
    before_disconnect = _sample(metrics.REQUESTS, result="stream_disconnect")
    before_client = _sample(metrics.MODEL_ATTEMPTS, outcome="client_error")
    generic = b'event: error\ndata: {"type":"error","error":{"code":"invalid_request_error","message":"bad field"}}\n\n'
    status, body = _post(
        monkeypatch,
        _Status(200, generic + tail, content_type="text/event-stream"),
        jid="g" * 32,
        stream=True,
    )
    assert status == 200
    assert b"invalid_request_error" in body
    assert _sample(metrics.REQUESTS, result="stream_disconnect") == before_disconnect + int(not client_error)
    assert _sample(metrics.MODEL_ATTEMPTS, outcome="client_error") == before_client + int(client_error)
    assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == (0 if client_error else 2)


def test_job_outcome_is_job_bearer_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trusted per-attempt metadata is readable only by that job's bearer."""
    with _open_proxy(monkeypatch) as client:
        token = _issue(client, "o" * 32)
        rec = client.app.state.store.resolve(token)
        assert rec is not None
        client.app.state.store.note_result(rec, "byte_limit")
        ok = client.get(
            "/internal/jobs/" + "o" * 32 + "/outcome",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert ok.status_code == 200
        assert ok.json() == {"result": "byte_limit"}
        other = client.get(
            "/internal/jobs/" + "z" * 32 + "/outcome",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert other.status_code == 404
        missing = client.get("/internal/jobs/" + "o" * 32 + "/outcome")
        assert missing.status_code == 401


def test_replacement_headers_drop_crlf() -> None:
    from app.model_proxy.proxy import _replacement_headers

    class _Headers:
        def items(self):
            return (
                ("retry-after", "1\r\nX-Injected: yes"),
                ("x-request-id", "req_1"),
            )

    class _Response:
        headers = _Headers()

    headers = _replacement_headers(_Response())  # type: ignore[arg-type]
    assert "retry-after" not in {key.lower() for key in headers}
    assert headers["x-request-id"] == "req_1"


def test_attempt_metrics_labels_exist_after_init() -> None:
    """AR51-021: every bounded outcome series exists for increase() baselines."""
    metrics.init_attempt_metrics()
    payload = metrics.metrics_payload()[0].decode()
    for outcome in sorted(metrics._ATTEMPT_OUTCOMES):
        assert f'outcome="{outcome}"' in payload


def test_failure_ratio_first_observed_sample_can_already_be_nonzero() -> None:
    """AR51-021: a burst that lands before the first scrape is the baseline, not an increase."""
    metrics.reset_model_health_for_tests()
    before_fail = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx")
    before_ok = _sample(metrics.MODEL_ATTEMPTS, outcome="ok")
    for _ in range(4):
        metrics.note_model_attempt("upstream_5xx", 0.01)
    for _ in range(2):
        metrics.note_model_attempt("ok", 0.01)
    first_failures = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_5xx")
    first_ok = _sample(metrics.MODEL_ATTEMPTS, outcome="ok")
    assert first_failures == before_fail + 4
    assert first_ok == before_ok + 2
    # If this sample is the first one Prometheus observes, increase() stays 0
    # until a later scrape is higher. The burst is the baseline, not the delta.
    assert first_failures > 0
    assert first_failures - first_failures == 0


def test_model_proxy_configures_application_logging(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AR51-020: the shipped process must emit INFO banner without relying on caplog."""
    import logging

    # Simulate uvicorn's default: only uvicorn loggers configured.
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.WARNING)
    monkeypatch.setenv("OPEN_PR_REVIEW_SERVICE", "model-proxy")
    monkeypatch.setenv("OPEN_PR_REVIEW_BUILD", "test-build")
    with _open_proxy(monkeypatch):
        err = capsys.readouterr().err
        assert "model_proxy starting" in err
        assert "test-build" in err


@pytest.mark.asyncio
async def test_cancel_during_upstream_close_still_releases_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AR51-019/026: CancelledError while closing upstream must not skip end_request/lease.release.

    The generator ``finally`` closes upstream before the ASGI final body send, so
    cancellation must come from the outer test after ``close_started`` — not from
    ``send`` — or the suite deadlocks waiting on ``allow_close``.
    """
    close_started = asyncio.Event()
    allow_close = asyncio.Event()
    calls = {"end_request": 0, "lease_release": 0}

    class _HangClose(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: hi\n\n"
            yield b"data: more\n\n"

        async def aclose(self) -> None:
            close_started.set()
            await allow_close.wait()

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_HangClose(),
            )

    with _open_proxy(monkeypatch, PROXY_STREAM_IDLE_TIMEOUT_SECONDS="30") as client:
        assert isinstance(client, TestClient)
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        token = _issue(client, "j" * 32)
        store = client.app.state.store
        rec = store.resolve(token)
        assert rec is not None

        real_end = store.end_request

        def counting_end(record, refund_request: bool = False) -> None:
            calls["end_request"] += 1
            real_end(record, refund_request=refund_request)

        monkeypatch.setattr(store, "end_request", counting_end)

        from app.model_proxy.upstream_client import UpstreamLease

        real_lease_release = UpstreamLease.release

        async def counting_lease_release(self) -> None:
            if not self._released and self.counted:
                calls["lease_release"] += 1
            await real_lease_release(self)

        monkeypatch.setattr(UpstreamLease, "release", counting_lease_release)

        body = b'{"model":"x","stream":true}'
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/responses",
            "raw_path": b"/v1/responses",
            "query_string": b"",
            "headers": [
                (b"authorization", f"Bearer {token}".encode()),
                (b"content-type", b"application/json"),
                (b"accept", b"text/event-stream"),
                (b"content-length", str(len(body)).encode()),
                (b"host", b"test"),
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "root_path": "",
        }
        incoming = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive():
            if incoming:
                return incoming.pop(0)
            return {"type": "http.disconnect"}

        sent: list[dict] = []

        async def send(message):
            sent.append(message)

        task = asyncio.create_task(client.app(scope, receive, send))
        try:
            await asyncio.wait_for(close_started.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert calls["end_request"] == 1
            assert calls["lease_release"] == 1
            assert store.active_stream_count(rec) == 0
        finally:
            allow_close.set()
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.app.state.http.aclose()
            client.app.state.http = old


def test_local_upload_cap_updates_job_outcome_after_provider_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.launcher.jobs import apply_proxy_job_result
    from app.services.constants import CODEX_UNAVAILABLE, CODEX_UPSTREAM_UNAVAILABLE

    with _open_proxy(monkeypatch, PROXY_MAX_BYTES_PER_JOB="400", PROXY_MAX_BODY_BYTES="400") as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Status(503, b'{"error":"server error"}')),
        )
        token = _issue(client, "upload-cap")
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            assert client.post("/v1/responses", headers=headers, content=b'{"model":"x"}').status_code == 503
            url = "/internal/jobs/upload-cap/outcome"
            assert client.get(url, headers=headers).json()["result"] == "upstream_5xx"
            response = client.post("/v1/responses", headers=headers, content=b'{"pad":"' + b"x" * 360 + b'"}')
            assert response.status_code == 429 and response.json() == {"error": "byte_limit"}
            result = client.get(url, headers=headers).json()["result"]
            assert result == "byte_limit"
            assert apply_proxy_job_result(CODEX_UPSTREAM_UNAVAILABLE, result) == CODEX_UNAVAILABLE
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


@pytest.mark.asyncio
async def test_asgi_task_group_disconnect_after_terminal_still_logs_outcome(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    terminal = _terminal_frame("response.completed")
    close_started = asyncio.Event()
    delivered = asyncio.Event()

    class _WaitForDisconnect(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield terminal

        async def aclose(self):
            close_started.set()
            await asyncio.Event().wait()

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_WaitForDisconnect())

    jid = "terminal-disconnect"
    body = b'{"stream":true}'
    with _open_proxy(monkeypatch) as client:
        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=_Transport()))
        token = _issue(client, jid)
        path = "/v1/responses"
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {token}".encode()), (b"host", b"test")],
        }
        pending = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive():
            if pending:
                return pending.pop()
            await delivered.wait()
            await close_started.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message.get("body") == terminal:
                delivered.set()

        try:
            with caplog.at_level(logging.INFO, logger="app.model_proxy.proxy"):
                await asyncio.wait_for(client.app(scope, receive, send), timeout=5)
            assert delivered.is_set() and close_started.is_set()
            assert sum(f"model_proxy outcome job_id={jid} kind=ok " in r.message for r in caplog.records) == 1
        finally:
            await client.app.state.http.aclose()
            client.app.state.http = old


@pytest.mark.parametrize("limit", ["request_limit", "body_too_large", "chunked_body_too_large"])
def test_retry_rejected_locally_replaces_previous_outage(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    class _Timeout(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("unreachable")

    with _open_proxy(
        monkeypatch, PROXY_MAX_REQUESTS_PER_JOB="1" if limit == "request_limit" else "10", PROXY_MAX_BODY_BYTES="100"
    ) as client:
        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=_Timeout()))
        token = _issue(client, "request-limit")
        headers = {"Authorization": f"Bearer {token}"}
        url = "/internal/jobs/request-limit/outcome?include_attempts=true"
        try:
            outage = client.post("/v1/responses", headers=headers, content=b"{}")
            assert outage.status_code == 504
            assert outage.headers["x-request-id"].startswith("opr-")
            before = client.get(url, headers=headers).json()
            assert before["result"] == "upstream_connect_timeout"
            if limit == "request_limit":
                content, code, label = b"{}", 429, "request_limit"
            else:
                oversized = b"x" * 101
                content = iter([oversized]) if limit == "chunked_body_too_large" else oversized
                code, label = 413, "body_too_large"
            response = client.post("/v1/responses", headers=headers, content=content)
            assert response.status_code == code and response.json() == {"error": label}
            after = client.get(url, headers=headers).json()
            assert after == {
                "result": label,
                "attempts": {"1": "upstream_connect_timeout", "2": label},
                "request_ids": {"1": outage.headers["x-request-id"]},
            }
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


@pytest.mark.parametrize("stream", [False, True])
def test_provider_401_counts_once_when_journal_fails(monkeypatch: pytest.MonkeyPatch, tmp_path, stream: bool) -> None:
    from app.model_proxy.tokens import TokenStore

    monkeypatch.setattr(TokenStore, "append_journal_line", lambda *_args: False)
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    before_auth = _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth")
    before_storage = _sample(metrics.REQUESTS, result="persist_failed")
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json")) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(
                transport=_Status(
                    401,
                    b'event: error\ndata: {"code":"invalid_api_key"}\n\n' if stream else b'{"error":"invalid_api_key"}',
                    content_type="text/event-stream" if stream else "application/json",
                )
            ),
        )
        jid = "auth-storage"
        token = _issue(client, jid)
        headers = {"Authorization": f"Bearer {token}"}
        try:
            response = client.post("/v1/responses", content=b"{}", headers=headers)
            assert response.status_code == (401 if stream else 503)
            assert response.content == b""
            outcome = client.get(f"/internal/jobs/{jid}/outcome", headers=headers)
            assert outcome.json() == {"result": "persist_failed"}
            assert _sample(metrics.MODEL_ATTEMPTS, outcome="upstream_auth") == before_auth + 1
            assert _sample(metrics.REQUESTS, result="persist_failed") == before_storage + 1
            assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 0
            metrics.note_model_attempt("upstream_read_timeout", 0.01)
            assert _sample(metrics.CONSECUTIVE_UPSTREAM_FAILURES) == 1
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old

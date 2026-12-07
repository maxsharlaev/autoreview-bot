"""ARB32-001..004: body bound, output cap, wall-clock deadlines, Accept-Encoding identity."""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import os
import socket
import struct
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

ISSUER = "test-issuer-token-32chars-ok!!"


def _base_env(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    env = {
        "PROXY_ISSUER_TOKEN": ISSUER,
        "OPENAI_API_KEY": "sk-test-upstream-default-key",
        "PROXY_OWNER_ACME_OPENAI_API_KEY": "sk-test-upstream-acme-key",
        "OPR_MAX_REVIEW_TIMEOUT_SECONDS": "600",
        "PROXY_TOKEN_GRACE_SECONDS": "30",
        "PROXY_MAX_BODY_BYTES": "4096",
        "PROXY_MAX_REQUESTS_PER_JOB": "50",
        "PROXY_MAX_BYTES_PER_JOB": "20000",
        "PROXY_MAX_CONCURRENT_PER_JOB": "4",
        "PROXY_STREAM_IDLE_TIMEOUT_SECONDS": "5",
        "PROXY_UPSTREAM_TIMEOUT_SECONDS": "5",
        "PROXY_UPSTREAM_HOST": "api.openai.com",
        "PROXY_UPSTREAM_SCHEME": "https",
        "PROXY_PROVIDER": "openai",
    }
    env.update(overrides)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def _issuer_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {ISSUER}"}


def _issue(client: TestClient, jid: str, **body) -> str:
    payload = {"timeout_seconds": 60, **body}
    r = client.post(f"/internal/jobs/{jid}/token", headers=_issuer_headers(), json=payload)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _open_proxy(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> TestClient:
    _base_env(monkeypatch, **overrides)
    from app.model_proxy.main import app

    return TestClient(app)


def _serve(handler: Callable[[socket.socket], None]) -> tuple[threading.Thread, int, threading.Event]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = int(sock.getsockname()[1])
    ready = threading.Event()
    stop = threading.Event()

    def _run() -> None:
        ready.set()
        sock.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                handler(conn)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
        try:
            sock.close()
        except OSError:
            pass

    thread = threading.Thread(target=_run, name="fake-upstream", daemon=True)
    thread.start()
    assert ready.wait(2)
    return thread, port, stop


def _read_http_request(conn: socket.socket, *, limit: int = 1 << 20) -> bytes:
    conn.settimeout(5.0)
    data = b""
    while b"\r\n\r\n" not in data and len(data) < limit:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    header, _, _rest = data.partition(b"\r\n\r\n")
    for line in header.split(b"\r\n")[1:]:
        if line.lower().startswith(b"content-length:"):
            try:
                need = int(line.split(b":", 1)[1].strip())
            except ValueError:
                need = 0
            body = data[len(header) + 4 :]
            while len(body) < need:
                more = conn.recv(4096)
                if not more:
                    break
                body += more
            break
    return data


def _stop_server(thread: threading.Thread, stop: threading.Event) -> None:
    stop.set()
    thread.join(timeout=2)


def _rebind_upstream(client: TestClient, *, http: httpx.AsyncClient | None = None) -> httpx.AsyncClient:
    """Refresh settings/provider from current env and optionally replace http client."""
    from app.model_proxy.providers import build_provider
    from app.model_proxy.settings import load_settings
    from app.model_proxy.tokens import TokenStore

    settings = load_settings()
    client.app.state.settings = settings
    client.app.state.provider = build_provider(settings)
    client.app.state.store = TokenStore(settings)
    old = client.app.state.http
    if http is not None:
        client.app.state.http = http
    return old


# ---------------------------------------------------------------------------
# ARB32-001
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_bounded_body_rejects_content_length(monkeypatch: pytest.MonkeyPatch) -> None:
    _base_env(monkeypatch)
    from app.model_proxy.proxy import read_bounded_body
    from starlette.requests import Request

    body_chunks_read = {"n": 0}

    async def receive():
        body_chunks_read["n"] += 1
        return {"type": "http.request", "body": b"x" * 10, "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/responses",
        "raw_path": b"/v1/responses",
        "query_string": b"",
        "headers": [
            (b"content-length", b"99999"),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 123),
        "server": ("test", 80),
    }
    request = Request(scope, receive)
    body, err = await read_bounded_body(request, max_bytes=100, idle_timeout=5.0, overall_timeout=30.0)
    assert body is None
    assert err is not None
    assert err.status_code == 413
    assert body_chunks_read["n"] == 0


@pytest.mark.asyncio
async def test_read_bounded_body_chunked_aborts(monkeypatch: pytest.MonkeyPatch) -> None:
    _base_env(monkeypatch)
    from app.model_proxy.proxy import read_bounded_body
    from starlette.requests import Request

    chunks = [b"a" * 40, b"b" * 40, b"c" * 40]
    state = {"i": 0}

    async def receive():
        i = state["i"]
        if i >= len(chunks):
            return {"type": "http.request", "body": b"", "more_body": False}
        state["i"] = i + 1
        return {"type": "http.request", "body": chunks[i], "more_body": i + 1 < len(chunks)}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/responses",
        "raw_path": b"/v1/responses",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 123),
        "server": ("test", 80),
    }
    request = Request(scope, receive)
    body, err = await read_bounded_body(request, max_bytes=64, idle_timeout=5.0, overall_timeout=30.0)
    assert body is None
    assert err is not None
    assert err.status_code == 413


def test_body_too_large_via_content(monkeypatch: pytest.MonkeyPatch) -> None:
    with _open_proxy(monkeypatch, PROXY_MAX_BODY_BYTES="100") as client:
        tok = _issue(client, "a" * 32)
        r = client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            content=b"x" * 200,
        )
        assert r.status_code == 413
        assert r.json()["error"] == "body_too_large"


# ---------------------------------------------------------------------------
# ARB32-002
# ---------------------------------------------------------------------------


def test_output_cap_non_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    with _open_proxy(monkeypatch, PROXY_MAX_BYTES_PER_JOB="80", PROXY_MAX_BODY_BYTES="40") as client:
        tok = _issue(client, "c" * 32)
        payload = b'{"model":"x"}'

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"pad": "y" * 200})

        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        # Restore token store record after rebind wiped store
        tok = _issue(client, "c" * 32)
        try:
            r = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                content=payload,
            )
            assert r.status_code == 429
            assert r.json()["error"] == "byte_limit"
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_output_cap_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    with _open_proxy(monkeypatch, PROXY_MAX_BYTES_PER_JOB="100", PROXY_MAX_BODY_BYTES="40") as client:
        body = b'{"model":"x","stream":true}'

        def handler(request: httpx.Request) -> httpx.Response:
            data = b"data: " + (b"z" * 500) + b"\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data)

        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        tok = _issue(client, "d" * 32)
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                content=body,
            ) as resp:
                assert resp.status_code == 200
                received = b"".join(resp.iter_bytes())
            # Incomplete upstream frame is dropped; a standalone byte_limit SSE
            # frame is emitted without forcing the metered counter past max.
            assert received.startswith(b"event: error\n")
            assert b'"error":"byte_limit"' in received
            assert b"data: z" not in received
            rec = client.app.state.store.resolve(tok)
            assert rec is not None
            assert client.app.state.store.bytes_used(rec) <= 100
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_output_cap_concurrent_same_job(monkeypatch: pytest.MonkeyPatch) -> None:
    with _open_proxy(
        monkeypatch,
        PROXY_MAX_BYTES_PER_JOB="150",
        PROXY_MAX_BODY_BYTES="20",
        PROXY_MAX_CONCURRENT_PER_JOB="4",
    ) as client:
        body = b'{"m":1}'

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"Q" * 200, headers={"content-type": "application/json"})

        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        tok = _issue(client, "e" * 32)
        results: list[httpx.Response] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                results.append(
                    client.post(
                        "/v1/responses",
                        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                        content=body,
                    )
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        try:
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert not errors
            assert len(results) == 2
            bodies = []
            for r in results:
                if r.status_code == 200:
                    bodies.append(r.content)
                else:
                    assert r.status_code == 429
                    # A sibling may still hold the bytes needed for the error body.
                    assert r.content in (b"", b'{"error":"byte_limit"}')
            for b in bodies:
                assert len(b) < 200
            rec = client.app.state.store.resolve(tok)
            assert rec is not None
            assert client.app.state.store.bytes_used(rec) <= 150
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_consume_bytes_out_atomic_unit() -> None:
    from app.model_proxy.settings import ProxySettings
    from app.model_proxy.tokens import TokenStore

    settings = ProxySettings(
        issuer_token="x" * 32,
        default_upstream_key="sk",
        owner_upstream_keys={},
        legacy_owner_upstream_keys={},
        upstream_host="api.openai.com",
        upstream_scheme="https",
        provider="openai",
        max_review_timeout_seconds=600,
        token_grace_seconds=0,
        token_first_use_ttl_seconds=120,
        max_body_bytes=1000,
        max_requests_per_job=100,
        max_bytes_per_job=100,
        max_concurrent_per_job=10,
        stream_idle_timeout_seconds=5.0,
        upstream_timeout_seconds=5.0,
    )
    store = TokenStore(settings)
    issued = store.issue(job_id="z" * 32, timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    assert store.begin_request(rec, body_len=0) is None
    results: list[int] = []

    def worker() -> None:
        total = 0
        for _ in range(50):
            total += store.consume_bytes_out(rec, 3)
        results.append(total)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(results) == 100
    assert store.bytes_used(rec) == 100
    store.end_request(rec)


def test_refund_and_try_consume_out_is_atomic() -> None:
    """Failed charge must roll back the refund so undelivered bytes stay metered."""
    from app.model_proxy.settings import ProxySettings
    from app.model_proxy.tokens import TokenStore

    settings = ProxySettings(
        issuer_token="x" * 32,
        default_upstream_key="sk",
        owner_upstream_keys={},
        legacy_owner_upstream_keys={},
        upstream_host="api.openai.com",
        upstream_scheme="https",
        provider="openai",
        max_review_timeout_seconds=600,
        token_grace_seconds=0,
        token_first_use_ttl_seconds=120,
        max_body_bytes=1000,
        max_requests_per_job=100,
        max_bytes_per_job=100,
        max_concurrent_per_job=10,
        stream_idle_timeout_seconds=5.0,
        upstream_timeout_seconds=5.0,
    )
    store = TokenStore(settings)
    issued = store.issue(job_id="y" * 32, timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    assert store.begin_request(rec, body_len=0) is None
    assert store.consume_bytes_out(rec, 90) == 90
    # Refunding 5 leaves 85 used; asking for 20 still exceeds the 100 cap.
    assert store.refund_and_try_consume_out(rec, 5, 20) is False
    assert store.bytes_used(rec) == 90
    assert store.refund_and_try_consume_out(rec, 5, 10) is True
    assert store.bytes_used(rec) == 95
    store.note_result(rec, "byte_limit")
    store.note_result(rec, "ok")
    assert rec.last_result == "byte_limit"
    store.note_result(rec, "upstream_5xx")
    assert rec.last_result == "upstream_5xx"
    # A later local cap is a different request and must stay visible.
    store.note_result(rec, "byte_limit")
    assert rec.last_result == "byte_limit"
    store.note_result(rec, "stream_disconnect")
    assert rec.last_result == "stream_disconnect"
    store.note_result(rec, "byte_limit")
    assert rec.last_result == "byte_limit"
    store.note_result(rec, "upstream_5xx")
    store.note_result(rec, "cancelled")
    assert rec.last_result == "upstream_5xx"
    store.note_result(rec, "cancelled")
    store.note_result(rec, "upstream_dns")
    assert rec.last_result == "upstream_dns"
    issued_later = store.issue(job_id="z" * 32, timeout_seconds=60)
    later = store.resolve(issued_later.token)
    assert later is not None
    assert store.begin_request(later, body_len=0) is None
    store.note_result(later, "cancelled")
    store.note_result(later, "upstream_5xx")
    assert later.last_result == "upstream_5xx"
    # A later attempt that succeeds recovers the outage. The local cap after that
    # is the failure the launcher should see.
    store.note_result(later, "ok")
    assert later.last_result == "ok"
    store.note_result(later, "byte_limit")
    assert later.last_result == "byte_limit"
    issued_ok = store.issue(job_id="o" * 32, timeout_seconds=60)
    completed = store.resolve(issued_ok.token)
    assert completed is not None
    assert store.begin_request(completed, body_len=0) is None
    store.note_result(completed, "ok")
    sibling_a = store.open_attempt(completed)
    sibling_b = store.open_attempt(completed)
    store.note_result(completed, "upstream_5xx", attempt=sibling_a)
    store.note_result(completed, "upstream_rate_limit", attempt=sibling_b)
    assert completed.last_result == "upstream_rate_limit"
    store.end_request(rec)
    store.end_request(later)
    store.end_request(completed)
    issued_pair = store.issue(job_id="q" * 32, timeout_seconds=60)
    pair = store.resolve(issued_pair.token)
    assert pair is not None
    assert store.begin_request(pair, body_len=0) is None
    earlier = store.open_attempt(pair)
    later_sibling = store.open_attempt(pair)
    store.note_result(pair, "upstream_quota", attempt=earlier)
    store.note_result(pair, "upstream_5xx", attempt=later_sibling)
    assert pair.last_result == "upstream_quota"
    store.end_request(pair)
    # The first stream publishes the outage, the retry recovers it, then the
    # first stream's cleanup must not restore the outage (AR51-046).
    issued_retry = store.issue(job_id="r" * 32, timeout_seconds=60)
    retry = store.resolve(issued_retry.token)
    assert retry is not None
    assert store.begin_request(retry, body_len=0) is None
    first = store.open_attempt(retry)
    store.note_result(retry, "upstream_5xx", attempt=first)
    second = store.open_attempt(retry)
    store.note_result(retry, "ok", attempt=second)
    assert retry.last_result == "ok"
    store.note_result(retry, "upstream_5xx", attempt=first)
    assert retry.last_result == "ok"
    store.note_result(retry, "byte_limit")
    assert retry.last_result == "byte_limit"
    store.end_request(retry)
    # Both requests are already in flight. The newer one succeeds, then the
    # older one fails. That failure is what ends the review (AR51-046).
    issued_race = store.issue(job_id="u" * 32, timeout_seconds=60)
    race = store.resolve(issued_race.token)
    assert race is not None
    older = store.open_attempt(race)
    newer = store.open_attempt(race)
    store.note_result(race, "ok", attempt=newer)
    assert race.last_result == "ok"
    store.note_result(race, "upstream_5xx", attempt=older)
    assert race.last_result == "upstream_5xx"
    store.note_result(race, "ok", attempt=newer)
    assert race.last_result == "upstream_5xx"
    for label in ("upstream_quota", "upstream_auth", "upstream_rate_limit"):
        issued_rejection = store.issue(job_id="rejection", timeout_seconds=60)
        rejection = store.resolve(issued_rejection.token)
        assert rejection is not None
        first, sibling = store.open_attempt(rejection), store.open_attempt(rejection)
        store.note_result(rejection, "ok", attempt=sibling)
        store.note_result(rejection, label, attempt=first)
        store.note_result(rejection, "cancelled", attempt=sibling)
        assert rejection.last_result == label
        retry_attempt = store.open_attempt(rejection)
        store.note_result(rejection, "ok", attempt=retry_attempt)
        assert rejection.last_result == "ok"
    store.end_request(race)


@pytest.mark.parametrize("label", ["upstream_quota", "upstream_auth", "upstream_rate_limit"])
@pytest.mark.parametrize("rejection_last", [False, True])
def test_overlapping_outage_preserves_terminal_provider_rejection(tmp_path, label: str, rejection_last: bool) -> None:
    from app.model_proxy.tokens import TokenStore

    settings = _budget_settings(str(tmp_path / "jobs.json"))
    store = TokenStore(settings)
    issued = store.issue(job_id="overlapping", timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    outage = store.open_attempt(rec)
    rejection = store.open_attempt(rec)
    ids = {
        str(outage): store.register_request_id(rec, outage, "req_transport"),
        str(rejection): store.register_request_id(rec, rejection, "req_rejection"),
    }
    results = [(outage, "upstream_read_timeout"), (rejection, label)]
    for attempt, result in results if rejection_last else reversed(results):
        store.note_result(rec, result, attempt=attempt)
    assert rec.last_result == label
    restored_store = TokenStore(settings)
    restored = restored_store.resolve(issued.token)
    assert restored is not None
    assert restored_store.job_results(restored) == (
        label,
        {str(outage): "upstream_read_timeout", str(rejection): label},
        ids,
    )
    retry = store.open_attempt(rec)
    store.note_result(rec, "ok", attempt=retry)
    assert rec.last_result == "ok"


@pytest.mark.parametrize("client_error_last", [False, True])
@pytest.mark.parametrize("client_result", ["upstream_status", "upstream_redirect"])
def test_generic_provider_outcome_keeps_its_request_id_after_reload(
    tmp_path, client_error_last: bool, client_result: str
) -> None:
    from app.launcher.jobs import _select_proxy_result
    from app.model_proxy.tokens import TokenStore

    settings = _budget_settings(str(tmp_path / "jobs.json"))
    store = TokenStore(settings)
    issued = store.issue(job_id="generic-outcome", timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    client_error = store.open_attempt(rec)
    timeout = store.open_attempt(rec)
    ids = {
        str(client_error): store.register_request_id(rec, client_error, "req_client_error"),
        str(timeout): store.register_request_id(rec, timeout, "req_timeout"),
    }
    outcomes = [(timeout, "upstream_read_timeout"), (client_error, client_result)]
    for attempt, result in outcomes if client_error_last else reversed(outcomes):
        store.note_result(rec, result, attempt=attempt)
    restarted = TokenStore(settings)
    restored = restarted.resolve(issued.token)
    assert restored is not None
    aggregate, attempts, request_ids = restarted.job_results(restored)
    assert attempts == {str(timeout): "upstream_read_timeout", str(client_error): client_result}
    assert request_ids == ids
    assert _select_proxy_result(aggregate, attempts, request_ids, "", "") == ""
    assert _select_proxy_result(aggregate, attempts, request_ids, "disconnect", "") == ""
    assert _select_proxy_result(aggregate, attempts, request_ids, "", "req_client_error") == client_result


def test_job_outcome_survives_a_new_process(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """AR51-001: a restarted proxy still returns the outcome for the same bearer."""
    state = tmp_path / "jobs.json"
    monkeypatch.setenv("PROXY_JOB_STATE_PATH", str(state))
    jid = "p" * 32
    with _open_proxy(monkeypatch) as client:
        token = _issue(client, jid)
        rec = client.app.state.store.resolve(token)
        assert rec is not None
        client.app.state.store.note_result(rec, "upstream_5xx")
    stored = state.read_text(encoding="utf-8")
    assert token not in stored
    assert "upstream_5xx" in stored
    with _open_proxy(monkeypatch) as restarted:
        outcome = restarted.get(
            f"/internal/jobs/{jid}/outcome",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert outcome.status_code == 200
        assert outcome.json() == {"result": "upstream_5xx"}


def test_restart_keeps_an_exhausted_request_allowance(tmp_path) -> None:
    """A restarted token does not get a fresh request budget."""
    from app.model_proxy.settings import ProxySettings
    from app.model_proxy.tokens import TokenStore

    settings = ProxySettings(
        issuer_token="x" * 32,
        default_upstream_key="sk",
        owner_upstream_keys={},
        legacy_owner_upstream_keys={},
        upstream_host="api.openai.com",
        upstream_scheme="https",
        provider="openai",
        max_review_timeout_seconds=600,
        token_grace_seconds=0,
        token_first_use_ttl_seconds=120,
        max_body_bytes=1000,
        max_requests_per_job=1,
        max_bytes_per_job=100,
        max_concurrent_per_job=10,
        stream_idle_timeout_seconds=5.0,
        upstream_timeout_seconds=5.0,
        job_state_path=str(tmp_path / "jobs.json"),
    )
    store = TokenStore(settings)
    issued = store.issue(job_id="e" * 32, timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    assert store.begin_request(rec, body_len=0) is None
    store.end_request(rec)
    restarted = TokenStore(settings)
    again = restarted.resolve(issued.token)
    assert again is not None
    assert restarted.begin_request(again, body_len=1) == "request_limit"
    assert restarted.bytes_used(again) == 0


def test_restart_keeps_an_exhausted_byte_allowance(tmp_path) -> None:
    """A restarted token does not get a fresh byte budget."""
    from app.model_proxy.settings import ProxySettings
    from app.model_proxy.tokens import TokenStore

    settings = ProxySettings(
        issuer_token="x" * 32,
        default_upstream_key="sk",
        owner_upstream_keys={},
        legacy_owner_upstream_keys={},
        upstream_host="api.openai.com",
        upstream_scheme="https",
        provider="openai",
        max_review_timeout_seconds=600,
        token_grace_seconds=0,
        token_first_use_ttl_seconds=120,
        max_body_bytes=1000,
        max_requests_per_job=10,
        max_bytes_per_job=8,
        max_concurrent_per_job=10,
        stream_idle_timeout_seconds=5.0,
        upstream_timeout_seconds=5.0,
        job_state_path=str(tmp_path / "jobs.json"),
    )
    store = TokenStore(settings)
    issued = store.issue(job_id="b" * 32, timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    assert store.begin_request(rec, body_len=8) is None
    store.end_request(rec)
    restarted = TokenStore(settings)
    again = restarted.resolve(issued.token)
    assert again is not None
    assert restarted.bytes_used(again) == 8
    assert restarted.begin_request(again, body_len=1) == "byte_limit"


def test_restored_row_without_budgets_is_not_authorized(tmp_path) -> None:
    """An older state file that omitted counters must not authorize the bearer."""
    import json

    from app.model_proxy.settings import ProxySettings
    from app.model_proxy.tokens import TokenStore

    token = "opr_job_" + "c" * 24
    path = tmp_path / "jobs.json"
    path.write_text(
        json.dumps(
            {
                TokenStore.hash_token(token): {
                    "job_id": "c" * 32,
                    "owner_id": "",
                    "issued_at": 1,
                    "expires_at": 10**12,
                    "first_used_at": None,
                    "last_result": "upstream_5xx",
                }
            }
        ),
        encoding="utf-8",
    )
    store = TokenStore(
        ProxySettings(
            issuer_token="x" * 32,
            default_upstream_key="sk",
            owner_upstream_keys={},
            legacy_owner_upstream_keys={},
            upstream_host="api.openai.com",
            upstream_scheme="https",
            provider="openai",
            max_review_timeout_seconds=600,
            token_grace_seconds=0,
            token_first_use_ttl_seconds=120,
            max_body_bytes=1000,
            max_requests_per_job=10,
            max_bytes_per_job=100,
            max_concurrent_per_job=10,
            stream_idle_timeout_seconds=5.0,
            upstream_timeout_seconds=5.0,
            job_state_path=str(path),
        )
    )
    assert store.resolve(token) is None


def test_unwritable_job_state_directory_is_counted(
    tmp_path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AR51-001: a root-owned volume must not fail the write in silence."""
    from app.model_proxy import metrics
    from app.model_proxy.settings import ProxySettings
    from app.model_proxy.tokens import TokenStore

    parent = tmp_path / "ro"
    parent.mkdir()
    monkeypatch.setattr("app.model_proxy.tokens.os.access", lambda path, mode: False)
    before = float(metrics.JOB_STATE_WRITE_FAILURES._value.get())
    with caplog.at_level("ERROR"):
        TokenStore(
            ProxySettings(
                issuer_token="x" * 32,
                default_upstream_key="sk",
                owner_upstream_keys={},
                legacy_owner_upstream_keys={},
                upstream_host="api.openai.com",
                upstream_scheme="https",
                provider="openai",
                max_review_timeout_seconds=600,
                token_grace_seconds=0,
                token_first_use_ttl_seconds=120,
                max_body_bytes=1000,
                max_requests_per_job=100,
                max_bytes_per_job=100,
                max_concurrent_per_job=10,
                stream_idle_timeout_seconds=5.0,
                upstream_timeout_seconds=5.0,
                job_state_path=str(parent / "jobs.json"),
            )
        )
    assert float(metrics.JOB_STATE_WRITE_FAILURES._value.get()) == before + 1
    assert any("not writable" in rec.message for rec in caplog.records)


def _budget_settings(path: str, *, max_requests: int = 2, max_bytes: int = 100):
    from app.model_proxy.settings import ProxySettings

    return ProxySettings(
        issuer_token="x" * 32,
        default_upstream_key="sk",
        owner_upstream_keys={},
        legacy_owner_upstream_keys={},
        upstream_host="api.openai.com",
        upstream_scheme="https",
        provider="openai",
        max_review_timeout_seconds=600,
        token_grace_seconds=0,
        token_first_use_ttl_seconds=120,
        max_body_bytes=1000,
        max_requests_per_job=max_requests,
        max_bytes_per_job=max_bytes,
        max_concurrent_per_job=10,
        stream_idle_timeout_seconds=5.0,
        upstream_timeout_seconds=5.0,
        job_state_path=path,
    )


def test_proxy_lifespan_rejects_second_process_on_same_job_state(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import subprocess
    import sys

    script = (
        "from fastapi.testclient import TestClient\n"
        "from app.model_proxy.main import app\n"
        "with TestClient(app) as client:\n"
        "    assert client.get('/healthz').status_code == 200\n"
    )
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json")) as client:
        assert client.get("/healthz").status_code == 200
        second = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=15)
        assert second.returncode != 0
        assert "cannot acquire exclusive model-proxy job state lock" in second.stderr

    restarted = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=15)
    assert restarted.returncode == 0, restarted.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_journal_wait_respects_upstream_deadline(monkeypatch: pytest.MonkeyPatch, tmp_path, stream: bool) -> None:
    from app.model_proxy.tokens import TokenStore

    body = b'{"model":"x"}'
    entered = threading.Event()
    release = threading.Event()
    closed = asyncio.Event()
    original_append = TokenStore.append_journal_line

    def slow_append(self, seq, token_hash, delta):
        if delta > 0 and not entered.is_set():
            with self._io_lock:
                entered.set()
                assert release.wait(5)
        return original_append(self, seq, token_hash, delta)

    monkeypatch.setattr(TokenStore, "append_journal_line", slow_append)

    class _Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: chunk\n\n" if stream else b'{"value":1}'
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            closed.set()

    path = tmp_path / "jobs.json"
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(path), PROXY_UPSTREAM_TIMEOUT_SECONDS="0.5") as client:
        outgoing = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream" if stream else "application/json"},
                    stream=_Body(),
                )
            )
        )
        old = _rebind_upstream(client, http=outgoing)
        token = _issue(client, "storage-deadline")
        store = client.app.state.store
        rec = store.resolve(token)
        assert rec is not None
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://test") as ac:
                sent = await asyncio.wait_for(
                    ac.post("/v1/responses", content=body, headers={"Authorization": f"Bearer {token}"}),
                    timeout=2,
                )
                assert entered.is_set() and not release.is_set()
                assert sent.status_code == (200 if stream else 503) and sent.content == b""
                assert closed.is_set()
                assert store.active_stream_count(rec) == 0
            release.set()
            await _wait_settled(store, rec, len(body))
            restarted = TokenStore(store._settings)
            restored = restarted.resolve(token)
            assert restored is not None and restarted.bytes_used(restored) == len(body)
        finally:
            release.set()
            await outgoing.aclose()
            client.app.state.http = old


@pytest.mark.parametrize("fail_checkpoint", [False, True])
def test_sse_quota_requires_durable_outcome_before_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path, fail_checkpoint: bool
) -> None:
    import anyio
    from app.launcher.jobs import _read_persisted_job_result
    from app.model_proxy import tokens
    from app.model_proxy.proxy import _TRUSTED_SSE

    state = tmp_path / "jobs.json"
    replace_synced = tokens._replace_synced
    failed = []

    def replace_snapshot(path, contents):
        if fail_checkpoint and path == state and '"last_result": "upstream_quota"' in contents:
            failed.append(path)
            raise OSError("simulated outcome snapshot replacement failure")
        return replace_synced(path, contents)

    monkeypatch.setattr(tokens, "_replace_synced", replace_snapshot)
    frame = b'event: error\ndata: {"code":"insufficient_quota","message":"provider quota"}\n\n'
    outgoing = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, headers={"content-type": "text/event-stream", "x-request-id": "req_quota"}, content=frame
            )
        )
    )
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(state)) as client:
        old = _rebind_upstream(client, http=outgoing)
        token = _issue(client, "quota-checkpoint")
        try:
            response = client.post("/v1/responses", headers={"Authorization": f"Bearer {token}"}, content=b"{}")
            assert response.status_code == 200
            assert bool(failed) == fail_checkpoint
            assert response.content == (b"" if fail_checkpoint else _TRUSTED_SSE["upstream_quota"])
            assert response.headers["x-upstream-request-id"] == "req_quota"
            request_id = response.headers["x-request-id"]
        finally:
            anyio.run(outgoing.aclose)
            client.app.state.http = old

    expected = "persist_failed" if fail_checkpoint else "upstream_quota"
    assert _read_persisted_job_result("quota-checkpoint", token, request_id=request_id) == expected


def test_overall_timeout_is_visible_while_outcome_checkpoint_is_blocked(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import anyio
    from app.launcher.jobs import _read_persisted_job_result, _select_proxy_result, apply_proxy_job_result
    from app.model_proxy import tokens
    from app.services.constants import CODEX_UNAVAILABLE, CODEX_UPSTREAM_UNAVAILABLE

    entered = threading.Event()
    release = threading.Event()
    state = tmp_path / "jobs.json"
    replace_synced = tokens._replace_synced

    def block_snapshot(path, contents):
        if path == state and '"last_result": "upstream_timeout"' in contents:
            entered.set()
            assert release.wait(5)
        return replace_synced(path, contents)

    async def wait_for_headers(_: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("upstream should have been cancelled")

    monkeypatch.setattr(tokens, "_replace_synced", block_snapshot)
    outgoing = httpx.AsyncClient(transport=httpx.MockTransport(wait_for_headers))
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(state), PROXY_UPSTREAM_TIMEOUT_SECONDS="0.3") as client:
        old = client.app.state.http
        client.app.state.http = outgoing
        token = _issue(client, "overall-timeout")
        headers = {"Authorization": f"Bearer {token}"}
        try:
            response = client.post("/v1/responses", headers=headers, content=b"{}")
            assert response.status_code == 504 and response.content == b""
            assert entered.wait(2)
            request_id = response.headers["x-request-id"]
            assert _read_persisted_job_result("overall-timeout", token, request_id=request_id) == ""
            live = client.get("/internal/jobs/overall-timeout/outcome?include_attempts=true", headers=headers).json()
            selected = _select_proxy_result(live["result"], live["attempts"], live["request_ids"], "", request_id)
            assert selected == "upstream_timeout"
            assert apply_proxy_job_result(CODEX_UNAVAILABLE, selected) == CODEX_UPSTREAM_UNAVAILABLE
        finally:
            release.set()
            anyio.run(outgoing.aclose)
            client.app.state.http = old

    assert _read_persisted_job_result("overall-timeout", token, request_id=request_id) == "upstream_timeout"


@pytest.mark.parametrize("shape", ["typed", "standalone", "minimal"])
def test_quota_at_byte_cap_uses_original_charge(monkeypatch: pytest.MonkeyPatch, tmp_path, shape: str) -> None:
    import anyio
    from app.launcher.jobs import _read_persisted_job_result, _select_proxy_result
    from app.model_proxy.proxy import _COMPACT_SSE, _SHORT_QUOTA_SSE, _TRUSTED_SSE
    from app.model_proxy.tokens import TokenStore

    request = b'{"stream":true}'
    frame = (
        b"event: response.failed\n"
        b'data: {"type":"response.failed","response":{"status":"failed",'
        b'"error":{"code":"insufficient_quota","message":"private"}}}\n\n'
    )
    compact = _COMPACT_SSE["upstream_quota"]
    assert len(compact) < len(frame) < len(_TRUSTED_SSE["upstream_quota"])
    expected = compact
    standalone = shape != "typed"
    if shape == "standalone":
        frame = b'event: error\ndata: {"code":"insufficient_quota"}\n\n'
        assert len(_SHORT_QUOTA_SSE) <= len(frame) < len(compact)
        expected = _SHORT_QUOTA_SSE
    elif shape == "minimal":
        frame = b'event:error\ndata:{"error":"upstream_quota"}\n\n'
        assert len(frame) < len(_SHORT_QUOTA_SSE)
        expected = frame
    cap = len(request) + len(frame)
    state = tmp_path / "jobs.json"
    outgoing = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=frame)
        )
    )
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(state), PROXY_MAX_BYTES_PER_JOB=str(cap)) as client:
        old = client.app.state.http
        client.app.state.http = outgoing
        token = _issue(client, "compact-quota")
        try:
            response = client.post("/v1/responses", headers={"Authorization": f"Bearer {token}"}, content=request)
            assert response.content == expected
        finally:
            anyio.run(outgoing.aclose)
            client.app.state.http = old

    restored_store = TokenStore(_budget_settings(str(state), max_bytes=cap))
    restored = restored_store.resolve(token)
    assert restored is not None
    assert restored_store.bytes_used(restored) == len(request) + len(expected)
    assert restored_store.job_results(restored)[0] == "upstream_quota"
    assert restored.quota_retry_stopped is standalone
    if standalone:
        committed = state.read_bytes()
        with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(state), PROXY_MAX_BYTES_PER_JOB=str(cap)) as restarted:
            headers = {"Authorization": f"Bearer {token}"}
            stopped = restarted.post("/v1/responses", headers=headers, content=request)
            assert stopped.status_code == 400 and stopped.content == b""
            request_id = stopped.headers["x-request-id"]
            assert state.read_bytes() == committed
            assert _read_persisted_job_result("compact-quota", token, request_id=request_id) == "upstream_quota"
            outcome = restarted.get(
                "/internal/jobs/compact-quota/outcome?include_attempts=true", headers=headers
            ).json()
            assert (
                _select_proxy_result(
                    outcome["result"],
                    outcome["attempts"],
                    outcome["request_ids"],
                    "",
                    request_id,
                    quota_stop_request_id=outcome["quota_stop_request_id"],
                )
                == "upstream_quota"
            )
            assert list(outcome["attempts"].values()) == ["upstream_quota"]
            live = restarted.app.state.store.resolve(token)
            assert live is not None and live.req_count == 1


@pytest.mark.parametrize("stream", [False, True])
def test_failed_outcome_snapshot_counts_provider_failure_but_not_undelivered_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path, stream: bool
) -> None:
    import anyio
    from app.model_proxy import metrics, tokens
    from prometheus_client import REGISTRY

    state = tmp_path / "jobs.json"
    replace_synced = tokens._replace_synced
    result = "upstream_5xx" if stream else "ok"
    checkpoint_failed = threading.Event()

    def replace_snapshot(path, contents):
        expected = result if stream else ""
        if path == state and f'"last_result": "{expected}"' in contents and '"bytes_out": 0' not in contents:
            checkpoint_failed.set()
            raise OSError("simulated outcome snapshot replacement failure")
        return replace_synced(path, contents)

    monkeypatch.setattr(tokens, "_replace_synced", replace_snapshot)

    sample = REGISTRY.get_sample_value

    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_read_timeout", 0.01)
    before_success = sample("model_proxy_last_upstream_success_timestamp_seconds")
    before_outage = sample("model_proxy_model_attempts_total", {"outcome": "upstream_5xx"})
    before_ok = sample("model_proxy_model_attempts_total", {"outcome": "ok"})
    before_local = sample("model_proxy_requests_total", {"result": "persist_failed"})
    frame = b'event: error\ndata: {"code":"server_error"}\n\n'
    outgoing = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: (
                httpx.Response(200, headers={"content-type": "text/event-stream"}, content=frame)
                if stream
                else httpx.Response(200, json={"status": "completed", "id": "resp_test", "output": []})
            )
        )
    )
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(state)) as client:
        old = client.app.state.http
        client.app.state.http = outgoing
        token = _issue(client, "checkpoint-metrics")
        try:
            headers = {"Authorization": f"Bearer {token}"}
            response = client.post("/v1/responses", headers=headers, content=b"{}")
            assert checkpoint_failed.is_set()
            assert response.status_code == (200 if stream else 503)
            assert response.content == b""
            assert client.get("/internal/jobs/checkpoint-metrics/outcome", headers=headers).json() == {
                "result": "persist_failed"
            }
            assert sample("model_proxy_last_upstream_success_timestamp_seconds") == before_success
            assert sample("model_proxy_model_attempts_total", {"outcome": "ok"}) == before_ok
            assert sample("model_proxy_model_attempts_total", {"outcome": "upstream_5xx"}) == before_outage + int(
                stream
            )
            assert sample("model_proxy_requests_total", {"result": "persist_failed"}) == (before_local or 0) + 1
            assert sample("model_proxy_consecutive_upstream_failures") == 1 + int(stream)
        finally:
            anyio.run(outgoing.aclose)
            client.app.state.http = old


@pytest.mark.asyncio
async def test_older_provider_rejection_remains_addressable_after_local_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from app.launcher.jobs import _read_persisted_job_result, _select_proxy_result, apply_proxy_job_result
    from app.services.constants import CODEX_AUTH, CODEX_UNAVAILABLE

    entered = asyncio.Event()
    release = asyncio.Event()

    async def reject(_: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return httpx.Response(401, headers={"x-request-id": "req_auth"}, json={"error": "invalid_api_key"})

    state = tmp_path / "jobs.json"
    outgoing = httpx.AsyncClient(transport=httpx.MockTransport(reject))
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(state), PROXY_MAX_CONCURRENT_PER_JOB="1") as client:
        old = client.app.state.http
        client.app.state.http = outgoing
        token = _issue(client, "overlap-local")
        headers = {"Authorization": f"Bearer {token}"}
        try:
            transport = httpx.ASGITransport(app=client.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                older = asyncio.create_task(ac.post("/v1/responses", headers=headers, content=b"{}"))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=3)
                    newer = await ac.post("/v1/responses", headers=headers, content=b"{}")
                    assert newer.status_code == 429 and newer.json()["error"] == "concurrency_limit"
                finally:
                    release.set()
                    response = await asyncio.wait_for(older, timeout=3)
                assert response.status_code == 401
                request_id = response.headers["x-request-id"]
                live = (
                    await ac.get("/internal/jobs/overlap-local/outcome?include_attempts=true", headers=headers)
                ).json()
                assert live["result"] == "concurrency_limit"
                selected = _select_proxy_result(live["result"], live["attempts"], live["request_ids"], "", request_id)
                assert selected == "upstream_auth"
                assert apply_proxy_job_result(CODEX_UNAVAILABLE, selected) == CODEX_AUTH
        finally:
            await outgoing.aclose()
            client.app.state.http = old

    assert _read_persisted_job_result("overlap-local", token, request_id=request_id) == "upstream_auth"
    assert _read_persisted_job_result("overlap-local", token) == "concurrency_limit"


def test_failed_checkpoint_does_not_restore_spent_allowance(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed write must not leave memory ahead of the file a restart loads."""
    from app.model_proxy.tokens import TokenStore

    settings = _budget_settings(str(tmp_path / "jobs.json"), max_requests=2)
    store = TokenStore(settings)
    issued = store.issue(job_id="f" * 32, timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    assert store.begin_request(rec, body_len=0) is None
    store.end_request(rec)

    real_replace = os.replace
    calls = {"n": 0}

    def fail_once(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("no space")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_once)
    assert store.begin_request(rec, body_len=0) == "persist_failed"
    monkeypatch.setattr(os, "replace", real_replace)

    restarted = TokenStore(settings)
    again = restarted.resolve(issued.token)
    assert again is not None
    assert restarted.bytes_used(again) == 0
    assert restarted.begin_request(again, body_len=0) is None
    restarted.end_request(again)
    assert restarted.begin_request(again, body_len=0) == "request_limit"


def test_failed_chunk_append_rolls_back_and_restart_keeps_the_journal(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chunk spend is a journal line. A failed append is not admitted."""
    from app.model_proxy.proxy import _durable_consume
    from app.model_proxy.tokens import TokenStore

    settings = _budget_settings(str(tmp_path / "jobs.json"), max_bytes=100)
    store = TokenStore(settings)
    issued = store.issue(job_id="g" * 32, timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    assert store.begin_request(rec, body_len=10) is None
    assert asyncio.run(_durable_consume(store, rec, 30)) == (30, False)
    assert store.bytes_used(rec) == 40

    def fail_append(self: TokenStore, seq: int, token_hash: str, delta: int) -> bool:
        return False

    monkeypatch.setattr(TokenStore, "append_journal_line", fail_append)
    assert asyncio.run(_durable_consume(store, rec, 20)) == (0, True)
    assert store.bytes_used(rec) == 40
    monkeypatch.undo()

    restarted = TokenStore(settings)
    again = restarted.resolve(issued.token)
    assert again is not None
    assert restarted.bytes_used(again) == 40
    assert asyncio.run(_durable_consume(restarted, again, 60)) == (60, False)
    assert restarted.bytes_used(again) == 100


@pytest.mark.asyncio
async def test_slow_chunk_journal_does_not_stall_the_event_loop(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow chunk checkpoint runs off the loop and does not hold the store lock."""
    from app.model_proxy.proxy import _durable_consume
    from app.model_proxy.tokens import TokenStore

    settings = _budget_settings(str(tmp_path / "jobs.json"), max_bytes=100)
    store = TokenStore(settings)
    issued = store.issue(job_id="h" * 32, timeout_seconds=60)
    other_issued = store.issue(job_id="i" * 32, timeout_seconds=60)
    rec = store.resolve(issued.token)
    other = store.resolve(other_issued.token)
    assert rec is not None and other is not None
    assert store.begin_request(rec, body_len=0) is None
    assert store.begin_request(other, body_len=0) is None

    started = threading.Event()
    release = threading.Event()

    def slow_append(self: TokenStore, seq: int, token_hash: str, delta: int) -> bool:
        started.set()
        release.wait(2)
        return True

    monkeypatch.setattr(TokenStore, "append_journal_line", slow_append)
    task = asyncio.create_task(_durable_consume(store, rec, 10))

    async def wait_started() -> bool:
        while not started.is_set():
            await asyncio.sleep(0.01)
        return True

    assert await asyncio.wait_for(wait_started(), timeout=1)
    t0 = time.monotonic()

    async def ping() -> str:
        return "ok"

    assert await asyncio.wait_for(ping(), timeout=0.2) == "ok"
    assert store.consume_bytes_out(other, 5) == 5
    assert time.monotonic() - t0 < 0.2
    release.set()
    assert await task == (10, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("over_budget", [False, True])
async def test_cancelled_non_stream_refunds_accepted_chunk(
    monkeypatch: pytest.MonkeyPatch, tmp_path, over_budget: bool
) -> None:
    """Cancelling after a buffered JSON chunk returns those bytes to the job."""
    body = b'{"model":"x"}'
    from app.model_proxy.tokens import TokenStore

    chunk = b"Q" * (120 if over_budget else 40)
    retry_body = b"Z" * 70
    charged = asyncio.Event()

    class _Hang(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield chunk
            if not over_budget:
                charged.set()
                await asyncio.Event().wait()

        async def aclose(self):
            if over_budget:
                charged.set()
                await asyncio.Event().wait()

    class _Transport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.calls == 1:
                return httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    stream=_Hang(),
                )
            return httpx.Response(200, content=retry_body, headers={"content-type": "application/json"})

    state = tmp_path / "jobs.json"
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(state),
        PROXY_MAX_BYTES_PER_JOB="100",
        PROXY_MAX_BODY_BYTES="80",
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="30",
        PROXY_UPSTREAM_TIMEOUT_SECONDS="30",
    ) as client:
        transport = _Transport()
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=transport, http2=False, follow_redirects=False),
        )
        token = _issue(client, "k" * 32)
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

        async def send(message):
            return None

        task = asyncio.create_task(client.app(scope, receive, send))
        try:
            await asyncio.wait_for(charged.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            store = client.app.state.store
            rec = store.resolve(token)
            assert rec is not None
            assert store.bytes_used(rec) == len(body)
            restarted = TokenStore(store._settings)
            restored = restarted.resolve(token)
            assert restored is not None and restarted.bytes_used(restored) == len(body)
            retry = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                content=body,
            )
            assert retry.status_code == 200, retry.text
            assert retry.content == retry_body
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.app.state.http.aclose()
            client.app.state.http = old


def test_journal_failure_is_storage_not_a_byte_limit(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """AR51-084: an unwritable journal is a 503, not a 429 byte cap."""
    from app.model_proxy.tokens import TokenStore

    def fail_append(self: TokenStore, seq: int, token_hash: str, delta: int) -> bool:
        return False

    monkeypatch.setattr(TokenStore, "append_journal_line", fail_append)
    payload = b'{"ok":true,"pad":"yyyy"}'
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json"),
        PROXY_MAX_BYTES_PER_JOB="100000",
        PROXY_MAX_BODY_BYTES="1000",
    ) as client:

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=payload, headers={"content-type": "application/json"})

        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        jid = "s" * 32
        tok = _issue(client, jid)
        try:
            response = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                content=b'{"model":"x"}',
            )
            assert response.status_code == 503, response.text
            assert response.content == b""
            outcome = client.get(
                f"/internal/jobs/{jid}/outcome",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert outcome.status_code == 200
            assert outcome.json() == {"result": "persist_failed"}
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_stream_journal_failure_is_not_a_byte_limit_trailer(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """AR51-084: a streaming completion with room in the budget does not become byte_limit."""
    from app.model_proxy.tokens import TokenStore

    def fail_append(self: TokenStore, seq: int, token_hash: str, delta: int) -> bool:
        return False

    monkeypatch.setattr(TokenStore, "append_journal_line", fail_append)
    frame = b"data: hi\n\n"
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json"),
        PROXY_MAX_BYTES_PER_JOB="100000",
        PROXY_MAX_BODY_BYTES="1000",
    ) as client:

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=frame, headers={"content-type": "text/event-stream"})

        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        jid = "t" * 32
        tok = _issue(client, jid)
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                content=b'{"model":"x","stream":true}',
            ) as resp:
                assert resp.status_code == 200
                body = b"".join(resp.iter_bytes())
            assert body == b""
            store = client.app.state.store
            restarted = TokenStore(store._settings)
            rec = restarted.resolve(tok)
            assert rec is not None
            assert restarted.bytes_used(rec) == len(b'{"model":"x","stream":true}')
            outcome = client.get(
                f"/internal/jobs/{jid}/outcome",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert outcome.json() == {"result": "persist_failed"}
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


# ---------------------------------------------------------------------------
# ARB32-003
# ---------------------------------------------------------------------------


def test_idle_timeout_trickle_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(conn: socket.socket) -> None:
        req = _read_http_request(conn)
        assert b"accept-encoding: identity" in req.lower()
        headers = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
        )
        conn.sendall(headers)
        for _ in range(8):
            piece = b"x"
            conn.sendall(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            time.sleep(0.85)
        conn.sendall(b"0\r\n\r\n")

    thread, port, stop = _serve(handler)
    try:
        with _open_proxy(
            monkeypatch,
            PROXY_UPSTREAM_HOST=f"127.0.0.1:{port}",
            PROXY_UPSTREAM_SCHEME="http",
            PROXY_STREAM_IDLE_TIMEOUT_SECONDS="0.6",
            PROXY_UPSTREAM_TIMEOUT_SECONDS="30",
            PROXY_MAX_BYTES_PER_JOB="100000",
        ) as client:
            old = _rebind_upstream(client, http=httpx.AsyncClient(http2=False, follow_redirects=False))
            tok = _issue(client, "f" * 32)
            try:
                t0 = time.monotonic()
                with client.stream(
                    "POST",
                    "/v1/responses",
                    headers={
                        "Authorization": f"Bearer {tok}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                    },
                    content=b'{"stream":true}',
                ) as resp:
                    assert resp.status_code == 200
                    data = b"".join(resp.iter_bytes())
                elapsed = time.monotonic() - t0
                assert elapsed < 8.0
                assert len(data) < 8
            finally:
                import anyio

                anyio.run(client.app.state.http.aclose)
                client.app.state.http = old
    finally:
        _stop_server(thread, stop)


def test_overall_deadline_trickle_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(conn: socket.socket) -> None:
        _read_http_request(conn)
        headers = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
        )
        conn.sendall(headers)
        for _ in range(40):
            piece = b"a"
            conn.sendall(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            time.sleep(0.25)
        conn.sendall(b"0\r\n\r\n")

    thread, port, stop = _serve(handler)
    try:
        with _open_proxy(
            monkeypatch,
            PROXY_UPSTREAM_HOST=f"127.0.0.1:{port}",
            PROXY_UPSTREAM_SCHEME="http",
            PROXY_STREAM_IDLE_TIMEOUT_SECONDS="5",
            PROXY_UPSTREAM_TIMEOUT_SECONDS="1.0",
            PROXY_MAX_BYTES_PER_JOB="100000",
        ) as client:
            old = _rebind_upstream(client, http=httpx.AsyncClient(http2=False, follow_redirects=False))
            tok = _issue(client, "g" * 32)
            try:
                t0 = time.monotonic()
                r = client.post(
                    "/v1/responses",
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    content=b'{"stream":false}',
                )
                elapsed = time.monotonic() - t0
                assert r.status_code == 504
                assert r.json()["error"] == "upstream_timeout"
                assert elapsed < 3.5
            finally:
                import anyio

                anyio.run(client.app.state.http.aclose)
                client.app.state.http = old
    finally:
        _stop_server(thread, stop)


def test_token_expiry_stops_upstream_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(conn: socket.socket) -> None:
        _read_http_request(conn)
        headers = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
        )
        conn.sendall(headers)
        for _ in range(30):
            piece = b"e"
            conn.sendall(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            time.sleep(0.3)
        conn.sendall(b"0\r\n\r\n")

    thread, port, stop = _serve(handler)
    try:
        with _open_proxy(
            monkeypatch,
            PROXY_UPSTREAM_HOST=f"127.0.0.1:{port}",
            PROXY_UPSTREAM_SCHEME="http",
            PROXY_TOKEN_GRACE_SECONDS="0",
            PROXY_TOKEN_FIRST_USE_TTL_SECONDS="120",
            OPR_MAX_REVIEW_TIMEOUT_SECONDS="1",
            PROXY_STREAM_IDLE_TIMEOUT_SECONDS="5",
            PROXY_UPSTREAM_TIMEOUT_SECONDS="30",
            PROXY_MAX_BYTES_PER_JOB="100000",
        ) as client:
            old = _rebind_upstream(client, http=httpx.AsyncClient(http2=False, follow_redirects=False))
            r = client.post(
                f"/internal/jobs/{'h' * 32}/token",
                headers=_issuer_headers(),
                json={"timeout_seconds": 1},
            )
            assert r.status_code == 200
            tok = r.json()["token"]
            try:
                t0 = time.monotonic()
                with client.stream(
                    "POST",
                    "/v1/responses",
                    headers={
                        "Authorization": f"Bearer {tok}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                    },
                    content=b'{"stream":true}',
                ) as resp:
                    assert resp.status_code == 200
                    data = b"".join(resp.iter_bytes())
                elapsed = time.monotonic() - t0
                assert elapsed < 5.0
                assert len(data) < 30
            finally:
                import anyio

                anyio.run(client.app.state.http.aclose)
                client.app.state.http = old
    finally:
        _stop_server(thread, stop)


def test_expired_token_does_not_flush_buffered_sse(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A frame held until EOF is not sent after the job token expires."""
    caplog.set_level("INFO", logger="app.model_proxy.proxy")
    leaked = b'data: {"leak":"SECRET_BUFFER"}\n\r'

    def handler(conn: socket.socket) -> None:
        _read_http_request(conn)
        headers = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
        )
        conn.sendall(headers)
        conn.sendall(f"{len(leaked):x}\r\n".encode() + leaked + b"\r\n")
        time.sleep(2.5)
        extra = b"event: response.completed\ndata: {}\n\n"
        conn.sendall(f"{len(extra):x}\r\n".encode() + extra + b"\r\n")
        conn.sendall(b"0\r\n\r\n")

    thread, port, stop = _serve(handler)
    try:
        with _open_proxy(
            monkeypatch,
            PROXY_UPSTREAM_HOST=f"127.0.0.1:{port}",
            PROXY_UPSTREAM_SCHEME="http",
            PROXY_TOKEN_GRACE_SECONDS="0",
            PROXY_TOKEN_FIRST_USE_TTL_SECONDS="120",
            OPR_MAX_REVIEW_TIMEOUT_SECONDS="1",
            PROXY_STREAM_IDLE_TIMEOUT_SECONDS="10",
            PROXY_UPSTREAM_TIMEOUT_SECONDS="30",
            PROXY_MAX_BYTES_PER_JOB="100000",
        ) as client:
            old = _rebind_upstream(client, http=httpx.AsyncClient(http2=False, follow_redirects=False))
            jid = "q" * 32
            issued = client.post(
                f"/internal/jobs/{jid}/token",
                headers=_issuer_headers(),
                json={"timeout_seconds": 1},
            )
            assert issued.status_code == 200
            tok = issued.json()["token"]
            try:
                with client.stream(
                    "POST",
                    "/v1/responses",
                    headers={
                        "Authorization": f"Bearer {tok}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                    },
                    content=b'{"stream":true}',
                ) as resp:
                    assert resp.status_code == 200
                    data = b"".join(resp.iter_bytes())
                assert b"SECRET_BUFFER" not in data
                assert b"response.completed" not in data
                assert f"job_id={jid} kind=expired" in caplog.text
            finally:
                import anyio

                anyio.run(client.app.state.http.aclose)
                client.app.state.http = old
    finally:
        _stop_server(thread, stop)


def test_transport_error_after_expiry_does_not_flush_buffered_sse(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An HTTP reset at the token deadline must not release a deferred SSE frame."""
    caplog.set_level("INFO", logger="app.model_proxy.proxy")
    leaked = b'data: {"leak":"SECRET_BUFFER"}\n\r'
    box: dict[str, TestClient] = {}

    def handler(conn: socket.socket) -> None:
        _read_http_request(conn)
        headers = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
        )
        conn.sendall(headers)
        conn.sendall(f"{len(leaked):x}\r\n".encode() + leaked + b"\r\n")
        # The proxy is blocked on the next read with the bare CR still held.
        time.sleep(0.4)
        store = box["client"].app.state.store
        with store._lock:
            for live in store._by_hash.values():
                live.expires_at = time.time() - 1
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        conn.close()

    thread, port, stop = _serve(handler)
    try:
        with _open_proxy(
            monkeypatch,
            PROXY_UPSTREAM_HOST=f"127.0.0.1:{port}",
            PROXY_UPSTREAM_SCHEME="http",
            PROXY_TOKEN_GRACE_SECONDS="0",
            PROXY_TOKEN_FIRST_USE_TTL_SECONDS="120",
            OPR_MAX_REVIEW_TIMEOUT_SECONDS="120",
            PROXY_STREAM_IDLE_TIMEOUT_SECONDS="10",
            PROXY_UPSTREAM_TIMEOUT_SECONDS="30",
            PROXY_MAX_BYTES_PER_JOB="100000",
        ) as client:
            box["client"] = client
            old = _rebind_upstream(client, http=httpx.AsyncClient(http2=False, follow_redirects=False))
            jid = "t" * 32
            issued = client.post(
                f"/internal/jobs/{jid}/token",
                headers=_issuer_headers(),
                json={"timeout_seconds": 120},
            )
            assert issued.status_code == 200
            tok = issued.json()["token"]
            try:
                with client.stream(
                    "POST",
                    "/v1/responses",
                    headers={
                        "Authorization": f"Bearer {tok}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                    },
                    content=b'{"stream":true}',
                ) as resp:
                    assert resp.status_code == 200
                    data = b"".join(resp.iter_bytes())
                assert b"SECRET_BUFFER" not in data
                assert f"job_id={jid} kind=expired" in caplog.text
            finally:
                import anyio

                anyio.run(client.app.state.http.aclose)
                client.app.state.http = old
    finally:
        _stop_server(thread, stop)


# ---------------------------------------------------------------------------
# ARB32-004
# ---------------------------------------------------------------------------


def test_accept_encoding_identity_and_strip_gzip_headers_non_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    with _open_proxy(monkeypatch) as client:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["accept-encoding"] = request.headers.get("Accept-Encoding", "")
            raw = b'{"ok":true}'
            # Valid gzip + Content-Encoding (identity request means no auto-decode).
            compressed = gzip.compress(raw)
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "content-encoding": "gzip",
                    "content-length": str(len(compressed)),
                },
                content=compressed,
            )

        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        tok = _issue(client, "i" * 32)
        try:
            r = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                content=b'{"model":"x"}',
            )
            assert r.status_code == 200
            assert seen["accept-encoding"] == "identity"
            assert "content-encoding" not in {k.lower() for k in r.headers.keys()}
            # MockTransport may still decode; production identity avoids decode. Accept either form.
            assert r.content == b'{"ok":true}' or r.content.startswith(b"\x1f\x8b")
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_strip_gzip_headers_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    with _open_proxy(monkeypatch) as client:
        seen: dict[str, str] = {}
        sse = b'data: {"x":1}\n\n'
        compressed = gzip.compress(sse)

        def handler(request: httpx.Request) -> httpx.Response:
            seen["accept-encoding"] = request.headers.get("Accept-Encoding", "")
            return httpx.Response(
                200,
                headers={
                    "content-type": "text/event-stream",
                    "content-encoding": "gzip",
                    "transfer-encoding": "chunked",
                },
                content=compressed,
            )

        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        tok = _issue(client, "j" * 32)
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                content=b'{"stream":true}',
            ) as resp:
                assert resp.status_code == 200
                assert seen["accept-encoding"] == "identity"
                assert "content-encoding" not in {k.lower() for k in resp.headers.keys()}
                data = b"".join(resp.iter_bytes())
            # MockTransport may decode gzip despite identity; header strip is the contract.
            assert data == sse or data == compressed or data.startswith(b"\x1f\x8b")
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old


def test_restart_does_not_replay_a_refund_already_in_the_snapshot(tmp_path) -> None:
    """The snapshot's ``_seq`` wins over a stale sidecar, so a refund is not applied twice."""
    import json

    from app.model_proxy.tokens import TokenStore

    token = "opr_job_" + "d" * 24
    digest = TokenStore.hash_token(token)
    row = {
        "job_id": "d" * 32,
        "owner_id": "",
        "issued_at": 1.0,
        "expires_at": time.time() + 3600,
        "first_used_at": None,
        "last_result": "",
        "req_count": 1,
        "bytes_in": 0,
        "bytes_out": 40,
        "attempt_seq": 0,
        "outage_attempt": None,
    }
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps({"_seq": 10, digest: row}), encoding="utf-8")
    (tmp_path / "jobs.json.journal").write_text(f"8 {digest} -40\n", encoding="utf-8")
    (tmp_path / "jobs.json.seq").write_text("1", encoding="utf-8")
    store = TokenStore(_budget_settings(str(path), max_bytes=100))
    rec = store.resolve(token)
    assert rec is not None
    assert store.bytes_used(rec) == 40

    newer = tmp_path / "newer.json"
    newer.write_text(json.dumps({"_seq": 5, digest: row}), encoding="utf-8")
    (tmp_path / "newer.json.journal").write_text(f"8 {digest} -40\n", encoding="utf-8")
    (tmp_path / "newer.json.seq").write_text("1", encoding="utf-8")
    restarted = TokenStore(_budget_settings(str(newer), max_bytes=100))
    again = restarted.resolve(token)
    assert again is not None
    assert restarted.bytes_used(again) == 0


def test_failed_token_replacement_keeps_the_old_bearer(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """A replacement that did not hit disk is not returned, and the old bearer still authorizes."""
    from app.model_proxy.tokens import TokenStore

    jid = "e" * 32
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json")) as client:
        token = _issue(client, jid)
        monkeypatch.setattr(TokenStore, "_write_snapshot", lambda self, path, payload, seq: False)
        failed = client.post(
            f"/internal/jobs/{jid}/token",
            headers=_issuer_headers(),
            json={"timeout_seconds": 60},
        )
        assert failed.status_code == 503, failed.text
        assert failed.json() == {"error": "persist_failed"}
        assert client.app.state.store.resolve(token) is not None
        assert client.app.state.store._by_job[jid] == TokenStore.hash_token(token)
        restarted = TokenStore(_budget_settings(str(tmp_path / "jobs.json")))
        assert restarted.resolve(token) is not None
        assert restarted._by_job[jid] == TokenStore.hash_token(token)


@pytest.mark.asyncio
async def test_cancelled_json_retry_preserves_previous_outcome(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from app.launcher.jobs import _read_persisted_job_result

    state = tmp_path / "jobs.json"
    outgoing = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"id": "resp_retry", "status": "completed", "output": []})
        )
    )
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(state)) as client:
        old = client.app.state.http
        client.app.state.http = outgoing
        token = _issue(client, "retry-disconnected")
        store = client.app.state.store
        live = store.resolve(token)
        assert live is not None
        previous = store.open_attempt(live)
        store.register_request_id(live, previous, "req_previous")
        assert store.note_result(live, "upstream_read_timeout", attempt=previous)

        async def cancel_at_headers(scope, receive, send):
            async def cancel(message):
                assert message["type"] == "http.response.start"
                assert message["status"] == 200
                raise asyncio.CancelledError

            await client.app(scope, receive, cancel)

        try:
            transport = httpx.ASGITransport(app=cancel_at_headers)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                with pytest.raises(asyncio.CancelledError):
                    await ac.post("/v1/responses", headers={"Authorization": f"Bearer {token}"}, content=b"{}")
            assert store.job_results(live) == (
                "upstream_read_timeout",
                {str(previous): "upstream_read_timeout"},
                {str(previous): "req_previous"},
            )
            await _wait_settled(store, live, 2)
        finally:
            await outgoing.aclose()
            client.app.state.http = old

    assert _read_persisted_job_result("retry-disconnected", token, request_id="req_previous") == "upstream_read_timeout"


@pytest.mark.asyncio
async def test_local_rejection_flood_coalesces_checkpoints_without_waiting_on_admission(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from app.model_proxy.tokens import TokenStore

    entered = threading.Event()
    release = threading.Event()
    original = TokenStore.try_local_checkpoint
    flushes = []

    def pause_writer(self):
        flushes.append(self)
        entered.set()
        assert release.wait(5)
        return original(self)

    monkeypatch.setattr(TokenStore, "try_local_checkpoint", pause_writer)
    state = tmp_path / "jobs.json"
    upstream_calls = []

    def reply(request):
        upstream_calls.append(request)
        return httpx.Response(200, json={"id": "resp_unrelated", "status": "completed", "output": []})

    outgoing = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    with _open_proxy(monkeypatch, PROXY_JOB_STATE_PATH=str(state), PROXY_MAX_BODY_BYTES="64") as client:
        old = client.app.state.http
        client.app.state.http = outgoing
        rejected = _issue(client, "rejection-flood")
        unrelated = _issue(client, "unrelated-job")
        store = client.app.state.store
        rec = store.resolve(rejected)
        assert rec is not None and store.resolve(unrelated) is not None
        try:
            transport = httpx.ASGITransport(app=client.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                rejected_headers = {"Authorization": f"Bearer {rejected}"}
                unrelated_headers = {"Authorization": f"Bearer {unrelated}"}
                first = await ac.post("/v1/responses", headers=rejected_headers, content=b"x" * 65)
                assert first.status_code == 413
                assert await asyncio.to_thread(entered.wait, 2)
                requests = [ac.post("/v1/responses", headers=rejected_headers, content=b"x" * 65) for _ in range(96)]
                requests.append(ac.post("/v1/responses", headers=unrelated_headers, content=b"{}"))
                *rejections, good = await asyncio.wait_for(asyncio.gather(*requests), timeout=2)
                assert all(response.status_code == 413 for response in rejections)
                assert good.status_code == 200
                assert len(upstream_calls) == 1
                assert flushes == [store]
                assert not release.is_set() and rec.last_result == "body_too_large"
                release.set()
                await _wait_settled(store, rec, 0)
        finally:
            release.set()
            await outgoing.aclose()
            client.app.state.http = old

    restored = TokenStore(store._settings).resolve(rejected)
    assert restored is not None and restored.last_result == "body_too_large"
    assert restored.req_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["request_limit", "concurrency_limit"])
async def test_exhausted_bearer_skips_admission_threads_during_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path, limit: str
) -> None:
    from app.model_proxy.tokens import TokenStore

    entered = threading.Event()
    release = threading.Event()
    commits = []
    journaled = []
    write_snapshot = TokenStore._write_snapshot
    commit_admission = TokenStore.commit_admission
    append = TokenStore.append_journal_line

    def block_local_snapshot(self, path, payload, seq):
        if not entered.is_set() and any(data["last_result"] == "body_too_large" for data in payload.values()):
            assert self._checkpoint_gate.locked()
            entered.set()
            assert release.wait(5)
        return write_snapshot(self, path, payload, seq)

    def observe_commit(self, rec, **kwargs):
        commits.append(rec.job_id)
        return commit_admission(self, rec, **kwargs)

    def observe_journal(self, seq, token_hash, delta):
        journaled.append(token_hash)
        return append(self, seq, token_hash, delta)

    monkeypatch.setattr(TokenStore, "_write_snapshot", block_local_snapshot)
    monkeypatch.setattr(TokenStore, "commit_admission", observe_commit)
    monkeypatch.setattr(TokenStore, "append_journal_line", observe_journal)
    outgoing = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"id": "resp_good", "status": "completed", "output": []})
        )
    )
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json"),
        PROXY_MAX_BODY_BYTES="64",
        PROXY_MAX_CONCURRENT_PER_JOB="1",
        PROXY_MAX_REQUESTS_PER_JOB="1" if limit == "request_limit" else "3",
    ) as client:
        old = client.app.state.http
        client.app.state.http = outgoing
        store = client.app.state.store
        exhausted = _issue(client, "exhausted")
        noisy = _issue(client, "noisy")
        good = _issue(client, "good")
        rec = store.resolve(exhausted)
        good_rec = store.resolve(good)
        assert rec is not None and good_rec is not None and store.resolve(noisy) is not None
        assert store.begin_request(rec) is None
        if limit == "request_limit":
            store.end_request(rec)
        commits.clear()

        try:
            transport = httpx.ASGITransport(app=client.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                rejected = await ac.post(
                    "/v1/responses", headers={"Authorization": f"Bearer {noisy}"}, content=b"x" * 65
                )
                assert rejected.status_code == 413
                assert await asyncio.to_thread(entered.wait, 2)
                good_task = asyncio.create_task(
                    ac.post("/v1/responses", headers={"Authorization": f"Bearer {good}"}, content=b"{}")
                )
                try:
                    rejected_headers = {"Authorization": f"Bearer {exhausted}"}
                    flood = [ac.post("/v1/responses", headers=rejected_headers, content=b"{}") for _ in range(64)]
                    responses = await asyncio.wait_for(asyncio.gather(*flood), timeout=2)
                    assert all(r.status_code == 429 and r.json()["error"] == limit for r in responses)
                    assert not good_task.done()
                    assert commits == [] and not release.is_set()
                finally:
                    release.set()
                    good_response = await asyncio.wait_for(good_task, timeout=3)
                assert good_response.status_code == 200
                assert commits == ["good"]
                assert good_rec.token_hash in journaled
        finally:
            release.set()
            if limit == "concurrency_limit":
                store.end_request(rec)
            await outgoing.aclose()
            client.app.state.http = old


def test_queued_admission_leaves_the_checkpoint_gate_free_for_running_workers(tmp_path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from app.model_proxy.tokens import TokenStore

    state = tmp_path / "jobs.json"
    store = TokenStore(_budget_settings(str(state)))
    uploads = [store.resolve(store.issue(job_id=f"upload-{i}", timeout_seconds=60).token) for i in range(2)]
    independent = store.resolve(store.issue(job_id="independent", timeout_seconds=60).token)
    assert independent is not None

    journal_entries = []
    for rec in uploads:
        assert rec is not None and store.begin_request(rec) is None
        charged, seq = store.stage_out(rec, 7)
        assert charged == 7
        journal_entries.append((seq, rec.token_hash, charged))

    def upload(rec):
        # Bound the probe so a regression fails without hanging executor teardown.
        assert store._checkpoint_gate.acquire(timeout=2), "queued admission blocked the workers that precede it"
        store._checkpoint_gate.release()
        return store.record_bytes_in(rec, 3)

    with ThreadPoolExecutor(max_workers=2) as pool:
        with store._io_lock:
            journals = [pool.submit(store.append_journal_line, *entry) for entry in journal_entries]
            queued_uploads = [pool.submit(upload, rec) for rec in uploads]
            assert store.prepare_admission(independent) == (True, None)
            admission = pool.submit(store.commit_admission, independent)
            assert store.prepare_admission(independent) == (False, None)
        assert all(journal.result(timeout=3) for journal in journals)
        assert [queued.result(timeout=3) for queued in queued_uploads] == [None, None]
        assert admission.result(timeout=3) is None

    assert store.active_stream_count(independent) == 1
    for rec in uploads:
        assert rec is not None and store.bytes_used(rec) == 10
        store.end_request(rec)
    store.end_request(independent)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["admission", "upload", "refund"])
async def test_ingress_checkpoint_stall_releases_the_request_and_slot(
    monkeypatch: pytest.MonkeyPatch, tmp_path, phase: str
) -> None:
    from app.model_proxy import tokens

    state = tmp_path / "jobs.json"
    entered = threading.Event()
    release = threading.Event()
    replace_synced = tokens._replace_synced
    armed = False

    def block_once(path, contents):
        if phase == "refund":
            target = '"req_count": 0' in contents
        else:
            byte_count = 2 if phase == "upload" else 0
            target = '"req_count": 1' in contents and f'"bytes_in": {byte_count}' in contents
        if armed and path == state and target and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return replace_synced(path, contents)

    monkeypatch.setattr(tokens, "_replace_synced", block_once)
    calls = []

    def reply(request):
        calls.append(request)
        return httpx.Response(200, json={"id": "resp_retry", "status": "completed", "output": []})

    outgoing = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(state),
        PROXY_UPSTREAM_TIMEOUT_SECONDS="0.5",
        PROXY_MAX_CONCURRENT_PER_JOB="1",
        PROXY_MAX_REQUESTS_PER_JOB="1",
        PROXY_MAX_BODY_BYTES="64",
    ) as client:
        old = client.app.state.http
        client.app.state.http = outgoing
        token = _issue(client, "admission-timeout")
        store = client.app.state.store
        live = store.resolve(token)
        assert live is not None
        armed = True

        async def large_chunk():
            yield b"x" * 65

        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://test") as ac:
                headers = {"Authorization": f"Bearer {token}"}
                body = large_chunk() if phase == "refund" else b"{}"
                failed = await asyncio.wait_for(ac.post("/v1/responses", headers=headers, content=body), timeout=2)
                assert entered.is_set() and not release.is_set()
                if phase == "refund":
                    assert failed.status_code == 413 and failed.json() == {"error": "body_too_large"}
                else:
                    assert failed.status_code == 503 and failed.json() == {"error": "persist_failed"}
                assert not calls

                release.set()
                received = 2 if phase == "upload" else 0
                await _wait_settled(store, live, received)
                assert store.active_stream_count(live) == 0
                restored = tokens.TokenStore(store._settings).resolve(token)
                assert restored is not None and restored.req_count == 0
                assert restored.bytes_in == received
                retry = await ac.post("/v1/responses", headers=headers, content=b"{}")
                assert retry.status_code == 200
                assert len(calls) == 1
        finally:
            release.set()
            await outgoing.aclose()
            client.app.state.http = old


@pytest.mark.asyncio
async def test_cancel_during_admission_releases_the_slot(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Cancelling while admission is still writing must not leave the concurrency slot taken."""
    from app.model_proxy.tokens import TokenStore

    started = threading.Event()
    release = threading.Event()
    armed = {"on": False}
    real = TokenStore._write_snapshot

    def blocking(self, path, payload, seq):
        if armed["on"]:
            started.set()
            assert release.wait(3)
        return real(self, path, payload, seq)

    monkeypatch.setattr(TokenStore, "_write_snapshot", blocking)
    body = b'{"model":"x"}'
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json"),
        PROXY_MAX_CONCURRENT_PER_JOB="1",
        PROXY_UPSTREAM_TIMEOUT_SECONDS="5",
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="5",
    ) as client:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(200, content=b'{"ok":true}', headers={"content-type": "application/json"})

        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        token = _issue(client, "m" * 32)
        armed["on"] = True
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

        async def send(message):
            return None

        task = asyncio.create_task(client.app(scope, receive, send))
        try:
            for _ in range(200):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert started.is_set()
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            assert calls["n"] == 0
            retry = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                content=body,
            )
            assert retry.status_code == 200, retry.text
        finally:
            release.set()
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.app.state.http.aclose()
            client.app.state.http = old


@pytest.mark.asyncio
async def test_sse_yield_rechecks_the_token_after_the_checkpoint(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """A frame finished during a blocked terminal write is not sent after the token expires."""
    import json

    from app.model_proxy.tokens import TokenStore

    payload = {
        "type": "response.completed",
        "response": {"id": "resp_secret", "status": "completed", "output": []},
    }
    frame = f"event: response.completed\rdata: {json.dumps(payload, separators=(',', ':'))}\r\r".encode()
    body = b'{"stream":true}'
    started = threading.Event()
    release = threading.Event()
    real_checkpoint = TokenStore.checkpoint

    def slow_checkpoint(self):
        if any(rec.bytes_out > 0 for rec in self._by_hash.values()):
            started.set()
            assert release.wait(3)
        return real_checkpoint(self)

    monkeypatch.setattr(TokenStore, "checkpoint", slow_checkpoint)

    class _Hang(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame
            await asyncio.Event().wait()

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Hang())

    state = tmp_path / "jobs.json"
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(state),
        PROXY_MAX_BYTES_PER_JOB="100000",
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="0.3",
        PROXY_UPSTREAM_TIMEOUT_SECONDS="5",
    ) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        token = _issue(client, "n" * 32)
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
        sent: list[dict] = []

        async def receive():
            if incoming:
                return incoming.pop(0)
            await asyncio.sleep(60)
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        task = asyncio.create_task(client.app(scope, receive, send))
        try:
            for _ in range(400):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert started.is_set()
            live = client.app.state.store.resolve(token)
            assert live is not None
            live.expires_at = time.time() - 1
            release.set()
            await asyncio.wait_for(task, timeout=5)
            forwarded = b"".join(part.get("body", b"") for part in sent if isinstance(part.get("body"), bytes))
            assert b"resp_secret" not in forwarded
            assert b"response.completed" not in forwarded
            assert (live.bytes_in, live.bytes_out) == (len(body), 0), (live.bytes_in, live.bytes_out)
            saved = json.loads(state.read_text())
            item = saved[TokenStore.hash_token(token)]
            assert int(item["bytes_in"]) + int(item["bytes_out"]) == len(body)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.app.state.http.aclose()
            client.app.state.http = old


async def _wait_settled(store, rec, expected: int) -> None:
    """Wait until background refunds have finished and the allowance matches."""
    from app.model_proxy.proxy import _background_settlements

    for _ in range(200):
        pending = [task for task in list(_background_settlements) if not task.done()]
        if not pending and store.bytes_used(rec) == expected:
            return
        await asyncio.sleep(0.01)
    assert store.bytes_used(rec) == expected


@pytest.mark.asyncio
async def test_cancel_during_journal_append_refunds_uncharged_chunk(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Cancellation while the chunk journal is in flight does not keep that allowance."""
    from app.model_proxy.tokens import TokenStore

    body = b'{"model":"x"}'
    chunk = b"Q" * 40
    retry_body = b"Z" * 70
    started = threading.Event()
    release = threading.Event()
    blocked = {"done": False}
    real_append = TokenStore.append_journal_line

    def block_first(self, seq: int, token_hash: str, delta: int) -> bool:
        if delta > 0 and not blocked["done"]:
            blocked["done"] = True
            started.set()
            assert release.wait(3)
        return real_append(self, seq, token_hash, delta)

    monkeypatch.setattr(TokenStore, "append_journal_line", block_first)

    class _Hang(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield chunk
            await asyncio.Event().wait()

    class _Transport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.calls == 1:
                return httpx.Response(200, headers={"content-type": "application/json"}, stream=_Hang())
            return httpx.Response(200, content=retry_body, headers={"content-type": "application/json"})

    state = tmp_path / "jobs.json"
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(state),
        PROXY_MAX_BYTES_PER_JOB="100",
        PROXY_MAX_BODY_BYTES="80",
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="30",
        PROXY_UPSTREAM_TIMEOUT_SECONDS="30",
    ) as client:
        transport = _Transport()
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=transport, http2=False, follow_redirects=False),
        )
        token = _issue(client, "p" * 32)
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

        async def send(message):
            return None

        task = asyncio.create_task(client.app(scope, receive, send))
        try:
            for _ in range(200):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert started.is_set()
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            store = client.app.state.store
            rec = store.resolve(token)
            assert rec is not None
            await _wait_settled(store, rec, len(body))
            restarted = TokenStore(_budget_settings(str(state), max_bytes=100))
            again = restarted.resolve(token)
            assert again is not None
            assert restarted.bytes_used(again) == len(body)
            retry = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                content=body,
            )
            assert retry.status_code == 200, retry.text
            assert retry.content == retry_body
        finally:
            release.set()
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.app.state.http.aclose()
            client.app.state.http = old


def test_failed_admission_rolls_back_beside_a_later_success(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A checkpoint that fails does not keep its slot after another admission commits."""
    from app.model_proxy.tokens import TokenStore

    settings = _budget_settings(str(tmp_path / "jobs.json"), max_requests=4)
    store = TokenStore(settings)
    issued = store.issue(job_id="v" * 32, timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    real = TokenStore._write_snapshot
    started = threading.Event()
    release = threading.Event()
    seen = {"n": 0}

    def fail_first(self, path, payload, seq):
        seen["n"] += 1
        if seen["n"] == 1:
            started.set()
            assert release.wait(3)
            return False
        return real(self, path, payload, seq)

    monkeypatch.setattr(TokenStore, "_write_snapshot", fail_first)
    results: dict[str, str | None] = {}

    def _first() -> None:
        results["a"] = store.begin_request(rec, body_len=0)

    def _second() -> None:
        assert started.wait(3)
        results["b"] = store.begin_request(rec, body_len=0)

    first = threading.Thread(target=_first)
    second = threading.Thread(target=_second)
    first.start()
    second.start()
    assert started.wait(2)
    release.set()
    first.join(3)
    second.join(3)
    assert results["a"] == "persist_failed"
    assert results["b"] is None
    assert store.active_stream_count(rec) == 1
    store.end_request(rec)
    assert store.active_stream_count(rec) == 0
    restarted = TokenStore(settings)
    again = restarted.resolve(issued.token)
    assert again is not None
    assert again.req_count == 1


@pytest.mark.asyncio
async def test_second_cancel_during_admission_releases_the_slot(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Two cancellations while admission is writing still free the concurrency slot."""
    from app.model_proxy.tokens import TokenStore

    started = threading.Event()
    release = threading.Event()
    armed = {"on": False}
    real = TokenStore._write_snapshot

    def blocking(self, path, payload, seq):
        if armed["on"]:
            started.set()
            assert release.wait(3)
        return real(self, path, payload, seq)

    monkeypatch.setattr(TokenStore, "_write_snapshot", blocking)
    body = b'{"model":"x"}'
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(tmp_path / "jobs.json"),
        PROXY_MAX_CONCURRENT_PER_JOB="1",
        PROXY_UPSTREAM_TIMEOUT_SECONDS="5",
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="5",
    ) as client:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(200, content=b'{"ok":true}', headers={"content-type": "application/json"})

        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        token = _issue(client, "w" * 32)
        armed["on"] = True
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

        async def send(message):
            return None

        task = asyncio.create_task(client.app(scope, receive, send))
        try:
            for _ in range(200):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert started.is_set()
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            assert calls["n"] == 0
            live = client.app.state.store.resolve(token)
            assert live is not None
            for _ in range(100):
                if client.app.state.store.active_stream_count(live) == 0:
                    break
                await asyncio.sleep(0.01)
            assert client.app.state.store.active_stream_count(live) == 0
            retry = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                content=body,
            )
            assert retry.status_code == 200, retry.text
        finally:
            release.set()
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.app.state.http.aclose()
            client.app.state.http = old


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["json_journal", "sse_journal", "sse_growth", "5xx_checkpoint", "5xx_headers"])
async def test_cancel_during_generated_error_journal_refunds(
    monkeypatch: pytest.MonkeyPatch, tmp_path, phase: str
) -> None:
    """Cancelling twice while a generated error body is journaled returns those bytes."""
    from app.model_proxy.proxy import _TRUSTED_SSE
    from app.model_proxy.tokens import TokenStore

    body = b'{"model":"x"}'
    started = threading.Event()
    release = threading.Event()
    stream = phase.startswith("sse_")
    error_frame = b'event: error\ndata: {"code":"api_error"}\n\n'
    if phase == "sse_journal":
        error_frame = b'event: error\ndata: {"code":"api_error","message":"' + b"x" * 256 + b'"}\n\n'
    growth = len(_TRUSTED_SSE["upstream_5xx"]) - len(error_frame)
    real_append = TokenStore.append_journal_line
    real_checkpoint = TokenStore.checkpoint
    blocked = {"done": False}

    def block_first(self, seq: int, token_hash: str, delta: int) -> bool:
        target = (
            (phase == "json_journal" and delta > 0)
            or (phase == "sse_journal" and delta < 0)
            or (phase == "sse_growth" and delta == growth)
        )
        if target and not blocked["done"]:
            blocked["done"] = True
            started.set()
            assert release.wait(3)
        return real_append(self, seq, token_hash, delta)

    def block_checkpoint(self):
        if phase == "5xx_checkpoint" and any(rec.last_result == "upstream_5xx" for rec in self._by_hash.values()):
            started.set()
            assert release.wait(3)
        return real_checkpoint(self)

    monkeypatch.setattr(TokenStore, "append_journal_line", block_first)
    monkeypatch.setattr(TokenStore, "checkpoint", block_checkpoint)

    class _Down(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if stream:
                frames = b'data: {"type":"response.created"}\n\n' + error_frame
                return httpx.Response(200, content=frames, headers={"content-type": "text/event-stream"})
            if phase.startswith("5xx_"):
                return httpx.Response(503, content=b'{"error":"unavailable"}')
            raise httpx.ConnectError("down")

    state = tmp_path / "jobs.json"
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(state),
        PROXY_MAX_BYTES_PER_JOB="100000",
        PROXY_UPSTREAM_TIMEOUT_SECONDS="5",
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="5",
    ) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Down(), http2=False, follow_redirects=False),
        )
        token = _issue(client, "x" * 32)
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

        async def send(message):
            if phase == "5xx_headers" and message["type"] == "http.response.start":
                started.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(client.app(scope, receive, send))
        try:
            for _ in range(200):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert started.is_set()
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            store = client.app.state.store
            rec = store.resolve(token)
            assert rec is not None
            await _wait_settled(store, rec, len(body))
            restarted = TokenStore(_budget_settings(str(state), max_bytes=100000))
            again = restarted.resolve(token)
            assert again is not None
            assert restarted.bytes_used(again) == len(body)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.app.state.http.aclose()
            client.app.state.http = old


@pytest.mark.asyncio
@pytest.mark.parametrize("server_failure", [False, True])
async def test_cancel_during_terminal_publish_preserves_confirmed_failure_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path, server_failure: bool
) -> None:
    """A cancelled delivery still counts a provider failure already classified."""
    import json

    from app.model_proxy import metrics
    from app.model_proxy.tokens import TokenStore

    payload = {
        "type": "response.completed",
        "response": {"id": "resp_secret", "status": "completed", "output": []},
    }
    frame = f"event: response.completed\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()
    if server_failure:
        frame = b'event:error\ndata:{"code":"server_error"}\n\n'
    metrics.reset_model_health_for_tests()
    metrics.note_model_attempt("upstream_connect_timeout", 0.01)
    metrics.note_model_attempt("upstream_read_timeout", 0.01)
    before = metrics.MODEL_ATTEMPTS.labels(outcome="upstream_5xx")._value.get()
    before_ok = metrics.MODEL_ATTEMPTS.labels(outcome="ok")._value.get()
    body = b'{"stream":true}'
    started = threading.Event()
    release = threading.Event()
    real_write = TokenStore._write_snapshot

    def block_delivery(self, path, payload_out, seq):
        if any(item["bytes_out"] > 0 for item in payload_out.values()):
            started.set()
            assert release.wait(3)
        return real_write(self, path, payload_out, seq)

    monkeypatch.setattr(TokenStore, "_write_snapshot", block_delivery)

    class _Hang(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame
            await asyncio.Event().wait()

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Hang())

    state = tmp_path / "jobs.json"
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(state),
        PROXY_MAX_BYTES_PER_JOB="100000",
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="2",
        PROXY_UPSTREAM_TIMEOUT_SECONDS="5",
    ) as client:
        old = _rebind_upstream(
            client,
            http=httpx.AsyncClient(transport=_Transport(), http2=False, follow_redirects=False),
        )
        token = _issue(client, "y" * 32)
        store = client.app.state.store
        live = store.resolve(token)
        assert live is not None
        previous = store.open_attempt(live)
        store.register_request_id(live, previous, "req_previous")
        assert store.note_result(live, "upstream_read_timeout", attempt=previous)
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
        sent: list[dict] = []

        async def receive():
            if incoming:
                return incoming.pop(0)
            await asyncio.sleep(60)
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        task = asyncio.create_task(client.app(scope, receive, send))
        try:
            for _ in range(200):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert started.is_set()
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            forwarded = b"".join(part.get("body", b"") for part in sent if isinstance(part.get("body"), bytes))
            assert forwarded == b""
            live = client.app.state.store.resolve(token)
            assert live is not None
            aggregate, attempts, ids = store.job_results(live)
            expected = "upstream_5xx" if server_failure else "upstream_read_timeout"
            assert aggregate == expected
            assert attempts[str(previous)] == "upstream_read_timeout"
            assert ids[str(previous)] == "req_previous"
            assert metrics.MODEL_ATTEMPTS.labels(outcome="upstream_5xx")._value.get() == before + int(server_failure)
            assert metrics.MODEL_ATTEMPTS.labels(outcome="ok")._value.get() == before_ok
            assert metrics.CONSECUTIVE_UPSTREAM_FAILURES._value.get() == 2 + int(server_failure)
            await _wait_settled(client.app.state.store, live, len(body))
            restarted = TokenStore(_budget_settings(str(state), max_bytes=100000))
            again = restarted.resolve(token)
            assert again is not None
            assert restarted.bytes_used(again) == len(body)
            assert again.last_result == expected
        finally:
            release.set()
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client.app.state.http.aclose()
            client.app.state.http = old


def test_overlapping_replacement_keeps_only_the_committed_bearer(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed replacement must not revive the old bearer after a later one commits."""
    import secrets

    from app.model_proxy.tokens import TOKEN_PREFIX, TokenPersistError, TokenStore

    settings = _budget_settings(str(tmp_path / "jobs.json"))
    store = TokenStore(settings)
    minted: list[str] = []

    def capture(nbytes: int) -> str:
        raw = f"{len(minted):02d}" + ("a" * (nbytes - 2))
        minted.append(TOKEN_PREFIX + raw)
        return raw

    monkeypatch.setattr(secrets, "token_urlsafe", capture)
    original = store.issue(job_id="b" * 32, timeout_seconds=60)
    assert original.token == minted[0]
    real = TokenStore._write_snapshot
    started = threading.Event()
    release = threading.Event()
    writes = {"n": 1}

    def fail_second(self, path, payload, seq):
        writes["n"] += 1
        if writes["n"] == 2:
            started.set()
            assert release.wait(3)
            return False
        return real(self, path, payload, seq)

    monkeypatch.setattr(TokenStore, "_write_snapshot", fail_second)
    outcome: dict[str, str] = {}

    def _failing() -> None:
        try:
            store.issue(job_id="b" * 32, timeout_seconds=60)
            outcome["fail"] = "returned"
        except TokenPersistError:
            outcome["fail"] = "persist"

    first = threading.Thread(target=_failing)
    first.start()
    assert started.wait(2)
    second_box: dict[str, str] = {}

    def _succeed() -> None:
        issued = store.issue(job_id="b" * 32, timeout_seconds=60)
        second_box["token"] = issued.token

    second = threading.Thread(target=_succeed)
    second.start()
    release.set()
    first.join(3)
    second.join(3)
    assert outcome["fail"] == "persist"
    assert second_box["token"] == minted[2]
    assert store.resolve(original.token) is None
    assert store.resolve(minted[1]) is None
    assert store.resolve(minted[2]) is not None
    monkeypatch.setattr(TokenStore, "_write_snapshot", real)
    restarted = TokenStore(settings)
    assert restarted.resolve(original.token) is None
    assert restarted.resolve(minted[1]) is None
    assert restarted.resolve(minted[2]) is not None


def test_slow_post_commit_maintenance_does_not_block_live_accounting_or_restore_old_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from app.model_proxy.tokens import TokenStore

    path = str(tmp_path / "jobs.json")
    settings = _budget_settings(path)
    store = TokenStore(settings)
    current = store.issue(job_id="current", timeout_seconds=60)
    other = store.issue(job_id="other", timeout_seconds=60)
    live = store.resolve(other.token)
    assert live is not None
    with store._lock:
        older_payload, older_seq = store._snapshot_locked()

    committed = threading.Event()
    release = threading.Event()

    def fail_compaction(self, journal, seq):
        committed.set()
        assert release.wait(3)
        raise OSError("journal compaction failed after checkpoint commit")

    monkeypatch.setattr(TokenStore, "_filter_journal", fail_compaction)
    with ThreadPoolExecutor(max_workers=3) as pool:
        replacement = pool.submit(store.issue, job_id="current", timeout_seconds=60)
        try:
            assert committed.wait(2)
            older = pool.submit(store._write_snapshot, path, older_payload, older_seq)
            accounted = pool.submit(store.stage_out, live, 3)
            assert accounted.result(timeout=1)[0] == 3
        finally:
            release.set()
        issued = replacement.result(timeout=2)
        assert older.result(timeout=2)

    restarted = TokenStore(settings)
    assert restarted.resolve(current.token) is None
    assert restarted.resolve(issued.token) is not None


@pytest.mark.parametrize("failure", ["access", "invalid-json"])
def test_unreadable_snapshot_cannot_be_replaced(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str) -> None:
    from app.model_proxy.tokens import TokenPersistError, TokenStore

    path = tmp_path / "jobs.json"
    settings = _budget_settings(str(path))
    store = TokenStore(settings)
    issued = store.issue(job_id="saved", timeout_seconds=60)
    saved = path.read_bytes()
    read_text = Path.read_text

    def fail_snapshot_read(target, *args, **kwargs):
        if target == path:
            if failure == "invalid-json":
                return "{"
            raise PermissionError("cannot read job snapshot")
        return read_text(target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", fail_snapshot_read)
        with pytest.raises(TokenPersistError, match="cannot load"):
            TokenStore(settings)
    assert path.read_bytes() == saved
    restored = TokenStore(settings).resolve(issued.token)
    assert restored is not None


def test_job_checkpoint_keeps_journal_if_snapshot_directory_sync_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.model_proxy import tokens

    path = tmp_path / "jobs.json"
    settings = _budget_settings(str(path))
    store = tokens.TokenStore(settings)
    issued = store.issue(job_id="saved", timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    charged, seq = store.stage_out(rec, 12)
    assert store.append_journal_line(seq, rec.token_hash, charged)
    journal = path.with_suffix(".json.journal")
    before = journal.read_bytes()

    def refuse_snapshot_sync(target: Path) -> None:
        if target == path:
            raise OSError("directory sync failed")

    with monkeypatch.context() as patch:
        patch.setattr(tokens, "_sync_parent", refuse_snapshot_sync)
        store.checkpoint()
    assert journal.read_bytes() == before
    resumed = tokens.TokenStore(settings)
    restored = resumed.resolve(issued.token)
    assert restored is not None and resumed.bytes_used(restored) == charged


@pytest.mark.parametrize("operation", ["replacement", "admission", "upload"])
@pytest.mark.parametrize("restore_fails", [False, True])
def test_job_state_acknowledgment_requires_durable_directory_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, operation: str, restore_fails: bool
) -> None:
    from app.model_proxy import tokens

    path = tmp_path / "jobs.json"
    settings = _budget_settings(str(path))
    store = tokens.TokenStore(settings)
    original = store.issue(job_id="existing", timeout_seconds=60)
    rec = store.resolve(original.token)
    assert rec is not None
    if operation == "upload":
        assert store.begin_request(rec) is None
    previous_snapshot = path.read_bytes()
    replace_synced = tokens._replace_synced
    restore_attempted = False

    def fail_sync(target: Path) -> None:
        if target == path:
            raise OSError("directory write failed")

    def restore_or_fail(target: Path, contents: str) -> None:
        nonlocal restore_attempted
        if target == path and contents.encode() == previous_snapshot:
            restore_attempted = True
            if restore_fails:
                raise OSError("restore write failed")
        replace_synced(target, contents)

    with monkeypatch.context() as patch:
        patch.setattr(tokens, "_sync_parent", fail_sync)
        patch.setattr(tokens, "_replace_synced", restore_or_fail)
        if operation == "replacement":
            with pytest.raises(tokens.TokenPersistError):
                store.issue(job_id="existing", timeout_seconds=60)
        elif operation == "admission":
            assert store.begin_request(rec) == "persist_failed"
        else:
            assert store.record_bytes_in(rec, 99) == "persist_failed"
        assert store.resolve(original.token) is None
        assert not store.still_valid(rec)
        assert store.begin_request(rec) == "persist_failed"
        assert store.record_bytes_in(rec, 1) == "persist_failed"

    assert restore_attempted
    assert (path.read_bytes() != previous_snapshot) is restore_fails
    restarted = tokens.TokenStore(settings)
    restored = restarted.resolve(original.token)
    assert restored is not None
    assert restored.req_count == int(operation == "upload") and restored.bytes_in == 0
    # The rollback is recoverable before any successful corrective write.
    assert tokens.read_job_snapshot(path).encode() == previous_snapshot
    assert store.checkpoint()
    assert store.resolve(original.token) is rec


def test_rejected_upload_recovers_when_snapshot_commit_and_restore_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sqlite3
    from contextlib import closing

    from app.model_proxy import tokens

    path = tmp_path / "jobs.json"
    settings = _budget_settings(str(path))
    store = tokens.TokenStore(settings)
    issued = store.issue(job_id="saved", timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    assert store.begin_request(rec) is None
    previous = tokens.read_job_snapshot(path)
    replace = tokens._replace_synced
    commit_snapshot = tokens._commit_snapshot
    failed_commit = False

    def fail_commit(conn: sqlite3.Connection, digest: str) -> None:
        nonlocal failed_commit
        conn.execute("PRAGMA busy_timeout = 0")
        try:
            commit_snapshot(conn, digest)
        except sqlite3.OperationalError as exc:
            assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
            assert not conn.in_transaction
            failed_commit = True
            raise

    def replace_without_restore(target: Path, contents: str) -> None:
        if target == path and contents == previous:
            raise OSError("restore write failed")
        replace(target, contents)

    monkeypatch.setattr(tokens, "_commit_snapshot", fail_commit)
    monkeypatch.setattr(tokens, "_replace_synced", replace_without_restore)
    with closing(sqlite3.connect(tokens._snapshot_commit_path(path))) as reader:
        # A concurrent reader lets the writer stage a complete transaction but
        # prevents COMMIT from obtaining the exclusive lock to publish it.
        reader.execute("BEGIN")
        assert reader.execute("SELECT digest FROM snapshot_commit WHERE id = 1").fetchone() is not None
        assert store.record_bytes_in(rec, 99) == "persist_failed"
    assert failed_commit
    assert path.read_text(encoding="utf-8") != previous
    assert tokens.read_job_snapshot(path) == previous
    restored = tokens.TokenStore(settings).resolve(issued.token)
    assert restored is not None and restored.bytes_in == 0


def test_acknowledged_bearer_replacement_survives_process_exit_without_outbound_journal(tmp_path: Path) -> None:
    import json
    import subprocess
    import sys
    from dataclasses import asdict

    from app.model_proxy.tokens import TokenStore

    path = tmp_path / "jobs.json"
    settings = _budget_settings(str(path))
    script = """
import json, os, sys
from app.model_proxy.settings import ProxySettings
from app.model_proxy.tokens import TokenStore

store = TokenStore(ProxySettings(**json.loads(sys.argv[1])))
original = store.issue(job_id="existing", timeout_seconds=60)
replacement = store.issue(job_id="existing", timeout_seconds=60)
print(json.dumps([original.token, replacement.token]), flush=True)
os._exit(0)
"""
    child = subprocess.run(
        [sys.executable, "-c", script, json.dumps(asdict(settings))], capture_output=True, text=True, timeout=15
    )
    assert child.returncode == 0, child.stderr
    assert not path.with_suffix(".json.journal").exists()
    original, replacement = json.loads(child.stdout)
    restarted = TokenStore(settings)
    assert restarted.resolve(original) is None
    assert restarted.resolve(replacement) is not None


@pytest.mark.parametrize("directory_stays_unavailable", [False, True])
def test_bearer_replacement_recovers_commit_boundary_without_outbound_journal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, directory_stays_unavailable: bool
) -> None:
    import sqlite3

    from app.model_proxy import tokens

    path = tmp_path / "jobs.json"
    settings = _budget_settings(str(path))
    store = tokens.TokenStore(settings)
    original = store.issue(job_id="existing", timeout_seconds=60)
    commit_snapshot = tokens._commit_snapshot
    sync_parent = tokens._sync_parent
    journal = path.with_suffix(".json.journal")
    probe = tokens._snapshot_commit_path(path)
    sync_attempted = False

    def fail_after_commit(conn: sqlite3.Connection, digest: str) -> None:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert conn.execute("PRAGMA synchronous").fetchone() == (3,)  # EXTRA
        assert not journal.exists()
        commit_snapshot(conn, digest)
        raise sqlite3.OperationalError("directory sync failed after journal deletion")

    def sync_or_fail(target: Path) -> None:
        nonlocal sync_attempted
        if target == probe:
            sync_attempted = True
            if directory_stays_unavailable:
                raise OSError("cannot confirm directory durability")
        sync_parent(target)

    with monkeypatch.context() as patch:
        patch.setattr(tokens, "_commit_snapshot", fail_after_commit)
        patch.setattr(tokens, "_sync_parent", sync_or_fail)
        if directory_stays_unavailable:
            with pytest.raises(tokens.TokenPersistError, match="job state write failed"):
                store.issue(job_id="existing", timeout_seconds=60)
            assert store.resolve(original.token) is None
            assert not store.checkpoint()
            with pytest.raises(tokens.TokenPersistError, match="cannot load"):
                tokens.TokenStore(settings)
        else:
            issued = store.issue(job_id="existing", timeout_seconds=60)
    assert sync_attempted
    assert not journal.exists()
    restarted = tokens.TokenStore(settings)
    assert restarted.resolve(original.token) is None
    if not directory_stays_unavailable:
        assert restarted.resolve(issued.token) is not None


def test_job_checkpoint_compacts_only_after_syncing_the_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.model_proxy import tokens

    path = tmp_path / "jobs.json"
    settings = _budget_settings(str(path))
    store = tokens.TokenStore(settings)
    issued = store.issue(job_id="saved", timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    with store._lock:
        payload, snapshot_seq = store._snapshot_locked()
    charged, seq = store.stage_out(rec, 12)
    assert store.append_journal_line(seq, rec.token_hash, charged)
    journal = path.with_suffix(".json.journal")
    events: list[tuple[str, str]] = []
    replace = os.replace
    fsync = os.fsync

    def tracked_replace(src, dst):
        events.append(("replace", dst.name))
        replace(src, dst)

    def tracked_fsync(fd):
        events.append(("file sync", ""))
        fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", tracked_replace)
        patch.setattr(os, "fsync", tracked_fsync)
        patch.setattr(tokens, "_sync_parent", lambda dest: events.append(("directory sync", dest.name)))
        assert store._write_snapshot(str(path), payload, snapshot_seq)

    installed = events.index(("replace", path.name))
    committed = events.index(("directory sync", path.name))
    reclaimed = events.index(("replace", journal.name))
    assert installed < committed < reclaimed
    assert events[reclaimed - 1] == ("file sync", "")
    assert events[reclaimed + 1] == ("directory sync", journal.name)
    restored_store = tokens.TokenStore(settings)
    restored = restored_store.resolve(issued.token)
    assert restored is not None and restored_store.bytes_used(restored) == charged


@pytest.mark.parametrize("deferred_repair", [False, True])
def test_partial_journal_append_is_repaired_before_next_charge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, deferred_repair: bool
) -> None:
    from app.model_proxy.tokens import TokenStore

    path = tmp_path / "jobs.json"
    journal = path.with_suffix(".json.journal")
    settings = _budget_settings(str(path))
    store = TokenStore(settings)
    issued = store.issue(job_id="partial-journal", timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    original, seq = store.stage_out(rec, 8)
    assert store.append_journal_line(seq, rec.token_hash, original)
    previous = journal.read_bytes()
    real_open = Path.open

    class _ShortWriter:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()

        def seek(self, *args):
            return self.handle.seek(*args)

        def truncate(self, length):
            if deferred_repair:
                raise OSError("temporary truncate failure")
            return self.handle.truncate(length)

        def fileno(self):
            return self.handle.fileno()

        def write(self, data):
            return self.handle.write(data[:8])

    def open_short_writer(target, mode="r", *args, **kwargs):
        handle = real_open(target, mode, *args, **kwargs)
        return _ShortWriter(handle) if target == journal and mode == "ab" else handle

    failed, seq = store.stage_out(rec, 11)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", open_short_writer)
        assert not store.append_journal_line(seq, rec.token_hash, failed)
    if deferred_repair:
        assert journal.read_bytes() != previous
    else:
        assert journal.read_bytes() == previous

    delivered, seq = store.stage_out(rec, 17)
    if deferred_repair:

        def refuse_repair(target, mode="r", *args, **kwargs):
            if target == journal and mode == "r+b":
                raise OSError("repair still unavailable")
            return real_open(target, mode, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", refuse_repair)
            assert not store.append_journal_line(seq, rec.token_hash, delivered)
    # The next writer runs before the failed request can checkpoint its rollback.
    assert store.append_journal_line(seq, rec.token_hash, delivered)
    store.rollback_out(rec, failed)
    reopened = TokenStore(settings)
    loaded = reopened.resolve(issued.token)
    assert loaded is not None and reopened.bytes_used(loaded) == original + delivered


@pytest.mark.parametrize("tail", [b"99 incomplete", b"99 malformed\n"])
def test_journal_startup_distinguishes_an_incomplete_tail_from_corruption(tmp_path: Path, tail: bytes) -> None:
    from app.model_proxy.tokens import TokenPersistError, TokenStore

    path = tmp_path / "jobs.json"
    journal = path.with_suffix(".json.journal")
    settings = _budget_settings(str(path))
    store = TokenStore(settings)
    issued = store.issue(job_id="restart-tail", timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    charged, seq = store.stage_out(rec, 8)
    assert store.append_journal_line(seq, rec.token_hash, charged)
    original = journal.read_bytes()
    journal.write_bytes(original + tail)

    if tail.endswith(b"\n"):
        with pytest.raises(TokenPersistError, match="cannot replay"):
            TokenStore(settings)
        assert journal.read_bytes() == original + tail
    else:
        restarted = TokenStore(settings)
        loaded = restarted.resolve(issued.token)
        assert loaded is not None and restarted.bytes_used(loaded) == charged
        assert journal.read_bytes() == original


def test_cannot_load_spent_allowance_when_journal_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.model_proxy.tokens import TokenPersistError, TokenStore

    settings = _budget_settings(str(tmp_path / "jobs.json"))
    store = TokenStore(settings)
    issued = store.issue(job_id="journal", timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    charged, seq = store.stage_out(rec, 8)
    assert store.append_journal_line(seq, rec.token_hash, charged)
    read_bytes = Path.read_bytes

    def fail_journal_read(path, *args, **kwargs):
        if path.name == "jobs.json.journal":
            raise PermissionError("cannot read job journal")
        return read_bytes(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", fail_journal_read)
        with pytest.raises(TokenPersistError, match="cannot replay"):
            TokenStore(settings)
    restarted = TokenStore(settings)
    restored = restarted.resolve(issued.token)
    assert restored is not None and restarted.bytes_used(restored) == charged


def test_failed_upload_charge_is_excluded_from_other_checkpoints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from app.model_proxy.tokens import TokenStore

    settings = _budget_settings(str(tmp_path / "jobs.json"))
    store = TokenStore(settings)
    issued = store.issue(job_id="uploads", timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    assert store.begin_request(rec) is None
    assert store.begin_request(rec) is None
    write_snapshot = store._write_snapshot
    started = threading.Event()
    release = threading.Event()
    second_at_gate = threading.Event()
    original_gate = store._checkpoint_gate

    class _ObservedGate:
        def __enter__(self):
            if started.is_set():
                second_at_gate.set()
            original_gate.acquire()

        def __exit__(self, *_exc):
            original_gate.release()

    def fail_first(path, payload, seq):
        if not started.is_set():
            started.set()
            assert release.wait(3)
            return False
        return write_snapshot(path, payload, seq)

    monkeypatch.setattr(store, "_write_snapshot", fail_first)
    monkeypatch.setattr(store, "_checkpoint_gate", _ObservedGate())
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(store.record_bytes_in, rec, 20)
        try:
            assert started.wait(2)
            sibling = pool.submit(store.record_bytes_in, rec, 30)
            assert second_at_gate.wait(2)
            snapshot = pool.submit(store.checkpoint)
        finally:
            release.set()
        assert first.result(timeout=2) == "persist_failed"
        assert sibling.result(timeout=2) is None
        assert snapshot.result(timeout=2)
    assert store.bytes_used(rec) == 30
    restarted = TokenStore(settings)
    restored = restarted.resolve(issued.token)
    assert restored is not None and restarted.bytes_used(restored) == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [False, True])
async def test_buffered_json_discards_body_when_headers_outlive_request(tmp_path: Path, disconnect: bool) -> None:
    from app.model_proxy.proxy import BufferedProviderResponse
    from app.model_proxy.tokens import TokenStore

    store = TokenStore(_budget_settings(str(tmp_path / "jobs.json")))
    issued = store.issue(job_id="buffered", timeout_seconds=60)
    rec = store.resolve(issued.token)
    assert rec is not None
    content = b'{"output":[]}'
    charged, seq = store.stage_out(rec, len(content))
    assert store.append_journal_line(seq, rec.token_hash, charged)
    response = BufferedProviderResponse(
        content,
        store=store,
        rec=rec,
        media_type="application/json",
        on_body_start=lambda: pytest.fail("discarded response started sending its body"),
    )
    headers_started = asyncio.Event()
    release_headers = asyncio.Event()
    messages = []

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.start":
            headers_started.set()
            await release_headers.wait()

    task = asyncio.create_task(response({"type": "http"}, None, send))
    try:
        await asyncio.wait_for(headers_started.wait(), timeout=2)
        if disconnect:
            task.cancel()
            error = asyncio.CancelledError
        else:
            rec.expires_at = time.time() - 1
            release_headers.set()
            error = ConnectionAbortedError
        with pytest.raises(error):
            await asyncio.wait_for(task, timeout=2)
        assert [message["type"] for message in messages] == ["http.response.start"]
        await _wait_settled(store, rec, 0)
        restarted = TokenStore(store._settings)
        restored = restarted.resolve(issued.token)
        assert restored is not None and restarted.bytes_used(restored) == 0
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["checkpoint", "slot_release"])
async def test_json_body_is_not_sent_when_the_token_expires(
    monkeypatch: pytest.MonkeyPatch, tmp_path, phase: str
) -> None:
    """The bearer must remain valid when the ASGI response starts."""

    import json

    from app.model_proxy.tokens import TokenStore

    provider = b'{"secret":"PROVIDER_BODY"}'
    request_body = b'{"model":"x"}'
    started = threading.Event()
    release = threading.Event()
    real_checkpoint = TokenStore.checkpoint

    def slow_checkpoint(self):
        if any(rec.last_result == "upstream_status" for rec in self._by_hash.values()):
            started.set()
            assert release.wait(3)
        return real_checkpoint(self)

    real_end = TokenStore.end_request

    def slow_end(self, rec, *, refund_request=False):
        started.set()
        assert release.wait(3)
        return real_end(self, rec, refund_request=refund_request)

    if phase == "checkpoint":
        monkeypatch.setattr(TokenStore, "checkpoint", slow_checkpoint)
    else:
        monkeypatch.setattr(TokenStore, "end_request", slow_end)
    state = tmp_path / "jobs.json"
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(state),
        PROXY_MAX_BYTES_PER_JOB="100000",
        PROXY_UPSTREAM_TIMEOUT_SECONDS="5",
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="5",
    ) as client:

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=provider, headers={"content-type": "application/json"})

        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        token = _issue(client, "c" * 32)
        live = client.app.state.store.resolve(token)
        assert live is not None
        box: dict[str, httpx.Response] = {}

        def _post() -> None:
            box["resp"] = client.post(
                "/v1/responses",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                content=request_body,
            )

        worker = threading.Thread(target=_post)
        worker.start()
        try:
            assert started.wait(3)
            live.expires_at = time.time() - 1
            release.set()
            worker.join(5)
            response = box["resp"]
            assert response.status_code == 401
            assert b"PROVIDER_BODY" not in response.content
            assert live.bytes_in + live.bytes_out == len(request_body)
            saved = json.loads(state.read_text())
            digest = TokenStore.hash_token(token)
            with monkeypatch.context() as patch:
                # Inspect the recovered accounting just before expiry, leaving the
                # on-disk snapshot and its journal untouched.
                patch.setattr(time, "time", lambda: float(saved[digest]["expires_at"]) - 1)
                restarted = TokenStore(_budget_settings(str(state), max_bytes=100000))
                again = restarted.resolve(token)
                assert again is not None
                assert restarted.bytes_used(again) == len(request_body)
        finally:
            release.set()
            worker.join(3)
            await client.app.state.http.aclose()
            client.app.state.http = old


@pytest.mark.parametrize("padding", [b"", b"x" * 1024])
def test_generated_sse_charge_survives_restart_after_a_refund_checkpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path, padding: bytes
) -> None:
    """A checkpoint between reservation and refund preserves the marker charge."""
    from app.model_proxy.proxy import _TRUSTED_SSE
    from app.model_proxy.tokens import TokenStore

    frame = b'event: error\ndata: {"code":"api_error","message":"' + padding + b'"}\n\n'
    marker = _TRUSTED_SSE["upstream_5xx"]
    append = TokenStore.append_journal_line

    def checkpoint_before_refund(self, seq, token_hash, delta):
        if delta < 0:
            # Another job can checkpoint while this refund awaits its journal write.
            assert self.checkpoint()
        return append(self, seq, token_hash, delta)

    monkeypatch.setattr(TokenStore, "append_journal_line", checkpoint_before_refund)
    state = tmp_path / "jobs.json"
    with _open_proxy(
        monkeypatch,
        PROXY_JOB_STATE_PATH=str(state),
        PROXY_MAX_BYTES_PER_JOB="100000",
        PROXY_STREAM_IDLE_TIMEOUT_SECONDS="2",
        PROXY_UPSTREAM_TIMEOUT_SECONDS="5",
    ) as client:

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=frame, headers={"content-type": "text/event-stream"})

        old = _rebind_upstream(client, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        token = _issue(client, "d" * 32)
        body = b'{"stream":true}'
        try:
            with client.stream(
                "POST",
                "/v1/responses",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                content=body,
            ) as resp:
                assert resp.status_code == 200
                forwarded = b"".join(resp.iter_bytes())
            assert marker in forwarded
            assert b"api_error" not in forwarded
            restarted = TokenStore(_budget_settings(str(state), max_bytes=100000))
            again = restarted.resolve(token)
            assert again is not None
            assert restarted.bytes_used(again) == len(body) + len(marker)
        finally:
            import anyio

            anyio.run(client.app.state.http.aclose)
            client.app.state.http = old

"""Allowlisted reverse proxy for POST /v1/responses with SSE passthrough."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine

import httpx
from fastapi import Request, Response
from fastapi.responses import StreamingResponse

from app.model_proxy import metrics
from app.model_proxy.failures import (
    classify_failed_response,
    classify_structured_error,
    classify_transport,
    classify_upstream_status,
    error_body,
    is_usable_completed_response,
)
from app.model_proxy.providers.base import Provider
from app.model_proxy.settings import DEFAULT_MAX_BYTES_PER_JOB, ProxySettings
from app.model_proxy.tokens import JobTokenRecord, TokenStore
from app.model_proxy.upstream_client import UpstreamLease

logger = logging.getLogger(__name__)


class _OwnedStreamingResponse(StreamingResponse):
    """Streaming response that releases the job slot even if the body never starts."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        release: Callable[[], Awaitable[None]],
        status_code: int,
        headers: dict[str, str] | None,
        media_type: str,
    ) -> None:
        super().__init__(content, status_code=status_code, headers=headers, media_type=media_type)
        self._release = release

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Task cancellation during send can abandon the async-for without
            # closing the body generator. aclose runs stream_body.finally so
            # terminal outcomes and ownership release still happen.
            iterator = getattr(self, "body_iterator", None)
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception):
                    await aclose()
            await self._release()


_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

_STRIP_RESPONSE_HEADERS = _HOP_BY_HOP | {
    "content-encoding",
    "content-length",
    "transfer-encoding",
}

# Responses API terminal events. EOF before a complete one of them is a broken stream.
# completed is a real success; incomplete, failed, and structured error finished normally
# and are not connectivity failures. A frame counts only after its terminating blank line.
_SSE_TERMINAL_RANK = {
    "response.completed": 3,
    "response.failed": 2,
    "response.incomplete": 1,
    "error": 2,
}
# Default unfinished-frame inspector cap when a caller does not pass the job
# byte budget. Forwarding still follows ``max_bytes_per_job``; overflow stops
# inspection only and does not truncate the stream early.
_MAX_SSE_FRAME_BYTES = DEFAULT_MAX_BYTES_PER_JOB
_UTF8_BOM = b"\xef\xbb\xbf"
# Emitted when a streaming response hits the job byte budget so Codex logs a
# stable local token instead of only "stream disconnected" (AR51-046/051).
# Complete SSE frame only — never glued onto a truncated upstream event.
# Top-level "error":"byte_limit" is what classify_codex_error trusts (AR51-046).
_BYTE_LIMIT_SSE = b'event: error\ndata: {"error":"byte_limit"}\n\n'
# Local storage failure. Distinct from the byte cap so operators are not sent
# to raise PROXY_MAX_BYTES_PER_JOB when the state volume could not be written.
_PERSIST_FAILED_SSE = b'event: error\ndata: {"error":"persist_failed"}\n\n'


# Prebuilt frames only — never interpolate a label into SSE (security).
_TRUSTED_SSE: dict[str, bytes] = {
    "upstream_5xx": b'event: error\ndata: {"error":"upstream_5xx"}\n\n',
    "upstream_quota": b'event: error\ndata: {"error":"upstream_quota"}\n\n',
    "upstream_rate_limit": b'event: error\ndata: {"error":"upstream_rate_limit"}\n\n',
    "upstream_auth": b'event: error\ndata: {"error":"upstream_auth"}\n\n',
}
_COMMITTABLE_SSE_ERRORS = frozenset(_TRUSTED_SSE)


def _trusted_outcome_sse(label: str) -> bytes:
    """Trusted SSE error frame Codex consumes for a classified provider failure.

    Replaces the original terminal event so classification is not stuck on a
    trailing marker Codex may never read (AR51-041).
    """
    return _TRUSTED_SSE.get(label, b"")


# Test hook: number of bytes examined by ``_next_line_break`` (AR51-018).
_line_break_scan_bytes = 0


def _sse_line_end(buf: bytearray | bytes, at: int, *, eof: bool = False) -> int | None:
    """Index after the line terminator at ``at``, or ``None`` if incomplete."""
    if at >= len(buf):
        return None
    if buf[at] == 0x0A:  # LF
        return at + 1
    if buf[at] == 0x0D:  # CR or CRLF
        if at + 1 < len(buf) and buf[at + 1] == 0x0A:
            return at + 2
        if at + 1 == len(buf):
            # Final CR may still become CRLF when another chunk arrives.
            return at + 1 if eof else None
        return at + 1
    return None


def _next_line_break(buf: bytearray | bytes, start: int) -> int:
    """Index of the next CR or LF at or after ``start``, or ``-1``.

    Single forward scan so an LF-only chunk does not re-walk the suffix for CR
    on every line (AR51-018).
    """
    global _line_break_scan_bytes
    n = len(buf)
    i = max(0, int(start))
    while i < n:
        _line_break_scan_bytes += 1
        b = buf[i]
        if b == 0x0A or b == 0x0D:
            return i
        i += 1
    return -1


def _find_sse_frame(
    buf: bytearray,
    *,
    start: int = 0,
    eof: bool = True,
) -> tuple[int, int] | None:
    """Return ``(empty-line index, index after empty line)`` for one complete frame.

    SSE ends a frame on an empty line. Line endings may be LF, CR, or CRLF, and
    consecutive lines may mix them (``data…\\n`` + blank ``\\r\\n`` → ``\\n\\r\\n``).
    ``start`` is ignored: the unfinished-frame buffer always begins at index 0.
    Trailing bare CR is accepted only when ``eof`` is true.
    """
    del start
    line_start = 0
    i = 0
    while i < len(buf):
        end = _sse_line_end(buf, i, eof=eof)
        if end is None:
            next_break = _next_line_break(buf, i + 1)
            if next_break < 0:
                return None
            i = next_break
            continue
        if i == line_start:
            return i, end
        line_start = end
        i = end
    return None


class _SseHold:
    """Incremental SSE frame buffer for the forwarding path (AR51-018 / AR51-027).

    Incomplete frames stay here until a blank line arrives (or EOF makes a trailing
    bare CR definitive). Scan work is linear: the cursor only walks new bytes.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self._line_start = 0
        self._cursor = 0

    def __len__(self) -> int:
        return len(self._buf)

    def extend(self, data: bytes) -> None:
        if data:
            self._buf.extend(data)

    def _reset_scan(self) -> None:
        self._line_start = 0
        self._cursor = 0

    def clear(self) -> int:
        """Drop the incomplete frame and return how many bytes were discarded."""
        n = len(self._buf)
        self._buf.clear()
        self._reset_scan()
        return n

    def take_frames(self, *, eof: bool = False) -> list[bytes]:
        """Return every complete SSE frame; leave an unfinished prefix in place."""
        frames: list[bytes] = []
        while True:
            if self._cursor >= len(self._buf):
                return frames
            end = _sse_line_end(self._buf, self._cursor, eof=eof)
            if end is None:
                if self._buf[self._cursor] in (0x0A, 0x0D) and not eof:
                    return frames  # trailing CR may still become CRLF
                next_break = _next_line_break(self._buf, self._cursor + 1)
                if next_break < 0:
                    # Whole unfinished prefix already searched (AR51-018).
                    self._cursor = len(self._buf)
                    return frames
                self._cursor = next_break
                continue
            if self._cursor == self._line_start:
                # Empty line ends the frame that started at buffer index 0.
                after = end
                frames.append(bytes(self._buf[:after]))
                del self._buf[:after]
                self._reset_scan()
                continue
            self._line_start = end
            self._cursor = end


def _sse_field(line: bytes, name: bytes) -> bytes | None:
    prefix = name + b":"
    if not line.startswith(prefix):
        return None
    value = line[len(prefix) :]
    if value.startswith(b" "):
        value = value[1:]
    return value


def _frame_terminal(frame: bytes) -> tuple[str, str]:
    """Return ``(terminal_name, error_result)`` for a finished SSE frame.

    Terminal Responses events need a JSON ``data`` object with matching ``type``,
    a ``response`` object, and a ``status`` consistent with the event. Structured
    ``error`` events need a decodeable payload; ``error_result`` carries the
    classified label. ``response.failed`` with a nested ``server_error`` also
    sets ``error_result`` to ``upstream_5xx``. Empty or malformed data is not
    terminal. Decoder-limit failures are inspection misses, not crashes. A BOM
    is not stripped here: only one BOM at the start of the stream is ignored,
    and that happens before a frame is committed (AR51-047 / AR51-071).
    """
    event_name = ""
    data_parts: list[bytes] = []
    normalized = frame.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    for line in normalized.split(b"\n"):
        if not line or line.startswith(b":"):
            continue
        event_value = _sse_field(line, b"event")
        if event_value is not None:
            event_name = event_value.decode("utf-8", "replace")
            continue
        data_value = _sse_field(line, b"data")
        if data_value is not None:
            data_parts.append(data_value)
    if not data_parts:
        return "", ""
    try:
        payload = json.loads(b"\n".join(data_parts))
    except (json.JSONDecodeError, UnicodeError, ValueError, RecursionError):
        return "", ""
    if not isinstance(payload, dict):
        return "", ""
    kind = payload.get("type")
    if not isinstance(kind, str):
        kind = event_name if event_name in _SSE_TERMINAL_RANK else ""
    if event_name and kind and event_name != kind:
        return "", ""
    if kind == "error" or event_name == "error":
        label = classify_structured_error(payload)
        # Empty / field-less error objects are not terminal (AR51-057).
        if not label:
            return "", ""
        return "error", label
    if kind not in _SSE_TERMINAL_RANK:
        return "", ""
    response_obj = payload.get("response")
    if not isinstance(response_obj, dict):
        return "", ""
    expected_status = kind.removeprefix("response.")
    if response_obj.get("status") != expected_status:
        return "", ""
    if kind == "response.completed" and not is_usable_completed_response(response_obj):
        return "", ""
    if kind == "response.failed":
        label, _outcome = classify_failed_response(payload)
        if label in {"upstream_5xx", "upstream_quota", "upstream_auth", "upstream_rate_limit"}:
            return kind, label
        return kind, ""
    return kind, ""


class _SseTerminals:
    """Highest-ranked terminal event whose full SSE frame has arrived.

    The unfinished frame lives in one ``bytearray``. An event that passes
    ``max_frame_bytes`` without a blank line sets ``overflow`` and drops the
    inspector buffer so a provider that never sends a delimiter cannot pin the
    process. Forwarding continues within the job byte budget; overflow only
    disables further classification. Line parsing is incremental: ``_cursor``
    only advances across new bytes, including mixed LF/CRLF endings split
    between HTTP chunks. Call ``flush_eof`` when the upstream stream ends so a
    trailing bare CR can close the frame.
    """

    def __init__(self, max_frame_bytes: int = _MAX_SSE_FRAME_BYTES) -> None:
        self._max_frame_bytes = max(1, int(max_frame_bytes))
        self._buf = bytearray()
        self._line_start = 0
        self._cursor = 0
        self._bom_pending = True
        self.terminal = ""
        self.error_result = ""
        self.overflow = False
        # A structured client error that must not block a later terminal and
        # must not be counted as a broken stream when it is the last event
        # (AR51-058 / AR51-062).
        self.client_error = False

    def _reset_scan(self) -> None:
        self._line_start = 0
        self._cursor = 0

    def _drop_leading_bom(self) -> None:
        """Ignore one UTF-8 BOM at the start of the inspected stream (AR51-047)."""
        if not self._bom_pending:
            return
        if len(self._buf) < len(_UTF8_BOM):
            # Incomplete prefix: wait unless it already cannot be a BOM.
            if self._buf and not _UTF8_BOM.startswith(bytes(self._buf)):
                self._bom_pending = False
            return
        if self._buf.startswith(_UTF8_BOM):
            del self._buf[: len(_UTF8_BOM)]
            self._reset_scan()
        self._bom_pending = False

    def _commit_frame(self, frame: bytes) -> None:
        name, error_result = _frame_terminal(frame)
        if name == "error":
            if error_result in _COMMITTABLE_SSE_ERRORS:
                # A later explicit provider error replaces an earlier one, but
                # never a completed response (AR51-058).
                if self.terminal != "response.completed":
                    self.terminal = name
                    self.error_result = error_result
                return
            if error_result == "upstream_status":
                self.client_error = True
            return
        if _SSE_TERMINAL_RANK.get(name, 0) > _SSE_TERMINAL_RANK.get(self.terminal, 0):
            self.terminal = name
            self.error_result = error_result

    def _accept_line_end(self, end: int) -> None:
        if self._cursor == self._line_start:
            frame = bytes(self._buf[: self._line_start])
            del self._buf[:end]
            self._reset_scan()
            self._commit_frame(frame)
            return
        self._line_start = end
        self._cursor = end

    def feed(self, piece: bytes) -> None:
        if self.overflow or not piece:
            return
        self._buf.extend(piece)
        self._drop_leading_bom()
        if self._bom_pending:
            return
        while True:
            if self._line_start > self._max_frame_bytes:
                self.overflow = True
                self._buf.clear()
                self._reset_scan()
                return
            if self._cursor >= len(self._buf):
                return
            end = _sse_line_end(self._buf, self._cursor)
            if end is None:
                if self._buf[self._cursor] in (0x0A, 0x0D):
                    return  # trailing CR may still become CRLF
                next_break = _next_line_break(self._buf, self._cursor + 1)
                if next_break < 0:
                    if len(self._buf) > self._max_frame_bytes:
                        self.overflow = True
                        self._buf.clear()
                        self._reset_scan()
                        return
                    # Whole prefix already searched; only new bytes need work.
                    self._cursor = len(self._buf)
                    return
                self._cursor = next_break
                continue
            self._accept_line_end(end)

    def flush_eof(self) -> None:
        """Accept a deferred trailing bare CR once the upstream stream has ended."""
        if self.overflow:
            return
        while self._cursor < len(self._buf):
            end = _sse_line_end(self._buf, self._cursor, eof=True)
            if end is None:
                return
            before = (self._line_start, self._cursor, len(self._buf))
            self._accept_line_end(end)
            if (self._line_start, self._cursor, len(self._buf)) == before:
                return


def allowlist_check(request: Request) -> str | None:
    """Return deny reason or None if allowed."""
    if request.method.upper() == "CONNECT":
        return "connect"
    if request.headers.get("upgrade", "").lower() == "websocket":
        return "websocket"
    path = request.url.path
    if path.startswith("http://") or path.startswith("https://"):
        return "absolute_url"
    if request.method.upper() != "POST":
        return "method"
    if path.rstrip("/") != "/v1/responses":
        return "path"
    return None


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _token_remaining(rec: JobTokenRecord) -> float:
    return max(0.0, float(rec.expires_at) - time.time())


async def read_bounded_body(
    request: Request,
    max_bytes: int,
    *,
    idle_timeout: float,
    overall_timeout: float,
    rec: JobTokenRecord | None = None,
    store: TokenStore | None = None,
) -> tuple[bytes | None, Response | None]:
    """Read the request body with size + wall-clock bounds.

    Rejects oversized ``Content-Length`` before reading. For chunked / unknown
    length, reads ``request.stream()`` incrementally and aborts at ``max_bytes``.
    Each chunk wait is bounded by idle, overall, and (when ``rec`` is set) token
    remaining lifetime via ``asyncio.timeout``.
    Returns ``(body, None)`` on success or ``(None, error_response)``.
    """
    cl_raw = request.headers.get("content-length")
    if cl_raw is not None and cl_raw.strip() != "":
        try:
            content_length = int(cl_raw)
        except ValueError:
            content_length = -1
        if content_length > max_bytes:
            metrics.REQUESTS.labels(result="body_too_large").inc()
            return None, Response(
                status_code=413,
                content='{"error":"body_too_large"}',
                media_type="application/json",
            )

    overall_deadline = time.monotonic() + float(overall_timeout)
    idle = float(idle_timeout)
    chunks: list[bytes] = []
    total = 0
    stream = request.stream()
    aiter = stream.__aiter__()
    while True:
        if store is not None and rec is not None and not store.still_valid(rec):
            metrics.REQUESTS.labels(result="expired").inc()
            return None, Response(
                status_code=401,
                content='{"error":"expired"}',
                media_type="application/json",
            )
        remaining = _remaining(overall_deadline)
        if remaining <= 0:
            metrics.REQUESTS.labels(result="upload_timeout").inc()
            return None, Response(
                status_code=408,
                content='{"error":"upload_timeout"}',
                media_type="application/json",
            )
        token_left = _token_remaining(rec) if rec is not None else remaining
        if rec is not None and token_left <= 0:
            metrics.REQUESTS.labels(result="expired").inc()
            return None, Response(
                status_code=401,
                content='{"error":"expired"}',
                media_type="application/json",
            )
        wait = min(idle, remaining, token_left if rec is not None else remaining)
        if wait <= 0:
            metrics.REQUESTS.labels(result="upload_timeout").inc()
            return None, Response(
                status_code=408,
                content='{"error":"upload_timeout"}',
                media_type="application/json",
            )
        try:
            if rec is not None:
                chunk = await _anext_or_invalidated(aiter, rec, wait)
            else:
                async with asyncio.timeout(wait):
                    chunk = await anext(aiter)
        except StopAsyncIteration:
            break
        except TimeoutError:
            if rec is not None and (rec.invalidated.is_set() or _token_remaining(rec) <= 0):
                metrics.REQUESTS.labels(result="expired").inc()
                return None, Response(
                    status_code=401,
                    content='{"error":"expired"}',
                    media_type="application/json",
                )
            if _remaining(overall_deadline) <= 0 or wait < idle:
                metrics.REQUESTS.labels(result="upload_timeout").inc()
                return None, Response(
                    status_code=408,
                    content='{"error":"upload_timeout"}',
                    media_type="application/json",
                )
            metrics.REQUESTS.labels(result="upload_idle_timeout").inc()
            return None, Response(
                status_code=408,
                content='{"error":"upload_idle_timeout"}',
                media_type="application/json",
            )
        if store is not None and rec is not None and not store.still_valid(rec):
            metrics.REQUESTS.labels(result="expired").inc()
            return None, Response(
                status_code=401,
                content='{"error":"expired"}',
                media_type="application/json",
            )
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            metrics.REQUESTS.labels(result="body_too_large").inc()
            return None, Response(
                status_code=413,
                content='{"error":"body_too_large"}',
                media_type="application/json",
            )
        chunks.append(chunk)
    return b"".join(chunks), None


async def _wait_invalidated(rec: JobTokenRecord, wait: float) -> bool:
    """Poll ``rec.invalidated`` until set or ``wait`` elapses. Cancellable.

    Returns True if invalidated, False on timeout. Uses a short sleep so a sync
    ``TokenStore.revoke`` (threadpool) wakes the waiter without blocking a worker
    thread for the full idle window.
    """
    deadline = time.monotonic() + float(wait)
    while time.monotonic() < deadline:
        if rec.invalidated.is_set():
            return True
        await asyncio.sleep(0.05)
    return rec.invalidated.is_set()


async def _aclose_httpx_response(resp: httpx.Response) -> None:
    try:
        await resp.aclose()
    except Exception:  # noqa: BLE001
        pass


async def _race_primary_or_invalidated[T](
    primary: Coroutine[object, object, T],
    rec: JobTokenRecord,
    wait: float,
    *,
    on_discard: Callable[[T], Awaitable[None]] | None = None,
) -> T:
    """Race ``primary`` against token invalidation for up to ``wait`` seconds.

    Cancellation-safe: a ``finally`` always cancels and awaits unfinished tasks.
    If ``primary`` completed with a value that is not returned to the caller
    (timeout, invalidation, or cancellation), ``on_discard`` is awaited on that
    value when provided (e.g. ``httpx.Response.aclose`` for a late upstream
    response).

    Returns the primary result when it finishes first and the token is still
    valid. Raises ``TimeoutError("expired")`` on invalidation and
    ``TimeoutError("idle")`` when the wait elapses without a primary result.
    Primary exceptions (including ``StopAsyncIteration``) propagate via
    ``Task.result()``.
    """
    if rec.invalidated.is_set():
        raise TimeoutError("expired")

    primary_task: asyncio.Task[T] = asyncio.create_task(primary)  # type: ignore[arg-type]
    inv_task = asyncio.create_task(_wait_invalidated(rec, wait))
    keep_result = False
    try:
        done, _pending = await asyncio.wait(
            {primary_task, inv_task},
            return_when=asyncio.FIRST_COMPLETED,
        )

        invalidated = rec.invalidated.is_set()
        if inv_task in done and not inv_task.cancelled():
            try:
                invalidated = invalidated or bool(inv_task.result())
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

        if invalidated:
            raise TimeoutError("expired")

        if primary_task in done and primary_task.cancelled():
            # A cancelled upstream task is the caller's cancellation, not a timeout.
            raise asyncio.CancelledError()

        if primary_task in done and not primary_task.cancelled():
            keep_result = True
            return primary_task.result()

        raise TimeoutError("idle")
    finally:
        for task in (primary_task, inv_task):
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, StopAsyncIteration, Exception):  # noqa: BLE001
                    pass
        if not keep_result and on_discard is not None and primary_task.done() and not primary_task.cancelled():
            if primary_task.exception() is None:
                try:
                    await on_discard(primary_task.result())
                except Exception:  # noqa: BLE001
                    pass


async def _anext_or_invalidated(
    aiter: AsyncIterator[bytes],
    rec: JobTokenRecord,
    wait: float,
) -> bytes:
    """Race ``anext(aiter)`` against token invalidation (revoke/expiry signal).

    Raises ``TimeoutError`` on idle/overall slice expiry, or when invalidated
    (caller distinguishes via ``rec.invalidated`` / ``still_valid``).
    Raises ``StopAsyncIteration`` on clean EOF.
    """
    return await _race_primary_or_invalidated(
        anext(aiter),  # type: ignore[arg-type]
        rec,
        wait,
    )


def _forward_response_headers(response: httpx.Response) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in response.headers.items():
        low = key.lower()
        if low in _STRIP_RESPONSE_HEADERS:
            continue
        if low == "authorization":
            continue
        out[key] = value
    return out


# Safe to keep when replacing a 5xx body with the stable upstream_5xx token.
# Retry guidance and provider correlation ids help clients and operators; body
# descriptors (content-length / encoding) are regenerated by Response.
_SAFE_5XX_HEADERS = frozenset(
    {
        "retry-after",
        "x-request-id",
        "x-openai-request-id",
        "openai-request-id",
        "cf-ray",
    }
)


_background_settlements: set[asyncio.Task[object]] = set()


def _track_settlement(task: asyncio.Task[object]) -> None:
    """Hold a refund/reap task until it finishes so cancellation cannot drop it."""
    _background_settlements.add(task)
    task.add_done_callback(_background_settlements.discard)


async def _append_out(store: TokenStore, rec: JobTokenRecord, taken: int, seq: int) -> bool:
    """Journal ``taken`` bytes. True means the caller now owns them.

    The refund for a cancelled request runs on its own task. A second
    cancellation therefore cannot leave the reservation charged (AR51-080).
    """
    loop = asyncio.get_running_loop()
    gate: asyncio.Future[bool] = loop.create_future()
    keep: asyncio.Future[bool] = loop.create_future()

    async def _run() -> bool:
        return await asyncio.to_thread(store.append_journal_line, seq, rec.token_hash, taken)

    append = asyncio.create_task(_run())

    def _finish(task: asyncio.Task[bool]) -> None:
        if gate.done():
            return
        if task.cancelled():
            gate.set_result(False)
            return
        exc = task.exception()
        if exc is not None:
            gate.set_exception(exc)
            return
        gate.set_result(bool(task.result()))

    append.add_done_callback(_finish)

    async def _settle() -> None:
        try:
            ok = await append
        except asyncio.CancelledError:
            ok = False
        if not ok:
            store.rollback_out(rec, taken)
            if not keep.done():
                keep.set_result(False)
            return
        try:
            retain = await keep
        except asyncio.CancelledError:
            retain = False
        if not retain:
            await _durable_refund(store, rec, taken)

    _track_settlement(asyncio.create_task(_settle()))
    try:
        ok = await gate
    except asyncio.CancelledError:
        if not keep.done():
            keep.set_result(False)
        raise
    if not ok:
        return False
    if not keep.done():
        keep.set_result(True)
    return True


async def _durable_consume(store: TokenStore, rec: JobTokenRecord, n: int) -> tuple[int, bool]:
    """Reserve outbound bytes and append the delta off the event loop.

    Returns ``(taken, persist_failed)``. A failed append rolls the reservation
    back and reports persistence separately from an exhausted byte budget
    (AR51-084). Callers must not forward bytes the next process would fail to
    count.
    """
    taken, seq = store.stage_out(rec, n)
    if taken == 0 or seq == 0:
        return taken, False
    if not await _append_out(store, rec, taken, seq):
        return 0, True
    return taken, False


async def _journal_existing_delta(store: TokenStore, rec: JobTokenRecord, delta: int) -> bool:
    """Append a journal line for bytes already moved in memory.

    Generated SSE replacements and trailers adjust the counter without a new
    reservation. The line has to land before the next snapshot, or a restart
    keeps the pre-adjustment charge (security / resource-limits).
    """
    if delta == 0:
        return True
    seq = store.alloc_journal_seq()
    if seq == 0:
        return True
    return await asyncio.to_thread(store.append_journal_line, seq, rec.token_hash, delta)


async def _durable_refund(store: TokenStore, rec: JobTokenRecord, n: int) -> int:
    """Return outbound bytes and journal the refund off the event loop."""
    refunded, seq = store.stage_refund(rec, n)
    if refunded == 0 or seq == 0:
        return refunded
    await asyncio.to_thread(store.append_journal_line, seq, rec.token_hash, -refunded)
    return refunded


async def _durable_note(
    store: TokenStore,
    rec: JobTokenRecord,
    result: str,
    attempt: int | None,
) -> None:
    """Checkpoint the outcome off the event loop."""
    await asyncio.to_thread(store.note_result, rec, result, attempt=attempt)


def _5xx_forward_headers(response: httpx.Response) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in response.headers.items():
        low = key.lower()
        if low not in _SAFE_5XX_HEADERS and not low.endswith("-request-id"):
            continue
        # Drop CR/LF so a provider header cannot inject a second header (security).
        if any(ch in value for ch in "\r\n\x00"):
            continue
        out[key] = value
    return out


async def forward_responses(
    *,
    request: Request,
    body: bytes,
    settings: ProxySettings,
    provider: Provider,
    store: TokenStore,
    rec: JobTokenRecord,
    upstream_api_key: str,
    client: httpx.AsyncClient,
    lease: UpstreamLease | None = None,
) -> Response:
    """Forward POST /v1/responses under a slot owned by the caller.

    Slot ownership:
    - On non-stream ``Response`` return / error return: caller keeps ownership and
      must ``end_request`` (this function does **not** release).
    - On ``StreamingResponse`` return: ownership transfers to ``stream_body`` which
      releases in its ``finally`` (exactly once after the stream ends).
    - On cancellation / exception before returning: caller releases.
    """
    reason = allowlist_check(request)
    if reason:
        metrics.ALLOWLIST_DENY.labels(reason=reason).inc()
        metrics.REQUESTS.labels(result="allowlist_deny").inc()
        return Response(status_code=403, content='{"error":"forbidden"}', media_type="application/json")

    if len(body) > settings.max_body_bytes:
        metrics.REQUESTS.labels(result="body_too_large").inc()
        return Response(status_code=413, content='{"error":"body_too_large"}', media_type="application/json")

    # Opened before the upstream result, so a sibling cannot be mistaken for a retry.
    attempt_id = store.open_attempt(rec)

    target = provider.responses_target()
    headers = {
        "Authorization": f"Bearer {upstream_api_key}",
        "Content-Type": request.headers.get("content-type") or "application/json",
        "Accept": request.headers.get("accept") or "application/json",
        "Accept-Encoding": "identity",
    }
    for name in ("openai-beta", "user-agent", "originator", "x-codex-beta-features"):
        value = request.headers.get(name)
        if value:
            headers[name] = value

    started = time.monotonic()
    overall_deadline = started + float(settings.upstream_timeout_seconds)
    idle = float(settings.stream_idle_timeout_seconds)
    httpx_timeout = httpx.Timeout(
        connect=min(10.0, float(settings.upstream_timeout_seconds)),
        read=max(idle, 1.0),
        write=60.0,
        pool=10.0,
    )

    async def _finish(result: str, *, error_kind: str | None = None) -> None:
        if error_kind:
            metrics.UPSTREAM_ERRORS.labels(kind=error_kind).inc()
        elapsed = time.monotonic() - started
        metrics.note_model_attempt(result, elapsed)
        logger.info(
            "model_proxy outcome job_id=%s kind=%s duration_ms=%s",
            rec.job_id,
            result,
            int(elapsed * 1000),
            extra={"job_id": rec.job_id, "kind": result},
        )
        await _durable_note(store, rec, result, attempt_id)

    async def _durable_fit(content: bytes) -> bytes:
        """Charge a generated body via the journal, or return empty when it does not fit."""
        want = len(content)
        if want == 0:
            return content
        taken, seq = store.stage_out(rec, want)
        if taken != want:
            if taken:
                store.rollback_out(rec, taken)
            return b""
        if seq and not await _append_out(store, rec, taken, seq):
            return b""
        metrics.BYTES.labels(direction="out").inc(want)
        return content

    response: httpx.Response | None = None
    try:
        if not store.still_valid(rec):
            metrics.REQUESTS.labels(result="expired").inc()
            return Response(status_code=401, content='{"error":"expired"}', media_type="application/json")

        upstream = client.build_request(
            "POST",
            target.url,
            headers=headers,
            content=body,
            timeout=httpx_timeout,
        )
        budget = min(_remaining(overall_deadline), _token_remaining(rec))
        if budget <= 0:
            await _finish("upstream_timeout", error_kind="timeout")
            return Response(
                status_code=504,
                content=await _durable_fit(error_body("upstream_timeout", "overall_timeout")),
                media_type="application/json",
            )
        try:
            # Shared cancellation-safe race: timeout / revoke / cancel always
            # cancel+await the upstream send and aclose any late response.
            response = await _race_primary_or_invalidated(
                client.send(upstream, stream=True),
                rec,
                budget,
                on_discard=_aclose_httpx_response,
            )
        except TimeoutError:
            if rec.invalidated.is_set() or not store.still_valid(rec):
                metrics.REQUESTS.labels(result="expired").inc()
                return Response(
                    status_code=401,
                    content='{"error":"expired"}',
                    media_type="application/json",
                )
            await _finish("upstream_timeout", error_kind="timeout")
            return Response(
                status_code=504,
                content=await _durable_fit(error_body("upstream_timeout", "overall_timeout")),
                media_type="application/json",
            )
    except (httpx.TimeoutException, httpx.HTTPError) as exc:
        logger.info("model_proxy upstream error kind=%s job_id=%s", type(exc).__name__, rec.job_id)
        error, kind, status_code, metric_kind = classify_transport(exc)
        # PoolTimeout is ordinary saturation: return backpressure and keep the
        # shared client. Rotating here would open a new 100-connection pool while
        # active streams still hold the retired one.
        await _finish(error, error_kind=metric_kind)
        return Response(
            status_code=status_code,
            content=await _durable_fit(error_body(error, kind)),
            media_type="application/json",
        )

    assert response is not None
    metrics.BYTES.labels(direction="in").inc(len(body))
    content_type = response.headers.get("content-type", "application/json")
    is_stream = "text/event-stream" in content_type.lower()
    out_headers = _forward_response_headers(response)

    async def _close_upstream() -> None:
        try:
            await response.aclose()
        except Exception:  # noqa: BLE001
            pass

    ownership_released = False

    async def _release_stream_ownership() -> None:
        """Release the job slot and upstream lease once.

        The body generator's finally is not run when the generator is closed
        before its first iteration, which is the window after response headers.
        The streaming response calls this from its own finally as well.

        Closing the upstream response can raise ``CancelledError``; the slot and
        lease must still be released so a disconnect cannot leak them.
        """
        nonlocal ownership_released
        if ownership_released:
            return
        ownership_released = True
        try:
            await _close_upstream()
        finally:
            store.end_request(rec)
            if lease is not None:
                await lease.release()

    async def _next_chunk(aiter: AsyncIterator[bytes]) -> bytes | None:
        """Wait for next upstream chunk; revoke interrupts even when upstream is silent."""
        if not store.still_valid(rec):
            await _close_upstream()
            return None
        remaining = _remaining(overall_deadline)
        token_left = _token_remaining(rec)
        if remaining <= 0:
            await _close_upstream()
            # Close can outlast the token. Do not report a plain overall timeout
            # after the job has already expired (security / authorization).
            if rec.invalidated.is_set() or not store.still_valid(rec) or _token_remaining(rec) <= 0:
                raise TimeoutError("expired")
            raise TimeoutError("overall")
        if token_left <= 0 or rec.invalidated.is_set():
            await _close_upstream()
            raise TimeoutError("expired")
        wait = min(idle, remaining, token_left)
        if wait <= 0:
            await _close_upstream()
            if rec.invalidated.is_set() or not store.still_valid(rec) or _token_remaining(rec) <= 0:
                raise TimeoutError("expired")
            raise TimeoutError("overall")
        try:
            chunk = await _anext_or_invalidated(aiter, rec, wait)
        except StopAsyncIteration:
            return None
        except TimeoutError as exc:
            await _close_upstream()
            if rec.invalidated.is_set() or not store.still_valid(rec) or _token_remaining(rec) <= 0:
                raise TimeoutError("expired") from exc
            if _remaining(overall_deadline) <= 0 or wait < idle:
                raise TimeoutError("overall") from exc
            raise TimeoutError("idle") from exc
        if not store.still_valid(rec):
            await _close_upstream()
            return None
        return chunk

    async def stream_body() -> AsyncIterator[bytes]:
        aiter = response.aiter_bytes()
        # HTTP 200 only means the stream opened. Success requires a committed
        # terminal completion frame — never the default for a 2xx stream
        # (AR51-042). Non-2xx streams take the status classifier immediately.
        if 200 <= response.status_code < 300:
            result_label = "stream_disconnect"
        else:
            result_label, _outcome = classify_upstream_status(response.status_code)
        cancelled = False
        # Inspector cap follows the job byte budget so a valid terminal inside
        # that budget is classified. Overflow only disables further inspection;
        # forwarding continues until the job byte budget stops it (AR51-034).
        seen = _SseTerminals(max_frame_bytes=int(settings.max_bytes_per_job))
        stream_open = 200 <= response.status_code < 300
        # Incomplete SSE frame held until its blank line arrives (AR51-046/051).
        hold = _SseHold()
        # Frames already inspected/committed; cleared cancelled only for these.
        # Set only once a drained frame is about to be yielded, not while its
        # outcome is still being saved (AR51-087).
        terminal_forwarded = False
        # Drained bytes not yet yielded. Publication can be cancelled before the send.
        unsent = 0
        outcome_published = False

        async def _publish_terminal() -> None:
            """Store the terminal label before the client is sent the frame (AR51-079)."""
            nonlocal outcome_published
            if outcome_published:
                return
            outcome_published = True
            await _durable_note(store, rec, result_label, attempt_id)

        # A known non-2xx status was already counted when the body did not fit.
        attempt_recorded = False

        def _see(piece: bytes) -> None:
            seen.feed(piece)

        def _apply_terminal() -> bool:
            """Commit a finished terminal frame into ``result_label``.

            Structured SSE ``error`` events apply even on non-2xx statuses so a
            429 quota body is not stuck as rate_limit (AR51-054). Completions
            only count on 2xx streams. Empty error labels never commit (AR51-057).
            """
            nonlocal result_label
            terminal = seen.terminal
            if terminal == "error":
                # Only supported string-classified labels end the stream.
                # Generic upstream_status / empty labels stay non-terminal so a
                # later completion can still arrive (AR51-057 / security).
                label = seen.error_result
                if label not in {
                    "upstream_rate_limit",
                    "upstream_quota",
                    "upstream_auth",
                    "upstream_5xx",
                }:
                    return False
                if not stream_open:
                    # Non-2xx stays on the HTTP status. The one same-family
                    # refinement is 429 rate_limit → quota (AR51-054). A 401
                    # body that says server_error must not become an outage.
                    if (
                        response.status_code == 429
                        and result_label == "upstream_rate_limit"
                        and label == "upstream_quota"
                    ):
                        result_label = "upstream_quota"
                        return True
                    if result_label in _TRUSTED_SSE:
                        return True
                    return False
                result_label = label
                return True
            if not stream_open:
                return False
            if terminal == "response.completed":
                result_label = "ok"
                return True
            if terminal == "response.incomplete":
                result_label = "response_incomplete"
                return True
            if terminal == "response.failed":
                # Only labels the proxy itself produced. A provider string is not
                # copied into the outcome (security). Nested quota, auth, and
                # rate-limit are those labels (AR51-074).
                label = (
                    seen.error_result
                    if seen.error_result
                    in {
                        "upstream_5xx",
                        "upstream_quota",
                        "upstream_auth",
                        "upstream_rate_limit",
                        "response_failed",
                    }
                    else ""
                )
                result_label = label or "response_failed"
                return True
            return False

        async def _drain_complete_frames(*, eof: bool = False) -> tuple[bytes, bool]:
            """Return ``(forwardable frames, terminal_committed)`` from ``hold``.

            When ``eof`` is set, flush inspector bare-CR state before committing
            the outcome so cancel mid-send cannot drop a completed attempt
            (AR51-016 / AR51-027). Classified provider errors are replaced with a
            single trusted SSE frame (AR51-041); never forward unmetered bytes.
            """
            out = bytearray()
            terminal = False
            frames = hold.take_frames(eof=eof)
            for index, frame in enumerate(frames):
                _see(frame)
                if eof:
                    seen.flush_eof()
                if _apply_terminal():
                    terminal = True
                    marker = _trusted_outcome_sse(result_label)
                    if marker:
                        # Swap the provider frame for the trusted token so Codex
                        # consumes the classification itself (AR51-041 / security).
                        # Journal the net delta before anything snapshots memory.
                        if store.refund_and_try_consume_out(rec, len(frame), len(marker)):
                            if await _journal_existing_delta(store, rec, len(marker) - len(frame)):
                                out.extend(marker)
                            else:
                                store.refund_and_try_consume_out(rec, len(marker), len(frame))
                        else:
                            # Rollback left the dropped frame charged (AR51-052).
                            store.refund_bytes_out(rec, len(frame))
                            if not await _journal_existing_delta(store, rec, -len(frame)):
                                store.try_consume_bytes_out(rec, len(frame))
                    else:
                        out.extend(frame)
                    for extra in frames[index + 1 :]:
                        store.refund_bytes_out(rec, len(extra))
                        if not await _journal_existing_delta(store, rec, -len(extra)):
                            store.try_consume_bytes_out(rec, len(extra))
                    break
                out.extend(frame)
            if eof and not terminal:
                seen.flush_eof()
                if _apply_terminal():
                    terminal = True
                    marker = _trusted_outcome_sse(result_label)
                    if marker and store.try_consume_bytes_out(rec, len(marker)):
                        if await _journal_existing_delta(store, rec, len(marker)):
                            out.extend(marker)
                        else:
                            store.refund_bytes_out(rec, len(marker))
            return bytes(out), terminal

        async def _unsent_after_expiry(emitted: bytes) -> bytes:
            """Drop buffered upstream bytes when the token died during the checkpoint.

            Re-check immediately before the yield. The timeout drain and the
            chunk path both await storage between the earlier validity check
            and this point (security / authorization).
            """
            if not emitted or store.still_valid(rec):
                return emitted
            await _durable_refund(store, rec, len(emitted))
            return b""

        async def _prepare_forward(emitted: bytes, terminal_done: bool) -> bytes | None:
            """Save a terminal outcome, then mark it delivered only as the send starts.

            ``None`` tells the caller to stop. Cancellation during the save leaves
            the bytes in ``unsent`` and does not record a delivered success
            (AR51-087).
            """
            nonlocal terminal_forwarded, result_label, unsent
            if emitted:
                unsent += len(emitted)
            if terminal_done:
                await _publish_terminal()
            if not emitted:
                return b""
            forwarded = await _unsent_after_expiry(emitted)
            if not forwarded:
                unsent = max(0, unsent - len(emitted))
                result_label = "expired"
                return None
            if terminal_done:
                terminal_forwarded = True
            unsent = max(0, unsent - len(emitted))
            metrics.BYTES.labels(direction="out").inc(len(forwarded))
            return forwarded

        async def _byte_limit_trailer() -> bytes:
            """Refund unyielded hold and emit a fully charged local trailer.

            Never send the trailer unless every byte is metered (security).
            The net delta is journaled before the trailer is returned so a
            later snapshot cannot keep only the pre-trailer charge.
            """
            dropped = len(hold)
            hold.clear()
            n = len(_BYTE_LIMIT_SSE)
            if store.refund_and_try_consume_out(rec, dropped, n):
                if not await _journal_existing_delta(store, rec, n - dropped):
                    store.refund_and_try_consume_out(rec, n, dropped)
                    return b""
                metrics.BYTES.labels(direction="out").inc(n)
                return _BYTE_LIMIT_SSE
            # The rollback put the discarded hold back on the counter, and the
            # finalizer sees an empty hold (AR51-052).
            store.refund_bytes_out(rec, dropped)
            if not await _journal_existing_delta(store, rec, -dropped):
                store.try_consume_bytes_out(rec, dropped)
            return b""

        try:
            while True:
                try:
                    chunk = await _next_chunk(aiter)
                except TimeoutError as exc:
                    kind = str(exc) or "timeout"
                    # An expired job token must not release bytes still in the
                    # hold, including a frame that eof would otherwise finish
                    # (security / authorization). Idle and overall timeouts
                    # still flush a completed frame.
                    # Revalidate before every timeout flush. An overall timeout
                    # can be raised after close, once the token has expired.
                    if kind == "expired" or not store.still_valid(rec):
                        result_label = "expired"
                        return
                    emitted, terminal_done = await _drain_complete_frames(eof=True)
                    forwarded = await _prepare_forward(emitted, terminal_done)
                    if forwarded is None:
                        return
                    if forwarded:
                        yield forwarded
                    if terminal_done:
                        return
                    if _apply_terminal():
                        return
                    # The HTTP status already classified a rejection. A stall is
                    # recorded on its own counter and must not replace that
                    # outcome with a connectivity failure.
                    if kind == "idle":
                        metrics.UPSTREAM_ERRORS.labels(kind="idle_timeout").inc()
                        if stream_open:
                            result_label = "idle_timeout"
                    elif kind == "expired":
                        result_label = "expired"
                    else:
                        metrics.UPSTREAM_ERRORS.labels(kind="timeout").inc()
                        if stream_open:
                            result_label = "upstream_timeout"
                    return
                except httpx.HTTPError as exc:
                    # A reset can win the read race after the token's wall-clock
                    # deadline. Do not eof-flush the hold in that case.
                    if not store.still_valid(rec):
                        result_label = "expired"
                        return
                    emitted, terminal_done = await _drain_complete_frames(eof=True)
                    forwarded = await _prepare_forward(emitted, terminal_done)
                    if forwarded is None:
                        return
                    if forwarded:
                        yield forwarded
                    if terminal_done:
                        return
                    if _apply_terminal():
                        return
                    # Headers were already sent, so the HTTP status cannot change.
                    # The metric still keeps the transport cause (read timeout versus reset).
                    # A known non-2xx rejection stays that outcome (auth stall).
                    error, _kind, _status_code, metric_kind = classify_transport(exc)
                    metrics.UPSTREAM_ERRORS.labels(kind=metric_kind).inc()
                    if stream_open:
                        result_label = error
                    logger.info(
                        "model_proxy upstream error kind=%s job_id=%s",
                        type(exc).__name__,
                        rec.job_id,
                    )
                    return
                if chunk is None:
                    # ``_next_chunk`` returns None when the token is already
                    # dead. That is not a clean upstream EOF: drop the hold
                    # instead of flushing it (security / authorization).
                    if not store.still_valid(rec):
                        result_label = "expired"
                        return
                    emitted, terminal_done = await _drain_complete_frames(eof=True)
                    forwarded = await _prepare_forward(emitted, terminal_done)
                    if forwarded is None:
                        return
                    if forwarded:
                        yield forwarded
                    if terminal_done:
                        return
                    if not store.still_valid(rec):
                        result_label = "expired"
                    elif not _apply_terminal():
                        if seen.client_error and result_label == "stream_disconnect":
                            # A finished generic SSE error is a client rejection,
                            # not a broken provider stream (AR51-062).
                            result_label = "upstream_status"
                        elif result_label == "stream_disconnect":
                            metrics.UPSTREAM_ERRORS.labels(kind="stream_disconnect").inc()
                    return
                if not chunk:
                    continue
                # Enforce the job byte budget before buffering. Only metered bytes
                # enter hold; never forward uncharged upstream payload (security).
                # Do not reserve trailer space that would truncate a fitting
                # response (AR51-051).
                accepted, persist_failed = await _durable_consume(store, rec, len(chunk))
                if persist_failed:
                    # The budget still has room. A full state volume is not a
                    # byte cap (AR51-084).
                    result_label = "persist_failed"
                    await _durable_note(store, rec, "persist_failed", attempt_id)
                    await _close_upstream()
                    if store.try_consume_bytes_out(rec, len(_PERSIST_FAILED_SSE)):
                        metrics.BYTES.labels(direction="out").inc(len(_PERSIST_FAILED_SSE))
                        yield _PERSIST_FAILED_SSE
                    return
                if accepted > 0:
                    hold.extend(chunk[:accepted])
                emitted, terminal_done = await _drain_complete_frames()
                # Commit before yield so a disconnect mid-send keeps the outcome
                # without treating an unsent hold inspection as success (security).
                forwarded = await _prepare_forward(emitted, terminal_done)
                if forwarded is None:
                    return
                if forwarded:
                    yield forwarded
                if terminal_done:
                    # Drop and refund any bytes buffered after the terminal so
                    # undelivered payload cannot linger charged (security).
                    dropped = hold.clear()
                    if dropped:
                        store.refund_bytes_out(rec, dropped)
                    await _close_upstream()
                    return
                if accepted < len(chunk):
                    # Commit before the cancellable close/yield so a disconnect
                    # during the trailer cannot record ``cancelled`` instead
                    # (AR51-046). A known HTTP rejection still counts as that
                    # provider attempt when the SSE body does not fit (AR51-069).
                    if response.status_code >= 300:
                        provider_result, _provider_outcome = classify_upstream_status(response.status_code)
                        metrics.note_model_attempt(provider_result, time.monotonic() - started)
                        attempt_recorded = True
                    result_label = "byte_limit"
                    await _durable_note(store, rec, "byte_limit", attempt_id)
                    await _close_upstream()
                    trailer = await _byte_limit_trailer()
                    if trailer:
                        yield trailer
                    return
        except (asyncio.CancelledError, GeneratorExit):
            # Only treat cancel as cancelled when no terminal frame was committed
            # for send. Inspecting hold without committing must not clear this.
            if not terminal_forwarded:
                cancelled = True
            raise
        finally:
            # Refund bytes that were charged but never yielded (security).
            # Drained frames are no longer in the hold; a task outside this
            # request refunds them even if this cleanup is cancelled (AR51-087).
            dropped = hold.clear()
            if dropped:
                store.refund_bytes_out(rec, dropped)
            pending = unsent
            unsent = 0
            if pending:
                _track_settlement(asyncio.create_task(_durable_refund(store, rec, pending)))
            try:
                await _release_stream_ownership()
            finally:
                # Record even when cleanup is cancelled (AR51-059).
                if terminal_forwarded:
                    cancelled = False
                if cancelled and result_label not in {"byte_limit", "persist_failed"}:
                    result_label = "cancelled"
                if attempt_recorded:
                    pass
                elif result_label in ("expired", "byte_limit", "persist_failed"):
                    metrics.REQUESTS.labels(result=result_label).inc()
                else:
                    metrics.note_model_attempt(result_label, time.monotonic() - started)
                await _durable_note(store, rec, result_label, attempt_id)
                elapsed_ms = int((time.monotonic() - started) * 1000)
                logger.info(
                    "model_proxy outcome job_id=%s kind=%s duration_ms=%s",
                    rec.job_id,
                    result_label,
                    elapsed_ms,
                )
                metrics.ACTIVE_JOBS.set(store.active_job_count())

    if response.status_code >= 500:
        # Codex only classifies the body it can log. Keep the status, replace the body
        # with the stable token so the review becomes CODEX_UPSTREAM_UNAVAILABLE.
        # Preserve retry/correlation headers; drop everything that described the
        # original body (content-length / encoding are set for the new JSON).
        # The replacement is still outbound traffic: if it does not fit the job
        # cap, send nothing rather than an uncharged token (security).
        await _close_upstream()
        payload = error_body("upstream_5xx", "upstream_5xx")
        charged = await _durable_fit(payload)
        if not charged:
            # The provider failed. Withholding the body is local; the status,
            # safe headers, and attempt stay the provider 5xx (AR51-063).
            await _finish("upstream_5xx")
            return Response(
                status_code=response.status_code,
                content=b"",
                media_type="application/json",
                headers=_5xx_forward_headers(response),
            )
        await _finish("upstream_5xx")
        return Response(
            status_code=response.status_code,
            content=charged,
            media_type="application/json",
            headers=_5xx_forward_headers(response),
        )

    if is_stream:
        # The response finally releases the slot even if the body generator never
        # starts. stream_body.finally remains the path that records the outcome.
        streaming = _OwnedStreamingResponse(
            stream_body(),
            release=_release_stream_ownership,
            status_code=response.status_code,
            headers=out_headers,
            media_type=content_type,
        )
        if lease is not None:
            lease.hand_to_stream()
        return streaming

    # Non-stream: caller retains slot ownership; we never end_request here.
    chunks: list[bytes] = []
    aiter = response.aiter_bytes()
    delivered = False

    async def _release_buffered() -> None:
        """Return charged bytes that this response will not forward.

        Runs on timeout, transport errors, and cancellation, including after at
        least one accepted chunk (security / resource-limits). Clearing first
        makes a second call a no-op.
        """
        discarded = sum(len(part) for part in chunks)
        chunks.clear()
        if discarded:
            await _durable_refund(store, rec, discarded)

    def _status_rejection() -> str:
        """HTTP status that already classifies the attempt, before the body is read."""
        if response.status_code < 300:
            return ""
        label, _outcome = classify_upstream_status(response.status_code)
        return label

    async def _keep_status_rejection(body_failure: str) -> Response | None:
        """Record a body-read failure without replacing a known HTTP rejection."""
        known = _status_rejection()
        if not known:
            return None
        metrics.UPSTREAM_ERRORS.labels(kind=body_failure).inc()
        await _finish(known)
        return Response(
            status_code=response.status_code,
            content=await _durable_fit(error_body(known, known)),
            media_type="application/json",
        )

    try:
        while True:
            try:
                chunk = await _next_chunk(aiter)
            except TimeoutError as exc:
                kind = str(exc) or "timeout"
                await _release_buffered()
                if kind == "expired":
                    metrics.REQUESTS.labels(result="expired").inc()
                    return Response(
                        status_code=401,
                        content='{"error":"expired"}',
                        media_type="application/json",
                    )
                kept = await _keep_status_rejection("idle_timeout" if kind == "idle" else "timeout")
                if kept is not None:
                    return kept
                if kind == "idle":
                    await _finish("idle_timeout", error_kind="idle_timeout")
                    return Response(
                        status_code=504,
                        content=await _durable_fit(error_body("idle_timeout", "idle_timeout")),
                        media_type="application/json",
                    )
                await _finish("upstream_timeout", error_kind="timeout")
                return Response(
                    status_code=504,
                    content=await _durable_fit(error_body("upstream_timeout", "overall_timeout")),
                    media_type="application/json",
                )
            except httpx.HTTPError as exc:
                await _release_buffered()
                error, fail_kind, status_code, metric_kind = classify_transport(exc)
                kept = await _keep_status_rejection(metric_kind)
                if kept is not None:
                    return kept
                await _finish(error, error_kind=metric_kind)
                logger.info("model_proxy upstream error kind=%s job_id=%s", type(exc).__name__, rec.job_id)
                return Response(
                    status_code=status_code,
                    content=await _durable_fit(error_body(error, fail_kind)),
                    media_type="application/json",
                )
            if chunk is None:
                # ARB32-007: invalidation with buffered chunks → discard, explicit 401.
                if not store.still_valid(rec):
                    await _release_buffered()
                    metrics.REQUESTS.labels(result="expired").inc()
                    return Response(
                        status_code=401,
                        content=await _durable_fit(b'{"error":"expired"}'),
                        media_type="application/json",
                    )
                break
            if not chunk:
                continue
            accepted, persist_failed = await _durable_consume(store, rec, len(chunk))
            if persist_failed:
                await _release_buffered()
                metrics.REQUESTS.labels(result="persist_failed").inc()
                await _durable_note(store, rec, "persist_failed", attempt_id)
                body_out = b'{"error":"persist_failed"}'
                if not store.try_consume_bytes_out(rec, len(body_out)):
                    body_out = b""
                else:
                    metrics.BYTES.labels(direction="out").inc(len(body_out))
                return Response(
                    status_code=503,
                    content=body_out,
                    media_type="application/json",
                )
            if accepted < len(chunk):
                await _close_upstream()
                # The accepted slice was reserved and is not forwarded. Give it
                # back and charge the local error body, or send nothing when
                # that body does not fit (security / resource-limits).
                discarded = accepted + sum(len(part) for part in chunks)
                chunks.clear()
                # The status is known even when the body does not fit. Account
                # for it so a 401 between transport failures clears the streak
                # (AR51-067). The client still receives the local cap.
                if response.status_code >= 300:
                    provider_result, _provider_outcome = classify_upstream_status(response.status_code)
                    metrics.note_model_attempt(provider_result, time.monotonic() - started)
                else:
                    metrics.REQUESTS.labels(result="byte_limit").inc()
                error_json = b'{"error":"byte_limit"}'
                if store.refund_and_try_consume_out(rec, discarded, len(error_json)):
                    content: bytes = error_json
                    metrics.BYTES.labels(direction="out").inc(len(error_json))
                else:
                    store.refund_bytes_out(rec, discarded)
                    content = b""
                # Snapshot after the refund so a restart does not keep bytes
                # that were never returned.
                await _durable_note(store, rec, "byte_limit", attempt_id)
                return Response(
                    status_code=429,
                    content=content,
                    media_type="application/json",
                )
            chunks.append(chunk[:accepted])
            metrics.BYTES.labels(direction="out").inc(accepted)

        data = b"".join(chunks)
        result, _outcome = classify_upstream_status(response.status_code, data)
        metrics.note_model_attempt(result, time.monotonic() - started)
        logger.info(
            "model_proxy outcome job_id=%s kind=%s duration_ms=%s",
            rec.job_id,
            result,
            int((time.monotonic() - started) * 1000),
            extra={"job_id": rec.job_id, "kind": result},
        )
        await _durable_note(store, rec, result, attempt_id)
        # The body was charged while the token was valid. Re-check after the
        # checkpoint await and before active_job_count purges the row, so the
        # refund still finds the bearer (security / authorization).
        if not store.still_valid(rec):
            await _release_buffered()
            return Response(
                status_code=401,
                content=await _durable_fit(b'{"error":"expired"}'),
                media_type="application/json",
            )
        metrics.ACTIVE_JOBS.set(store.active_job_count())
        delivered = True
        return Response(
            content=data,
            status_code=response.status_code,
            headers=out_headers,
            media_type=content_type,
        )
    finally:
        if not delivered:
            await _release_buffered()
        await _close_upstream()

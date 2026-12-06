"""Bounded classification of model-proxy upstream failures.

HTTP status stays 504 for deadlines and 502 for transport. The JSON ``error``
token is what Codex may echo into the session log; ``kind`` is the precise cause.
Neither field ever contains a URL, token, or response body.
"""

from __future__ import annotations

import json
import ssl

import httpx

# Stable tokens. classify_codex_error matches these substrings.
ERROR_CONNECT_TIMEOUT = "upstream_connect_timeout"
ERROR_POOL_TIMEOUT = "upstream_pool_timeout"
ERROR_READ_TIMEOUT = "upstream_read_timeout"
ERROR_WRITE_TIMEOUT = "upstream_write_timeout"
ERROR_TIMEOUT = "upstream_timeout"
ERROR_IDLE = "idle_timeout"
ERROR_DNS = "upstream_dns"
ERROR_TLS = "upstream_tls"
ERROR_CONNECT = "upstream_connect"
ERROR_RESET = "upstream_reset"
ERROR_PROTOCOL = "upstream_protocol"
ERROR_TRANSPORT = "upstream_error"
ERROR_STREAM = "stream_disconnect"

_DNS_NEEDLES = (
    "getaddrinfo",
    "name or service not known",
    "nodename nor servname",
    "temporary failure in name resolution",
    "name resolution",
)
_SECRET_NEEDLES = ("sk-", "bearer ", "api_key", "authorization")


def error_body(error: str, kind: str) -> bytes:
    return json.dumps({"error": error, "kind": kind}).encode()


def _chain(exc: BaseException):
    seen: set[int] = set()
    current: BaseException | None = exc
    for _ in range(6):
        if current is None or id(current) in seen:
            return
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _safe_text(exc: BaseException) -> str:
    text = str(exc).lower()[:300]
    for needle in _SECRET_NEEDLES:
        text = text.replace(needle, "")
    return text


def _is_dns(exc: BaseException) -> bool:
    for item in _chain(exc):
        name = type(item).__name__.lower()
        if "gaierror" in name or name == "herror":
            return True
        text = _safe_text(item)
        if any(needle in text for needle in _DNS_NEEDLES):
            return True
    return False


def _is_tls(exc: BaseException) -> bool:
    return any(isinstance(item, ssl.SSLError) for item in _chain(exc))


def classify_transport(exc: BaseException) -> tuple[str, str, int, str]:
    """Return ``(error, kind, http_status, metric_kind)`` for a transport failure.

    ``metric_kind`` is the ``model_proxy_upstream_errors_total`` label.
    """
    if isinstance(exc, TimeoutError) and not isinstance(exc, httpx.HTTPError):
        kind_name = str(exc) or "overall"
        if kind_name == "idle":
            return ERROR_IDLE, "idle_timeout", 504, "idle_timeout"
        return ERROR_TIMEOUT, "overall_timeout", 504, "timeout"
    if isinstance(exc, httpx.ConnectTimeout):
        return ERROR_CONNECT_TIMEOUT, "connect_timeout", 504, "connect_timeout"
    if isinstance(exc, httpx.PoolTimeout):
        return ERROR_POOL_TIMEOUT, "pool_timeout", 504, "pool_timeout"
    if isinstance(exc, httpx.WriteTimeout):
        return ERROR_WRITE_TIMEOUT, "write_timeout", 504, "write_timeout"
    if isinstance(exc, httpx.ReadTimeout):
        return ERROR_READ_TIMEOUT, "read_timeout", 504, "read_timeout"
    if isinstance(exc, httpx.TimeoutException):
        return ERROR_TIMEOUT, "timeout", 504, "timeout"
    if isinstance(exc, httpx.ConnectError):
        if _is_tls(exc):
            return ERROR_TLS, "tls", 502, "tls"
        if _is_dns(exc):
            return ERROR_DNS, "dns", 502, "dns"
        return ERROR_CONNECT, "connect", 502, "connect"
    if isinstance(
        exc,
        (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError, ConnectionResetError, BrokenPipeError),
    ):
        return ERROR_RESET, "connection_reset", 502, "connection_reset"
    if isinstance(exc, httpx.ProtocolError):
        return ERROR_PROTOCOL, "protocol", 502, "protocol"
    return ERROR_TRANSPORT, "unknown_transport", 502, "http_error"


def _nonblank_str(value: object) -> str:
    """Return a stripped lowercased string, or ``""`` for non-strings / blanks."""
    if isinstance(value, str):
        return value.strip().lower()
    return ""


def classify_structured_error(payload: dict) -> str:
    """Map a structured provider error object to a proxy result label.

    Used for standalone SSE ``error`` events and for nested ``error`` fields on
    failed Responses bodies. ``server_error`` (and close cousins) are connectivity
    evidence; quota / rate-limit / auth stay non-connectivity.

    Empty / field-less / non-string error fields return ``""`` so a 2xx stream is
    not ended on a malformed frame (AR51-057).
    """
    err = payload.get("error")
    if isinstance(err, str) and err.strip():
        token = err.strip().lower()
        if token in {
            "upstream_quota",
            "upstream_rate_limit",
            "upstream_auth",
            "upstream_5xx",
            "upstream_status",
            "byte_limit",
        }:
            return token
        code, message = token, ""
    elif isinstance(err, dict):
        # Only real strings count — str(dict)/str(list)/str(int) must not invent
        # a terminal label (AR51-057).
        code = _nonblank_str(err.get("code")) or _nonblank_str(err.get("type"))
        message = _nonblank_str(err.get("message"))
    else:
        code = _nonblank_str(payload.get("code"))
        message = _nonblank_str(payload.get("message"))
    if not code and not message:
        return ""
    blob = f"{code} {message}"
    if "insufficient_quota" in blob or "exceeded your current quota" in blob:
        return "upstream_quota"
    if "rate_limit" in blob or code in {"rate_limit_exceeded", "rate_limit_error"}:
        return "upstream_rate_limit"
    if any(
        needle in blob for needle in ("invalid_api_key", "authentication", "unauthorized", "invalid_auth")
    ) or code in {"invalid_api_key", "unauthorized"}:
        return "upstream_auth"
    if "server_error" in blob or code in {"server_error", "internal_error", "api_error"}:
        return "upstream_5xx"
    return "upstream_status"


def classify_failed_response(payload: dict) -> tuple[str, str]:
    """Classify a Responses body (or SSE response object) with ``status: failed``."""
    checks: list[dict] = [payload]
    err = payload.get("error")
    if isinstance(err, dict):
        checks.append({"error": err})
    response_obj = payload.get("response")
    if isinstance(response_obj, dict):
        checks.append(response_obj)
        nested = response_obj.get("error")
        if isinstance(nested, dict):
            checks.append({"error": nested})
    # Quota, auth, and rate-limit are actionable. A nested server_error is the
    # outage. Anything else stays a generic failed response (AR51-074).
    ranked = (
        ("upstream_quota", "quota"),
        ("upstream_auth", "upstream_auth"),
        ("upstream_rate_limit", "rate_limit"),
        ("upstream_5xx", "upstream_5xx"),
    )
    labels = [classify_structured_error(item) for item in checks]
    for label, outcome in ranked:
        if label in labels:
            return label, outcome
    return "response_failed", "response_failed"


def is_usable_completed_response(payload: dict) -> bool:
    """True when a Responses object is a usable ``status: completed`` result.

    A bare ``{"status":"completed"}`` is not enough (AR51-037): require a
    non-empty ``id`` and an ``output`` list (empty output is allowed).
    """
    if payload.get("status") != "completed":
        return False
    response_id = payload.get("id")
    if not isinstance(response_id, str) or not response_id.strip():
        return False
    output = payload.get("output")
    return isinstance(output, list)


def classify_upstream_status(status: int, body: bytes = b"") -> tuple[str, str]:
    """Return ``(result_label, attempt_outcome)`` for a completed upstream HTTP status.

    Only a usable Responses JSON body with ``status: completed``, a response
    ``id``, and an ``output`` list is ``ok``. Queued / in-progress / missing
    status, status-only bodies, malformed JSON, and empty 2xx bodies are not
    successful model calls. ``incomplete`` / ``failed`` match the SSE outcomes
    and do not advance last-success. A ``failed`` body whose nested error is a
    provider ``server_error`` is ``upstream_5xx``. 3xx is not followed (the client
    disables redirects) and is ``client_error``. 401 and 403 are connectivity
    evidence. Other completed 4xx responses are ``client_error`` so they stay in
    the attempt denominator without counting as a connectivity failure.
    """
    if 200 <= status < 300:
        if not body:
            return "upstream_status", "client_error"
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeError, ValueError, RecursionError):
            return "upstream_status", "client_error"
        if not isinstance(payload, dict):
            return "upstream_status", "client_error"
        model_status = payload.get("status")
        if model_status == "completed":
            if is_usable_completed_response(payload):
                return "ok", "ok"
            return "upstream_status", "client_error"
        if model_status == "incomplete":
            return "response_incomplete", "incomplete"
        if model_status == "failed":
            return classify_failed_response(payload)
        return "upstream_status", "client_error"
    if 300 <= status < 400:
        return "upstream_redirect", "client_error"
    if status in (401, 403):
        return "upstream_auth", "upstream_auth"
    if status == 429:
        low = body.lower()
        if b"insufficient_quota" in low or b"exceeded your current quota" in low:
            return "upstream_quota", "quota"
        return "upstream_rate_limit", "rate_limit"
    if status >= 500:
        return "upstream_5xx", "upstream_5xx"
    return "upstream_status", "client_error"

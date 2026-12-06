from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from app.metrics import record_codex_attempt
from app.security.codex_policy import prepare_codex_home
from app.security.sandbox import sandbox_env, validate_review_sandbox
from app.services.constants import (
    CODEX_AUTH,
    CODEX_QUOTA,
    CODEX_SANDBOX,
    CODEX_TIMEOUT,
    CODEX_UNAVAILABLE,
    CODEX_UPSTREAM_UNAVAILABLE,
)

logger = logging.getLogger(__name__)

_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_\-]+")


class CodexRunnerError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


_EXACT_UPSTREAM_TOKENS = frozenset(
    {
        "upstream_connect_timeout",
        "upstream_pool_timeout",
        "upstream_read_timeout",
        "upstream_write_timeout",
        "upstream_timeout",
        "upstream_dns",
        "upstream_tls",
        "upstream_connect",
        "upstream_reset",
        "upstream_protocol",
        "upstream_error",
        "upstream_5xx",
        "idle_timeout",
        "stream_disconnect",
    }
)


_EXACT_PROXY_ERRORS = frozenset(
    {
        "upstream_connect_timeout",
        "upstream_pool_timeout",
        "upstream_read_timeout",
        "upstream_write_timeout",
        "upstream_timeout",
        "upstream_dns",
        "upstream_tls",
        "upstream_connect",
        "upstream_reset",
        "upstream_protocol",
        "upstream_error",
        "upstream_5xx",
        "upstream_rate_limit",
        "upstream_quota",
        "upstream_auth",
        "byte_limit",
        "idle_timeout",
        "stream_disconnect",
    }
)


def _proxy_object_token(payload_text: str, *, allow_trailer: bool = False) -> str:
    """Token from a JSON object that occupies ``payload_text`` with no leftover.

    A ``{...}`` slice pulled out of a longer reviewed line is rejected: trailing
    source, a second statement, or text around the braces is not a proxy frame.
    ``allow_trailer`` is only for an HTTP 502/503 diagnostic, where Codex may
    append a url or request id after the proxy body (AR51-001).
    """
    raw = payload_text.strip()
    if not raw.startswith("{"):
        return ""
    try:
        payload, end = json.JSONDecoder().raw_decode(raw)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return ""
    if raw[end:].strip() and not allow_trailer:
        return ""
    if not isinstance(payload, dict):
        return ""
    for key in ("error", "kind", "code", "type"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip().lower() in _EXACT_PROXY_ERRORS:
            return value.strip().lower()
    return ""


def _json_proxy_error(line: str) -> str:
    """Exact ``error`` / ``kind`` string from one pure proxy frame, or ``""``.

    Accepted shapes are a whole-line JSON object or the same object after a
    ``data:``, ``provider error``, or ``proxy error`` prefix. Reviewed source
    that merely contains those words, or a brace pair with trailing text, must
    not become a provider outage (P1 / security).
    """
    stripped = line.strip()
    for prefix in ("data:", "provider error", "proxy error"):
        if stripped.startswith(prefix):
            return _proxy_object_token(stripped[len(prefix) :])
    if stripped.startswith("{"):
        return _proxy_object_token(stripped)
    return ""


def _proxy_shaped_line(low: str) -> bool:
    stripped = low.lstrip()
    return (
        stripped.startswith("data:")
        or stripped.startswith("{")
        or stripped.startswith("event: error")
        or stripped.startswith("provider error")
        or stripped.startswith("proxy error")
    )


def _bare_json_line(line: str) -> bool:
    """True when the line is a JSON object without a proxy prefix."""
    stripped = line.lstrip()
    return stripped.startswith("{") and not stripped.startswith("data:")


_HTTP_STATUS_RE = re.compile(r"\b(502|503)\b")


def _http_diagnostic_line(line: str) -> bool:
    """Codex/httpx line that reports HTTP 502 or 503, not a source comment."""
    stripped = line.strip().lower()
    if not (stripped.startswith("error:") or stripped.startswith("warning:")):
        return False
    return _HTTP_STATUS_RE.search(stripped) is not None


def _suffix_proxy_token(line: str) -> str:
    """Proxy token from the JSON object on an HTTP 502/503 diagnostic line.

    A url or request id after the object is kept (AR51-001). This is not used
    for reviewed source.
    """
    start = line.rfind("{")
    if start < 0:
        return ""
    return _proxy_object_token(line[start:], allow_trailer=True)


def _http_envelope_token(message: str) -> str:
    """Token from a terminating HTTP 502/503 diagnostic (AR51-001).

    Codex logs the status and the proxy body on the ``Error:`` line, or on the
    following line when that line is only the JSON object. Other lines that
    merely mention 502 or 503 are ignored.
    """
    lines = [ln for ln in message.splitlines() if ln.strip()]
    for index, line in enumerate(lines):
        if not _http_diagnostic_line(line):
            continue
        token = _suffix_proxy_token(line.lower())
        if token:
            return token
        if index + 1 >= len(lines):
            continue
        nxt = lines[index + 1].strip().lower()
        if nxt.startswith("{"):
            token = _proxy_object_token(nxt, allow_trailer=True)
            if token:
                return token
    return ""


def _picked_diagnostic_lines(message: str) -> str:
    """Error / SSE / proxy lines from a session log (AR51-053 / security).

    Proxy tokens are accepted only on proxy-shaped lines whose JSON ``error``
    or ``kind`` is an exact known value. A source line that merely contains
    the substring is ignored.
    """
    picked: list[str] = []
    for ln in message.splitlines():
        if not ln.strip():
            continue
        low = ln.lower()
        stripped = low.lstrip()
        if _proxy_shaped_line(low) and _json_proxy_error(low):
            picked.append(ln)
            continue
        if stripped.startswith("event: error"):
            picked.append(ln)
            continue
        # ``error:`` / ``warning:`` only — not ``error_handler`` source lines.
        if stripped.startswith("error:") or stripped.startswith("warning:"):
            picked.append(ln)
            continue
        if stripped.startswith("stream disconnected before completion") or stripped == "stream_disconnect":
            picked.append(ln)
    return "\n".join(picked[-40:])


def _tail_diagnostic_text(message: str) -> str:
    """Last Error/warning/disconnect lines only — not reviewed source dumps."""
    lines = [ln for ln in message.splitlines() if ln.strip()]
    picked: list[str] = []
    for ln in reversed(lines[-40:]):
        low = ln.lower().lstrip()
        if (
            low.startswith("error:")
            or low.startswith("warning:")
            or low.startswith("stream disconnected before completion")
            or low == "stream_disconnect"
            or "gateway timeout" in low
            or low in _EXACT_UPSTREAM_TOKENS
        ):
            picked.append(ln)
            if len(picked) >= 12:
                break
    if picked:
        return "\n".join(reversed(picked)).lower()
    # A one-line message is the diagnostic itself. A later line of a session
    # log is reviewed output and must not supply quota or outage phrases.
    if len(lines) == 1:
        return lines[0].strip().lower()
    return ""


_EXITED_LINE_RE = re.compile(r"^exited \d+ in \d+ms:?$")


def _drop_tool_output(message: str) -> str:
    """Drop Codex tool output between a bare ``exec`` line and ``exited N in Nms``.

    The session log mixes Codex's own diagnostics with file contents and diffs.
    A 16KiB tail can start inside a tool block, so an ``exited`` line that
    appears before any ``exec`` drops the sliced prefix (security / log integrity).
    """
    lines = message.splitlines()
    exec_at = next((i for i, ln in enumerate(lines) if ln.strip().lower() == "exec"), None)
    exited_at = next(
        (i for i, ln in enumerate(lines) if _EXITED_LINE_RE.match(ln.strip().lower())),
        None,
    )
    if exited_at is not None and (exec_at is None or exited_at < exec_at):
        lines = lines[exited_at + 1 :]
    kept: list[str] = []
    in_tool = False
    saw_exec = False
    for ln in lines:
        low = ln.strip().lower()
        if not in_tool and low == "exec":
            in_tool = True
            saw_exec = True
            continue
        if in_tool:
            if _EXITED_LINE_RE.match(low):
                in_tool = False
            continue
        kept.append(ln)
    if not saw_exec and exited_at is None:
        return message
    return "\n".join(kept)


def classify_codex_error(message: str) -> str:
    # Tool output is reviewed data. Diagnostics are Codex's own lines only.
    message = _drop_tool_output(message)
    # Trusted JSON tokens only from picked diagnostic lines. Phrases use picked
    # or a narrow diagnostic tail — never the raw 16KiB dump (AR51-053 / security).
    picked = _picked_diagnostic_lines(message)
    picked_low = picked.lower()
    phrases = picked_low or _tail_diagnostic_text(message)
    if any(
        needle in phrases
        for needle in (
            "no credits remaining",
            "insufficient_quota",
            "insufficient quota",
            "exceeded your current quota",
            "quota exceeded",
            "add credits",
        )
    ):
        return CODEX_QUOTA
    if any(
        needle in phrases
        for needle in (
            "missing bearer",
            "incorrect api key",
            "invalid_api_key",
            "invalid or expired api key",
            "you didn't provide an api key",
            "openai_api_key is empty",
        )
    ):
        return CODEX_AUTH
    http_token = _http_envelope_token(message)
    if http_token in {"byte_limit", "persist_failed", "upstream_rate_limit"}:
        return CODEX_UNAVAILABLE
    if http_token == "upstream_quota":
        return CODEX_QUOTA
    if http_token == "upstream_auth":
        return CODEX_AUTH
    if http_token in _EXACT_UPSTREAM_TOKENS:
        return CODEX_UPSTREAM_UNAVAILABLE
    # Exact JSON tokens on proxy-shaped lines only (P1 / security).
    # A bare JSON object is the proxy body only when it is the whole message.
    # The same line inside a session log is reviewed output and must not win.
    content_lines = [ln for ln in message.splitlines() if ln.strip()]
    bare_json_is_whole_message = len(content_lines) == 1
    for ln in picked.splitlines():
        if _bare_json_line(ln) and not bare_json_is_whole_message:
            continue
        token = _json_proxy_error(ln.lower()) if _proxy_shaped_line(ln.lower()) else ""
        if token in {"byte_limit", "persist_failed"}:
            return CODEX_UNAVAILABLE
        if token == "upstream_quota":
            return CODEX_QUOTA
        if token == "upstream_auth":
            return CODEX_AUTH
        if token == "upstream_rate_limit":
            # Rate limit is not a connectivity outage (security / log integrity).
            return CODEX_UNAVAILABLE
        if token in _EXACT_UPSTREAM_TOKENS:
            return CODEX_UPSTREAM_UNAVAILABLE
        bare = ln.strip().lower().removeprefix("error:").strip().strip('"')
        if bare in _EXACT_UPSTREAM_TOKENS:
            return CODEX_UPSTREAM_UNAVAILABLE
    if any(needle in phrases for needle in ("504 gateway timeout", "gateway timeout")):
        return CODEX_UPSTREAM_UNAVAILABLE
    # Exact proxy result tokens on their own line (non-stream label, no JSON).
    scan_lines = picked.splitlines() if picked else [ln for ln in message.splitlines() if ln.strip()][-20:]
    for ln in scan_lines:
        token = ln.strip().lower().removeprefix("error:").strip().strip('"')
        if token in _EXACT_UPSTREAM_TOKENS:
            return CODEX_UPSTREAM_UNAVAILABLE
    if any(
        needle in phrases
        for needle in (
            "stream_disconnect",
            "stream disconnected before completion",
        )
    ):
        return CODEX_UPSTREAM_UNAVAILABLE
    # upload_idle_timeout contains "idle_timeout" but is the launcher upload
    # deadline. A later stream disconnect or gateway timeout is matched above.
    if "idle_timeout" in phrases and "upload_idle" not in phrases:
        return CODEX_UPSTREAM_UNAVAILABLE
    return CODEX_UNAVAILABLE


def codex_terminal_message(line: bytes) -> str:
    """Extract the terminal error from Codex stdout in JSONL mode."""
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(event, dict) or event.get("type") != "turn.failed":
        return ""
    error = event.get("error")
    if not isinstance(error, dict) or not isinstance(error.get("message"), str):
        return ""
    return error["message"].strip()


_CODEX_REQUEST_ID_RE = re.compile(r"(?:^|,\s*)request id:\s*([A-Za-z0-9_.:-]{1,128})(?=\s*(?:,|$))")


def codex_terminal_request_id(message: str) -> str:
    """Read the request id Codex appends to its terminal diagnostic, if present."""
    ids = _CODEX_REQUEST_ID_RE.findall(message)
    return ids[-1] if ids else ""


def codex_provider_diagnostic(message: str) -> str:
    """Provider category from a trusted terminal message."""
    low = message.lower()
    tokens = set(re.findall(r"[a-z_0-9]+", low))
    code = classify_codex_error(message)
    if code == CODEX_QUOTA or "upstream_quota" in tokens:
        return "upstream_quota"
    if code == CODEX_AUTH or "upstream_auth" in tokens:
        return "upstream_auth"
    if low.startswith("rate limit") or tokens & {"rate_limit_exceeded", "upstream_rate_limit"}:
        return "upstream_rate_limit"
    if tokens & (_EXACT_UPSTREAM_TOKENS - {"stream_disconnect"}):
        return "outage"
    if (
        "stream disconnected before completion" in low
        or "stream closed before response.completed" in low
        or "stream_disconnect" in tokens
    ):
        return "disconnect"
    if code == CODEX_UPSTREAM_UNAVAILABLE:
        return "outage"
    return ""


def _redact_secrets(text: str) -> str:
    return _SECRET_RE.sub("sk-***", text)


def _error_snippet(text: str, max_len: int = 240) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in reversed(lines):
        low = line.lower()
        if low.startswith("error:") or "no credits" in low or "401" in low:
            return _redact_secrets(line)[:max_len]
    if lines:
        return _redact_secrets(lines[-1])[:max_len]
    return "no output"


def build_codex_command(
    *,
    binary: str,
    schema_path: Path,
    output_path: Path,
    model: str,
    reasoning_effort: str = "medium",
    sandbox: str = "read-only",
    approval_policy: str = "never",
) -> list[str]:
    """Unattended review: sandbox blocks dangerous ops; `never` rejects prompts instead of hanging."""
    # `--ask-for-approval` is a global flag. `codex exec --ask-for-approval` is rejected
    # by current CLI; it must come before the subcommand. Exec also takes -c.
    # shell_environment_policy is also written to CODEX_HOME/config.toml; the -c
    # overrides below reinforce inherit=core even if a layer merges oddly.
    cmd = [
        binary,
        "--ask-for-approval",
        approval_policy,
        "exec",
        "--json",
        "--sandbox",
        sandbox,
        "--ephemeral",
        "--output-schema",
        str(schema_path),
        "-o",
        str(output_path),
        "-m",
        model,
        "-c",
        f'approval_policy="{approval_policy}"',
        "-c",
        'shell_environment_policy.inherit="core"',
        "-c",
        "shell_environment_policy.ignore_default_excludes=false",
    ]
    effort = reasoning_effort.strip()
    if effort:
        cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
    cmd.append("-")
    return cmd


def _is_session_boundary(line: str) -> bool:
    low = line.lower()
    if low in {"exec", "codex", "tokens used", "user"}:
        return True
    return low.startswith(("warning:", "error:", "exited "))


_SOURCE_CODE_PATTERNS = (
    "function",
    "const ",
    "let ",
    "var ",
    "if ",
    "if(",
    "for ",
    "for(",
    "while ",
    "while(",
    "return ",
    "class ",
    "async ",
    "await ",
    "import ",
    "export ",
    "def ",
    "try ",
    "try:",
    "catch ",
    "catch(",
    "=>",
    "() {",
    "(){",
    ") {",
    "){",
)


def _looks_like_source_code(text_after_prefix: str) -> bool:
    """Check if text looks like source code rather than an error message."""
    text = text_after_prefix.strip().lower()
    if not text:
        return False
    return any(text.startswith(pattern) for pattern in _SOURCE_CODE_PATTERNS)


def _looks_like_sandbox_failure(text_lower: str) -> bool:
    """True when Codex/bwrap reports the Linux sandbox cannot start."""
    needles = (
        "no permissions to create a new namespace",
        "unprivileged_userns_clone",
        "execvp codex-linux-sandbox",
        "could not start sandbox",
        "failed to create user namespace",
    )
    return any(n in text_lower for n in needles)


def probe_linux_sandbox(env: dict[str, str], *, binary: str, sandbox: str = "read-only") -> str | None:
    """Return an error snippet if ``codex sandbox`` cannot run ``/bin/true``, else None.

    Uses the same ``sandbox_mode`` the review will pass to ``codex exec`` so the
    preflight and the real invocation share one effective mode.
    """
    try:
        completed = subprocess.run(
            [
                binary,
                "sandbox",
                "-c",
                f'sandbox_mode="{sandbox}"',
                "--",
                "/bin/true",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"sandbox probe failed: {exc}"
    blob = ((completed.stdout or "") + "\n" + (completed.stderr or "")).lower()
    if completed.returncode != 0 or _looks_like_sandbox_failure(blob):
        snippet = (completed.stderr or completed.stdout or "sandbox probe failed").strip()
        return snippet[:240] or "linux sandbox probe failed"
    return None


class CodexLogFilter:
    """Codex writes the session, prompt echo, and tool output to stderr."""

    def __init__(self) -> None:
        self._mode = "normal"
        self._skip_count = 0
        self._exec_cmd_logged = False
        self._bwrap_path = False
        self._bwrap_userns = False
        self.sandbox_unavailable = False

    def _flush_skip(self, what: str) -> None:
        if self._skip_count:
            logger.info("codex skipped %s (%s lines)", what, self._skip_count)
        self._skip_count = 0

    def emit(self, text: str) -> None:
        stripped = _redact_secrets(text.strip())
        if not stripped or stripped == "--------":
            return

        if self._mode == "prompt":
            if _is_session_boundary(stripped):
                self._flush_skip("prompt echo")
                self._mode = "normal"
                self.emit(stripped)
            else:
                self._skip_count += 1
            return

        if self._mode == "exec":
            if _is_session_boundary(stripped):
                self._flush_skip("exec output")
                self._mode = "normal"
                self.emit(stripped)
                return
            if not self._exec_cmd_logged:
                self._exec_cmd_logged = True
                logger.info("codex exec %s", stripped[:160])
                return
            self._skip_count += 1
            return

        if stripped == "user" or stripped.startswith("<untrusted_"):
            self._mode = "prompt"
            self._skip_count = 0 if stripped == "user" else 1
            return
        if stripped == "exec":
            self._mode = "exec"
            self._skip_count = 0
            self._exec_cmd_logged = False
            return

        low = stripped.lower()
        if "could not find bubblewrap on path" in low:
            if not self._bwrap_path:
                self._bwrap_path = True
                logger.info("codex using bundled bubblewrap (bwrap not on PATH)")
            return
        if _looks_like_sandbox_failure(low):
            self.sandbox_unavailable = True
            if not self._bwrap_userns:
                self._bwrap_userns = True
                logger.warning(
                    "codex linux sandbox unavailable (user namespaces or sandbox helper); "
                    "reviews will fail closed unless codex.allow_unsandboxed is true"
                )
            return
        if stripped == "codex":
            return
        if stripped.startswith("{") and len(stripped) > 80:
            logger.info("codex json payload (%s chars)", len(stripped))
            return
        if low.startswith("error:"):
            text_after = stripped[6:]
            if not _looks_like_source_code(text_after):
                logger.warning("codex %s", stripped[:400])
            return
        if low.startswith(("warning:", "exited ")):
            logger.info("codex %s", stripped[:240])
            return
        if low == "tokens used" or stripped.replace(",", "").isdigit():
            logger.info("codex %s", stripped[:80])
            return
        if any(
            low.startswith(prefix)
            for prefix in (
                "openai codex ",
                "workdir:",
                "model:",
                "provider:",
                "approval:",
                "sandbox:",
                "reasoning effort:",
                "reasoning summaries:",
                "session id:",
            )
        ):
            logger.info("codex %s", stripped[:160])
            return


def _emit_codex_line(stream: str, text: str) -> None:
    """Back-compat for tests; production uses CodexLogFilter."""
    del stream
    CodexLogFilter().emit(text)


async def _pump_stream(stream: asyncio.StreamReader | None, log_filter: CodexLogFilter) -> None:
    if stream is None:
        return
    while line := await stream.readline():
        log_filter.emit(line.decode("utf-8", errors="replace"))


async def _pump_codex_events(stream: asyncio.StreamReader | None, terminal: list[str]) -> None:
    if stream is None:
        return
    line = bytearray()
    oversized = False
    while chunk := await stream.read(65536):
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            if not oversized:
                if len(line) + len(part) <= 65536:
                    line.extend(part)
                else:
                    oversized = True
            if index < len(parts) - 1:
                if not oversized and (message := codex_terminal_message(line)):
                    terminal[:] = [message]
                line.clear()
                oversized = False
    if not oversized and (message := codex_terminal_message(line)):
        terminal[:] = [message]


async def run_codex(
    *,
    checkout: Path,
    prompt: str,
    schema_path: Path,
    output_path: Path,
    model: str,
    timeout_seconds: int,
    openai_api_key: str,
    reasoning_effort: str = "medium",
    sandbox: str = "read-only",
    approval_policy: str = "never",
    allow_unsandboxed: bool = False,
) -> str:
    binary = shutil.which("codex")
    if not binary:
        record_codex_attempt(result=CODEX_UNAVAILABLE, duration_s=0)
        raise CodexRunnerError(CODEX_UNAVAILABLE, "codex CLI is not installed")
    if not openai_api_key.strip():
        record_codex_attempt(result=CODEX_AUTH, duration_s=0)
        raise CodexRunnerError(CODEX_AUTH, "OPENAI_API_KEY is empty")

    try:
        sandbox = validate_review_sandbox(sandbox, allow_unsandboxed=allow_unsandboxed)
    except ValueError as exc:
        record_codex_attempt(result=CODEX_SANDBOX, duration_s=0)
        raise CodexRunnerError(CODEX_SANDBOX, str(exc)) from exc

    cmd = build_codex_command(
        binary=binary,
        schema_path=schema_path,
        output_path=output_path,
        model=model,
        reasoning_effort=reasoning_effort,
        sandbox=sandbox,
        approval_policy=approval_policy,
    )
    # Per-run CODEX_HOME: shell_environment_policy (no model key for children) +
    # execpolicy rules. Codex's own process still receives the key via sandbox_env.
    # Codex refuses PATH aliases when CODEX_HOME is under a "temporary" dir
    # such as /tmp (bwrap then cannot find codex-linux-sandbox). Prefer /var/tmp.
    _codex_home_root = Path("/var/tmp")
    if not _codex_home_root.is_dir():
        _codex_home_root = Path(tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="opr-codex-home-", dir=str(_codex_home_root)) as home_name:
        seed_env = sandbox_env(openai_api_key)
        codex_home = prepare_codex_home(Path(home_name), seed_env)
        env = sandbox_env(openai_api_key, codex_home=codex_home)
        probe_err = await asyncio.to_thread(probe_linux_sandbox, env, binary=binary, sandbox=sandbox)
        if probe_err:
            if allow_unsandboxed:
                logger.warning(
                    "codex sandbox unavailable but allow_unsandboxed=true; continuing: %s",
                    probe_err,
                )
            else:
                record_codex_attempt(result=CODEX_SANDBOX, duration_s=0)
                raise CodexRunnerError(
                    CODEX_SANDBOX,
                    f"linux sandbox unavailable (fail closed): {probe_err}",
                )
        logger.info(
            "codex start model=%s effort=%s sandbox=%s timeout=%ss cwd=%s auth=CODEX_API_KEY codex_home=%s",
            model,
            reasoning_effort,
            sandbox,
            timeout_seconds,
            checkout,
            codex_home,
        )
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(checkout),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None
        started = time.monotonic()

        async def _heartbeat() -> None:
            while True:
                await asyncio.sleep(20)
                logger.info("codex still running (%ss elapsed)", int(time.monotonic() - started))

        heartbeat = asyncio.create_task(_heartbeat())
        terminal: list[str] = []
        log_filter = CodexLogFilter()
        try:
            process.stdin.write(prompt.encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()
            await asyncio.wait_for(
                asyncio.gather(
                    _pump_codex_events(process.stdout, terminal),
                    _pump_stream(process.stderr, log_filter),
                ),
                timeout=timeout_seconds,
            )
            await asyncio.wait_for(process.wait(), timeout=30)
        except TimeoutError as exc:
            process.kill()
            record_codex_attempt(result=CODEX_TIMEOUT, duration_s=time.monotonic() - started)
            raise CodexRunnerError(CODEX_TIMEOUT, f"codex timed out after {timeout_seconds}s") from exc
        except asyncio.CancelledError:
            process.kill()
            await process.wait()
            raise
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat

        elapsed = int(time.monotonic() - started)
        if log_filter.sandbox_unavailable and not allow_unsandboxed:
            record_codex_attempt(result=CODEX_SANDBOX, duration_s=elapsed)
            raise CodexRunnerError(
                CODEX_SANDBOX,
                "linux sandbox became unavailable during the run (fail closed)",
            )
        if process.returncode != 0:
            message = terminal[-1] if terminal else ""
            family = codex_provider_diagnostic(message) if not allow_unsandboxed else ""
            code = {
                "upstream_quota": CODEX_QUOTA,
                "upstream_auth": CODEX_AUTH,
                "outage": CODEX_UPSTREAM_UNAVAILABLE,
                "disconnect": CODEX_UPSTREAM_UNAVAILABLE,
            }.get(family, CODEX_UNAVAILABLE)
            snippet = _error_snippet(message) if message else "Codex emitted no terminal error event"
            record_codex_attempt(result=code, duration_s=elapsed)
            raise CodexRunnerError(code, f"codex exit {process.returncode} after {elapsed}s: {snippet}")

        if not output_path.is_file():
            record_codex_attempt(result="AI_OUTPUT_INVALID", duration_s=elapsed)
            raise CodexRunnerError("AI_OUTPUT_INVALID", "codex did not write output file")
        record_codex_attempt(result="ok", duration_s=elapsed)
        logger.info("codex finished in %ss, output %s bytes", elapsed, output_path.stat().st_size)
        return output_path.read_text(encoding="utf-8")

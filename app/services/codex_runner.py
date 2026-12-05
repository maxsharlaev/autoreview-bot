from __future__ import annotations

import asyncio
import contextlib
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


_TRUSTED_UPSTREAM_JSON = (
    '"error":"upstream_connect_timeout"',
    '"error":"upstream_pool_timeout"',
    '"error":"upstream_read_timeout"',
    '"error":"upstream_write_timeout"',
    '"error":"upstream_timeout"',
    '"error":"upstream_dns"',
    '"error":"upstream_tls"',
    '"error":"upstream_connect"',
    '"error":"upstream_reset"',
    '"error":"upstream_protocol"',
    '"error":"upstream_error"',
    '"error":"upstream_5xx"',
    '"error":"upstream_rate_limit"',
    '"kind":"upstream_connect_timeout"',
    '"kind":"upstream_pool_timeout"',
    '"kind":"upstream_read_timeout"',
    '"kind":"upstream_write_timeout"',
    '"kind":"upstream_timeout"',
    '"kind":"upstream_dns"',
    '"kind":"upstream_tls"',
    '"kind":"upstream_connect"',
    '"kind":"upstream_reset"',
    '"kind":"upstream_protocol"',
    '"kind":"upstream_error"',
    '"kind":"upstream_5xx"',
    '"kind":"upstream_rate_limit"',
)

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


def _has_trusted_proxy_token(low: str) -> bool:
    return (
        '"error":"upstream_' in low
        or '"error":"byte_limit"' in low
        or '"kind":"upstream_' in low
        or '"kind":"byte_limit"' in low
    )


def _picked_diagnostic_lines(message: str) -> str:
    """Error / SSE / proxy lines from a session log (AR51-053 / security).

    Only Codex diagnostic lines and trusted proxy tokens — never arbitrary
    source lines that merely contain ``error`` or a JSON fixture substring.
    """
    picked: list[str] = []
    for ln in message.splitlines():
        if not ln.strip():
            continue
        low = ln.lower()
        stripped = low.lstrip()
        if stripped.startswith("data:"):
            if _has_trusted_proxy_token(low):
                picked.append(ln)
            continue
        if stripped.startswith("event: error"):
            picked.append(ln)
            continue
        # ``error:`` / ``warning:`` only — not ``error_handler`` source lines.
        if stripped.startswith("error:") or stripped.startswith("warning:"):
            picked.append(ln)
            continue
        if " error:" in low:
            picked.append(ln)
            continue
        # Whole-line non-stream JSON body from the proxy.
        if stripped.startswith("{") and _has_trusted_proxy_token(low):
            picked.append(ln)
            continue
        # Codex / launcher echoes like ``provider error {"error":"upstream_…"}``.
        if _has_trusted_proxy_token(low) and (
            "provider error" in low or "proxy error" in low or stripped.startswith("opr-")
        ):
            picked.append(ln)
            continue
        if "stream disconnect" in low:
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
            or " error:" in ln.lower()
            or "stream disconnect" in low
            or "gateway timeout" in low
            or low in _EXACT_UPSTREAM_TOKENS
        ):
            picked.append(ln)
            if len(picked) >= 12:
                break
    if picked:
        return "\n".join(reversed(picked)).lower()
    # Single-line proxy tokens / phrases with no Error: prefix.
    if lines:
        return lines[-1].strip().lower()
    return ""


def classify_codex_error(message: str) -> str:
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
            '"error":"upstream_quota"',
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
            '"error":"upstream_auth"',
        )
    ):
        return CODEX_AUTH
    # Trusted proxy JSON tokens — picked lines only (P1 / security).
    if picked_low and any(needle in picked_low for needle in _TRUSTED_UPSTREAM_JSON):
        return CODEX_UPSTREAM_UNAVAILABLE
    if any(needle in phrases for needle in ("504 gateway timeout", "gateway timeout")):
        return CODEX_UPSTREAM_UNAVAILABLE
    # Exact proxy result tokens on their own line (non-stream JSON / labels).
    scan_lines = picked.splitlines() if picked else [ln for ln in message.splitlines() if ln.strip()][-20:]
    for ln in scan_lines:
        token = ln.strip().lower().removeprefix("error:").strip().strip('"')
        if token in _EXACT_UPSTREAM_TOKENS:
            return CODEX_UPSTREAM_UNAVAILABLE
    # Trusted local job-budget signal from the proxy trailer only (AR51-046/049).
    if any(
        needle in picked_low
        for needle in (
            '"error":"byte_limit"',
            '"code":"byte_limit"',
            '"type":"byte_limit"',
            "code=byte_limit",
        )
    ):
        return CODEX_UNAVAILABLE
    if not picked_low:
        last = _tail_diagnostic_text(message)
        if any(
            needle in last
            for needle in (
                '"error":"byte_limit"',
                '"code":"byte_limit"',
                '"type":"byte_limit"',
            )
        ):
            return CODEX_UNAVAILABLE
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


async def _pump_stream(
    stream: asyncio.StreamReader | None,
    log_filter: CodexLogFilter,
    collected: list[str] | None = None,
) -> None:
    if stream is None:
        return
    while True:
        line = await stream.readline()
        if not line:
            break
        text = line.decode("utf-8", errors="replace")
        log_filter.emit(text)
        if collected is not None:
            collected.append(text)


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
        collected: list[str] = []
        log_filter = CodexLogFilter()
        try:
            process.stdin.write(prompt.encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()
            await asyncio.wait_for(
                asyncio.gather(
                    _pump_stream(process.stdout, log_filter, collected),
                    _pump_stream(process.stderr, log_filter, collected),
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
            blob = "".join(collected)[-8000:]
            code = classify_codex_error(blob)
            snippet = _error_snippet(blob)
            record_codex_attempt(result=code, duration_s=elapsed)
            raise CodexRunnerError(code, f"codex exit {process.returncode} after {elapsed}s: {snippet}")

        if not output_path.is_file():
            record_codex_attempt(result="AI_OUTPUT_INVALID", duration_s=elapsed)
            raise CodexRunnerError("AI_OUTPUT_INVALID", "codex did not write output file")
        record_codex_attempt(result="ok", duration_s=elapsed)
        logger.info("codex finished in %ss, output %s bytes", elapsed, output_path.stat().st_size)
        return output_path.read_text(encoding="utf-8")

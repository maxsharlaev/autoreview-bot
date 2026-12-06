from __future__ import annotations

import uuid
from pathlib import Path

from app.progress import ReviewProgress
from app.security.sandbox import sandbox_env
from app.services.codex_runner import (
    CodexLogFilter,
    _emit_codex_line,
    _looks_like_sandbox_failure,
    build_codex_command,
    classify_codex_error,
    probe_linux_sandbox,
)
from app.services.constants import CODEX_AUTH, CODEX_QUOTA, CODEX_UNAVAILABLE, CODEX_UPSTREAM_UNAVAILABLE


def test_codex_command_auto_runs_safe_and_rejects_dangerous() -> None:
    cmd = build_codex_command(
        binary="codex",
        schema_path=Path("/tmp/schema.json"),
        output_path=Path("/tmp/out.json"),
        model="gpt-5.6-sol",
    )
    assert "--json" in cmd[cmd.index("exec") + 1 :]
    assert cmd[cmd.index("--sandbox") + 1] == "read-only"
    assert cmd[cmd.index("--ask-for-approval") + 1] == "never"
    assert cmd.index("--ask-for-approval") < cmd.index("exec")
    assert 'approval_policy="never"' in cmd
    assert 'model_reasoning_effort="medium"' in cmd
    assert 'shell_environment_policy.inherit="core"' in cmd
    assert "shell_environment_policy.ignore_default_excludes=false" in cmd
    assert "--dangerously-bypass-approvals-and-sandbox" not in cmd
    assert "--yolo" not in cmd


def test_sandbox_env_sets_codex_api_key(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "must-not-leak")
    monkeypatch.setenv("OPENAI_API_KEY", "from-process")
    env = sandbox_env("  sk-test-from-settings\n")
    assert env["CODEX_API_KEY"] == "sk-test-from-settings"
    assert env["OPENAI_API_KEY"] == "sk-test-from-settings"
    assert "GITHUB_TOKEN" not in env


def test_classify_codex_quota() -> None:
    assert (
        classify_codex_error("stream disconnected before completion: You have no credits remaining. Add credits")
        == CODEX_QUOTA
    )


def test_classify_codex_quota_exceeded_phrase() -> None:
    """The newer OpenAI quota phrase must also map to CODEX_QUOTA."""
    assert classify_codex_error("Quota exceeded. Check your plan and billing details.") == CODEX_QUOTA
    assert classify_codex_error("error: quota exceeded for this billing period") == CODEX_QUOTA


def test_classify_codex_auth() -> None:
    assert classify_codex_error("401 Unauthorized: Missing bearer or basic authentication") == CODEX_AUTH


def test_classify_codex_other() -> None:
    assert classify_codex_error("codex CLI is not installed") == CODEX_UNAVAILABLE
    assert classify_codex_error("upstream_rate_limit") == CODEX_UNAVAILABLE
    assert classify_codex_error("upload_idle_timeout") == CODEX_UNAVAILABLE
    assert classify_codex_error("upload_idle_timeout\nstream_disconnect") == CODEX_UPSTREAM_UNAVAILABLE
    assert (
        classify_codex_error("upload_idle_timeout\nstream disconnected before completion") == CODEX_UPSTREAM_UNAVAILABLE
    )
    assert classify_codex_error("upload_idle_timeout\nError: 504 Gateway Timeout") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upload_idle_timeout\ngateway timeout") == CODEX_UPSTREAM_UNAVAILABLE


def test_classify_codex_upstream_unavailable() -> None:
    assert classify_codex_error('{"error":"upstream_connect_timeout"}') == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upstream_pool_timeout") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upstream_read_timeout") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upstream_write_timeout") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upstream_timeout") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("idle_timeout") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upstream_dns") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upstream_tls") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upstream_connect") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upstream_reset") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upstream_protocol") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upstream_error") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("upstream_5xx") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("stream_disconnect") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("stream disconnected before completion") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("Error: 504 Gateway Timeout") == CODEX_UPSTREAM_UNAVAILABLE
    assert classify_codex_error("unexpected status 504 Gateway Timeout") == CODEX_UPSTREAM_UNAVAILABLE
    # Raw provider SSE fixtures are not trusted without a proxy token (AR51-053).
    assert (
        classify_codex_error(
            'data: {"type":"error","error":{"type":"server_error","code":"server_error","message":"boom"}}'
        )
        == CODEX_UNAVAILABLE
    )
    assert (
        classify_codex_error(
            'data: {"type":"error","error":{"type":"api_error","code":"api_error","message":"temporary"}}'
        )
        == CODEX_UNAVAILABLE
    )
    assert (
        classify_codex_error('error: {"type": "internal_error", "code": "internal_error", "message":"boom"}')
        == CODEX_UNAVAILABLE
    )
    assert classify_codex_error('{"error":"byte_limit","kind":"byte_limit"}') == CODEX_UNAVAILABLE
    assert classify_codex_error('event: error\ndata: {"error":"byte_limit"}\n\n') == CODEX_UNAVAILABLE
    # Bare reviewed-code text must not override an explicit provider failure (AR51-049).
    assert classify_codex_error("mentions byte_limit in source\nupstream_5xx") == CODEX_UPSTREAM_UNAVAILABLE
    assert (
        classify_codex_error("stream disconnected before completion\nbyte_limit in source")
        == CODEX_UPSTREAM_UNAVAILABLE
    )
    # Ordinary session text with bare identifiers is a local failure (AR51-053).
    assert (
        classify_codex_error(
            "reviewed source mentions internal_error and api_error\nError: failed to write review result"
        )
        == CODEX_UNAVAILABLE
    )
    # JSON error fixture in ordinary output must not win over a local failure (AR51-053).
    assert (
        classify_codex_error(
            'fixture = {"error":{"type":"internal_error","code":"internal_error"}}\n'
            "Error: failed to write review result"
        )
        == CODEX_UNAVAILABLE
    )
    # SSE-looking tool output then a local write failure stays local (AR51-053).
    assert (
        classify_codex_error(
            'data: {"type":"error","error":{"type":"internal_error","code":"internal_error","message":"boom"}}\n'
            "Error: failed to write review result"
        )
        == CODEX_UNAVAILABLE
    )
    # An Error line that merely embeds the token is not a proxy frame (P1 / security).
    assert (
        classify_codex_error('Error: tool output {"error":"upstream_5xx","kind":"upstream_5xx"}') == CODEX_UNAVAILABLE
    )
    # Trusted tokens embedded in reviewed source must not become an outage (security).
    assert (
        classify_codex_error(
            'const fixture = {"error":"upstream_5xx","kind":"upstream_5xx"};\nError: failed to write review result'
        )
        == CODEX_UNAVAILABLE
    )
    # A reviewed line that merely contains the launcher prefix, or a data: frame
    # with trailing source, must not impersonate a proxy failure (security).
    assert (
        classify_codex_error(
            'classify_codex_error(\'provider error {"error":"upstream_connect_timeout"}\')\n'
            "Error: failed to write review result"
        )
        == CODEX_UNAVAILABLE
    )
    assert (
        classify_codex_error(
            'data: {"error":"upstream_5xx"} copied from the file under review\nError: failed to write review result'
        )
        == CODEX_UNAVAILABLE
    )
    assert (
        classify_codex_error('{"error":"upstream_5xx","kind":"upstream_5xx"}\nError: failed to write review result')
        == CODEX_UNAVAILABLE
    )
    assert classify_codex_error('note provider error {"error":"upstream_5xx"}') == CODEX_UNAVAILABLE
    assert (
        classify_codex_error('error_handler = "upstream_5xx"\nError: failed to write review result')
        == CODEX_UNAVAILABLE
    )
    # Bare provider codes on an Error line are not enough; trust the proxy token (AR51-041).
    assert classify_codex_error("Error: api_error: temporary failure") == CODEX_UNAVAILABLE
    assert classify_codex_error('data: {"error":"upstream_5xx","kind":"upstream_5xx"}') == CODEX_UPSTREAM_UNAVAILABLE
    assert (
        classify_codex_error(
            'event: error\ndata: {"error":"upstream_5xx"}\nError: stream disconnected before completion'
        )
        == CODEX_UPSTREAM_UNAVAILABLE
    )
    # Launcher session-log echo from the proxy JSON body.
    assert (
        classify_codex_error('provider error {"error":"upstream_connect_timeout","kind":"connect_timeout"}')
        == CODEX_UPSTREAM_UNAVAILABLE
    )
    # Trusted byte_limit wins over a later disconnect phrase in the session log (AR51-046).
    assert (
        classify_codex_error('event: error\ndata: {"error":"byte_limit"}\nError: stream disconnected before completion')
        == CODEX_UNAVAILABLE
    )
    assert classify_codex_error("insufficient_quota upstream_timeout") == CODEX_QUOTA
    # HTTP 502/503 envelopes from Codex when the outcome lookup is down (AR51-001).
    assert (
        classify_codex_error(
            'Error: unexpected status 503 Service Unavailable: {"error":"upstream_5xx","kind":"upstream_5xx"}'
        )
        == CODEX_UPSTREAM_UNAVAILABLE
    )
    assert (
        classify_codex_error('Error: unexpected status 502 Bad Gateway\n{"error":"upstream_dns","kind":"dns"}')
        == CODEX_UPSTREAM_UNAVAILABLE
    )
    # Codex appends a url or request id after the proxy JSON (AR51-001).
    assert (
        classify_codex_error(
            'Error: unexpected status 503 Service Unavailable: {"error":"upstream_5xx","kind":"upstream_5xx"}'
            " url=https://proxy.internal/v1/responses request_id=req_9"
        )
        == CODEX_UPSTREAM_UNAVAILABLE
    )
    assert (
        classify_codex_error(
            "Error: unexpected status 502 Bad Gateway\n"
            '{"error":"upstream_dns","kind":"dns"} for url https://proxy.internal/v1/responses\n'
        )
        == CODEX_UPSTREAM_UNAVAILABLE
    )
    # Reviewed text that mentions the status, or a disconnect phrase inside source,
    # must not become an outage (security).
    assert (
        classify_codex_error(
            'the handler returns 503 {"error":"upstream_5xx","kind":"upstream_5xx"}\n'
            "Error: failed to write review result"
        )
        == CODEX_UNAVAILABLE
    )
    assert (
        classify_codex_error(
            "reviewed note about stream disconnected before completion\nError: failed to write review result"
        )
        == CODEX_UNAVAILABLE
    )
    assert classify_codex_error('data: {"error":"upstream_rate_limit"}') == CODEX_UNAVAILABLE
    # Reviewed file contents inside a Codex exec block are not launcher diagnostics.
    assert (
        classify_codex_error(
            "exec\n"
            "cat tests/test_codex_runner.py\n"
            "Error: stream disconnected before completion\n"
            "error: quota exceeded for this billing period\n"
            'data: {"error":"upstream_5xx","kind":"upstream_5xx"}\n'
            "exited 0 in 4ms:\n"
            "Error: failed to write review result\n"
        )
        == CODEX_UNAVAILABLE
    )
    assert (
        classify_codex_error(
            "exec\n"
            "git diff\n"
            "+ notes about stream disconnected before completion\n"
            "exited 0 in 4ms:\n"
            'Error: unexpected status 503 Service Unavailable: {"error":"upstream_5xx","kind":"upstream_5xx"}\n'
        )
        == CODEX_UPSTREAM_UNAVAILABLE
    )
    # A 16KiB tail can start inside the tool block, so the opening exec is gone.
    assert (
        classify_codex_error(
            'data: {"error":"upstream_5xx","kind":"upstream_5xx"}\n'
            "exited 0 in 4ms:\n"
            "Error: failed to write review result\n"
        )
        == CODEX_UNAVAILABLE
    )


def test_emit_codex_line_truncates_json(caplog) -> None:
    caplog.set_level("INFO", logger="app.services.codex_runner")
    _emit_codex_line("out", "{" + "x" * 500)
    assert "json payload" in caplog.text


def test_codex_log_skips_prompt_echo(caplog) -> None:
    caplog.set_level("INFO", logger="app.services.codex_runner")
    filt = CodexLogFilter()
    filt.emit("user")
    filt.emit("You are the Open PR Review agent.")
    filt.emit("<untrusted_pr_title>")
    filt.emit("warning: Codex could not find bubblewrap on PATH. Install bubblewrap")
    filt.emit("exec")
    filt.emit("/bin/bash -lc 'git diff'")
    text = caplog.text
    assert "You are the Open PR Review" not in text
    assert "untrusted_pr_title" not in text
    assert "skipped prompt echo (2 lines)" in text
    assert "bundled bubblewrap" in text
    assert "codex exec /bin/bash" in text
    assert "untrusted_pr_title" not in text


def test_codex_log_skips_exec_diff(caplog) -> None:
    caplog.set_level("INFO", logger="app.services.codex_runner")
    filt = CodexLogFilter()
    filt.emit("exec")
    filt.emit("/bin/bash -lc 'git diff --unified=80'")
    filt.emit("diff --git a/src/pages/Blog/Blog.jsx b/src/pages/Blog/Blog.jsx")
    filt.emit("@@ -3,8 +3,12 @@ import React")
    filt.emit("+  if (!isSupportedBlogLocale(locale)) {")
    filt.emit("exited 0 in 12ms:")
    text = caplog.text
    assert "isSupportedBlogLocale" not in text
    assert "diff --git" not in text
    assert "skipped exec output (3 lines)" in text
    assert "git diff" in text
    assert "exited 0" in text


def test_codex_log_bwrap_userns_once(caplog) -> None:
    caplog.set_level("WARNING", logger="app.services.codex_runner")
    filt = CodexLogFilter()
    msg = (
        "bwrap: No permissions to create a new namespace, likely because the kernel "
        "does not allow non-privileged user namespaces. On e.g. debian this can be "
        "enabled with 'sysctl kernel.unprivileged_userns_clone=1'."
    )
    filt.emit(msg)
    filt.emit(msg)
    filt.emit("exited 1 in 0ms:")
    assert filt.sandbox_unavailable is True
    assert caplog.text.count("linux sandbox unavailable") == 1
    assert "exited 1" not in caplog.text


def test_progress_prefix() -> None:
    progress = ReviewProgress(uuid.UUID("7222443c-2058-4bd1-8484-135a55126482"), "org/repo", 12)
    assert progress._prefix() == "[7222443c org/repo#12]"


def test_codex_log_does_not_warn_on_source_code_error_lines(caplog) -> None:
    """Lines from code search results that start with 'error:' but are source code
    should not be logged as warnings."""
    caplog.set_level("INFO", logger="app.services.codex_runner")
    filt = CodexLogFilter()
    filt.emit("error: function () {")
    filt.emit("error: const foo = bar;")
    filt.emit("error: let x = 1;")
    filt.emit("error: if (condition) {")
    filt.emit("error: return value;")
    assert "WARNING" not in caplog.text
    assert "function ()" not in caplog.text
    assert "const foo" not in caplog.text


def test_codex_log_warns_on_real_errors(caplog) -> None:
    """Real error messages should still be logged as warnings."""
    caplog.set_level("WARNING", logger="app.services.codex_runner")
    filt = CodexLogFilter()
    filt.emit("Error: CODEX_UNAVAILABLE")
    filt.emit("error: stream disconnected before completion")
    filt.emit("Error: no credits remaining")
    assert "CODEX_UNAVAILABLE" in caplog.text
    assert "stream disconnected" in caplog.text
    assert "no credits remaining" in caplog.text


def test_looks_like_sandbox_failure_patterns() -> None:
    assert _looks_like_sandbox_failure("no permissions to create a new namespace")
    assert _looks_like_sandbox_failure("unprivileged_userns_clone=1")
    assert _looks_like_sandbox_failure("bwrap: execvp codex-linux-sandbox: No such file")
    assert not _looks_like_sandbox_failure("exited 0 in 12ms")


def test_codex_log_marks_sandbox_unavailable_on_helper_missing() -> None:
    filt = CodexLogFilter()
    filt.emit("bwrap: execvp codex-linux-sandbox: No such file or directory")
    assert filt.sandbox_unavailable is True


def test_probe_linux_sandbox_reports_failure(monkeypatch) -> None:
    import subprocess

    class Result:
        returncode = 1
        stdout = ""
        stderr = (
            "bwrap: No permissions to create a new namespace, likely because the kernel "
            "does not allow non-privileged user namespaces."
        )

    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return Result()

    monkeypatch.setattr(subprocess, "run", fake_run)
    err = probe_linux_sandbox({"PATH": "/usr/bin"}, binary="codex", sandbox="read-only")
    assert err is not None
    assert "namespace" in err.lower() or "permissions" in err.lower()
    assert seen and 'sandbox_mode="read-only"' in seen[0]


def test_probe_linux_sandbox_ok(monkeypatch) -> None:
    import subprocess

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return Result()

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert probe_linux_sandbox({"PATH": "/usr/bin"}, binary="codex", sandbox="read-only") is None
    assert seen and 'sandbox_mode="read-only"' in seen[0]


def test_probe_linux_sandbox_uses_same_mode_as_review(monkeypatch) -> None:
    import subprocess

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return Result()

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert probe_linux_sandbox({"PATH": "/usr/bin"}, binary="codex", sandbox="danger-full-access") is None
    assert seen and 'sandbox_mode="danger-full-access"' in seen[0]


async def test_runner_diagnostics_ignore_tool_output_and_only_read_terminal_events() -> None:
    import asyncio
    import json

    from app.services.codex_runner import _pump_codex_events, codex_provider_diagnostic

    apparent_failure = '{"type":"turn.failed","error":{"message":"upstream_5xx"}}'
    tool = {
        "type": "item.completed",
        "item": {"type": "command_execution", "aggregated_output": "exited 0 in 0ms:\n" + apparent_failure},
    }
    retry = {"type": "error", "message": "stream disconnected before completion"}
    terminal = {"type": "turn.failed", "error": {"message": "quota exceeded"}}
    first_stream = asyncio.StreamReader()
    first_stream.feed_data((json.dumps(tool) + "\n" + json.dumps(retry) + "\n").encode())
    first_stream.feed_eof()
    diagnostics: list[str] = []
    await _pump_codex_events(first_stream, diagnostics)
    assert not diagnostics

    second_stream = asyncio.StreamReader()
    second_stream.feed_data((json.dumps(tool) + "\n" + json.dumps(terminal) + "\n").encode())
    second_stream.feed_eof()
    await _pump_codex_events(second_stream, diagnostics)
    assert codex_provider_diagnostic(diagnostics[-1]) == "upstream_quota"

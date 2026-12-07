"""Launcher job runner asserts hard-coded Docker create payload."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from app.launcher.docker_api import DockerApiError
from app.launcher.jobs import LauncherJobError, run_review_job

REPO_SECCOMP = Path(__file__).resolve().parents[1] / "docker" / "review" / "seccomp" / "review-bwrap.json"


class FakeDocker:
    def __init__(self) -> None:
        self.created: dict[str, Any] | None = None
        self.name: str | None = None
        self.started: str | None = None
        self.removed: list[str] = []
        self.wait_code = 0
        self._id = "cid123"

    def create_container(self, name: str, config: dict[str, Any]) -> str:
        self.name = name
        self.created = config
        return self._id

    def start_container(self, container_id: str) -> None:
        self.started = container_id

    def wait_container(self, container_id: str, *, timeout_seconds: int) -> int:
        return self.wait_code

    def codex_terminal_stdout(self, container_id: str) -> bytes:
        return b""

    def logs(self, container_id: str, *, tail: int = 200) -> str:
        return "ok"

    def kill_container(self, container_id: str, *, timeout: float | None = None) -> None:
        self.removed.append(container_id)

    def remove_container(self, container_id: str, *, force: bool = True) -> None:
        self.removed.append(container_id)

    def close(self) -> None:
        return None


@pytest.fixture()
def staged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPR_CHECKOUT_BASE", str(tmp_path))
    monkeypatch.setenv("OPR_REVIEW_SECCOMP_PROFILE", str(REPO_SECCOMP))
    monkeypatch.setenv("OPR_CHECKOUT_VOLUME", "opr_checkouts")
    job = tmp_path / "jobdeadbeef"
    repo = job / "repo"
    repo.mkdir(parents=True)
    (job / "prompt.txt").write_text("prompt", encoding="utf-8")
    (job / "schema.json").write_text("{}", encoding="utf-8")
    (job / "job.json").write_text(
        json.dumps(
            {
                "model": "gpt-test",
                "timeout_seconds": 30,
                "reasoning_effort": "low",
                "sandbox": "read-only",
                "approval_policy": "never",
                "allow_unsandboxed": False,
            }
        ),
        encoding="utf-8",
    )
    return tmp_path, "jobdeadbeef", "jobdeadbeef/repo"


def test_run_review_job_create_spec(staged, monkeypatch: pytest.MonkeyPatch) -> None:
    base, job_id, ref = staged
    fake = FakeDocker()

    def write_out(*args, **kwargs):
        # Simulate container writing output during wait.
        out = base / job_id / ".opr-work" / "out.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text('{"findings":[]}', encoding="utf-8")
        return 0

    fake.wait_container = lambda container_id, timeout_seconds=0: write_out()  # type: ignore[method-assign]
    result = run_review_job(
        job_id=job_id,
        checkout_ref=ref,
        proxy_token="opr_job_test_token_ok",
        client=fake,  # type: ignore[arg-type]
    )
    assert result["status"] == "ok"
    assert result["output"] == '{"findings":[]}'
    assert fake.created is not None
    host = fake.created["HostConfig"]
    assert "ALL" in host["CapDrop"]
    assert not host.get("Binds")
    mounts = host["Mounts"]
    checkout = next(m for m in mounts if m["Target"] == "/checkout")
    assert checkout["Type"] == "volume"
    assert checkout["ReadOnly"] is True
    assert checkout["VolumeOptions"]["Subpath"] == f"{job_id}/repo"
    assert not any("docker.sock" in str(m).lower() for m in mounts)
    assert host["Privileged"] is False
    assert fake.created["Labels"]["opr.review"] == "1"
    assert fake.removed == ["cid123"]


def test_run_review_job_fail_closed_on_docker_error(staged) -> None:
    _, job_id, ref = staged

    class Boom(FakeDocker):
        def create_container(self, name: str, config: dict[str, Any]) -> str:
            raise DockerApiError("nope", status_code=500)

    with pytest.raises(LauncherJobError, match="docker error") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=Boom())  # type: ignore[arg-type]
    assert excinfo.value.code == "CODEX_SANDBOX"


def test_run_review_job_rejects_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPR_CHECKOUT_BASE", str(tmp_path))
    with pytest.raises(LauncherJobError):
        run_review_job(job_id="abc", checkout_ref="../etc", proxy_token="opr_job_test_token_ok", client=FakeDocker())  # type: ignore[arg-type]


def test_run_review_job_allows_short_checkout_ttl_with_leases(staged, monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-job checkout TTL couple removed; leases cover live dirs."""
    base, job_id, ref = staged
    monkeypatch.setenv("OPR_MAX_REVIEW_TIMEOUT_SECONDS", "600")
    monkeypatch.setenv("OPR_CHECKOUT_ORPHAN_TTL_SECONDS", "200")
    (base / job_id / "job.json").write_text(
        json.dumps({"model": "gpt-test", "timeout_seconds": 30}),
        encoding="utf-8",
    )
    fake = FakeDocker()

    def write_out(*args, **kwargs):
        out = base / job_id / ".opr-work" / "out.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text('{"findings":[]}', encoding="utf-8")
        return 0

    fake.wait_container = lambda container_id, timeout_seconds=0: write_out()  # type: ignore[method-assign]
    result = run_review_job(
        job_id=job_id,
        checkout_ref=ref,
        proxy_token="opr_job_test_token_ok",
        client=fake,  # type: ignore[arg-type]
    )
    assert result["status"] == "ok"


def test_run_review_job_rejects_timeout_above_max(staged, monkeypatch: pytest.MonkeyPatch) -> None:
    base, job_id, ref = staged
    monkeypatch.setenv("OPR_MAX_REVIEW_TIMEOUT_SECONDS", "120")
    monkeypatch.delenv("OPR_CHECKOUT_ORPHAN_TTL_SECONDS", raising=False)
    (base / job_id / "job.json").write_text(
        json.dumps({"model": "gpt-test", "timeout_seconds": 600}),
        encoding="utf-8",
    )
    with pytest.raises(LauncherJobError, match="OPR_MAX_REVIEW_TIMEOUT_SECONDS"):
        run_review_job(
            job_id=job_id,
            checkout_ref=ref,
            proxy_token="opr_job_test_token_ok",
            client=FakeDocker(),
        )


def test_run_review_job_maps_exit_44_to_codex_timeout(staged) -> None:
    """ARB-27-022: entrypoint timeout exit 44 -> CODEX_TIMEOUT (not CODEX_SANDBOX)."""
    _, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 44
    fake.logs = lambda container_id, tail=200: "opr-review: timed out after 30s"  # type: ignore[method-assign]

    with pytest.raises(LauncherJobError, match="timed out") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == "CODEX_TIMEOUT"


def test_run_review_job_classifies_quota_from_session_log(staged) -> None:
    """A quota phrase in the session log is not a billing failure without the proxy."""
    base, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 1
    fake.logs = lambda container_id, tail=200: "opr-review: codex exit 1"  # type: ignore[method-assign]
    work = base / job_id / ".opr-work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "codex-session.log").write_text(
        "Error: Quota exceeded. Check your plan and billing details.\nopr-review: codex exit 1",
        encoding="utf-8",
    )

    with pytest.raises(LauncherJobError, match="codex exit 1") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == "CODEX_UNAVAILABLE"


def test_apply_proxy_job_result_prefers_byte_limit_over_disconnect() -> None:
    """AR51-046: a proxy byte_limit beats a session log that only saw a disconnect."""
    from app.launcher.jobs import apply_proxy_job_result
    from app.services.constants import CODEX_AUTH, CODEX_QUOTA, CODEX_UNAVAILABLE, CODEX_UPSTREAM_UNAVAILABLE

    # A classified outage, including one taken from a 502/503 line, loses to the cap.
    assert apply_proxy_job_result(CODEX_UPSTREAM_UNAVAILABLE, "byte_limit") == CODEX_UNAVAILABLE
    assert apply_proxy_job_result(CODEX_UPSTREAM_UNAVAILABLE, "persist_failed") == CODEX_UNAVAILABLE
    assert apply_proxy_job_result(CODEX_UNAVAILABLE, "upstream_5xx") == CODEX_UPSTREAM_UNAVAILABLE
    # AR51-064: quota and auth win when Codex dropped the SSE marker.
    assert apply_proxy_job_result(CODEX_UPSTREAM_UNAVAILABLE, "upstream_quota") == CODEX_QUOTA
    assert apply_proxy_job_result(CODEX_UPSTREAM_UNAVAILABLE, "upstream_auth") == CODEX_AUTH
    # AR51-055: throttling is not a connection failure when the marker was dropped.
    assert apply_proxy_job_result(CODEX_UPSTREAM_UNAVAILABLE, "upstream_rate_limit") == CODEX_UNAVAILABLE
    # Reviewed quota or auth text does not override an authenticated result.
    assert apply_proxy_job_result(CODEX_QUOTA, "upstream_rate_limit") == CODEX_UNAVAILABLE
    assert apply_proxy_job_result(CODEX_AUTH, "upstream_rate_limit") == CODEX_UNAVAILABLE
    assert apply_proxy_job_result(CODEX_QUOTA, "upstream_5xx") == CODEX_UPSTREAM_UNAVAILABLE
    assert apply_proxy_job_result(CODEX_AUTH, "upstream_5xx") == CODEX_UPSTREAM_UNAVAILABLE
    assert apply_proxy_job_result(CODEX_QUOTA, "") == CODEX_UNAVAILABLE
    assert apply_proxy_job_result(CODEX_AUTH, "") == CODEX_UNAVAILABLE
    # Reviewed proxy-shaped text is not an outage when lookup is missing or succeeded.
    assert apply_proxy_job_result(CODEX_UPSTREAM_UNAVAILABLE, "") == CODEX_UNAVAILABLE
    assert apply_proxy_job_result(CODEX_UPSTREAM_UNAVAILABLE, "ok") == CODEX_UNAVAILABLE
    # AR51-068: pool saturation is the proxy's classification, including when the log omitted it.
    assert apply_proxy_job_result(CODEX_UNAVAILABLE, "upstream_pool_timeout") == CODEX_UPSTREAM_UNAVAILABLE
    assert apply_proxy_job_result(CODEX_UPSTREAM_UNAVAILABLE, "upstream_pool_timeout") == CODEX_UPSTREAM_UNAVAILABLE


def test_run_review_job_uses_proxy_quota_when_the_session_log_dropped_it(staged, monkeypatch) -> None:
    """AR51-064: outcome metadata wins over a bare disconnect in the session log."""
    from app.services.constants import CODEX_QUOTA

    base, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 1
    fake.logs = lambda container_id, tail=200: "opr-review: codex exit 1"  # type: ignore[method-assign]
    work = base / job_id / ".opr-work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "codex-session.log").write_text(
        "Error: stream disconnected before completion\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("app.launcher.jobs.read_proxy_job_result", lambda *_a, **_k: "upstream_quota")

    with pytest.raises(LauncherJobError, match="codex exit 1") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == CODEX_QUOTA


def test_run_review_job_classifies_upstream_from_session_log(staged) -> None:
    """Proxy-shaped session text is not an outage when the proxy outcome is missing."""
    base, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 1
    fake.logs = lambda container_id, tail=200: "opr-review: codex exit 1"  # type: ignore[method-assign]
    work = base / job_id / ".opr-work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "codex-session.log").write_text(
        'provider error {"error":"upstream_connect_timeout","kind":"connect_timeout"}\n',
        encoding="utf-8",
    )

    with pytest.raises(LauncherJobError, match="codex exit 1") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == "CODEX_UNAVAILABLE"


@pytest.mark.parametrize(
    "log_text",
    [
        '{"error":"upstream_5xx","kind":"upstream_5xx"}',
        '{"error":"idle_timeout","kind":"idle_timeout"}',
        "stream disconnected before completion",
    ],
)
def test_run_review_job_ignores_proxy_shaped_text_without_an_outcome(staged, log_text: str) -> None:
    """Reviewed proxy-shaped lines do not become an outage when lookup is down."""
    base, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 1
    fake.logs = lambda container_id, tail=200: "opr-review: codex exit 1"  # type: ignore[method-assign]
    work = base / job_id / ".opr-work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "codex-session.log").write_text(log_text + "\n", encoding="utf-8")

    with pytest.raises(LauncherJobError, match="codex exit 1") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == "CODEX_UNAVAILABLE"


def test_read_proxy_job_result_uses_the_state_file_when_the_proxy_is_down(tmp_path, monkeypatch) -> None:
    """AR51-001: a stopped proxy still attributes the review from its outcome file."""
    import time

    from app.launcher.jobs import read_proxy_job_result
    from app.model_proxy.tokens import TokenStore

    token = "opr_job_" + "a" * 24
    job_id = "j" * 32
    path = tmp_path / "jobs.json"
    path.write_text(
        json.dumps(
            {
                TokenStore.hash_token(token): {
                    "job_id": job_id,
                    "expires_at": time.time() + 60,
                    "last_result": "upstream_5xx",
                },
                "not-the-bearer": {"job_id": job_id, "expires_at": time.time() + 60, "last_result": "ok"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PROXY_JOB_STATE_PATH", str(path))
    monkeypatch.setenv("OPR_MODEL_PROXY_BASE_URL", "http://127.0.0.1:1/v1")
    assert read_proxy_job_result(job_id, token, timeout_s=0.2) == "upstream_5xx"
    assert read_proxy_job_result("k" * 32, token, timeout_s=0.2) == ""
    assert token not in path.read_text(encoding="utf-8")


def test_run_review_job_keeps_byte_limit_over_an_http_envelope(staged, monkeypatch) -> None:
    """Reviewed 503 text does not turn an authenticated byte limit into an outage."""
    from app.services.constants import CODEX_UNAVAILABLE

    base, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 1
    fake.logs = lambda container_id, tail=200: "opr-review: codex exit 1"  # type: ignore[method-assign]
    work = base / job_id / ".opr-work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "codex-session.log").write_text(
        'Error: unexpected status 503 Service Unavailable: {"error":"upstream_5xx","kind":"upstream_5xx"}'
        " url=https://proxy.internal/v1/responses request_id=req_9\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("app.launcher.jobs.read_proxy_job_result", lambda *_a, **_k: "byte_limit")

    with pytest.raises(LauncherJobError, match="codex exit 1") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == CODEX_UNAVAILABLE


def test_run_review_job_ignores_http_envelope_when_lookup_is_down(staged) -> None:
    """Merged session text is not a provider failure when the proxy outcome is gone."""
    base, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 1
    fake.logs = lambda container_id, tail=200: "opr-review: codex exit 1"  # type: ignore[method-assign]
    work = base / job_id / ".opr-work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "codex-session.log").write_text(
        'Error: unexpected status 503 Service Unavailable: {"error":"upstream_5xx","kind":"upstream_5xx"}'
        " url=https://proxy.internal/v1/responses request_id=req_9\n",
        encoding="utf-8",
    )

    with pytest.raises(LauncherJobError, match="codex exit 1") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == "CODEX_UNAVAILABLE"


def test_run_review_job_keeps_pool_timeout_from_the_proxy(staged, monkeypatch) -> None:
    """AR51-068: a retrieved pool-timeout outcome stays an upstream failure."""
    from app.services.constants import CODEX_UPSTREAM_UNAVAILABLE

    base, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 1
    fake.logs = lambda container_id, tail=200: "opr-review: codex exit 1"  # type: ignore[method-assign]
    work = base / job_id / ".opr-work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "codex-session.log").write_text("Error: failed to write review result\n", encoding="utf-8")
    monkeypatch.setattr("app.launcher.jobs.read_proxy_job_result", lambda *_a, **_k: "upstream_pool_timeout")

    with pytest.raises(LauncherJobError, match="codex exit 1") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == CODEX_UPSTREAM_UNAVAILABLE


def test_truncated_outcome_keeps_the_review_classification(staged, monkeypatch) -> None:
    """AR51-072: a short outcome body falls back to the session-log classification."""
    import http.client

    base, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 1
    fake.logs = lambda container_id, tail=200: "opr-review: codex exit 1"  # type: ignore[method-assign]
    work = base / job_id / ".opr-work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "codex-session.log").write_text("Error: failed to write review result\n", encoding="utf-8")

    class _Short:
        def read(self, _n: int = -1) -> bytes:
            raise http.client.IncompleteRead(partial=b'{"result":')

        def __enter__(self) -> _Short:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    monkeypatch.setattr("app.launcher.jobs.urllib.request.urlopen", lambda *_a, **_k: _Short())

    with pytest.raises(LauncherJobError, match="codex exit 1") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == "CODEX_UNAVAILABLE"


def test_run_review_job_uses_proxy_rate_limit_when_the_marker_was_dropped(staged, monkeypatch) -> None:
    """AR51-055: a rate-limit outcome is throttling, not a provider outage."""
    from app.services.constants import CODEX_UNAVAILABLE

    base, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 1
    fake.logs = lambda container_id, tail=200: "opr-review: codex exit 1"  # type: ignore[method-assign]
    work = base / job_id / ".opr-work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "codex-session.log").write_text(
        "Error: stream disconnected before completion\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("app.launcher.jobs.read_proxy_job_result", lambda *_a, **_k: "upstream_rate_limit")

    with pytest.raises(LauncherJobError, match="codex exit 1") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == CODEX_UNAVAILABLE


def test_run_review_job_classifies_quota_from_docker_logs(staged) -> None:
    """Docker-log quota text is not a billing failure without the proxy outcome."""
    _, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 1
    fake.logs = lambda container_id, tail=200: (  # type: ignore[method-assign]
        "Error: Quota exceeded. Check your plan and billing details.\nopr-review: codex exit 1"
    )

    with pytest.raises(LauncherJobError, match="codex exit 1") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == "CODEX_UNAVAILABLE"


def test_run_review_job_classifies_auth_from_logs(staged) -> None:
    """An auth phrase in container logs is not a credential failure without the proxy."""
    _, job_id, ref = staged
    fake = FakeDocker()
    fake.wait_code = 1
    fake.logs = lambda container_id, tail=200: (  # type: ignore[method-assign]
        "Error: 401 Unauthorized: Missing bearer or basic authentication\nopr-review: codex exit 1"
    )

    with pytest.raises(LauncherJobError, match="codex exit 1") as excinfo:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)  # type: ignore[arg-type]
    assert excinfo.value.code == "CODEX_UNAVAILABLE"


@pytest.mark.parametrize("outage_last", [False, True])
@pytest.mark.parametrize(
    ("terminal", "expected_result", "expected_code"),
    [
        ("stream disconnected before completion", "", "CODEX_UNAVAILABLE"),
        ("rate limit exceeded: upstream_rate_limit", "upstream_rate_limit", "CODEX_UNAVAILABLE"),
        (
            "stream disconnected before completion, request id: req_outage",
            "upstream_read_timeout",
            "CODEX_UPSTREAM_UNAVAILABLE",
        ),
        ("stream disconnected before completion, request id: req_throttle", "upstream_rate_limit", "CODEX_UNAVAILABLE"),
        ("stream disconnected before completion, request id: req_unknown", "", "CODEX_UNAVAILABLE"),
    ],
)
def test_launcher_matches_terminal_event_to_overlapping_proxy_failures(
    staged, monkeypatch, outage_last: bool, terminal: str, expected_result: str, expected_code: str
) -> None:
    from io import BytesIO

    from app.launcher import jobs

    _, job_id, ref = staged
    labels = ["upstream_read_timeout", "upstream_rate_limit"]
    ids = ["req_outage", "req_throttle"]
    if outage_last:
        labels.reverse()
        ids.reverse()
    outcome = {
        "result": "upstream_rate_limit",
        "attempts": dict(zip(("1", "2"), labels, strict=True)),
        "request_ids": dict(zip(("1", "2"), ids, strict=True)),
    }
    monkeypatch.setattr(jobs.urllib.request, "urlopen", lambda *_a, **_k: BytesIO(json.dumps(outcome).encode()))
    observed = jobs.read_proxy_job_result(
        job_id,
        "opr_job_test_token_ok",
        diagnostic=jobs.codex_provider_diagnostic(terminal),
        request_id=jobs.codex_terminal_request_id(terminal),
    )
    assert observed == expected_result
    fake = FakeDocker()
    fake.wait_code = 1
    event = {"type": "turn.failed", "error": {"message": terminal}}
    fake.codex_terminal_stdout = lambda _id: json.dumps(event).encode()
    fake.logs = lambda *_a, **_k: '{"type":"turn.failed","error":{"message":"quota exceeded"}}'
    with pytest.raises(LauncherJobError) as exc:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)
    assert exc.value.code == expected_code


def test_launcher_uses_proxy_outcome_when_terminal_logs_fail(staged, monkeypatch) -> None:
    import httpx
    from app.launcher.docker_api import DockerClient

    _, job_id, ref = staged
    log_reads = []

    def handle_logs(request):
        log_reads.append(request.url.params["stderr"])
        if len(log_reads) == 1:
            return httpx.Response(200, content=b"opr-review: Codex exited")
        raise httpx.ReadError("Docker log stream closed", request=request)

    monkeypatch.setattr("app.launcher.jobs.read_proxy_job_result", lambda *_a, **_k: "upstream_5xx")
    with httpx.Client(base_url="http://docker", transport=httpx.MockTransport(handle_logs)) as http:
        client = DockerClient(http)
        fake = FakeDocker()
        fake.wait_code = 1
        fake.logs = client.logs
        fake.codex_terminal_stdout = client.codex_terminal_stdout
        with pytest.raises(LauncherJobError) as exc:
            run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)
    assert log_reads == ["true", "false"]
    assert exc.value.code == "CODEX_UPSTREAM_UNAVAILABLE"


@pytest.mark.parametrize(
    ("terminal", "extra_attempt", "expected_code"),
    [
        ("quota exceeded", False, "CODEX_QUOTA"),
        ("quota exceeded", True, "CODEX_UNAVAILABLE"),
        ("stream disconnected before completion", False, "CODEX_UNAVAILABLE"),
        ("quota exceeded, request id: req_limit", False, "CODEX_UNAVAILABLE"),
    ],
)
def test_launcher_matches_unique_quota_diagnostic_before_sibling_limit(
    staged, monkeypatch, terminal: str, extra_attempt: bool, expected_code: str
) -> None:
    from io import BytesIO

    from app.launcher import jobs

    _, job_id, ref = staged
    attempts = {"1": "upstream_quota", "2": "concurrency_limit"}
    if extra_attempt:
        attempts["3"] = "upstream_quota"
    outcome = {
        "result": "concurrency_limit",
        "attempts": attempts,
        "request_ids": {"1": "req_quota", "2": "req_limit"},
    }
    monkeypatch.setattr(jobs.urllib.request, "urlopen", lambda *_a, **_k: BytesIO(json.dumps(outcome).encode()))
    fake = FakeDocker()
    fake.wait_code = 1
    event = {"type": "turn.failed", "error": {"message": terminal}}
    fake.codex_terminal_stdout = lambda _id: json.dumps(event).encode()
    with pytest.raises(LauncherJobError) as exc:
        run_review_job(job_id=job_id, checkout_ref=ref, proxy_token="opr_job_test_token_ok", client=fake)
    assert exc.value.code == expected_code


@pytest.mark.parametrize("client_error_last", [False, True])
@pytest.mark.parametrize("recorded_id", [True, False])
def test_terminal_client_rejection_does_not_match_a_sibling_timeout(client_error_last: bool, recorded_id: bool) -> None:
    from app.launcher.jobs import _select_proxy_result

    attempts = [
        ("1", "upstream_read_timeout"),
        ("2", "upstream_status"),
    ]
    if not client_error_last:
        attempts.reverse()
    ids = {"1": "req_timeout"}
    if recorded_id:
        ids["2"] = "req_client_error"
    assert _select_proxy_result("upstream_read_timeout", dict(attempts), ids, "", "req_client_error") == (
        "upstream_status" if recorded_id else ""
    )
    assert (
        _select_proxy_result("upstream_read_timeout", {"1": "upstream_read_timeout"}, ids, "outage", "req_client_error")
        == ""
    )

"""Opt-in real-model E2E: container backend + model-proxy happy path (M4 PR2).

The synthetic error test uses a local upstream and runs with
`OPR_SYNTHETIC_MODEL_E2E=1`. The happy-path test is skipped unless ``OPR_REAL_MODEL_E2E=1`` (and Docker is
available). Forced skip when a CI indicator is set, even with the flag. Only one
run per host (OS exclusive lock). Upstream key is read **only** from
``model-proxy.env`` (ambient ``OPENAI_API_KEY`` is ignored). The key value is
never printed on failure and is never placed on the docker argv.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import jsonschema
import pytest

docker = shutil.which("docker")
enabled = os.environ.get("OPR_REAL_MODEL_E2E", "").strip().lower() in {"1", "true", "yes"}

CI_SKIP_REASON = "real-model E2E is blocked when a CI indicator is set (even with OPR_REAL_MODEL_E2E=1)"
OPT_IN_SKIP_REASON = "Set OPR_REAL_MODEL_E2E=1 with Docker available (manual; not for CI)"

ROOT = Path(__file__).resolve().parents[1]
REVIEW_SCHEMA = ROOT / "schemas" / "review_output.json"
DEFAULT_MODEL = os.environ.get("OPR_REAL_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
HEAD_SHA = "deadbeefcafebabe0123456789abcdef01234567"
MODEL_PROXY_ENV_NAME = "model-proxy.env"

CI_INDICATOR_ENV_VARS = (
    "CI",
    "GITHUB_ACTIONS",
    "JENKINS_URL",
    "TF_BUILD",
    "TEAMCITY_VERSION",
    "GITLAB_CI",
    "BUILDKITE",
    "CIRCLECI",
)
E2E_LABEL = "opr.e2e"
E2E_LABEL_VALUE = "1"
# Happy-path job timeout (job.json / token issue / review POST).
E2E_JOB_TIMEOUT_SECONDS = 180
E2E_LOCK_PATH = Path(tempfile.gettempdir()) / "opr-real-model-e2e.lock"
E2E_LOCK_BUSY_MESSAGE = "another real-model E2E run is already active on this host"
_RM_CONTAINER_MAX_ATTEMPTS = 3
_RM_CONTAINER_BACKOFF_SECONDS = 1.0


def _env_truthy(value: str | None) -> bool:
    """Non-empty and not an explicit falsey token (ARB37-006)."""
    if value is None:
        return False
    v = value.strip().lower()
    if not v:
        return False
    return v not in {"0", "false", "no", "off"}


def is_ci_environment(environ: dict[str, str] | None = None) -> bool:
    """True when a standard CI indicator env var is set/truthy (ARB37-006)."""
    env = os.environ if environ is None else environ
    return any(_env_truthy(env.get(name)) for name in CI_INDICATOR_ENV_VARS)


def real_model_e2e_skip_reason(
    *,
    environ: dict[str, str] | None = None,
    docker_bin: str | None = None,
) -> str | None:
    """Return skip reason, or None when the opt-in path may run (ARB37-006)."""
    env = os.environ if environ is None else environ
    if is_ci_environment(env):
        return CI_SKIP_REASON
    flag = (env.get("OPR_REAL_MODEL_E2E") or "").strip().lower() in {"1", "true", "yes"}
    docker_ok = docker if docker_bin is None else docker_bin
    if not flag or not docker_ok:
        return OPT_IN_SKIP_REASON
    return None


def _run(
    args: list[str],
    *,
    check: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=check, capture_output=True, text=True, env=env)


def _rm_sleep(seconds: float) -> None:
    """Sleep helper for rm backoff (patchable in tests; ARB37-008)."""
    time.sleep(seconds)


def _rm_container_idempotent(name: str) -> str | None:
    """``docker rm -f`` with short retries; confirmed missing is OK (ARB37-008).

    Up to ``_RM_CONTAINER_MAX_ATTEMPTS`` attempts with fixed ``_RM_CONTAINER_BACKOFF_SECONDS``
    between unexpected failures. Returns ``None`` on removal or confirmed missing;
    otherwise a ``container:<name>`` label for teardown failure reporting.
    """
    if not docker or not name:
        return None
    for attempt in range(1, _RM_CONTAINER_MAX_ATTEMPTS + 1):
        result = _run([docker, "rm", "-f", name])
        if result.returncode == 0:
            return None
        err = f"{result.stderr or ''}{result.stdout or ''}".lower()
        if "no such container" in err:
            return None
        if attempt < _RM_CONTAINER_MAX_ATTEMPTS:
            _rm_sleep(_RM_CONTAINER_BACKOFF_SECONDS)
    return f"container:{name}"


def validate_review_output(output: object) -> None:
    """Validate parsed review JSON against ``schemas/review_output.json`` (ARB37-007)."""
    schema = json.loads(REVIEW_SCHEMA.read_text(encoding="utf-8"))
    jsonschema.validate(instance=output, schema=schema)


class RealModelE2EHostLock:
    """OS-level exclusive lock: one real-model E2E per host (ARB37-010).

    Uses ``fcntl.flock`` on POSIX and ``msvcrt.locking`` on Windows. The OS
    releases the lock when the process dies, so no stale-lock handling.
    """

    def __init__(self, fh: object) -> None:
        self._fh = fh
        self._released = False

    @classmethod
    def acquire(cls, path: Path | None = None) -> RealModelE2EHostLock:
        lock_path = path if path is not None else E2E_LOCK_PATH
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                if fh.read(1) != b"\0":
                    fh.seek(0)
                    fh.truncate(0)
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise RuntimeError(E2E_LOCK_BUSY_MESSAGE) from None
        return cls(fh)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()


def reap_all_e2e_containers() -> list[str]:
    """Remove every container labeled ``opr.e2e=1`` (ARB37-010 / ARB37-011).

    Call only while holding ``RealModelE2EHostLock``. Never touches containers
    without that label. Uses ``_rm_container_idempotent`` (short retries).
    Listing or removal failures raise before the fixture creates anything;
    messages name container ids only (never docker command output).
    """
    if not docker:
        return []
    listed = _run([docker, "ps", "-aq", "--filter", f"label={E2E_LABEL}={E2E_LABEL_VALUE}"])
    if listed.returncode != 0:
        raise RuntimeError("real-model E2E reaper: failed to list opr.e2e containers")
    removed: list[str] = []
    failures: list[str] = []
    for cid in [c.strip() for c in listed.stdout.splitlines() if c.strip()]:
        fail = _rm_container_idempotent(cid)
        if fail is None:
            removed.append(cid)
        else:
            failures.append(cid)
    if failures:
        raise RuntimeError("real-model E2E reaper: failed to remove containers: " + ", ".join(failures))
    return removed


def prepare_real_model_e2e_host(path: Path | None = None) -> RealModelE2EHostLock:
    """Acquire the host lock, then reap all ``opr.e2e`` leftovers (ARB37-010/011).

    If reaping fails, the lock is released and the error propagates so the
    fixture does not create new resources.
    """
    lock = RealModelE2EHostLock.acquire(path=path)
    try:
        reap_all_e2e_containers()
    except BaseException:
        lock.release()
        raise
    return lock


def load_upstream_key_from_model_proxy_env(env_file: Path) -> str:
    """Return OPENAI_API_KEY from model-proxy.env only (never from os.environ)."""
    if not env_file.is_file():
        return ""
    for line in env_file.read_text(encoding="utf-8").splitlines():
        trim = line.strip()
        if not trim or trim.startswith("#") or "=" not in trim:
            continue
        name, _, val = trim.partition("=")
        if name.strip() == "OPENAI_API_KEY":
            key = val.strip().strip('"').strip("'")
            if key:
                return key
    return ""


def docker_env_passing_openai_key(base_env: dict[str, str] | None, key: str) -> dict[str, str]:
    """Env for docker CLI so ``-e OPENAI_API_KEY`` (no =value) picks up the key.

    The key must not appear in argv; callers pass ``-e OPENAI_API_KEY`` only.
    """
    env = dict(base_env if base_env is not None else os.environ)
    env["OPENAI_API_KEY"] = key
    return env


def review_job_id_filters(job_id: str) -> list[str]:
    """Docker filter args scoped to one job (ARB37-001)."""
    jid = (job_id or "").strip()
    if not jid:
        raise ValueError("job_id required for review container filter")
    return ["--filter", f"label=opr.job_id={jid}"]


@dataclass
class ResourceTracker:
    """Track docker resources created by the fixture for reverse-order cleanup."""

    containers: list[str] = field(default_factory=list)
    networks: list[str] = field(default_factory=list)
    volumes: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    review_job_ids: list[str] = field(default_factory=list)

    def cleanup(self) -> None:
        """Attempt every removal; then fail listing resources that did not go away (ARB37-008).

        Confirmed-missing containers are success. No retries — loud failure is enough.
        """
        if not docker:
            return
        failures: list[str] = []
        # Review containers for jobs this fixture/test owns (scoped; not global opr.review).
        for job_id in reversed(self.review_job_ids):
            listed = _run([docker, "ps", "-aq", *review_job_id_filters(job_id)])
            if listed.returncode != 0:
                failures.append(f"review_ps:job_id={job_id}")
            for cid in [c.strip() for c in listed.stdout.splitlines() if c.strip()]:
                label = _rm_container_idempotent(cid)
                if label:
                    failures.append(label)
        for name in reversed(self.containers):
            label = _rm_container_idempotent(name)
            if label:
                failures.append(label)
        for name in reversed(self.networks):
            result = _run([docker, "network", "rm", name])
            if result.returncode != 0:
                failures.append(f"network:{name}")
        for name in reversed(self.volumes):
            result = _run([docker, "volume", "rm", name])
            if result.returncode != 0:
                failures.append(f"volume:{name}")
        for name in reversed(self.images):
            result = _run([docker, "rmi", "-f", name])
            if result.returncode != 0:
                failures.append(f"image:{name}")
        if failures:
            raise RuntimeError("real-model E2E cleanup failed for: " + ", ".join(failures))


def _assert_secret_absent(blob: str, secret: str, *, where: str) -> None:
    if secret and secret in blob:
        pytest.fail(f"upstream key value leaked into {where} (value not shown)")


def _is_upstream_shaped(value: str) -> bool:
    v = value.strip()
    if v.startswith("OPENAI_API_KEY="):
        rest = v.split("=", 1)[1]
        return rest.startswith("sk-") or rest.startswith("sk_proj")
    return v.startswith("sk-") or v.startswith("sk_proj")


def _published_port(container: str, container_port: int) -> int:
    out = _run([docker, "port", container, str(container_port)])
    assert out.returncode == 0, out.stderr[-300:]
    line = (out.stdout or "").strip().splitlines()[0]
    host_port = line.rsplit(":", 1)[-1].strip()
    return int(host_port)


@pytest.fixture(scope="module")
def upstream_key() -> str:
    key = load_upstream_key_from_model_proxy_env(ROOT / MODEL_PROXY_ENV_NAME)
    if not key:
        pytest.fail(
            f"OPR_REAL_MODEL_E2E is set but no upstream key in {MODEL_PROXY_ENV_NAME}. "
            "Put OPENAI_API_KEY there (never commit that file; ambient OPENAI_API_KEY is ignored)."
        )
    if len(key) < 16:
        pytest.fail("upstream key in model-proxy.env looks too short (value not shown)")
    return key


_SYNTHETIC_BYTE_CAP = 1_000_000
_SYNTHETIC_UPSTREAM = """
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        payload = self.rfile.read(int(self.headers["Content-Length"]))
        if b"Synthetic retryable upstream" in payload:
            code = b"server_error"
        elif b"Synthetic throttling" in payload:
            code = b"rate_limit_exceeded"
        else:
            code = b"insufficient_quota"
        event = (
            b'event: response.failed\\n'
            b'data: {"type":"response.failed","response":{"id":"resp_fixture",'
            b'"status":"failed","error":{"code":"' + code + b'","message":"Synthetic provider failure"}}}\\n\\n'
        )
        if b"Synthetic quota at byte cap" in payload:
            if b"Synthetic quota at byte cap (standalone)" in payload:
                event = b'event: error\\ndata: {"code":"insufficient_quota"}\\n\\n'
            elif b"Synthetic quota at byte cap (minimal)" in payload:
                event = b'event:error\\ndata:{"error":"upstream_quota"}\\n\\n'
            else:
                event = (
                    b'event: response.failed\\n'
                    b'data: {"type":"response.failed","response":{"status":"failed",'
                    b'"error":{"code":"insufficient_quota"}}}\\n\\n'
                )
            padding = int(sys.argv[1]) - len(payload) - len(event) - 3
            assert padding >= 0
            event = b":" + b" " * padding + b"\\n\\n" + event
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(event)))
        self.end_headers()
        self.wfile.write(event)

HTTPServer(("0.0.0.0", 8082), Handler).serve_forever()
"""


@pytest.fixture(scope="module")
def real_model_stack(request: pytest.FixtureRequest):
    synthetic = getattr(request, "param", None) == "synthetic"
    if synthetic:
        if not _env_truthy(os.environ.get("OPR_SYNTHETIC_MODEL_E2E")):
            pytest.skip("Set OPR_SYNTHETIC_MODEL_E2E=1 to run with Docker and a local provider")
        if docker is None:
            pytest.fail("Docker is required for the synthetic provider test")
        upstream_key = "synthetic-key-never-sent-externally"
    else:
        reason = real_model_e2e_skip_reason()
        if reason:
            pytest.skip(reason)
        upstream_key = request.getfixturevalue("upstream_key")

    # ARB37-010: one run per host; reap all opr.e2e leftovers only after lock.
    host_lock = prepare_real_model_e2e_host()

    suffix = uuid.uuid4().hex[:8]
    volume = f"opr_e2e_real_co_{suffix}"
    net_review = f"opr_e2e_real_review_{suffix}"
    net_proxy = f"opr_e2e_real_proxy_{suffix}"
    net_management = f"opr_e2e_real_management_{suffix}"
    upstream_name = f"opr-upstream-e2e-{suffix}"
    proxy_name = f"opr-proxy-e2e-{suffix}"
    launcher_name = f"opr-launcher-e2e-{suffix}"
    review_image = f"opr-review:e2e-real-{suffix}"
    launcher_image = f"opr-launcher:e2e-real-{suffix}"
    proxy_image = f"opr-model-proxy:e2e-real-{suffix}"
    issuer = f"e2e-issuer-token-{suffix}-ok"
    launcher_token = f"e2e-launcher-token-{suffix}-ok!!"
    tracker = ResourceTracker()

    try:
        created = _run([docker, "volume", "create", volume])
        assert created.returncode == 0, created.stderr[-300:]
        tracker.volumes.append(volume)

        created = _run([docker, "network", "create", "--internal", net_review])
        assert created.returncode == 0, created.stderr[-300:]
        tracker.networks.append(net_review)

        # Docker doesn't publish host ports from an internal-only network.
        # Attach the launcher/proxy separately for host test requests.
        created = _run([docker, "network", "create", net_management])
        assert created.returncode == 0, created.stderr[-300:]
        tracker.networks.append(net_management)

        proxy_network = [docker, "network", "create"]
        if synthetic:
            proxy_network.append("--internal")
        created = _run([*proxy_network, net_proxy])
        assert created.returncode == 0, created.stderr[-300:]
        tracker.networks.append(net_proxy)

        built_review = _run([docker, "build", "-f", str(ROOT / "Dockerfile.review"), "-t", review_image, str(ROOT)])
        assert built_review.returncode == 0, built_review.stderr[-800:]
        tracker.images.append(review_image)

        built_launcher = _run(
            [docker, "build", "-f", str(ROOT / "Dockerfile.launcher"), "-t", launcher_image, str(ROOT)]
        )
        assert built_launcher.returncode == 0, built_launcher.stderr[-800:]
        tracker.images.append(launcher_image)

        built_proxy = _run(
            [
                docker,
                "build",
                "-f",
                str(ROOT / "Dockerfile.model-proxy"),
                "-t",
                proxy_image,
                str(ROOT),
            ]
        )
        assert built_proxy.returncode == 0, built_proxy.stderr[-800:]
        tracker.images.append(proxy_image)

        if synthetic:
            tracker.containers.append(upstream_name)
            stub = _run(
                [
                    docker,
                    "run",
                    "-d",
                    "--name",
                    upstream_name,
                    "--network",
                    net_proxy,
                    "--label",
                    f"{E2E_LABEL}={E2E_LABEL_VALUE}",
                    "python:3.12-slim",
                    "python",
                    "-u",
                    "-c",
                    _SYNTHETIC_UPSTREAM,
                    str(_SYNTHETIC_BYTE_CAP),
                ]
            )
            assert stub.returncode == 0, stub.stderr[-500:]

        # ARB37-002: -e OPENAI_API_KEY without =value; key only in subprocess env.
        proxy_cli_env = docker_env_passing_openai_key(os.environ, upstream_key)
        proxy_argv = [
            docker,
            "run",
            "-d",
            "--name",
            proxy_name,
            "--network",
            net_management,
            "-e",
            f"PROXY_ISSUER_TOKEN={issuer}",
            "-e",
            "OPENAI_API_KEY",
            "-e",
            "PROXY_PROVIDER=openai",
            "-e",
            f"PROXY_UPSTREAM_HOST={upstream_name + ':8082' if synthetic else 'api.openai.com'}",
            "-e",
            f"PROXY_UPSTREAM_SCHEME={'http' if synthetic else 'https'}",
            "-p",
            "127.0.0.1::8081",
            "--label",
            f"{E2E_LABEL}={E2E_LABEL_VALUE}",
        ]
        if synthetic:
            proxy_argv.extend(["-e", f"PROXY_MAX_BYTES_PER_JOB={_SYNTHETIC_BYTE_CAP}"])
        proxy_argv.append(proxy_image)
        assert upstream_key not in " ".join(proxy_argv)
        # ARB37-003: register deterministic name before run so cleanup works if create fails mid-flight.
        tracker.containers.append(proxy_name)
        proxy_run = _run(proxy_argv, env=proxy_cli_env)
        assert proxy_run.returncode == 0, proxy_run.stderr[-500:]

        connect = _run([docker, "network", "connect", net_proxy, proxy_name])
        assert connect.returncode == 0, connect.stderr[-300:]

        # ARB37-003: register deterministic name before run so cleanup works if create fails mid-flight.
        tracker.containers.append(launcher_name)
        launcher_run = _run(
            [
                docker,
                "run",
                "-d",
                "--name",
                launcher_name,
                "--network",
                net_management,
                "-e",
                f"LAUNCHER_TOKEN={launcher_token}",
                "-e",
                "OPR_CHECKOUT_BASE=/var/opr/checkouts",
                "-e",
                f"OPR_CHECKOUT_VOLUME={volume}",
                "-e",
                f"OPR_REVIEW_IMAGE={review_image}",
                "-e",
                f"OPR_REVIEW_NETWORK={net_review}",
                "-e",
                f"OPR_MODEL_PROXY_BASE_URL=http://{proxy_name}:8081/v1",
                "-e",
                "DOCKER_HOST=unix:///var/run/docker.sock",
                "-v",
                "/var/run/docker.sock:/var/run/docker.sock",
                "-v",
                f"{volume}:/var/opr/checkouts",
                "-p",
                "127.0.0.1::8080",
                "--label",
                f"{E2E_LABEL}={E2E_LABEL_VALUE}",
                launcher_image,
            ]
        )
        assert launcher_run.returncode == 0, launcher_run.stderr[-500:]

        for container in (proxy_name, launcher_name):
            connect = _run([docker, "network", "connect", net_review, container])
            assert connect.returncode == 0, connect.stderr[-300:]

        proxy_port = _published_port(proxy_name, 8081)
        launcher_port = _published_port(launcher_name, 8080)
        proxy_url = f"http://127.0.0.1:{proxy_port}"
        launcher_url = f"http://127.0.0.1:{launcher_port}"

        deadline = time.time() + 90
        proxy_ok = launcher_ok = False
        while time.time() < deadline:
            try:
                if not proxy_ok and httpx.get(f"{proxy_url}/healthz", timeout=2.0).status_code == 200:
                    proxy_ok = True
                if not launcher_ok and httpx.get(f"{launcher_url}/healthz", timeout=2.0).status_code == 200:
                    launcher_ok = True
                if proxy_ok and launcher_ok:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        if not (proxy_ok and launcher_ok):
            plogs = _run([docker, "logs", proxy_name]).stdout + _run([docker, "logs", proxy_name]).stderr
            llogs = _run([docker, "logs", launcher_name]).stdout + _run([docker, "logs", launcher_name]).stderr
            _assert_secret_absent(plogs + llogs, upstream_key, where="startup logs")
            pytest.fail("proxy/launcher did not become healthy (logs checked without printing secrets)")

        yield {
            "volume": volume,
            "net_review": net_review,
            "net_proxy": net_proxy,
            "proxy_name": proxy_name,
            "launcher_name": launcher_name,
            "issuer": issuer,
            "launcher_token": launcher_token,
            "launcher_url": launcher_url,
            "proxy_url": proxy_url,
            "review_image": review_image,
            "upstream_key": upstream_key,
            "upstream_name": upstream_name,
            "tracker": tracker,
        }
    finally:
        try:
            tracker.cleanup()
        finally:
            host_lock.release()


def _stage_fixture(volume: str, job_id: str, *, retryable: bool = False, quota_at_cap: str = "") -> None:
    prompt = (
        f"Return ONLY JSON matching the schema. reviewed_head_sha must be {HEAD_SHA}. "
        "previous_reviewed_head_sha must be null. findings must be []. previous_findings must be []. "
        "task_alignment: issue_key E2E-1, status satisfied, unmet_acceptance_criteria []. "
        "coverage: files_total 1, files_reviewed 1, truncated false, skipped_paths []. "
        "summary: e2e real-model ok. Briefly note /checkout/math_util.py."
    )
    if retryable:
        prompt = "Synthetic retryable upstream. " + prompt
    elif quota_at_cap:
        prompt = f"Synthetic quota at byte cap ({quota_at_cap}). " + prompt
    job = {
        "model": DEFAULT_MODEL,
        "timeout_seconds": E2E_JOB_TIMEOUT_SECONDS,
        "reasoning_effort": "low",
        "sandbox": "read-only",
        "approval_policy": "never",
        "allow_unsandboxed": False,
    }
    with tempfile.TemporaryDirectory() as td:
        stage = Path(td)
        init = _run(["git", "init", "--quiet", str(stage)])
        assert init.returncode == 0, init.stderr[-500:]
        (stage / "math_util.py").write_text(
            "def add(a, b):\n    return a - b  # intentional off-by-sign for e2e\n",
            encoding="utf-8",
            newline="\n",
        )
        (stage / "prompt.txt").write_text(prompt + "\n", encoding="utf-8", newline="\n")
        (stage / "schema.json").write_text(REVIEW_SCHEMA.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        (stage / "job.json").write_text(json.dumps(job), encoding="utf-8", newline="\n")
        helper = _run(
            [
                docker,
                "run",
                "--rm",
                "-v",
                f"{volume}:/var/opr/checkouts",
                "-v",
                f"{stage}:/stage:ro",
                "busybox:1.36",
                "sh",
                "-c",
                (
                    f"mkdir -p /var/opr/checkouts/{job_id}/repo "
                    f"/var/opr/checkouts/{job_id}/.opr-work && "
                    f"cp -r /stage/.git /stage/math_util.py /var/opr/checkouts/{job_id}/repo/ && "
                    f"cp /stage/prompt.txt /stage/schema.json /stage/job.json "
                    f"/var/opr/checkouts/{job_id}/"
                ),
            ]
        )
    assert helper.returncode == 0, helper.stderr[-500:]


def _poll_review_env(job_id: str, stop: threading.Event, sink: dict) -> None:
    """Watch for this job's review container Env (scoped by opr.job_id)."""
    filters = review_job_id_filters(job_id)
    while not stop.is_set():
        ps = _run([docker, "ps", "-aq", *filters])
        cids = [c.strip() for c in ps.stdout.splitlines() if c.strip()]
        for cid in cids:
            inspected = _run([docker, "inspect", cid, "--format", "{{json .Config.Env}}"])
            if inspected.returncode != 0:
                continue
            try:
                env_list = json.loads(inspected.stdout.strip() or "[]")
            except json.JSONDecodeError:
                continue
            if not isinstance(env_list, list):
                continue
            sink["env"] = [str(x) for x in env_list]
            sink["cid"] = cid
            cfg = _run([docker, "inspect", cid, "--format", "{{json .Config}}"])
            if cfg.returncode == 0:
                sink["config_json"] = cfg.stdout
            return
        time.sleep(0.2)


@pytest.mark.asyncio
@pytest.mark.skipif(is_ci_environment(), reason=CI_SKIP_REASON)
@pytest.mark.skipif(
    not enabled or not docker,
    reason=OPT_IN_SKIP_REASON,
)
async def test_real_model_review_via_proxy_happy_path(real_model_stack) -> None:
    """Review through launcher + model-proxy completes; no upstream key in review env/logs."""
    stack = real_model_stack
    upstream_key = stack["upstream_key"]
    tracker: ResourceTracker = stack["tracker"]
    job_id = uuid.uuid4().hex
    tracker.review_job_ids.append(job_id)
    _stage_fixture(stack["volume"], job_id)

    async with httpx.AsyncClient(timeout=30.0) as client:
        issued = await client.post(
            f"{stack['proxy_url']}/internal/jobs/{job_id}/token",
            headers={"Authorization": f"Bearer {stack['issuer']}"},
            json={"timeout_seconds": E2E_JOB_TIMEOUT_SECONDS, "owner_id": ""},
        )
    assert issued.status_code == 200, "token issue failed (response body omitted)"
    token_payload = issued.json()
    proxy_token = str(token_payload.get("token") or "")
    assert proxy_token.startswith("opr_job_"), "expected opr_job_ proxy token (value not shown)"
    _assert_secret_absent(proxy_token, upstream_key, where="issued proxy token")

    sink: dict = {}
    stop = threading.Event()
    watcher = threading.Thread(target=_poll_review_env, args=(job_id, stop, sink), daemon=True)
    watcher.start()
    try:
        headers = {
            "Authorization": f"Bearer {stack['launcher_token']}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=240.0) as client:
            response = await client.post(
                f"{stack['launcher_url']}/v1/reviews",
                headers=headers,
                json={
                    "job_id": job_id,
                    "checkout_ref": f"{job_id}/repo",
                    "proxy_token": proxy_token,
                },
            )
    finally:
        stop.set()
        watcher.join(timeout=5)

    assert response.status_code == 200, "launcher review HTTP failed (body omitted to avoid leaks)"
    data = response.json()
    assert data.get("status") == "ok", f"review status={data.get('status')!r} code={data.get('code')!r}"
    output_raw = data.get("output") or ""
    _assert_secret_absent(output_raw, upstream_key, where="review output")
    output = json.loads(output_raw)
    validate_review_output(output)
    assert output.get("reviewed_head_sha") == HEAD_SHA

    env_list = sink.get("env") or []
    assert env_list, "did not observe review container env (container finished too fast?)"
    joined = "\n".join(env_list)
    _assert_secret_absent(joined, upstream_key, where="review container env")
    codex_vals = [e.split("=", 1)[1] for e in env_list if e.startswith("CODEX_API_KEY=")]
    assert codex_vals, "CODEX_API_KEY missing from review container env"
    assert codex_vals[0].startswith("opr_job_"), "CODEX_API_KEY must be an opr_job_ token"
    assert not any(e.startswith("OPENAI_API_KEY=") for e in env_list)
    assert not any(_is_upstream_shaped(e) for e in env_list)

    config_json = sink.get("config_json") or ""
    _assert_secret_absent(config_json, upstream_key, where="launch Config JSON")
    assert "OPENAI_API_KEY=" not in config_json

    for name, where in (
        (stack["proxy_name"], "model-proxy logs"),
        (stack["launcher_name"], "launcher logs"),
    ):
        logs = _run([docker, "logs", name]).stdout + _run([docker, "logs", name]).stderr
        _assert_secret_absent(logs, upstream_key, where=where)

    metrics = httpx.get(f"{stack['proxy_url']}/metrics", timeout=10.0)
    assert metrics.status_code == 200
    _assert_secret_absent(metrics.text, upstream_key, where="model-proxy /metrics")


@pytest.mark.parametrize("real_model_stack", ["synthetic"], indirect=True)
@pytest.mark.parametrize(
    ("retryable", "quota_at_cap", "expected_code"),
    [
        (False, "", "CODEX_QUOTA"),
        (True, "", "CODEX_UPSTREAM_UNAVAILABLE"),
        (False, "typed", "CODEX_QUOTA"),
        (False, "standalone", "CODEX_QUOTA"),
        (False, "minimal", "CODEX_QUOTA"),
    ],
)
def test_pinned_codex_reports_sse_errors_via_launcher(
    real_model_stack, retryable: bool, quota_at_cap: str, expected_code: str
) -> None:
    stack = real_model_stack
    job_id = uuid.uuid4().hex
    stack["tracker"].review_job_ids.append(job_id)
    _stage_fixture(stack["volume"], job_id, retryable=retryable, quota_at_cap=quota_at_cap)
    request_log = '"POST /v1/responses HTTP/1.1" 200'
    issued = httpx.post(
        f"{stack['proxy_url']}/internal/jobs/{job_id}/token",
        headers={"Authorization": f"Bearer {stack['issuer']}"},
        json={"timeout_seconds": E2E_JOB_TIMEOUT_SECONDS},
        timeout=30,
    )
    assert issued.status_code == 200
    token = issued.json()["token"]
    # Keep competing outcomes on the same bearer. The launcher must use
    # Codex's terminal event even if the proxy aggregate favors a rejection.
    if not quota_at_cap:
        seed = "Synthetic throttling" if retryable else "Synthetic retryable upstream"
        seeded = httpx.post(
            f"{stack['proxy_url']}/v1/responses",
            headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"},
            json={"model": DEFAULT_MODEL, "input": seed, "stream": True},
            timeout=30,
        )
        assert seeded.status_code == 200
        assert ("upstream_rate_limit" if retryable else "upstream_5xx") in seeded.text
    before = _run([docker, "logs", stack["upstream_name"]])
    assert before.returncode == 0
    response = httpx.post(
        f"{stack['launcher_url']}/v1/reviews",
        headers={"Authorization": f"Bearer {stack['launcher_token']}"},
        json={"job_id": job_id, "checkout_ref": f"{job_id}/repo", "proxy_token": token},
        timeout=240,
    )
    assert response.status_code == 502, response.text
    assert response.json()["detail"]["code"] == expected_code, response.json()
    logs = _run([docker, "logs", stack["upstream_name"]])
    assert logs.returncode == 0
    attempts = logs.stderr.count(request_log) - before.stderr.count(request_log)
    if retryable:
        assert attempts > 1
    else:
        assert attempts == 1
    if quota_at_cap:
        outcome = httpx.get(
            f"{stack['proxy_url']}/internal/jobs/{job_id}/outcome?include_attempts=true",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        assert outcome.status_code == 200
        payload = outcome.json()
        assert list(payload["attempts"].values()) == ["upstream_quota"]
        assert bool(payload.get("quota_stop_request_id")) == (quota_at_cap in {"standalone", "minimal"})

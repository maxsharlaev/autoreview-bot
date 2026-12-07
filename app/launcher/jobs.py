"""Run one review container from the hard-coded spec."""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from app.launcher.codex_config import model_proxy_base_url
from app.launcher.docker_api import DockerApiError, DockerClient, DockerDeadlineExceeded
from app.launcher.job_lifecycle import lifecycle
from app.launcher.paths import CheckoutPathError, job_work_dir, resolve_checkout, validate_job_id
from app.launcher.spec import (
    assert_safe_host_config,
    build_container_config,
    build_host_config,
    checkout_volume_name,
    container_name,
)
from app.launcher.timeouts import (
    CONTAINER_WAIT_GRACE_SECONDS,
    launcher_cancel_deadline_seconds,
    launcher_cancel_wait_seconds,
    max_review_timeout_seconds,
    validate_checkout_orphan_ttl,
)
from app.model_proxy.tokens import (
    LOCAL_FAILURE_RESULTS,
    load_attempt_request_ids,
    load_attempt_results,
    read_job_snapshot,
    valid_proxy_request_id,
)
from app.services.codex_runner import codex_provider_diagnostic, codex_terminal_message, codex_terminal_request_id
from app.services.constants import CODEX_AUTH, CODEX_QUOTA, CODEX_UNAVAILABLE, CODEX_UPSTREAM_UNAVAILABLE

_RUN_ID_RE = re.compile(r"\A[0-9a-fA-F-]{1,36}\Z")


def safe_review_run_id(value: str | None) -> str:
    """Keep a UUID-shaped id for logs. Anything else is dropped, not rejected."""
    text = (value or "").strip()
    return text if _RUN_ID_RE.fullmatch(text) else ""


logger = logging.getLogger(__name__)

_PROXY_UPSTREAM_RESULTS = frozenset(
    {
        "upstream_5xx",
        "upstream_timeout",
        "upstream_connect_timeout",
        "upstream_read_timeout",
        "upstream_write_timeout",
        "upstream_dns",
        "upstream_tls",
        "upstream_connect",
        "upstream_reset",
        "upstream_protocol",
        "upstream_error",
        "upstream_pool_timeout",
        "idle_timeout",
        "stream_disconnect",
    }
)


def read_proxy_job_result(
    job_id: str, proxy_token: str, *, timeout_s: float = 1.0, diagnostic: str = "", request_id: str = ""
) -> str:
    """Get a recorded outcome consistent with the terminal Codex diagnostic."""
    base = model_proxy_base_url()
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    url = f"{base}/internal/jobs/{job_id}/outcome?include_attempts=true"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {proxy_token}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            # A proxy that dies after the headers leaves a short body. That is a
            # missing lookup, not a new launcher failure (AR51-072).
            payload = json.loads(resp.read(65536).decode("utf-8", "replace"))
    except (
        urllib.error.URLError,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
        ValueError,
        http.client.HTTPException,
    ):
        # The proxy process is down. The outcome file is written by that
        # process and is not the review log (AR51-001).
        return _read_persisted_job_result(job_id, proxy_token, diagnostic=diagnostic, request_id=request_id)
    if not isinstance(payload, dict):
        return ""
    return _select_proxy_result(
        payload.get("result"),
        payload.get("attempts"),
        payload.get("request_ids"),
        diagnostic,
        request_id,
        quota_stop_request_id=payload.get("quota_stop_request_id"),
    )


def _select_proxy_result(
    result: object,
    history: object,
    request_ids: object,
    diagnostic: str,
    request_id: str,
    *,
    quota_stop_request_id: object = None,
) -> str:
    fallback = result if isinstance(result, str) else ""
    attempts = load_attempt_results(history)
    observed_ids = load_attempt_request_ids(request_ids, attempts)
    if request_id:
        if valid_proxy_request_id(quota_stop_request_id) and request_id == quota_stop_request_id:
            return "upstream_quota"
        matched = [attempts[key] for key, observed_id in observed_ids.items() if request_id == observed_id]
        return matched[0] if len(matched) == 1 else ""

    def family(label: str) -> str:
        return "outage" if label in _PROXY_UPSTREAM_RESULTS else label

    if diagnostic and diagnostic != "disconnect":
        matched = [
            label for label in attempts.values() if label not in LOCAL_FAILURE_RESULTS and family(label) == diagnostic
        ]
        # A sibling's local rejection can be displaced only by a unique
        # provider attempt. Ordinary provider retries can repeat the same failure.
        if matched and (len(matched) == 1 or fallback not in LOCAL_FAILURE_RESULTS):
            return matched[-1]
    if fallback in LOCAL_FAILURE_RESULTS:
        return fallback
    # A disconnect without a request id is inconclusive when attempts disagree.
    if len({family(label) for label in attempts.values()}) > 1:
        return ""
    return fallback


def _read_persisted_job_result(job_id: str, proxy_token: str, *, diagnostic: str = "", request_id: str = "") -> str:
    """Outcome row for this bearer, or ``""`` when the file is missing or stale."""
    path = os.environ.get("PROXY_JOB_STATE_PATH", "").strip()
    token = (proxy_token or "").strip()
    if not path or not token.startswith("opr_job_"):
        return ""
    try:
        data = json.loads(read_job_snapshot(Path(path)))
    except (OSError, json.JSONDecodeError, UnicodeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    from app.model_proxy.tokens import TokenStore

    item = data.get(TokenStore.hash_token(token))
    if not isinstance(item, dict) or str(item.get("job_id") or "") != job_id:
        return ""
    try:
        if float(item.get("expires_at") or 0) <= time.time():
            return ""
    except (TypeError, ValueError):
        return ""
    return _select_proxy_result(
        item.get("last_result"),
        item.get("recent_failures"),
        item.get("request_ids"),
        diagnostic,
        request_id,
        quota_stop_request_id=item.get("quota_stop_request_id"),
    )


def apply_proxy_job_result(classified: str, proxy_result: str) -> str:
    """Prefer the proxy's own result over a session log that dropped the marker.

    Quota, authentication, and rate-limit outcomes win even when Codex only
    logged a disconnect (AR51-064 / AR51-055). A quota or auth phrase in the
    merged log does not override an authenticated throttle or outage, and does
    not become a billing or credential failure on its own (security).
    """
    if proxy_result == "upstream_quota":
        return CODEX_QUOTA
    if proxy_result == "upstream_auth":
        return CODEX_AUTH
    if proxy_result in LOCAL_FAILURE_RESULTS:
        # Authenticated metadata. A 502/503 line in the merged log is the same
        # untrusted text as the classification and must not restore an outage.
        # persist_failed is a local state-volume error, not a provider outage.
        return CODEX_UNAVAILABLE
    if proxy_result == "upstream_rate_limit":
        return CODEX_UNAVAILABLE
    if proxy_result in _PROXY_UPSTREAM_RESULTS:
        return CODEX_UPSTREAM_UNAVAILABLE
    # Quota and auth phrases in the merged log are reviewed content. They count
    # only when the proxy recorded them above (security / log integrity).
    if classified in (CODEX_QUOTA, CODEX_AUTH, CODEX_UPSTREAM_UNAVAILABLE):
        return CODEX_UNAVAILABLE
    return classified


class LauncherJobError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def checkout_base() -> Path:
    raw = os.environ.get("OPR_CHECKOUT_BASE", "/var/opr/checkouts").strip()
    return Path(raw)


def stage_paths(job_id: str, checkout_ref: str) -> tuple[Path, Path, Path, Path, Path]:
    """Resolve checkout + expected staged prompt/schema/work/out under the base."""
    jid = validate_job_id(job_id)
    base = checkout_base()
    checkout = resolve_checkout(base, checkout_ref)
    # Prompt/schema are staged by the worker next to the checkout under the job dir.
    # Preferred layout: {base}/{job_id}/repo  + {base}/{job_id}/prompt.txt + schema.json
    job_dir = checkout.parent if checkout.name == "repo" else checkout
    prompt = job_dir / "prompt.txt"
    schema = job_dir / "schema.json"
    if not prompt.is_file():
        # Fallback: files written inside the checkout by older staging.
        prompt = checkout / ".open-pr-review-prompt.txt"
    if not schema.is_file():
        schema = checkout / ".open-pr-review-schema.json"
    if not prompt.is_file() or not schema.is_file():
        raise LauncherJobError("CODEX_SANDBOX", "staged prompt/schema missing for job")
    work = job_work_dir(base, jid)
    work.mkdir(parents=True, exist_ok=True)
    # Review containers run as uid 1000; volume dirs created here are root-owned.
    try:
        os.chmod(work, 0o777)
    except OSError:
        pass
    out_file = work / "out.json"
    if out_file.exists():
        out_file.unlink()
    return checkout, prompt, schema, work, out_file


def read_job_meta(job_dir: Path) -> dict:
    import json

    meta_path = job_dir / "job.json"
    if not meta_path.is_file():
        return {}
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _volume_subpath(base: Path, path: Path) -> str:
    """Return a POSIX-relative subpath of ``path`` under ``base`` for VolumeOptions.Subpath."""
    rel = path.resolve().relative_to(base.resolve())
    text = rel.as_posix()
    if not text or text.startswith("/") or ".." in text.split("/"):
        raise LauncherJobError("CODEX_SANDBOX", "staged path escapes checkout volume")
    return text


def run_review_job(
    *,
    job_id: str,
    checkout_ref: str,
    proxy_token: str,
    review_run_id: str = "",
    client: DockerClient | None = None,
) -> dict:
    """Create, start, wait, remove a review container. Returns result metadata."""
    if not (proxy_token or "").strip():
        raise LauncherJobError("CODEX_SANDBOX", "proxy token missing")
    if not str(proxy_token).strip().startswith("opr_job_"):
        raise LauncherJobError("CODEX_SANDBOX", "proxy token must be an opr_job_ bearer")
    review_run_id = safe_review_run_id(review_run_id)
    try:
        lifecycle.accept(job_id)
    except RuntimeError as exc:
        raise LauncherJobError("CODEX_SANDBOX", str(exc)) from exc

    cancelled = False
    container_id = ""
    owns = client is None
    docker = client or DockerClient()
    started = time.monotonic()
    try:
        try:
            checkout, prompt, schema, work, out_file = stage_paths(job_id, checkout_ref)
        except CheckoutPathError as exc:
            raise LauncherJobError("CODEX_SANDBOX", str(exc)) from exc

        job_dir = prompt.parent
        meta = read_job_meta(job_dir)
        model = str(meta.get("model") or os.environ.get("OPR_DEFAULT_MODEL") or "gpt-5.6-sol")
        timeout_seconds = int(meta.get("timeout_seconds") or 600)
        max_timeout = max_review_timeout_seconds()
        if timeout_seconds > max_timeout:
            raise LauncherJobError(
                "CODEX_SANDBOX",
                f"timeout_seconds ({timeout_seconds}) exceeds OPR_MAX_REVIEW_TIMEOUT_SECONDS ({max_timeout})",
            )
        try:
            validate_checkout_orphan_ttl(timeout_seconds=timeout_seconds)
        except RuntimeError as exc:
            raise LauncherJobError("CODEX_SANDBOX", str(exc)) from exc
        reasoning_effort = str(meta.get("reasoning_effort") or "medium")
        sandbox = str(meta.get("sandbox") or "read-only")
        approval_policy = str(meta.get("approval_policy") or "never")
        allow_unsandboxed = bool(meta.get("allow_unsandboxed") or False)
        logger.info(
            "container review start review_run_id=%s job_id=%s model=%s",
            review_run_id or "-",
            job_id,
            model,
        )

        base = checkout_base()
        host_config = build_host_config(
            volume_name=checkout_volume_name(),
            checkout_subpath=_volume_subpath(base, checkout),
            work_subpath=_volume_subpath(base, work),
            prompt_subpath=_volume_subpath(base, prompt),
            schema_subpath=_volume_subpath(base, schema),
        )
        assert_safe_host_config(host_config)
        from app.launcher.codex_config import render_opr_proxy_config

        # Seed CODEX_HOME config on the RW /work mount (entrypoint prefers this file).
        codex_cfg = work / "codex-config.toml"
        codex_cfg.write_text(render_opr_proxy_config(), encoding="utf-8")
        try:
            os.chmod(codex_cfg, 0o644)
        except OSError:
            pass
        config = build_container_config(
            job_id=job_id,
            host_config=host_config,
            model=model,
            timeout_seconds=timeout_seconds,
            reasoning_effort=reasoning_effort,
            sandbox=sandbox,
            approval_policy=approval_policy,
            allow_unsandboxed=allow_unsandboxed,
            proxy_token=proxy_token.strip(),
        )
        assert_safe_host_config(config["HostConfig"])

        name = container_name(job_id)
        try:
            lifecycle.check_not_cancelled(job_id)
            lifecycle.mark_creating(job_id)
            container_id = docker.create_container(name, config)
            lifecycle.check_not_cancelled(job_id)
            docker.start_container(container_id)
            lifecycle.mark_running(job_id, container_id)
            status_code = docker.wait_container(
                container_id, timeout_seconds=timeout_seconds + CONTAINER_WAIT_GRACE_SECONDS
            )
        except DockerApiError as exc:
            body = (getattr(exc, "body", None) or str(exc)).lower()
            code = getattr(exc, "status_code", None)
            if code == 404 or "no such container" in body or "not found" in body:
                raise LauncherJobError(
                    "CODEX_SANDBOX",
                    "review container removed during wait (cancelled or reaped)",
                ) from exc
            raise LauncherJobError("CODEX_SANDBOX", f"docker error: {exc}") from exc
        except RuntimeError as exc:
            # Lifecycle cancel signals (DockerApiError is also a RuntimeError ??? handled above).
            cancelled = "cancelled" in str(exc).lower()
            if cancelled:
                raise LauncherJobError("CODEX_SANDBOX", f"review cancelled: {exc}") from exc
            raise LauncherJobError("CODEX_SANDBOX", str(exc)) from exc

        logs = ""
        try:
            logs = docker.logs(container_id)
        except DockerApiError:
            logs = ""

        if status_code != 0:
            snippet = logs.strip().splitlines()[-1] if logs.strip() else f"exit {status_code}"
            if status_code == 43:
                raise LauncherJobError(
                    "CODEX_SANDBOX",
                    f"linux sandbox unavailable inside review container: {snippet[:240]}",
                )
            if status_code == 44:
                # entrypoint.sh: timeout --signal=KILL -> exit 44
                raise LauncherJobError(
                    "CODEX_TIMEOUT",
                    f"review container timed out: {snippet[:240]}",
                )
            diagnostic = ""
            request_id = ""
            try:
                if not allow_unsandboxed:
                    for line in reversed(docker.codex_terminal_stdout(container_id).splitlines()):
                        if message := codex_terminal_message(line):
                            diagnostic = codex_provider_diagnostic(message)
                            request_id = codex_terminal_request_id(message)
                            break
            except DockerApiError:
                pass
            code = apply_proxy_job_result(
                CODEX_UNAVAILABLE,
                read_proxy_job_result(job_id, proxy_token, diagnostic=diagnostic, request_id=request_id),
            )
            if code not in (CODEX_QUOTA, CODEX_AUTH, CODEX_UNAVAILABLE, CODEX_UPSTREAM_UNAVAILABLE):
                code = "CODEX_SANDBOX"
            logger.info(
                "container review failed review_run_id=%s job_id=%s code=%s",
                review_run_id or "-",
                job_id,
                code,
            )
            raise LauncherJobError(
                code,
                f"review container exit {status_code}: {snippet[:240]}",
            )
        if not out_file.is_file():
            raise LauncherJobError("CODEX_SANDBOX", "review container produced no output file")
        text = out_file.read_text(encoding="utf-8")
        return {
            "job_id": job_id,
            "status": "ok",
            "output_path": str(out_file),
            "output": text,
            "duration_seconds": round(time.monotonic() - started, 3),
        }
    finally:
        if container_id:
            try:
                docker.remove_container(container_id, force=True)
            except DockerApiError as exc:
                logger.warning("failed to remove review container %s: %s", container_id[:12], exc)
        lifecycle.mark_finished(job_id, cancelled=cancelled or lifecycle.is_cancelled(job_id))
        if owns:
            docker.close()


# Below this remaining budget, skip the Docker call (do not inflate timeout above real left).
_MIN_CANCEL_DOCKER_BUDGET_SECONDS = 0.05


def _remaining_cancel_budget(
    deadline_monotonic: float,
    *,
    min_usable: float = _MIN_CANCEL_DOCKER_BUDGET_SECONDS,
) -> float:
    """Seconds left before the overall cancel deadline.

    Never returns more than the actual remaining time. If remaining is positive but
    below ``min_usable`` (default 50ms for Docker calls), returns ``0.0`` so callers
    skip the call; cancel then returns ``confirmed=false`` (worker keeps staging).
    Pass ``min_usable=0.0`` for lifecycle wait, which may use any positive remainder.
    """
    left = deadline_monotonic - time.monotonic()
    if left < float(min_usable):
        return 0.0
    return float(left)


def _force_remove_job_containers(
    docker: DockerClient,
    jid: str,
    *,
    deadline_monotonic: float,
) -> int:
    """Kill + force-remove all containers labeled for ``jid``. Returns removals count.

    Each Docker call uses only the remaining overall cancel budget as a *wall-clock*
    deadline (see ``DockerClient`` cancel-path requests). On deadline the loop stops
    early so ``cancel_review_job`` can return ``confirmed=False`` (worker keeps staging).
    """
    removed = 0
    budget = _remaining_cancel_budget(deadline_monotonic)
    if budget <= 0:
        return 0
    try:
        containers = docker.list_containers_for_job(jid, timeout=budget)
    except DockerDeadlineExceeded:
        logger.warning("cancel list hit wall-clock deadline job=%s", jid)
        return 0
    except DockerApiError as exc:
        raise LauncherJobError("CODEX_SANDBOX", f"docker list failed: {exc}") from exc
    for item in containers:
        cid = str(item.get("Id") or "")
        if not cid:
            continue
        budget = _remaining_cancel_budget(deadline_monotonic)
        if budget <= 0:
            break
        try:
            docker.kill_container(cid, timeout=budget)
        except DockerDeadlineExceeded:
            logger.warning("cancel kill hit wall-clock deadline job=%s cid=%s", jid, cid[:12])
            break
        except DockerApiError:
            pass
        budget = _remaining_cancel_budget(deadline_monotonic)
        if budget <= 0:
            break
        try:
            docker.remove_container(cid, force=True, timeout=budget)
            removed += 1
        except DockerDeadlineExceeded:
            logger.warning("cancel remove hit wall-clock deadline job=%s cid=%s", jid, cid[:12])
            break
        except DockerApiError as exc:
            logger.warning("cancel remove failed job=%s cid=%s: %s", jid, cid[:12], exc)
    return removed


def cancel_review_job(*, job_id: str, client: DockerClient | None = None) -> dict:
    """Force-remove review containers for ``job_id`` and coordinate with in-flight launches.

    Marks the job cancelled (tombstone if unknown), **immediately** kills any visible
    containers, then waits briefly for an in-flight launch to reach a terminal state,
    and removes again. ``confirmed`` is True only when no container remains and no
    launch is active.

    The whole operation (Docker list/kill/remove + lifecycle wait) shares one deadline
    ``LAUNCHER_CANCEL_DEADLINE_SECONDS`` (< worker DELETE read timeout). Each Docker
    call receives only the remaining budget as a wall-clock bound (async HTTPX +
    ``asyncio.timeout``). If the deadline fires, return ``confirmed=False`` so the
    worker keeps staging for the reaper.
    """
    from app.launcher.paths import validate_uuid_job_id

    jid = validate_uuid_job_id(job_id)
    lifecycle.request_cancel(jid)

    owns = client is None
    docker = client or DockerClient()
    removed = 0
    deadline = time.monotonic() + launcher_cancel_deadline_seconds()
    try:
        # Kill first so a blocked wait_container can finish and mark_finished promptly.
        removed += _force_remove_job_containers(docker, jid, deadline_monotonic=deadline)
        wait_budget = min(launcher_cancel_wait_seconds(), _remaining_cancel_budget(deadline, min_usable=0.0))
        if wait_budget > 0:
            lifecycle.wait_until_launch_idle(jid, timeout=wait_budget)
        removed += _force_remove_job_containers(docker, jid, deadline_monotonic=deadline)

        leftover: list = ["?"]
        budget = _remaining_cancel_budget(deadline)
        if budget > 0:
            try:
                leftover = docker.list_containers_for_job(jid, timeout=budget)
            except DockerDeadlineExceeded:
                leftover = ["?"]
            except DockerApiError:
                leftover = ["?"]
        else:
            leftover = ["?"]
        confirmed = (not leftover) and (not lifecycle.launch_active(jid))
        # Tokens are not revoked; TTL covers residual.
        # Reaper + worker finally remain idempotent backstops.
        return {"job_id": jid, "removed": removed, "confirmed": confirmed}
    finally:
        if owns:
            docker.close()

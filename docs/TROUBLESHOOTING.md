<!-- section: operations-and-troubleshooting -->
# Operations and troubleshooting

The goal of this page: find out quickly **whether the worker is alive and why a review does not appear on a PR**, without reading all of the Codex output. First deployment: [DEPLOY.md](DEPLOY.md). Dashboards and alerts: [OBSERVABILITY.md](OBSERVABILITY.md).

<!-- section: how-reviews-start -->
## How reviews start

The service does not poll GitHub. Something has to call it.

| Trigger | When | What to configure |
| --- | --- | --- |
| GitHub Actions in each reviewed repository | Simplest; supports path and branch filters | The workflow below and two repository/org settings. **Not** this repository's `ci.yml`. |
| Direct GitHub webhook | App or repository webhook, signed with `X-Hub-Signature-256` | [GITHUB_SETUP.md](GITHUB_SETUP.md) |
| Manual `POST /api/v1/reviews` | Debugging, scripts | [API.md](API.md) |

This repository's `ci.yml` only runs lint, tests and a Docker build. It does not and should not request reviews.

<!-- section: github-actions-in-a-reviewed-repository -->
### GitHub Actions in a reviewed repository

1. Add the repository to `github.allowed_repos` (or the owner's `allowed_repos`), otherwise the API answers `403 repo_not_allowed`.
2. Copy [examples/github/ai-review-trigger.yml](../examples/github/ai-review-trigger.yml) to `.github/workflows/ai-review.yml` in that repository.
3. Set, in the repository or the organization:

   | Name | Kind | Value |
   | --- | --- | --- |
   | `AI_REVIEW_API_KEY` | secret | Same value as `REVIEW_API_KEY` on the server (or the owner's scoped key) |
   | `AI_REVIEW_URL` | variable | `https://review.example.com`, without a trailing `/` |

4. The example uses `maxsharlaev/autoreview-bot@main`. For a fork, or when Actions can't read this repository, change `uses:` or copy the `steps` of [`.github/workflows/ai-review-trigger.yml`](../.github/workflows/ai-review-trigger.yml) into the calling workflow.
5. The job calls `POST /api/v1/reviews` with `pull_url` and `force: false`. No webhook HMAC is involved.

The `on.pull_request` filters decide **which PRs call the service at all**; they are not in the service's `.env`:

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
    branches:          # the PR base branch (merge target)
      - main
      - develop
    paths:             # review unless only docs changed
      - "**"
      - "!docs/**"
      - "!**/*.md"
```

- The workflow runs if at least one changed file matches the `paths` patterns.
- Pattern order matters: a later pattern overrides an earlier one. Here `**` matches everything and the `!` patterns then exclude docs, so a docs-only PR is skipped, while a PR touching `src/` and `docs/` still runs.
- GitHub does not allow `paths` and `paths-ignore` for the same event: use one of them, with `!` patterns in `paths` to combine inclusion and exclusion.
- `branches` filters the **base** branch, not the feature branch.
- The example skips drafts with an `if:`; `ready_for_review` runs it after a draft is marked ready.
- The example skips forks (`head.repo != github.repository`).
- `workflow_dispatch` lets you run it by hand with a `pull_url`.

Changing filters is a commit to the reviewed repository; the worker needs no restart. Using both Actions and a direct webhook on one repository is safe (requests for one PR are serialized and the same SHA is reused, see [API.md](API.md#concurrency-guarantees)), but it doubles the calls; prefer one trigger.

<!-- section: 60-seconds-without-grafana -->
## 60 seconds without Grafana

```bash
curl -fsS http://localhost:8000/health
curl -fsS http://localhost:8000/is-ready
curl -fsS http://localhost:8000/metrics | grep open_pr_review
./scripts/stack.sh compose exec worker python -c "import urllib.request;print(urllib.request.urlopen('http://localhost:9100/metrics').read().decode()[:200])"
./scripts/stack.sh status
./scripts/stack.sh logs worker
```

Queue and recent failures (operator key):

```bash
curl -fsS -H "Authorization: Bearer $REVIEW_API_KEY" http://localhost:8000/api/v1/ops/status
```

```powershell
Invoke-RestMethod -Uri "http://localhost:8000/api/v1/ops/status" -Headers @{ Authorization = "Bearer $env:REVIEW_API_KEY" }
```

The `hints` field is a plain-language diagnosis: no model quota, no key, jobs queued but none running (the worker does not consume the queue), stale pending/running runs.

<!-- section: what-should-be-green -->
## What should be green

| Check | Good | Bad |
| --- | --- | --- |
| `GET /health` | `ok` | API did not start |
| `GET /is-ready` | `ready` | Postgres or Redis unreachable |
| `up{job="open-pr-review-worker"}` | 1 | Worker dead or `:9100` not scraped |
| `open_pr_review_arq_queue_jobs` | 0 or falling | Growing while nothing runs |
| `open_pr_review_review_stale_in_flight` | 0 | A run pending/running for over 15 min |
| Latest `error_code` | empty or a skip | `CODEX_QUOTA`, `CODEX_AUTH`, `GIT_*` |

Worker log lines to look for: `worker ready`, `queued review_run=`, `job start`, `codex start`, `job done`, `review_finished`, `failed: CODEX_QUOTA`. The worker also logs a Codex heartbeat every 20 s. Use the run id to correlate.

<!-- section: symptom-action -->
## Symptom → action

<!-- section: api-answers-202-nothing-appears-on-github -->
### API answers `202`, nothing appears on GitHub

1. `GET /api/v1/ops/status`.
2. `queue_jobs > 0` and `in_flight.running = 0`: **the worker does not consume the queue.** Is the container up (`./scripts/stack.sh status`)? Does the log show `worker ready`, or did it fail at startup (an owner config error stops the worker with exit code 1)? Does `:9100/metrics` answer?
3. `last_failures[].error_code = CODEX_QUOTA`: **no model quota.** The review does not hang; it fails within about 30–40 s. Top up billing for the key's organization. Until then, repeated requests only add failed runs.
4. `CODEX_AUTH`: the key does not reach the sandbox. Check `OPENAI_API_KEY` (or the owner's key) in the **worker** environment, then recreate the worker.
5. `status=completed` right away on the same SHA: the run was reused (webhook, or `force: false`). The manual API defaults to `force: true`; the Actions example sends `force: false`.
6. `GIT_FORBIDDEN` / clone `403`: PAT Contents access or App installation; see [GITHUB_SETUP.md](GITHUB_SETUP.md).
7. `GIT_REF_NOT_FOUND`: the branch was deleted and the SHA or PR ref is gone.
8. The Action does not start: check `on.pull_request.paths` / `branches`, draft, fork. Job runs but the API says `401`: `AI_REVIEW_API_KEY`. `403`: repository not allowed. Check that `AI_REVIEW_URL` has no trailing `/`.
9. A skip: `skip_reason` on `GET /api/v1/reviews/{id}` (draft, fork, author without write access, size guard, owner reasons). Skips publish no full review.

<!-- section: worker-hangs-in-codex-heartbeat-codex-still-running -->
### Worker "hangs" in Codex (heartbeat `codex still running`)

Normal up to `codex.timeout_seconds` (default 600 s). After `WORKER_JOB_TIMEOUT` (default 900 s) ARQ cancels the job and the run becomes `REVIEW_TIMEOUT`. `stale_in_flight > 0` for more than 15 minutes means a run left `running` (for example the process died). Recreate the worker; the next request for that SHA replaces the stale run, and the cleanup job closes its progress status.

<!-- section: run-completed-no-sticky-comment -->
### Run `completed`, no sticky comment

Check `skip_reason` / `error_code` on `GET /api/v1/reviews/{id}`. Check Pull requests **write** for the PAT/App and the publisher log lines. A reused run does not post again.

<!-- section: pr-queue-busy-503 -->
### `pr_queue_busy` (503)

Another request for the same PR held the per-PR lock for 20 s (usually a slow GitHub read or a stuck database). Nothing changed. Retry the request, or redeliver the webhook from the App's or repository's "Recent deliveries".

<!-- section: no-dashboard-or-no-metrics-in-grafana -->
### No dashboard or no metrics in Grafana

Prometheus must reach `:8000/metrics` and `:9100/metrics` (network, security groups, the scrape job from [`observability/prometheus-scrape.yml`](../observability/prometheus-scrape.yml)). The dashboard is a manual JSON import; alerts from [`observability/alerts.yml`](../observability/alerts.yml) are loaded once into your Prometheus.

<!-- section: metrics-but-no-logs-in-grafana -->
### Metrics but no logs in Grafana

The service only writes to stdout; your log agent ships it. Locally: `./scripts/stack.sh logs worker`.

<!-- section: error-and-skip-codes -->
## Error and skip codes

| Code | Kind | Meaning |
| --- | --- | --- |
| `draft_pr` | skip | Draft PR. |
| `fork_pr` | skip | PR from a fork. |
| `author_no_write_access` | skip | Author lacks write, maintain or admin permission. |
| `repo_not_allowed` | skip | Repository not in the allowlist. |
| `PR_TOO_LARGE_FOR_AI_REVIEW` | skip / notice | Size guard hard threshold or `codex.max_files` (all changed files, skipped ones included) / `max_diff_lines` exceeded. |
| `owner_not_configured`, `owner_disabled`, `owner_changed` | skip | The run's owner was removed, disabled, or the repository routes elsewhere now. |
| `ISSUE_CONTEXT_UNAVAILABLE` | warning | Jira could not be read; the code review still runs. |
| `AI_OUTPUT_INVALID` | error | Invalid model JSON after one retry. |
| `CODEX_QUOTA` | error | Model quota or billing. Not retried. |
| `CODEX_AUTH` | error | Missing or rejected model key. Not retried. |
| `CODEX_TIMEOUT` | error | One Codex call exceeded `codex.timeout_seconds`. |
| `CODEX_UNAVAILABLE` | error | Codex failed to start or returned an unclassified error. Rate limit stays here. |
| `CODEX_UPSTREAM_UNAVAILABLE` | error | The model connection failed before a completed response: connect, pool, read, or write timeout, overall deadline, idle timeout, DNS, TLS, reset, protocol error, generic transport error, upstream 5xx, or a stream that broke after headers. Not retried. |
| `GIT_FORBIDDEN` | error | Clone denied. |
| `GIT_REF_NOT_FOUND` | error | Commit or ref no longer exists. |
| `GITHUB_UNAVAILABLE` | error | GitHub API or clone failure during the run. |
| `HEAD_CHANGED` | error (status `cancelled`) | The PR head moved before pickup, or before a private repository's review was published. |
| `QUEUE_UNAVAILABLE` | error | Enqueueing to Redis failed. |
| `REVIEW_TIMEOUT` | error | The job exceeded `WORKER_JOB_TIMEOUT`. |
| `INTERNAL_ERROR` | error | Unexpected error, or a run whose job was lost. |

<!-- section: model-proxy-connectivity -->
## Model proxy connectivity

Three different questions, and a `401` from the provider answers only the second:

| Question | What to look at | What it does not mean |
| --- | --- | --- |
| Is the process up? | `up{job="open-pr-review-model-proxy"}` with `OpenPrReviewModelProxyDown` from `alerts-model-proxy.yml` | Not that a model call works. Load that rule only for container deployments; `in_process` omits it |
| Can we reach the provider? | A fast `401`/`403` on a real request (`upstream_auth`) | Not a successful generation. Do not treat it as a green health check |
| Did a real call succeed? | `model_proxy_last_upstream_success_timestamp_seconds` greater than 0, and `model_proxy outcome` with `kind=ok` | A gauge stuck at 0 means no success has been observed in this process. That is unknown, including when the proxy is idle |

A cancelled caller, including one that disconnects after stream headers, is propagated and is not recorded as a timeout or a successful review. A completed provider response of 500 or higher keeps its HTTP status and is replaced with `{"error":"upstream_5xx"}`, so the review is `CODEX_UPSTREAM_UNAVAILABLE`. Codex's own `stream disconnected before completion` (when the text is not quota or auth) is the same code: the HTTP status was already sent and cannot carry the token. The launcher matches the request ID from Codex's structured `turn.failed` diagnostic against the proxy's bounded per-attempt outcomes. A disconnect without a request ID stays a general error when recorded causes compete. A proxy JSON `error` token can confirm `CODEX_UPSTREAM_UNAVAILABLE`. `kind` is the precise cause. HTTP status stays 504 for a deadline and 502 for transport. After response headers are already on the wire, the HTTP status cannot change. A later read timeout stays `upstream_read_timeout`, and a connection reset stays `upstream_reset`. A 200 SSE stream that ends before any complete terminal event (`response.completed`, `response.incomplete`, `response.failed`, or a structured `error` event) is `stream_disconnect`. Those events end the attempt only after the whole SSE event, including its blank line, has been forwarded. A completion needs a Responses object whose `status` matches the event; a type-only frame does not count. Text that only mentions the event name does not. A provider that then stays silent or drops the connection does not turn a finished response into a timeout. `response.incomplete`, `response.failed`, and structured SSE `error` events (rate limit, quota, auth, other client errors) are finished responses, not connectivity failures. A completed auth, quota, rate-limit, other 4xx, incomplete, or failed response clears the consecutive-failure streak and does not set last success. A 3xx is not followed and is not a successful model call. A proxy `504` (`upstream_timeout` or the text `504 Gateway Timeout`) is this same connection failure, not a sandbox failure. The upstream client does not reuse sockets. If the pool is exhausted (`upstream_pool_timeout`), the proxy returns a classified 504 and **keeps the shared client** — that is backpressure, not a wedged-pool rotation. Active streams on the same pool keep their sockets; later reviews share the same limit until connections free up. Saturation looks like repeated `upstream_pool_timeout` with otherwise healthy provider reachability (fast `401`/`403` on a probe still works). A true connectivity outage shows connect/DNS/TLS/5xx tokens and moves the consecutive-failure gauge. Wedged-pool rotation (`retire_upstream_client`) is reserved for a stuck client, not ordinary pool timeouts. None of these is a successful review. Worker, launcher, and model-proxy must be the same build: an older worker turns `CODEX_UPSTREAM_UNAVAILABLE` into `CODEX_SANDBOX`.

| `error` token | Cause |
| --- | --- |
| `upstream_connect_timeout` | TCP connect deadline |
| `upstream_pool_timeout` | No free connection from the pool |
| `upstream_read_timeout` | Read deadline |
| `upstream_write_timeout` | Write deadline |
| `upstream_timeout` | Overall deadline, or a timeout whose subtype is not known |
| `idle_timeout` | Stream went quiet longer than the idle limit |
| `upstream_dns` | Name resolution failed |
| `upstream_tls` | TLS handshake failed |
| `upstream_connect` | Connect failed and the cause was not DNS or TLS |
| `upstream_reset` | Connection reset or read/write error |
| `upstream_protocol` | Protocol error, including an SSE event larger than 16 MiB with no blank line |
| `upstream_error` | Transport error whose cause could not be classified |
| `stream_disconnect` | SSE stream closed before any terminal response event |

Logs contain the exception type and these tokens, not the URL, the token, the prompt, or the body. Join worker `container review start review_run_id=… job_id=…` to proxy `model_proxy outcome job_id=…`.

Check the running build from the `model_proxy starting … build=` line (`OPEN_PR_REVIEW_BUILD` or `GIT_COMMIT`). The image that is running can be older than the commit that was just merged.

These alerts do not restart anything. Consecutive failures live in process memory and go back to 0 on restart. `increase()` on the attempt counter still works across that restart. Quota stays `CODEX_QUOTA` and is a separate alert. `increase()` uses the first scraped sample as its baseline, so a burst that finishes before that scrape does not move the failure-ratio alert. The process creates zero-valued series at startup; scrape once before traffic so that baseline is zero (AR51-021).

<!-- section: restarts-and-data -->
## Restarts and data

| Action | How |
| --- | --- |
| Restart the worker | `./scripts/stack.sh restart worker` / `.\scripts\stack.ps1 restart worker`; the queue in Redis survives. |
| Apply `.env` / `config.yaml` changes | `./scripts/stack.sh compose up -d --force-recreate api worker` / `.\scripts\stack.ps1 compose -- up -d --force-recreate api worker` |
| Backup | The `postgres_data` volume. Redis holds the queue, not the source of truth. |
| Never on production without a backup | `./scripts/stack.sh down -v` / `.\scripts\stack.ps1 down -v` deletes the database and the queue. |

Back up Postgres before schema upgrades ([UPGRADE.md](UPGRADE.md)).

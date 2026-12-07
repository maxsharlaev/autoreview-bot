<!-- section: upgrade-and-rollback -->
# Upgrade and rollback

There are no versioned releases yet; deployments track `main`. Notable changes are listed in [CHANGELOG.md](../CHANGELOG.md).

<!-- section: upgrading-a-compose-deployment -->
## Upgrading a Compose deployment

1. Read the `Unreleased` section of the changelog for new permissions, keys or migrations.
2. Back up the Postgres volume (`postgres_data`), for example with `pg_dump` from the `postgres` container.
3. Update the checkout (`git pull`) and rebuild with the stack helper: `./scripts/stack.sh up` / `.\scripts\stack.ps1 up` (or `--in-process` / `-InProcess` when `codex.runner_backend: in_process`).
4. Compose starts `migrate` first (`alembic upgrade head`, one shot); `api` and `worker` start only after it exits successfully. Check `./scripts/stack.sh logs migrate` / `.\scripts\stack.ps1 logs migrate`.
5. Check `GET /health`, `GET /is-ready`, the API startup log (owners, default owner, config warnings) and `GET /api/v1/ops/status`.

Without Compose: stop the worker, run `alembic upgrade head` with the new code and the production `DATABASE_URL`, then start the API and worker.

Configuration stays compatible: new keys have defaults that keep the previous behaviour, and unknown top-level YAML keys are ignored. Restart the API and worker after changing `config.yaml` or `.env`.

<!-- section: model-proxy-monitoring -->
## Model-proxy monitoring

The shared scrape fragment contains only the API and worker targets. When upgrading a `container` deployment with an external Prometheus, merge [prometheus-scrape-model-proxy.yml](../observability/prometheus-scrape-model-proxy.yml) and add [alerts-model-proxy.yml](../observability/alerts-model-proxy.yml) to `rule_files` in the same reload. Keep a single `open-pr-review-model-proxy` scrape job. Verify the proxy target is **UP** and `OpenPrReviewModelProxyDown` appears under **Status → Rules**. With `in_process`, use the shared fragments.

Before reloading the rules for a `container` deployment, verify that the external Prometheus supports `increase(... anchored)`. Prometheus 3.16 supports it by default. The shared rules for `in_process` can be reloaded on Prometheus 3.7.2.

<!-- section: shell-scripts-lf-on-windows -->
## Shell scripts must stay LF (Windows checkouts)

`.gitattributes` forces `*.sh` / `*.bash` to LF so Docker images (especially `scripts/run-api.sh` in the api image) do not break Alpine/`sh` with `set: Illegal option -`.

If this repo was already checked out on Windows **before** that attribute landed, Git may leave CRLF copies of unchanged scripts in your worktree. After `git pull`, restore them from HEAD (safe; discards only local edits to those paths):

```bash
git checkout HEAD -- scripts/run-api.sh scripts/stack.sh docker/review/entrypoint.sh
```

PowerShell:

```powershell
git checkout HEAD -- scripts/run-api.sh scripts/stack.sh docker/review/entrypoint.sh
```

Then rebuild images (`./scripts/stack.sh up` / `.\scripts\stack.ps1 up`). If you still see CRLF (`git grep -I $'\r' -- '*.sh'`), run the same `checkout` again after confirming `.gitattributes` is present.

<!-- section: migrations -->
## Migrations

| Revision | Change | Notes |
| --- | --- | --- |
| `001_initial` | Repositories, pull requests, review runs, findings, transitions, task snapshots, digest runs. | |
| `002_bot_title` | Bot-owned PR titles and their source hash. | Needed for `pr_description.title_mode`. |
| `003_comment_authors` | GitHub identities that published sticky comments. | Run the new version once with the old credentials before switching between PAT and App, so older comments stay recognized. |
| `004_finding_details_visibility` | Where finding details were created (private/public). | Last revision before multi-owner support. |
| `005_owner_id` | `owner_id` on repositories, review runs, digest runs (default `default`). | |
| `006_comment_authors_objects` | Comment authors stored as `{login, owner_id, kind}` objects. | |
| `007_findings_owner_id` | `owner_id` on findings, required. | Downgrade may need `MIGRATION_007_DOWNGRADE_DROP_DUPLICATES=1` (below). |
| `008_review_run_progress` | `progress_status`, `comment_url`, `has_sensitive_content` on review runs. | NULL for existing rows. |
| `009_admin_users` | `admin_users` for the admin API. | |
| `010_finding_admin_status` | `status_changed_by`, `status_changed_at`, `status_reason` on findings (admin suppress / unsuppress). | NULL for existing rows. |
| `011_run_comment_cleanup` | `comment_cleaned_by`, `comment_cleaned_at`, `comment_cleanup_reason` on review runs (admin comment cleanup). | NULL for existing rows. |

<!-- section: rollback -->
## Rollback

- **Configuration only** (for example an owner block): restore the previous `config.yaml` / `.env` and recreate the API and worker. Runs queued for a removed owner are skipped as `owner_not_configured`, for a disabled one as `owner_disabled`; their rows stay. See [MULTI_OWNER.md](MULTI_OWNER.md#upgrade-and-rollback) for the order that also closes progress statuses.
- **Code with the same schema:** check out the previous commit and rebuild.
- **Code with an older schema:** downgrade **with the new image first**, then deploy the old one: `./scripts/stack.sh compose run --rm migrate alembic downgrade <revision>`. Going back to an image from before multi-owner support needs `alembic downgrade 004_finding_details_visibility`; the old image cannot use the upgraded schema (after `007` `findings.owner_id` is required without a default, after `006` comment authors are objects).
- The `007_findings_owner_id` downgrade refuses, and reports the count, while findings of several owners share a stable id on one pull request. With `MIGRATION_007_DOWNGRADE_DROP_DUPLICATES=1` it keeps the repository owner's row (or the oldest) and deletes the others with their transitions.

Always back up the Postgres volume before a downgrade.

<!-- section: moving-to-several-owners -->
## Moving to several owners

Step-by-step upgrade to an `owners:` block, keeping history with `aliases: [default]`, and rollback: [MULTI_OWNER.md](MULTI_OWNER.md#upgrade-and-rollback).

<!-- section: m4-container-default -->
## M4: container backend is the default (hard cut)

`codex.runner_backend` now defaults to **`container`**. There is no warning-only release and no silent fallback to `in_process`.

On upgrade, pick one:

1. **Stay on container (recommended):** keep or add `LAUNCHER_TOKEN` and `PROXY_ISSUER_TOKEN` in `.env`, create/update `model-proxy.env`, then `./scripts/stack.ps1 up` / `./scripts/stack.sh up` (helper runs `--profile build-review build review-image` and includes the container-runner overlay by default; for non-helper deploys build `review-image` yourself first). If prerequisites are missing, the worker refuses to start (fail-fast).
2. **Explicit fallback:** set `codex.runner_backend: in_process` in `config.yaml` and start with `./scripts/stack.ps1 -InProcess up` / `./scripts/stack.sh --in-process up` (omit the overlay).

Existing configs that already set `runner_backend: in_process` keep that behavior; configs that omit the key pick up the new default.

<!-- section: m3-container-proxy-rolling -->
## Container backend + model-proxy (M3): no rolling mix

Worker, launcher, and model-proxy for `codex.runner_backend: container` are **not**
rolling-compatible across the M3 proxy-token cut. Upgrade them together:

1. **Drain:** stop intake (pause GitHub Actions / webhook delivery, or scale worker to 0 after
   the current ARQ jobs finish). Wait until no review containers / launcher jobs are active
   (`./scripts/stack.sh status`, launcher/reaper logs).
2. **Upgrade together:** rebuild and recreate **worker + launcher + model-proxy** from the same
   checkout (`./scripts/stack.sh up`
   or `./scripts/stack.ps1 up`). Create/update `model-proxy.env` from
   `model-proxy.env.example` before start; keep real keys out of worker/launcher env.
3. **Rollback:** symmetric — recreate the same three services from the previous commit (and the
   matching `model-proxy.env`). Do not run a new worker against an old launcher (or the reverse):
   the launcher returns **426** `CODEX_UPGRADE_REQUIRED` with
   `worker too old: upgrade worker, launcher and model-proxy together` when `proxy_token` is
   missing or a legacy `X-Model-Api-Key` header is present (the key is never forwarded).

<!-- section: worker-metrics-port-no-longer-published -->
## Worker metrics port no longer published

The Compose file no longer maps the worker's metrics port to `127.0.0.1:9100` on the host; it is exposed only on the Docker network, so `./scripts/stack.sh compose up -d --scale worker=N` works. If your Prometheus scraped `127.0.0.1:9100` / `localhost:9100`, switch it to the Docker network: attach Prometheus to the stack's network and use the bundled `dns_sd_configs` job from [`observability/prometheus-scrape.yml`](../observability/prometheus-scrape.yml), which scrapes every replica. To keep a host port for a single worker, add a `docker-compose.override.yml` with `ports: ["127.0.0.1:9100:9100"]` on `worker` (then it can't be scaled). Reload `observability/alerts.yml` too: `OpenPrReviewWorkerDown` keeps `severity: page` but now fires only when no worker replica is discovered or every known worker target is down. The per-replica case (a discovered replica cannot be scraped) moved to the new `OpenPrReviewWorkerTargetDown` with `severity: warning`; add a route for it if you want those notifications.

<!-- section: new-github-permissions -->
## New GitHub permissions

Progress status (from `008_review_run_progress`) uses **Checks: Read and write** (App) or **Commit statuses: Read and write** (PAT). Without them reviews keep working without a status ([PROGRESS_STATUS.md](PROGRESS_STATUS.md)).

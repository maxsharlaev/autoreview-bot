<!-- section: deploy-autoreview-bot -->
# Деплой autoreview-bot

Цель: запустить **один** инстанс сервиса ревью и подключить его к GitHub и к уже существующему стеку Prometheus/Grafana. Grafana, Prometheus и Loki этим сервисом **не** устанавливаются.

Связанные документы: [GITHUB_SETUP.md](GITHUB_SETUP.md), [CONFIGURATION.md](CONFIGURATION.md), [ENVIRONMENT.md](ENVIRONMENT.md), [TROUBLESHOOTING.md](TROUBLESHOOTING.md), [OBSERVABILITY.md](OBSERVABILITY.md), [SECURITY.md](../../SECURITY.md), [английская версия](../DEPLOY.md).

<!-- section: outcome -->
## Результат

Стек Compose работает на внутреннем хосте (виртуальная машина или Docker-хост). Открытый PR в репозитории из allowlist получает sticky-комментарий. Worker виден в Grafana через скрейпинг метрик.

<!-- section: out-of-scope -->
## Вне рамок

- Установка Grafana, Prometheus или Loki из этого репозитория.
- Отправка логов в Loki из приложения (только stdout; отправляет ваш агент).
- Блокирующая проверка GitHub (статус прогресса информационный, [PROGRESS_STATUS.md](PROGRESS_STATUS.md)).
- Создание задач в Jira (сервис только комментирует и переводит статус, если включено).

<!-- section: what-is-deployed -->
## Что разворачивается

Compose из корня репозитория (`docker-compose.yml`):

| Сервис | Назначение | Порт внутри | Наружу |
| --- | --- | --- | --- |
| `postgres` | Состояние ревью | 5432 | **Нет** (только Docker-сеть) |
| `redis` | Очередь ARQ | 6379 | **Нет** |
| `migrate` | Однократный `alembic upgrade head` | — | Нет |
| `api` | FastAPI | 8000 | `127.0.0.1:8000` → HTTPS reverse proxy |
| `worker` | Clone, Codex, публикация, метрики | 9100 | **Нет**: только Docker-сеть (`expose`), поэтому реплики можно масштабировать |

Compose не публикует порты Postgres и Redis. API опубликован только на `127.0.0.1:8000`, а метрики worker'а не публикуются вовсе; для внешнего HTTPS и удалённого Prometheus используйте reverse proxy или закрытую сеть.

Worker **обязан** работать с `security_opt: seccomp:unconfined` и `apparmor:unconfined` (уже есть в Compose), чтобы внутренняя песочница bubblewrap у Codex могла стартовать. Не убирайте их, не проверив на целевом хосте.

<!-- section: what-to-collect-first -->
## Что собрать заранее

| Что | Зачем |
| --- | --- |
| Этот репозиторий (ветка для деплоя) | Compose и `observability/` |
| Список `owner/repo` для ревью | `github.allowed_repos` в `config.yaml` |
| `OPENAI_API_KEY` и подтверждённые **кредиты** в его организации | Codex. Без кредитов ревью падает с `CODEX_QUOTA` примерно за 30 с |
| GitHub: fine-grained PAT **или** право создать GitHub App | Clone и комментарий в PR ([GITHUB_SETUP.md](GITHUB_SETUP.md)) |
| Jira, если нужна: URL, email сервисного аккаунта, API-токен, проект → `rework_status` | Иначе выключите `jira_comment` / `jira_transition` |
| Публичное HTTPS-имя хоста, доступное GitHub/Actions | Например `https://review.example.com` |
| Откуда скрейпятся метрики | API: IP/DNS `api:8000` с точки зрения Prometheus; worker: `worker:9100` только из Docker-сети стека (DNS-обнаружение реплик) |

<!-- section: host-resources -->
## Ресурсы хоста

- Docker Engine и Compose v2.
- Исходящий HTTPS к `github.com`, `api.github.com`, `api.openai.com` (и к Jira, если включена).
- Диск: том `postgres_data` плюс временные клоны на worker'е (сотни МБ на job).
- CPU/RAM: Codex тяжёлый. Для 4 параллельных job (`WORKER_MAX_JOBS=4`) закладывайте несколько vCPU и не меньше 8 ГБ RAM или снизьте параллелизм.

<!-- section: network-and-tls -->
## Сеть и TLS

1. Из интернета/GitHub открывайте **только** API по HTTPS. Завершайте TLS на nginx, Caddy или ingress.
2. Проксируйте `/` → `api:8000`. Не открывайте `/metrics` (заблокируйте location или используйте ACL). Рассмотрите блокировку `/docs` и `/openapi.json`; они без аутентификации.
3. `GET /health` и `GET /is-ready` не требуют секрета и могут оставаться открытыми для проб.
4. Worker `:9100`: только Prometheus/внутренняя сеть.
5. Webhooks и Actions GitHub вызывают `https://<host>/api/v1/…`. GitHub не принимает самоподписанные сертификаты.

<!-- section: configuration-on-the-host -->
## Конфигурация на хосте

```bash
cp .env.example .env
cp config.example.yaml config.yaml
# fill in, never commit
```

<!-- section: env-secrets -->
### `.env` (секреты)

Сгенерируйте `POSTGRES_PASSWORD` и `REVIEW_API_KEY` (каждый `openssl rand -hex 32`). Пароль Postgres должен быть URL-безопасным, потому что Compose подставляет его в `DATABASE_URL`. `REVIEW_API_KEY` — **не** PAT GitHub.

Обязательно:

```bash
POSTGRES_PASSWORD=<generated hex>
REVIEW_API_KEY=<generated key>
OPENAI_API_KEY=sk-...          # also passed as CODEX_API_KEY inside the sandbox
GITHUB_TOKEN=github_pat_...    # or the App fields below
WORKER_MAX_JOBS=4
WORKER_JOB_TIMEOUT=900
LOG_LEVEL=INFO
LOG_FORMAT=text                # json only if your log agent expects JSON
METRICS_PORT=9100
```

GitHub App вместо PAT: `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, необязательно `GITHUB_INSTALLATION_ID=0`. `GITHUB_WEBHOOK_SECRET`, если используете webhooks.

Jira: `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`. Slack по умолчанию выключен (`SLACK_BOT_TOKEN` пуст, `slack.enabled: false`).

Compose собирает `DATABASE_URL` для `migrate`, `api` и `worker` из `POSTGRES_PASSWORD`; `REDIS_URL` остаётся внутренним. Для локального процесса Python задайте `DATABASE_URL` сами. Все переменные: [ENVIRONMENT.md](ENVIRONMENT.md).

<!-- section: config-yaml -->
### `config.yaml`

```yaml
github:
  allowed_repos:
    - example-org/example-repo
language:
  summary: en
  details: en
features:
  jira_comment: false    # true when Jira is connected
  jira_transition: false
  digest_enabled: true
```

Задайте непустой allowlist: пустой список разрешает любой репозиторий, доступный кредам. Оба поля языка принимают `en` или `ru`. После изменений YAML пересоздайте `api` и `worker`; конфигурация кэшируется. Все ключи: [CONFIGURATION.md](CONFIGURATION.md).

Свои инструкции ревью: скопируйте `prompts/review.md` в `prompts/local/review.md`, отредактируйте копию и задайте `codex.prompt_file: prompts/local/review.md`. `prompts/local/` в git-ignore; Compose монтирует `./prompts` в worker только для чтения, а путь задаётся относительно `/app` в контейнере. Сохраните в заменяющем промпте схему вывода и правила для недоверенного ввода. Отсутствующий файл явно проваливает ревью. Правки файла применяются к следующему ревью; смена пути требует перезапуска worker'а.

<!-- section: compose-scripts -->
## Скрипты Compose

На Windows держите shell-скрипты в LF (см. [UPGRADE.md](UPGRADE.md#shell-скрипты-должны-оставаться-lf-checkout-на-windows), если после pull в старом checkout остались CRLF `*.sh`).

Предпочтительные локальные команды (из корня репозитория):

```powershell
.\scripts\stack.ps1 up
.\scripts\stack.ps1 -Observability up
.\scripts\stack.ps1 -InProcess up
.\scripts\stack.ps1 compose -- config
.\scripts\stack.ps1 compose config
.\scripts\stack.ps1 status
.\scripts\stack.ps1 down
```

```bash
./scripts/stack.sh up
./scripts/stack.sh --observability up
./scripts/stack.sh --in-process up
./scripts/stack.sh compose config
./scripts/stack.sh compose -- config
./scripts/stack.sh status
./scripts/stack.sh down
```

С M4 команда `up` **по умолчанию** подключает `docker-compose.container-runner.yml` (launcher + model-proxy), собирает сервис `review-image` (`--profile build-review`, тег `${OPR_REVIEW_IMAGE:-opr-review:local}`) и **требует** `LAUNCHER_TOKEN` (≥ 16 символов) в окружении или `.env` (скрипт печатает, как сгенерировать токен; само значение не печатает). `status` / `down` / `restart` / `logs` по-прежнему используют этот overlay без `-InProcess`, но **не** перепроверяют `LAUNCHER_TOKEN`. Отказ от overlay: `-InProcess` / `--in-process` и `codex.runner_backend: in_process`. `-Container` / `--container` оставлены для совместимости (no-op). Passthrough `compose` (`./scripts/stack.sh compose …` / `.\scripts\stack.ps1 compose -- …`) использует те же `-f` без проверки токена/сборки образа; один необязательный ведущий `--` после `compose` поглощается (не передаётся в `docker compose`). «Сырые» `docker compose -f …` — запасной non-helper вариант.

<!-- section: deployment-steps -->
## Шаги деплоя

1. Склонируйте репозиторий на хост; создайте `.env` и `config.yaml`, как описано выше.
2. Проверьте, что Postgres/Redis не опубликованы на хосте, `8000` доступен reverse proxy через loopback, а `9100` — только внутри Docker-сети.
3. Backend по умолчанию — `codex.runner_backend: container` (M4). Задайте `LAUNCHER_TOKEN` и `PROXY_ISSUER_TOKEN` в `.env`, создайте `model-proxy.env` из `model-proxy.env.example` (ограниченные права; не монтируйте на worker/launcher), затем `./scripts/stack.ps1 up` (или `./scripts/stack.sh up`) — helper запускает `docker compose … --profile build-review build review-image` (тег `${OPR_REVIEW_IMAGE:-opr-review:local}`) и подключает overlay container-runner по умолчанию. Дождитесь `migrate` (exit 0), затем Up у `api`, `worker`, `launcher` и `model-proxy`. Для ручного / non-helper деплоя по-прежнему нужен `docker compose -f docker-compose.yml -f docker-compose.container-runner.yml --profile build-review build review-image` перед `docker compose -f docker-compose.yml -f docker-compose.container-runner.yml up -d --build`. Явный fallback `in_process`: `codex.runner_backend: in_process` и `./scripts/stack.ps1 -InProcess up` (или `./scripts/stack.sh --in-process up`). Ограничьте host firewall / cloud security group для Compose `proxy_egress` upstream-хостом модели (`PROXY_UPSTREAM_HOST`). Worker, launcher и model-proxy обновляйте после drain вместе — см. [UPGRADE.md](UPGRADE.md#container-backend--model-proxy-m3-без-rolling-mix).

4. Проверки с хоста или из внутренней сети:

   ```bash
   curl -sS https://review.example.com/health
   curl -sS https://review.example.com/is-ready    # "ready", otherwise Postgres/Redis
   ./scripts/stack.sh compose exec worker python -c "import urllib.request;print(urllib.request.urlopen('http://localhost:9100/metrics').read().decode()[:200])"
   ```

5. Reverse proxy и TLS. Проверьте, что `/metrics` **не** доступен снаружи.
6. Подключите GitHub (ниже).
7. Подключите Prometheus/Grafana.
8. Smoke-тест на реальном PR.

<!-- section: how-events-reach-the-service -->
## Как события доходят до сервиса

Сервис **не** опрашивает репозитории. Выберите один автоматический триггер на репозиторий.

<!-- section: option-a-github-actions-in-each-reviewed-repository -->
### Вариант A: GitHub Actions в каждом ревьюируемом репозитории

Проще всего; поддерживает фильтры `paths` / `branches`; работает с PAT или App.

1. Добавьте репозиторий в `allowed_repos`.
2. Секрет организации/репозитория `AI_REVIEW_API_KEY` = `REVIEW_API_KEY` (или ключ owner'а).
3. Переменная `AI_REVIEW_URL` = `https://review.example.com` (без `/` в конце).
4. Скопируйте [examples/github/ai-review-trigger.yml](../../examples/github/ai-review-trigger.yml) в `.github/workflows/ai-review.yml` ревьюируемого репозитория.
5. Пример вызывает `maxsharlaev/autoreview-bot/.github/workflows/ai-review-trigger.yml@main`. Если Actions не видит этот репозиторий, вставьте `steps` из `.github/workflows/ai-review-trigger.yml` вместо `uses:`.
6. Настройте `on.pull_request.branches` и либо `paths`, либо `paths-ignore`, но не оба ([TROUBLESHOOTING.md](TROUBLESHOOTING.md#github-actions-в-ревьюируемом-репозитории)).

`ci.yml` этого репозитория ревью не запускает, только тесты сервиса. Фильтры Action и allowlist сервиса — отдельные уровни: зелёный API без запуска Action означает, что нужно проверить `paths`/`branches`/draft.

<!-- section: option-b-direct-webhook -->
### Вариант B: прямой webhook

Webhook GitHub App (или репозитория) на `/api/v1/pull-request`. Каждая доставка должна быть подписана `GITHUB_WEBHOOK_SECRET` (`X-Hub-Signature-256`). Никогда не кладите секрет в URL. Чеклист: [GITHUB_SETUP.md](GITHUB_SETUP.md).

Оба триггера на одном репозитории не создают дублирующих прогонов для одного SHA (см. [API.md](API.md#гарантии-конкурентности)), но удваивают запросы.

<!-- section: admin-control-ui-optional -->
## Admin control UI (опционально)

Опциональная статическая панель на **`ADMIN_UI_BASE_PATH`** (по умолчанию **`/control/`**, не `/admin`). В `.env`: `ADMIN_API_ENABLED=true` и `ADMIN_UI_ENABLED=true` (один только UI на старте отвергается). Образ api кладёт Next.js export в `/app/admin_ui_out` (`ADMIN_UI_DIST`). Путь — **build-arg**: он вшивается в статику при `docker compose build` (или rebuild) `api`. После смены `ADMIN_UI_BASE_PATH` в `.env` пересоберите образ `api` и recreate контейнер — одного restart/recreate недостаточно, в бандле останется старый path. Runtime env должен совпадать с build-arg.

В проде — TLS, чтобы работал `ADMIN_COOKIE_SECURE=true` (default). Cookie сессии `SameSite=Strict`: UI и API на одном origin. Для локального plain HTTP: `ADMIN_COOKIE_SECURE=false` и открывайте UI через порт api (например `http://127.0.0.1:8000/control/`), а не отдельный порт Next без same-origin proxy.

<!-- section: observability-your-stack -->
## Наблюдаемость (ваш стек)

Приложение **не** отправляет метрики и логи само; их забирает ваш скрейпер.

1. Prometheus: влейте [observability/prometheus-scrape.yml](../../observability/prometheus-scrape.yml). API: `api:8000` (или host/IP при скрейпинге снаружи Docker-сети). Worker: Prometheus должен быть в Docker-сети стека (или иметь явную маршрутизацию в неё); job worker'а находит все реплики через `dns_sd_configs` по имени сервиса `worker`. Чтобы скрейпить worker с хоста, добавьте `docker-compose.override.yml` с `ports: ["127.0.0.1:9100:9100"]` для `worker` (см. [UPGRADE.md](UPGRADE.md)); тогда worker нельзя масштабировать. Оставьте имена job `open-pr-review-api` / `open-pr-review-worker`.
2. Правила: [observability/alerts.yml](../../observability/alerts.yml): `OpenPrReviewWorkerDown`, `OpenPrReviewWorkerTargetDown`, `OpenPrReviewApiDown`, `OpenPrReviewCodexQuota`, `OpenPrReviewQueueNotDraining`, `OpenPrReviewStaleReviews`.
3. Для backend `container` также добавьте [prometheus-scrape-model-proxy.yml](../../observability/prometheus-scrape-model-proxy.yml) в `scrape_configs` и [alerts-model-proxy.yml](../../observability/alerts-model-proxy.yml) в `rule_files` рядом с общими правилами. После перезагрузки Prometheus проверьте `up{job="open-pr-review-model-proxy"} == 1` и наличие правила `OpenPrReviewModelProxyDown` в **Status → Rules**. При `in_process` эти два файла пропустите.
4. Grafana: импортируйте [observability/grafana/dashboards/autoreview-bot.json](../../observability/grafana/dashboards/autoreview-bot.json). UID datasource'ов по умолчанию — `prometheus` и `loki`; направьте их на свои.
5. Логи: ваш агент (Promtail/Alloy) читает stdout `api` и `worker`. Compose задаёт `OPEN_PR_REVIEW_SERVICE` (`api` / `worker`), которое попадает в поле `service` JSON-логов (`LOG_FORMAT=json`). Клиента Loki в сервисе нет; панель логов дашборда остаётся пустой, пока ваш агент не отправляет логи в Loki.

`GET /api/v1/ops/status` (Bearer `REVIEW_API_KEY`) даёт снимок очереди без Grafana.

<!-- section: acceptance-criteria -->
## Критерии приёмки

- [ ] `GET /health` и `GET /is-ready` отвечают на имени хоста сервиса.
- [ ] `/metrics` и порты Postgres/Redis недоступны снаружи.
- [ ] Prometheus скрейпит api и worker (`up{job="open-pr-review-worker"} == 1`).
- [ ] Дашборд импортирован; алерты загружены в Prometheus.
- [ ] На тестовом **открытом, не draft** PR из allowlist:
  - лог worker'а: `worker ready` → `job start` → `codex start` → `job done` / `review_finished`;
  - в PR есть sticky-комментарий с маркером `<!-- open-pr-review -->`;
  - `GET /api/v1/ops/status` не показывает `CODEX_QUOTA` / `CODEX_AUTH` среди недавних ошибок.
- [ ] Повтор того же SHA переиспользует прогон (webhook или Action с `force: false`).
- [ ] `./scripts/stack.sh restart worker` / `.\scripts\stack.ps1 restart worker` сохраняет очередь. Никогда не выполняйте `./scripts/stack.sh down -v` / `.\scripts\stack.ps1 down -v` на production без резервной копии томов.
- [ ] [Чеклист hardening](../../SECURITY.md#deployment-hardening-checklist) выполнен.

API `202`, но комментария нет: [TROUBLESHOOTING.md](TROUBLESHOOTING.md) (`ops/status`, квота модели, PAT Contents, allowlist).

<!-- section: several-owners -->
## Несколько owner'ов

Чтобы обслуживать ещё одну организацию GitHub из того же деплоя, добавьте блок `owners:` в `config.yaml` и его переменные `OWNER_<ID>_*` в `.env`, затем пересоздайте `api` и `worker`. Пока вы этого не сделали, ничего не меняется: деплой без `owners:` сохраняет одного owner'а `default` и пишет `owner=default`. Всё остальное: [MULTI_OWNER.md](MULTI_OWNER.md).

<!-- section: manual-real-model-e2e -->
## Manual real-model E2E (opt-in)

Happy-path проверка, что ревью через backend **container** + **model-proxy** завершается с реальной upstream-моделью. Skipped unless you set `OPR_REAL_MODEL_E2E=1`. **Never runs in CI** (forced skip when a standard CI indicator is set — `CI`, `GITHUB_ACTIONS`, `JENKINS_URL`, `TF_BUILD`, `TEAMCITY_VERSION`, `GITLAB_CI`, `BUILDKITE`, `CIRCLECI` — even with the flag; CI stays green without any model key).

GitHub Actions проверяет SSE на локальном имитаторе провайдера с закреплённым образом ревью. На коммите `906eecf` обе проверки прошли: при исчерпании квоты Codex сделал один запрос, а при ошибке сервера повторил запрос. [Лог CI](https://github.com/maxsharlaev/autoreview-bot/actions/runs/47649850117/job/146083131616#step:7:1)

<!-- section: real-model-e2e-prerequisites -->
### Prerequisites

- Docker Engine available to the host (same as local `stack up`).
- A **separate low-limit** OpenAI-issued API key used **only** for this test (the E2E hard-codes `PROXY_PROVIDER=openai` and `api.openai.com`; only one upstream provider is implemented).
- Put that key in `model-proxy.env` as `OPENAI_API_KEY=...` (gitignored; copy from `model-proxy.env.example`). The test reads **only** that file (ambient `OPENAI_API_KEY` is ignored). Do **not** put the key in `.env` for this test path, and never commit it.
- Optional: `OPR_REAL_MODEL` (default `gpt-4o-mini`) to pick a cheap chat model.

<!-- section: real-model-e2e-how-to-run -->
### How to run

From the repo root (PowerShell):

```powershell
$env:OPR_REAL_MODEL_E2E = "1"
# key must be in model-proxy.env only (ambient OPENAI_API_KEY ignored)
python -m pytest tests/test_real_model_e2e.py -q
```

Bash:

```bash
# key must be in model-proxy.env only (ambient OPENAI_API_KEY ignored)
OPR_REAL_MODEL_E2E=1 python -m pytest tests/test_real_model_e2e.py -q
```

Without the flag the test is collected and skipped (safe for CI / full suite).

The E2E talks only to the **local** Docker daemon (do not point `DOCKER_HOST` at a shared/remote daemon for this test). Only **one** real-model E2E run per host at a time (OS exclusive lock; a second run fails fast). If a run crashes, leftover containers labeled `opr.e2e=1` are removed on the next run after the lock is acquired; or remove the listed containers manually. Review containers are scoped by `opr.job_id` (the launcher does not set `opr.e2e`).

<!-- section: real-model-e2e-expected-cost -->
### Expected cost

One short review against a small fixture (default `gpt-4o-mini`, low reasoning). Expect on the order of **a few cents** per run; use a key with a hard spend cap.

<!-- section: real-model-e2e-what-it-checks -->
### What it checks

- Launcher + model-proxy + real `Dockerfile.review` image path completes with `status=ok` and schema-valid JSON.
- Review container env has `CODEX_API_KEY` starting with `opr_job_` and **no** `OPENAI_API_KEY` / upstream `sk-` value in the launch spec.
- Proxy / launcher logs and model-proxy `/metrics` do **not** contain the upstream key value (asserted without printing it).

No TTL / negative-path coverage here — happy path only.

<!-- section: after-rollout -->
## После выката

| Действие | Как |
| --- | --- |
| Перезапустить worker | `./scripts/stack.sh restart worker` / `.\scripts\stack.ps1 restart worker`; очередь Redis сохраняется |
| Изменить `.env` / `config.yaml` | `./scripts/stack.sh compose up -d --force-recreate api worker` / `.\scripts\stack.ps1 compose -- up -d --force-recreate api worker` |
| Резервная копия | Том `postgres_data`; Redis — очередь, а не источник истины |
| Авария | `down -v` удаляет базу и очередь |
| Обновление | [UPGRADE.md](UPGRADE.md) |

Дежурство: [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

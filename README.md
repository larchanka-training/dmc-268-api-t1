# DMC-268 API (Team 1)

Бэкенд на FastAPI для агента автоматического код-ревью.

Архитектура и модель данных: [`docs/BACKEND_ARCHITECTURE.md`](docs/BACKEND_ARCHITECTURE.md),
[`docs/erd.md`](docs/erd.md). Требования к поведению живут в `openspec/specs/` и меняются
только через OpenSpec-change.

## Задачи

Доска команды — GitHub Project [`dmc-268-t1`](https://github.com/orgs/larchanka-training/projects/7).
Бэкендовые тикеты заводятся в этом репозитории, фронтовые — в
[`dmc-268-ui-t1`](https://github.com/larchanka-training/dmc-268-ui-t1/issues). Доска собирает
и те, и другие.

## Правила разработки и агенты

Критичный минимум — в [`AGENTS.md`](AGENTS.md). Детали лежат в `.agents/`:

| Что | Где |
|---|---|
| Правила стека: команды, слои, швы, тесты | [`.agents/rules/backend.md`](.agents/rules/backend.md) |
| Ветки, задачи, пул-реквесты, работа с замечаниями | [`.agents/rules/git-and-pr.md`](.agents/rules/git-and-pr.md) |
| Скиллы: TDD, ревью, пул-реквест, миграции | [`.agents/skills/`](.agents/skills/) |
| Шаблоны кода и тестов | [`.agents/templates/backend/`](.agents/templates/backend/) |

Свой инструмент каждый подключает локально — каталоги инструментов не коммитятся:

```bash
ln -s ../.agents/skills .claude/skills    # или .cursor/, .codex/, .opencode/
openspec init --tools <tool>              # то же самое, если инструмент поддержан
ln -s AGENTS.md CLAUDE.md                 # Claude Code читает CLAUDE.md
```

Симлинк, а не копия: копия разойдётся с оригиналом на первой же правке. Antigravity исключение —
он читает `.agents/skills` сам.

Актуальную документацию библиотек агент берёт из [context7](https://context7.com) — MCP-сервера,
который отдаёт документацию нужной версии. Подключение тоже личное, конфиг MCP не коммитится:

```bash
claude mcp add --scope user --transport http context7 https://mcp.context7.com/mcp   # Claude Code
npx ctx7 setup --cursor                    # или --claude, --opencode
```

Для остальных инструментов — [инструкция context7](https://context7.com/docs/resources/all-clients).
Ключ API необязателен, с ним выше лимиты. Правило, когда сверяться с документацией, — в
[`.agents/rules/backend.md`](.agents/rules/backend.md), «Документация библиотек и проверка на
практике».

Системные промпты ревью-агента, которого мы разрабатываем, —
[`prompts/review/README.md`](prompts/review/README.md).

## Требования

- Python 3.14, версия зафиксирована в `.python-version` и проверяется через `requires-python`.
  `uv` скачает его сам; системный `python3`, скорее всего, другой версии.
- [uv](https://docs.astral.sh/uv/) для зависимостей.
- PostgreSQL, чтобы запускать сервис и интеграционные тесты.

## Установка

```bash
uv sync --all-extras
uv run pre-commit install   # перед каждым коммитом гоняет ruff, mypy, lint-imports и openspec validate (нужен Node)
```

## Запуск

### Самый короткий путь: Docker Compose

```bash
cp .env.example .env
docker compose up
```

Поднимает API, воркер и кабинет вместе с PostgreSQL и RabbitMQ. Сначала PostgreSQL
отчитывается о готовности, затем одноразовый сервис `migrate` применяет миграции
(`alembic upgrade head`) и завершается с кодом 0; API и воркер стартуют только
после этого, поэтому миграции идут один раз, а не при каждом старте API. Порты
(`8000`, `8080`, `5432`, `5672`, `6379`) опубликованы только на `127.0.0.1`: с других
машин стек недоступен. API отдаётся на `localhost:8000`, `GET /health` отвечает
`{"status": "ok"}`. Кабинет открывается на `localhost:8080`: образ интерфейса собирается из
репозитория `dmc-268-ui-t1`, nginx кабинета проксирует `/api/` на API. Войти через GitHub
можно только с реквизитами App в `.env` (ниже) и `PUBLIC_ORIGIN=http://localhost:8080`;
без них открываются лендинг и страница статуса. Данные PostgreSQL остаются в именованном томе и переживают
`docker compose down` / `up`; чтобы стереть их, добавьте `-v` к `down`.

Воркеру нужен `LLM_BACKEND` (см. раздел о модели ниже): без него он не стартует.

**Демо-режим.** В `.env.example` включён `DEMO_MODE=true`: после миграций одноразовый
сервис `seed` (`python -m app.worker.seed_demo`) записывает демо-данные — два репозитория,
запросы на изменение и прогоны с шагами и находками, — и кабинет на `localhost:8080`
показывает их без входа и без GitHub App. Демо — только чтение: подключить репозиторий,
запустить прогон или пополнить баланс без входа нельзя (`401`), дифф демо-прогона не
строится. Если App в `.env` настроен, вход через GitHub работает как обычно, и вошедший
видит только свои настоящие данные. Выключить — `DEMO_MODE=false`. На стенде демо-режим
запрещён: `infra/` не передаёт `DEMO_MODE` приложению стенда.

Сколько ждать. Job `compose-smoke` в CI поднимает стек на чистом раннере, без кэша образов, и
пишет в summary прогона холодный старт: `docker compose up -d --wait` целиком (сборка образов,
скачивание, готовность всех сервисов) и старт API (от запуска контейнера до записи uvicorn
«Application startup complete.»). Размер образа API — в summary job'а `image`. Порога нет:
раннеры GitHub шумят, цифры — чтобы заметить регресс после новой зависимости. Базовая точка —
медиана трёх прогонов `compose-smoke`:

| Что | Значение | Когда |
|---|---|---|
| Образ API: `docker image inspect` `.Size` / `docker save \| gzip` | 77,49 / 77,01 MiB | 2026-11-18, `a2f25188` |
| `docker compose up -d --wait`, холодный | 52,5 с (50,3 · 52,5 · 56,8) | 2026-11-18, `a2f25188` |
| Старт API | 2,5 с (1,9 · 2,5 · 2,9) | 2026-11-18, `a2f25188` |

Обе цифры образа — сжатый размер, а не место на диске. Docker на раннере хранит образы в
containerd image store (в логе сборки — `unpacking to …` и attestation manifest): там
`docker image inspect` отдаёт размер контента, то есть сжатых слоёв, а `docker save | gzip`
пережимает уже сжатые слои, поэтому значения почти совпадают. Распакованный размер
`collect` не меряет.

Redis — локальная инфраструктура без потребителей: из API и воркера в него никто
не ходит, поэтому по умолчанию он не поднимается. Нужен — включите профиль:
`docker compose --profile redis up -d redis`. Он понадобится первой же задаче,
которой нужны идемпотентность, rate limiting или кэш (см.
`docs/BACKEND_ARCHITECTURE.md`, «Добавление Redis»).

### Путь без лишних зависимостей: свой PostgreSQL

Сервис читает `DATABASE_URL` и без него не стартует. Таблицы он не создаёт:
схема появляется через миграции. Полный список переменных, которые читает
процесс, — в [`.env.example`](.env.example); скопируйте его в `.env`, если не
хотите экспортировать их руками. Секрет вебхуков там — `local-dev-secret`, тот же,
что в `docker-compose.yml`: заглушка для локального запуска, с настоящей GitHub App
его заменяют на webhook secret из её настроек.

```bash
docker run -d --name dmc268-db -p 5432:5432 \
  -e POSTGRES_USER=dmc -e POSTGRES_PASSWORD=dmc -e POSTGRES_DB=dmc268 \
  postgres:18-alpine

export DATABASE_URL="postgresql+psycopg://dmc:dmc@localhost:5432/dmc268"

uv run alembic upgrade head
uv run uvicorn app.main:app --reload
```

`GET /health` отвечает `{"status": "ok"}`. Контракт API строится из кода: сервер отдаёт схему по
`/openapi.json` и в Swagger UI на `/docs`, её экспорт лежит в `docs/openapi/openapi.json` — по нему
фронтенд генерирует типы. После правки ручки или модели ответа обновите экспорт, CI проверяет, что
он свежий:

```bash
uv run python scripts/export_openapi.py           # записать docs/openapi/openapi.json
uv run python scripts/export_openapi.py --check   # то же, что в CI: rc=1, если файл устарел
```

Ручки `/api/v1`, кроме вебхуков, входа и статуса сервиса, требуют сессию. Для входа через GitHub
нужны `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET` и `PUBLIC_ORIGIN`
(см. `.env.example`), а callback `<PUBLIC_ORIGIN>/api/v1/auth/github/callback`
должен быть зарегистрирован в настройках GitHub App. `PUBLIC_ORIGIN` — origin, на
котором браузер открывает и кабинет, и API (на стенде они за одним nginx). Локально
`http://localhost:8000` из `.env.example` подходит, когда API открывают напрямую.
Для кабинета с настоящим бэкендом (`VITE_USE_MOCK_API=false`, dev-сервер на `:3000`
проксирует `/api` сюда) ставьте `http://localhost:3000`.
Cookie сессии ставится с `Secure`: вход работает по HTTPS и на `localhost`, по
голому HTTP на другом хосте — нет.

### Статус сервиса

`GET /api/v1/status` — публичная ручка страницы статуса, без сессии: сводное состояние и
состояние API, воркера и очереди (`operational`, `degraded`, `outage`, `unknown`). Источник —
сработавшие критические алерты Prometheus (`infra/README.md`, «Алерты»), адрес — настройка
`PROMETHEUS_URL`. Не задана, Prometheus недоступен или ответил не по формату — всё `unknown`,
ответ всё равно `200`. Оценка кэшируется в процессе API на 15 секунд; пока один запрос её
обновляет, остальные получают прошлую, и `checked_at` старше на время проверки. В docker compose адрес
по умолчанию — `http://prometheus:9090`: статус настоящий с профилем `observability`, без него —
`unknown`.

### Ключ шифрования токенов пользователя

При входе сервис сохраняет токен пользователя GitHub App (user access token, а если у
App включено истечение токенов — и refresh token) при сессии: по нему GitHub отдаёт
список репозиториев, доступных пользователю. В базе токен лежит только зашифрованным
(AES-256-GCM, таблица `provider_tokens`), ключ — настройка `USER_TOKEN_ENCRYPTION_KEY`:
32 случайных байта в base64.

```bash
openssl rand -base64 32        # ключ для .env или для секрета стенда
# стенд: секрет, который deploy.yml передаёт в TF_VAR_user_token_encryption_key
openssl rand -base64 32 | gh secret set USER_TOKEN_KEY_DMC268_T1 -R larchanka-training/dmc-268-api-t1
```

Ключ не задан — вход отвечает `/login?error=provider_unavailable` (токен открытым не
пишется никогда), ключ битый — API не стартует и называет настройку, не печатая
значение. На стенде без секрета `USER_TOKEN_KEY_DMC268_T1` падает уже `tofu apply`.
Смена ключа делает сохранённые токены нечитаемыми: ручки репозиториев отвечают `401`,
сессия закрывается, пользователь входит заново. Сессии, открытые до хранения токенов,
ведут себя так же.

Тот же стек — PostgreSQL, RabbitMQ и контейнеры API и воркера — описан ещё раз в
[`infra/`](infra/README.md), для сервера. Два описания одного стека уже дважды
разъезжались и ломали стенд, поэтому факты, которые обязаны совпадать (миграции
до приёма трафика, точка монтирования тома PostgreSQL, что публикуется наружу),
вынесены в спеку `openspec/specs/backend-delivery/`. Правя одно описание,
сверьтесь со вторым.

Если вы создавали базу на более ранней ревизии этой ветки, удалите её и создайте
заново. Базовую миграцию исправили на месте, пока она ещё не была смёржена,
поэтому старая база заявляет ревизию `0001`, но содержит ограничения в том виде,
в каком они были до исправления.

## Локальный запуск против настоящего GitHub

Весь бэкенд на своей машине — API, воркер, PostgreSQL, RabbitMQ и Ollama — со своей GitHub App и
туннелем для вебхуков: PR в тестовом репозитории получает ревью от локального воркера.

```bash
make run-local    # проверить и поднять всё; чего не хватает - перечислит с подсказкой
make stop-local   # остановить API, воркер и туннель
```

Своя dev App, а не командная: командная, перенаправленная на туннель, отрезает стенд от вебхуков.
Настройка App, вход, подключение репозитория и разбор сбоев — [`docs/LOCAL_RUN.md`](docs/LOCAL_RUN.md).

## Тесты

Всё, что ниже адаптеров, чистое, так что большей части тестов ничего не нужно.

Короткие команды - в `Makefile`, список - `make help`: `make check` (проверки job lint как в CI),
`make test-db` (сам поднимет PostgreSQL и RabbitMQ из compose и базу `dmc268_test`), `make test-all`
(весь набор как в CI), `make sandbox-demo` (первый прогон песочницы воркера одной командой), `make sandbox` (песочница воркера с локальной Ollama), `make run-worker` и т. д.
Флаги pytest или песочницы передаются через `ARGS`: `make test-db ARGS="-k migration -x"`.
Тесты с брокером идут в отдельный vhost `dmc268_test` (`make test-queue-vhost`), а не в `/` стека разработки.
`make run-api`, `make run-worker` и `make migrate` берут настройки из `.env`: процессу make передаёт только
то, что вы задали явно - в команде (`make run-worker LLM_BACKEND=ollama`) или в окружении оболочки.

```bash
uv run pytest                                       # чистые тесты, база не нужна
TEST_DATABASE_URL=... TEST_RABBITMQ_URL=... uv run pytest   # вместе с адаптерами, брокером и E2E
```

Схемы ответа модели держат порог 100% строк и ветвей, считанный только по их собственным тестам
(шаг CI в job `lint`, #275); новая ветвь в валидации ответа модели без теста роняет CI. Локально —
`make cov-llm-schema`, он же входит в `make check`. Порог меряет ветви кода, а не ограничения
полей (`min_length`, `ge`, `extra="forbid"` исполняются при импорте): их держит тест, который
требует случай отказа для каждого поля схемы (`tests/application/test_llm_schema.py`).

Маркеры `live`, `eval` и `load` исключены в `addopts` (`pyproject.toml`), поэтому
ключ `-m` в обычном прогоне не нужен: явный `-m` перекрывает это исключение.

Тесты, которым нужен PostgreSQL, помечены `integration` и пропускаются, если
`TEST_DATABASE_URL` не задан; сквозным (`tests/e2e/`), обвязке eval и малому
нагрузочному прогону нужен ещё и RabbitMQ в `TEST_RABBITMQ_URL`.
Тест алярма брокера (`tests/queue/test_broker_blocked.py`) включает алярм памяти
через `docker exec` в контейнере RabbitMQ: имя или идентификатор контейнера —
в `TEST_RABBITMQ_CONTAINER`, без него тест пропускается.

В CI пропуск — провал: шаг pytest идёт с `PYTEST_FAIL_ON_SKIP=1`, и плагин
`tests/strict_skips.py` (подключён в `addopts`) завершает прогон с кодом 1, если хоть один тест
пропущен, и перечисляет пропущенные. Локально так же — той же переменной:

```bash
PYTEST_FAIL_ON_SKIP=1 TEST_DATABASE_URL=... TEST_RABBITMQ_URL=... TEST_RABBITMQ_CONTAINER=... uv run pytest
```

Этому правилу нужен кластер PostgreSQL без мигрированной dev-базы, как в CI. Роль `dmc268_monitor`
кластерная, и ревизия 0017 даёт ей права в каждой мигрированной базе: если рядом с `dmc268_test`
мигрирована `dmc268` (`make migrate`), снять роль из тестовой базы нельзя, и два теста отката
ревизии 0013 (`tests/db/test_pg_monitor_role_migration.py`) пропускаются — `make test-all`
красный. Остальные тесты базы проходят и так.

Эта переменная намеренно не `DATABASE_URL`, и никакого отката на неё нет.
Подготовка тестовой базы удаляет её схему, так что если направить тесты на базу,
с которой работает сервис, она окажется пустой. Выделите тестам отдельную:

```bash
createdb dmc268_test
export TEST_DATABASE_URL="postgresql+psycopg://dmc:dmc@localhost:5432/dmc268_test"
```

Роли, под которой идёт подключение, нужно право создавать роли: один из тестов
создаёт роль, чтобы проверить, что пароль в percent-encoding корректно проходит
через `alembic.ini`.

Живые тесты (`tests/live/`, маркер `live`) ходят в настоящий EUrouter и платные, поэтому основной прогон CI их исключает.
Их запускает workflow `LLM live` (`.github/workflows/llm-live.yml`) с ключом организации - секрет `AI_DMC268_T1` и переменная `AI_DMC268_URL` - на pull request и push, меняющих код модели или промпты, и вручную (`gh workflow run "LLM live"`).
Запросы в них синтетические: код проверяемых репозиториев наружу не уходит.
Без ключа тесты пропускаются; локально с ключом:

```bash
EUROROUTER_API_KEYS=... EUROROUTER_BASE_URL=https://api.eurouter.ai/api/v1 \
EUROROUTER_MODEL=glm-5.3 EUROROUTER_REASONING_EFFORT=low uv run pytest -m live tests/live
```

Сквозной стенд (`tests/e2e/stack.py`) прогоняет подписанный вебхук через API, базу, RabbitMQ и воркер до публикации в GitHub; GitHub подменён на уровне HTTP, модель - за портом.
На нём же стоят eval правил и нагрузочный прогон; сценарии и результаты - в [`docs/testing/RULES_E2E_REPORT.md`](docs/testing/RULES_E2E_REPORT.md).

- Eval правил на живой модели (маркер `eval`): `gh workflow run "LLM eval"` или локально с ключами EUrouter и сервисами `uv run pytest -s -m eval tests/eval`; отчёт - в `EVAL_REPORT_DIR`.
- Полный нагрузочный прогон (маркер `load`): `gh workflow run Load` или локально `uv run pytest -s -m load tests/load`; профиль и пороги - переменными `LOAD_*` (см. `tests/load/test_load.py`).
- Chaos-сьют (маркер `chaos`): job `chaos` в CI на каждом PR, локально с сервисами `uv run pytest -m chaos tests/chaos`; сценарии отказов, регрессии и security-аудита - в [`docs/testing/SECURITY_AND_REGRESSION_REPORT.md`](docs/testing/SECURITY_AND_REGRESSION_REPORT.md).

### Локальный прогон воркера без инфраструктуры

Настоящий воркер и пайплайн ревью на мок-PR, без Docker, PostgreSQL, RabbitMQ и GitHub — нужна только
локальная Ollama. Начать отсюда — `make sandbox-demo`: проверит окружение (`make sandbox-doctor`),
поставит зависимости, поднимет Ollama, скачает модель и прогонит мок-PR; остановить поднятую так
Ollama — `make sandbox-down`.

```bash
make sandbox-demo
```

Кейс корпуса — `make sandbox`: поднимет Ollama, если она не отвечает, скачает модель и прогонит кейс:

```bash
make sandbox CASE=04-users-sql-injection
```

Свои мок-данные, режимы без модели (`make sandbox-stub`, `sandbox-oracle`, `sandbox-script`), все ключи
и коды выхода — [`tests/sandbox/README.md`](tests/sandbox/README.md).

Что tree-sitter отдаёт модели из AST, офлайн и без модели, — `make sandbox-outline-demo`,
подробно — [`tests/sandbox/outline/README.md`](tests/sandbox/outline/README.md).

## Проверки

```bash
uv run ruff check .      # стиль
uv run mypy .            # типы, строгий режим на app/
uv run lint-imports      # правило слоёв, см. документ по архитектуре
```

`lint-imports` роняет сборку, когда модуль импортирует что-то из внешнего слоя,
например когда что-нибудь в `app/domain` тянется к SQLAlchemy. `mypy` работает в
строгом режиме по `app/`; для `tests/` действует послабление
(`[[tool.mypy.overrides]]` в `pyproject.toml`), потому что стиль pytest —
нетипизированные фикстуры и `def test_x():` — там норма. Все три проверки, как и `openspec validate --strict`,
работают и как хуки `pre-commit` (`uv run pre-commit install`, см. «Установка»),
и в CI.

## Миграции

```bash
uv run alembic upgrade head        # применить
uv run alembic downgrade base      # откатить, ничего после себя не оставив
uv run alembic heads               # должна быть ровно одна
```

Сгенерированные миграции проходят ревью перед коммитом. Соглашения и рецепт с
`ALTER TYPE` для расширения enum описаны в документе по архитектуре.

## Настройки GitHub App

Сервис работает через одно GitHub App. Если меняете приложение или создаёте своё, выставьте все
поля из таблицы в [`docs/GITHUB_APP.md`](docs/GITHUB_APP.md), раздел «Настройки приложения»:
пропущенное поле не ломает старт, а молча отключает часть работы. Там же описано, чем грозит
«Any account» и как сменить приложение на стенде.

## Регистрация репозитория

Что такое приложение, установка и подключение, кто что настраивает и почему в списке не все
репозитории пользователя — [`docs/GITHUB_APP.md`](docs/GITHUB_APP.md).

Вебхуки репозиториев, которых нет в системе, сервис игнорирует: регистрацию
по вебхуку спека запрещает — её выполняет отдельная операция с авторизацией.

Основной путь — кабинет, страница «Репозитории». Список — `GET /api/v1/repositories`: все
репозитории установок GitHub App, которые пользователь видит на GitHub, подключённые и нет;
его отдаёт сам GitHub по токену пользователя, сохранённому при входе, с правами на каждый
репозиторий. Поля строки и `install_url` (кнопка «Добавить репозитории из GitHub», slug — из
`GET /app`) описаны в контракте, `docs/openapi/openapi.json`.

Включить ревью — `POST /api/v1/repositories`: только с правом admin или maintain, проверка —
два запроса к GitHub, репозиторий по id токеном пользователя и установка приложения на нём.
Выключить — `DELETE /api/v1/repositories/{id}`, с теми же правами: запись и история прогонов
остаются; на вебхук `pull_request` прогона нет, а на head ставится проверка `success`
«Ревью выключено в сервисе» (см. «Merge gate»); на `pull_request_review_thread` тред
записывается, а на head ставится та же проверка. Повторный `POST` включает его обратно с
прежним `id`. Возврат с экрана установки — Setup URL `GET /api/v1/auth/github/setup`: после
установки (`setup_action=install`) при «Only select repositories» подключает выбранные
репозитории, где у пользователя admin или maintain и которых в сервисе ещё нет, только с `state`
из `install_url` этой сессии; после изменения установки (`update`) только обновляет список. Прописывается в настройках
GitHub App (см. `docs/GITHUB_APP.md`, «Настройки приложения»). Запросы идут из лимита
пользователя, `installation_id` не хранится. Нужен ключ `USER_TOKEN_ENCRYPTION_KEY` (см. «Ключ
шифрования токенов пользователя»); разрешений App сверх **Metadata: read** список не требует.
Истёкший user access token сервис обновляет сам по refresh token.

Для разработки, без кабинета и установленного App, репозиторий можно внести вручную:

```bash
psql "$DATABASE_URL" -c "
  INSERT INTO repositories (id, provider, provider_id, full_name,
                            default_branch, auto_review_enabled)
  VALUES (gen_random_uuid(), 'github', '<числовой id репозитория>',
          '<owner>/<имя>', '<ветка по умолчанию>', true);"
```

Числовой `id` и `full_name` репозитория — из API хостинга (`GET /repos/{owner}/{repo}`).
Повторная вставка того же `(provider, provider_id)` упадёт на уникальном
индексе `uq_repositories_provider_id` — повторное внесение невозможно по
конструкции.

## Правила ревью и разрешения GitHub App

Воркер довыбирает через contents API `.review/rules.md` (с коммита целевой
ветки PR) и изменённые файлы (с `head_sha`) для AST-окружения, поэтому GitHub
App нужно разрешение **Contents: read**. Без него прогон падает: дифф берётся
через `GET /repos/{r}/compare/…`, а ему тоже нужен Contents (см.
[`docs/GITHUB_APP.md`](docs/GITHUB_APP.md), «Настройки приложения»). Если
недоступен только `.review/rules.md`, правила уходят в дефолтный фоллбэк
(`rules.status = unavailable`).
Формат правил — [`prompts/review/custom-rules.md`](prompts/review/custom-rules.md),
лимиты сборки контекста (`CONTEXT_MAX_TOKENS`, `DIFF_MAX_BYTES`, `RULES_MAX_BYTES`,
`AST_MAX_FILES`, …) — в [`app/config.py`](app/config.py).

## Merge gate

После публикации ревью бот ставит на `head_sha` check run `dmc-268-ai-review`: `failure`,
пока открыт тред с замечанием не ниже порога `min_severity` из настроек репозитория (по
умолчанию `critical`), иначе `success`; порог назван в заголовке проверки. Когда тред
закрывают, бот пересчитывает проверку сразу по текущему порогу, нового пуша не нужно; сама
смена порога стоящую проверку не меняет. У репозитория с выключенным ревью
(`DELETE /api/v1/repositories/{id}`) прогона нет ни на `opened` и `synchronize`, ни на
`edited` со сменой целевой ветки, но бот ставит на head `success` «Ревью выключено в сервисе»:
иначе с обязательной проверкой каждый новый PR висел бы в «Expected — Waiting for status».
Сбой GitHub на вебхуке PR не повторяется, проверка появится со следующим push. Закрытие треда у
выключенного тоже ставит эту проверку, а не пересчёт по тредам, но без этой защиты: при сбое GitHub
вебхук отвечает `502`, и GitHub переотправит доставку. После повторного включения
head, запушенный в выключенный период, остаётся с проверкой «Ревью выключено» до следующего
push. Само выключение к GitHub не ходит:
открытый PR, где проверка уже красная, разблокирует push или закрытие треда. При
`auto_review_enabled = false` в настройках путь тот же, только проверка — «Авторевью выключено в
настройках»; выключенный в сервисе репозиторий важнее настройки. Для этого App нужно разрешение
**Checks: write** и подписка на событие `pull_request_review_thread`. Мердж блокирует только обязательная проверка, и делать её
обязательной надо **с источником — нашим App**. Проверку «по имени» закрывает любой check run
с тем же именем, например из workflow автора PR с `checks: write`, и любой commit status от
того, у кого есть право записи. С источником GitHub не даст смёржить, если статус выставил
кто-то другой.

PR из форка от авторов вне `OWNER`, `MEMBER` и `COLLABORATOR` (по `author_association` из
вебхука) бот не ревьюит, и проверки `dmc-268-ai-review` на таком PR нет: это временная защита
ключа модели, до биллинга. PR из ветки самого репозитория ревьюится всегда: запушить её может
только тот, у кого есть право записи, а скрытое членство в организации GitHub пишет в вебхук
как `CONTRIBUTOR`. Если проверка обязательная, такой PR смёржит
только admin в обход правила.

В интерфейсе: Settings → Rules → Rulesets → New branch ruleset → Require status checks
to pass → Add checks → `dmc-268-ai-review`, источник — наш App вместо «Any source». App
появляется в списке источников, только когда он недавно ставил check run в этом
репозитории: сначала прогоните ревью на любом PR. Через API источник задаёт
`integration_id` — id App (переменная репозитория `APP_ID_DMC268_T1`, у нас `5262828`):

```bash
gh api -X POST repos/<owner>/<repo>/rulesets --input - <<'EOF'
{
  "name": "Merge gate ревью-бота",
  "target": "branch",
  "enforcement": "active",
  "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
  "rules": [{
    "type": "required_status_checks",
    "parameters": {
      "strict_required_status_checks_policy": false,
      "required_status_checks": [
        {"context": "dmc-268-ai-review", "integration_id": 5262828}
      ]
    }
  }]
}
EOF
```

Обязательную проверку проходят `success`, `neutral` и `skipped`, блокируют `failure`,
`action_required` и незавершённый check (`in_progress`). Наш бот ставит `in_progress`,
`success` и `failure`. «Details» у check прогона открывает этот прогон в кабинете
(`PUBLIC_ORIGIN/reviews/{id}`), у check паузы ссылки нет.

Пока ревью идёт, на head «Идёт ревью» (`in_progress`): его ставит воркер, когда берёт прогон.
Кроме открытых `critical`, бот блокирует head ещё в трёх случаях:

- **Сменилась целевая ветка PR.** Прежний `success` проверял дифф против другой ветки,
  поэтому приём сразу ставит на head «Идёт ревью», не дожидаясь воркера. Блокировку снимает
  только ревью нового диффа. Прогон, который шёл по старой ветке, отменяется и ничего не
  публикует.
- **Ревью не удалось.** Если последний прогон на head упал, бот ставит `failure` «Ревью не
  удалось», и на первом ревью коммита тоже: иначе «Идёт ревью» висел бы. Повторного ревью сам
  не запускает: блокировку снимает новый push или ручной запуск по ссылке из check. Так же
  завершается прогон, задачу которого не удалось поставить в очередь.
- **Воркер умер посреди ревью.** Примерно через 30 минут без прогресса (6 часов, если задача
  потерялась в очереди) очистка ставит тот же check, узнав номер установки у GitHub по репозиторию
  прогона, и один раз на коммит сама запускает ревью заново. Это best-effort: перезапуска нет, если
  GitHub или очередь недоступны, PR закрыт, его head сменился или ревью на паузе. Если на коммите
  уже был упавший прогон, снова нужен push или ручной запуск.

Закрытие треда пересчитывает gate, только когда последний прогон на head в статусе
`completed`. Пока ревью идёт или упало, закрытие треда блокировку не снимает.

Проверено на практике (2026-10-24, временный ruleset в этом репозитории): `success` с тем же
именем от пользователя проверку с источником не закрывает, `success` от нужного App —
закрывает. Но `failure` с тем же именем от любого, у кого есть право записи, мердж
блокирует: обойти gate так нельзя, придержать — можно.

## Модель

Воркер обращается к модели через адаптер, который выбирает `LLM_BACKEND`; без этой переменной воркер не стартует.

- `stub` - заглушка без похода к модели: прогон доходит до `completed` с пустым ревью. Её выбирает `.env.example`; у `docker compose` значения по умолчанию нет.
- `ollama` - локальная модель в нашей сети (`OLLAMA_BASE_URL`, `OLLAMA_MODEL`).
- `eurorouter` - hosted-провайдер Eurorouter основным и единственным (`EUROROUTER_BASE_URL` только на `https://`, `EUROROUTER_MODEL`, `EUROROUTER_API_KEYS`): код проверяемых репозиториев уходит ему на каждом прогоне. Так работает стенд — Ollama там нет (#245).

Локальная модель поднимается профилем compose:

```bash
docker compose --profile ollama up -d
docker compose exec ollama ollama pull qwen2.5-coder:7b
# в .env: LLM_BACKEND=ollama, OLLAMA_MODEL=qwen2.5-coder:7b
docker compose up -d worker
```

Фоллбэком после локальной модели Eurorouter подключается при `LLM_BACKEND=ollama` и `LLM_HOSTED_FALLBACK=true` вместе с `EUROROUTER_BASE_URL`, `EUROROUTER_MODEL` и `EUROROUTER_API_KEYS` (ключи через запятую).
С `LLM_BACKEND=eurorouter` фоллбэк не сочетается.
`EUROROUTER_REASONING_EFFORT` (`low`, `medium`, `high`) добавляет `reasoning_effort` в запрос к Eurorouter; пусто — параметр не отправляется: модель, которая его не знает, шлюз может отвергнуть. Стенд, `llm-live` и eval берут модель и параметр из `.github/eurorouter-model` и `.github/eurorouter-reasoning-effort` (#267). Оба способа отправляют код проверяемых репозиториев за пределы нашей сети; какие провайдеры включены, воркер пишет в лог при старте.

Окно модели (`LLM_CONTEXT_WINDOW_TOKENS`) должно вмещать пакет контекста (`CONTEXT_MAX_TOKENS`), системный промпт и резерв ответа (`LLM_MAX_OUTPUT_TOKENS`): иначе воркер не стартует.
Все переменные с пояснениями - в [`.env.example`](.env.example).

## Трассировка

API и воркер пишут спаны OpenTelemetry: HTTP-запрос, вызовы GitHub и модели,
запросы к базе, публикация в очередь и обработка в воркере по этапам — один
трейс на прогон; его trace id клиент видит в `X-Trace-ID`. По умолчанию спаны
никуда не уходят. Посмотреть их локально:

```bash
OTEL_TRACES_EXPORTER=console uv run uvicorn app.main:app --reload
OTEL_TRACES_EXPORTER=console uv run python -m app.worker
```

`OTEL_SERVICE_NAME` переопределяет имя сервиса (`dmc-268-api`, `dmc-268-worker`),
`OTEL_SDK_DISABLED=true` выключает трассировку. Атрибуты спанов SQL и httpx — стабильные
имена semconv (`db.query.text`, `http.request.method`, `url.full`): без
`OTEL_SEMCONV_STABILITY_OPT_IN` код ставит `database,http` сам. Экспорт в хранилище
трейсов — #89.
Это телеметрия для команды: данные прогона для кабинета — длительность, токены,
шаги — берутся из базы.

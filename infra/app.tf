# Приложение: контейнеры api и worker из образа API в реестре.
# Миграции сюда не входят: их применяет шаг деплоя до `tofu apply`
# (.github/scripts/deploy/migrate.sh) с окружением из выхода migrate_env.

# Образ собирается и публикуется в CI, контейнеры ссылаются на него по digest
# (`api_image` без него не пройдёт проверку). Ресурса docker_image у образа
# API нет: его замена на каждом коммите шла уже после остановки старого API и
# добавляла к простою pull (6 с в деплое #202). Скачивает образ шаг деплоя
# «Скачать образ API» по той же ссылке до полного apply, и провайдер создаёт контейнер из готового
# образа: сам он тянет образ, только если того нет на сервере (README.md,
# «Деплой»).
#
# В ссылке контейнера только digest, без тега: атрибут image сравнивается
# строкой, и новый тег при том же digest пересоздавал бы api и worker (в CI тег
# — commit sha, новый на каждом коммите). Тег остаётся в api_image для лога и
# summary деплоя.
locals {
  api_image_ref = join("@", regex("^(.+?)(?::[\\w][\\w.-]{0,127})?@(sha256:[0-9a-f]{64})$", var.api_image))
}

resource "docker_container" "api" {
  name    = "dmc268-api"
  image   = local.api_image_ref
  restart = "unless-stopped"

  # Остановка api: SIGTERM и ожидание. Худший случай — 5 с graceful shutdown
  # (рвутся потоки SSE), затем lifespan shutdown. В uvicorn он начинается после
  # окна --timeout-graceful-shutdown и им не ограничен, поэтому его время
  # прибавляется к 5 с. Сначала Container.aclose закрывает очередь — до 4 с:
  # join потока heartbeat 1 с плюс 3 с на lock и закрытие соединения
  # (RabbitMQJobQueue.close). Затем shutdown_tracing закрывает три провайдера
  # телеметрии последовательно (трейсы, метрики, логи), и у каждого батча свой
  # таймаут 4 с (OTEL_EXPORTER_OTLP_TIMEOUT в local.telemetry_env). Очереди
  # батчей capped 512 (OTEL_BSP/BLRP_MAX_QUEUE_SIZE там же): худший замер при
  # лежащем коллекторе — 9,5 с вместо 17–18 с с очередью по умолчанию, когда
  # 15 с не хватало и api получал SIGKILL со спанами (замечание ревью PR #130).
  # Итого 5 + 4 + 9,5 = 18,5 ≤ 20. destroy_grace_seconds — то же окно при
  # пересоздании провайдером; 20 с — как у stop_grace_period api в
  # docker-compose.yml.
  stop_timeout          = 20
  destroy_grace_seconds = 20

  # Наш образ: пользователь не root (USER в Dockerfile), приложение ничего не
  # пишет на диск, поэтому файловая система только для чтения и без capabilities.
  # Те же ограничения у миграций — флаги docker run в migrate.sh.
  read_only     = true
  tmpfs         = { "/tmp" = "rw,noexec,nosuid,size=64m" }
  security_opts = ["no-new-privileges:true"]
  init          = true
  memory        = 512
  memory_swap   = 512
  log_driver    = "json-file"
  log_opts      = local.log_opts

  capabilities {
    drop = ["ALL"]
  }

  # Миграции к этому моменту уже применены шагом деплоя.
  depends_on = [
    docker_container.postgres,
    docker_container.rabbitmq,
  ]

  # API — единственный, кто стоит в обеих сетях: запросы приходят из сети
  # входа, база и брокер — в сети данных. Сеть входа не internal: через неё
  # же API ходит в GitHub (OAuth, метаданные PR), и на ней опубликован порт
  # на петле для отладки.
  networks_advanced {
    name = docker_network.dmc268.name
  }

  networks_advanced {
    name = docker_network.backend.name
  }

  # Реквизиты GitHub App: VCS-шлюз у вебхуков (метаданные PR) и у воркера,
  # OAuth и origin — у входа и проверки сессии, ключ токенов пользователя — у
  # входа и ручек репозиториев. Телеметрия — local.telemetry_env: со включённым
  # стеком логи, трейсы и метрики идут по OTLP в коллектор, а страница статуса
  # читает алерты Prometheus (local.status_env).
  env = concat(local.app_env, local.telemetry_env, local.status_env, [
    "OTEL_RESOURCE_ATTRIBUTES=${local.telemetry_resource},service.instance.id=dmc268-api",
    "GITHUB_APP_ID=${var.github_app_id}",
    "GITHUB_APP_PRIVATE_KEY=${var.github_app_private_key}",
    "GITHUB_APP_CLIENT_ID=${var.github_app_client_id}",
    "GITHUB_APP_CLIENT_SECRET=${var.github_app_client_secret}",
    "PUBLIC_ORIGIN=${var.public_origin}",
    # Ключ шифрования токенов пользователя GitHub — только API: воркер их не читает.
    "USER_TOKEN_ENCRYPTION_KEY=${var.user_token_encryption_key}",
    # Приём оплаты Stripe — тоже только API; пустые — приём выключен.
    "STRIPE_WEBHOOK_SECRET=${var.stripe_webhook_secret}",
    "STRIPE_API_KEY=${var.stripe_api_key}",
    "INCREMENTAL_REVIEW_ENABLED=${var.incremental_review_enabled}",
  ])

  ports {
    internal = 8000
    external = var.api_port
    ip       = var.bind_ip
  }

  # Apply считает API выкаченным, только когда тот healthy: провайдер после
  # создания контейнера опрашивает его состояние и роняет apply, если healthy
  # не наступил за wait_timeout. Ждёт он только при создании, поэтому
  # повторный деплой без замены API не замедляет. Здоровый API становится
  # healthy за секунды (start_interval ниже); 90 с — запас медленному старту.
  wait         = true
  wait_timeout = 90

  # /health существует именно для этого. Без healthcheck Docker знает только,
  # что процесс не завершился, и зависший uvicorn остался бы живым в его
  # представлении до следующего деплоя. Значения — в local.api_healthcheck.
  healthcheck {
    test           = local.api_healthcheck.test
    interval       = local.api_healthcheck.interval
    timeout        = local.api_healthcheck.timeout
    retries        = local.api_healthcheck.retries
    start_period   = local.api_healthcheck.start_period
    start_interval = local.api_healthcheck.start_interval
  }

  # Правку healthcheck провайдер 4.6.0 планирует обновлением на месте, но
  # Docker не меняет healthcheck запущенного контейнера: diff остаётся вечным,
  # а проверка — старой (проверено на Docker 29.9.2). Поэтому любая правка
  # healthcheck пересоздаёт API.
  lifecycle {
    replace_triggered_by = [terraform_data.api_healthcheck.output]
  }
}

# Healthcheck API отдельным значением: от него пересоздаётся контейнер API
# (replace_triggered_by), потому что на месте провайдер его не меняет.
#
# start_interval — частота проверок в start_period: без него первая проверка
# шла бы через interval, и wait ждал бы 30 с даже здоровый API. Длительности
# — в формате Go, в котором провайдер читает их обратно ("2s", "30s", "1m0s"):
# "1m" давал бы вечный diff. curl в образе нет, python есть. start_period не
# короче wait_timeout: всё ожидание выката идёт с проверкой раз в секунду, и
# медленный старт не ждёт следующей проверки через interval (до 30 с простоя,
# а у края wait_timeout — упавший apply). Здоровый API healthy через секунду.
locals {
  api_healthcheck = {
    test = [
      "CMD-SHELL",
      "python -c \"import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)\"",
    ]
    interval       = "30s"
    timeout        = "5s"
    retries        = 3
    start_period   = "1m30s"
    start_interval = "1s"
  }
}

resource "terraform_data" "api_healthcheck" {
  input = local.api_healthcheck
}

# Экземпляры воркера (#99). Все потребляют одну очередь: прогон захватывает
# один воркер (спека job-queue), а prefetch 1 не даёт одному забрать две
# задачи, пока другой простаивает. Первый сохраняет имя dmc268-worker — то же,
# что до масштабирования, — следующие получают номер: dmc268-worker-2,
# dmc268-worker-3. Ключ for_each — имя контейнера: план называет экземпляр,
# который создаётся или удаляется, а уменьшение worker_replicas снимает
# последние номера, не трогая первые. Имена по этому правилу ищут и проверка
# деплоя (.github/scripts/deploy/check-worker.sh), и алерты (local.worker_rules).
locals {
  worker_names = [for i in range(var.worker_replicas) : i == 0 ? "dmc268-worker" : "dmc268-worker-${i + 1}"]
}

# До #99 воркер был один и жил в состоянии по адресу без ключа: moved
# переносит его в первый экземпляр, и контейнер от этого не пересоздаётся. На
# стенде перенос делает раньше infra.sh (`tofu state mv`): с непроведённым
# переносом targeted-план базы и брокера не строится.
moved {
  from = docker_container.worker
  to   = docker_container.worker["dmc268-worker"]
}

# Воркер: тот же образ, что у API, другая команда. Портов нет: с остальным
# стеком он говорит только через очередь и базу (`backend-delivery`), наружу —
# исходящими запросами к GitHub API за диффом, правилами и файлами.
resource "docker_container" "worker" {
  for_each = toset(local.worker_names)

  name    = each.key
  image   = local.api_image_ref
  restart = "unless-stopped"
  command = ["python", "-m", "app.worker"]

  # По SIGTERM воркер дорабатывает сообщение в работе. Худший случай — два
  # вызова модели (ревью и верификатор) × LLM_TIMEOUT_SECONDS (300) ×
  # LLM_MAX_ATTEMPTS (2) × провайдеры (два с фоллбэком), плюс минута на GitHub
  # и базу. stop_timeout — для docker stop, destroy_grace_seconds — для
  # пересоздания: без него провайдер удаляет контейнер сразу SIGKILL. Окно у
  # всех экземпляров одно, а пересоздаёт их apply параллельно (parallelism 10
  # по умолчанию больше потолка worker_replicas): ожидание выката — одно окно,
  # а не по окну на экземпляр (timeout-minutes job deploy в deploy.yml).
  stop_timeout          = local.worker_stop_seconds
  destroy_grace_seconds = local.worker_stop_seconds

  # Те же основания, что у api: образ один.
  read_only     = true
  tmpfs         = { "/tmp" = "rw,noexec,nosuid,size=64m" }
  security_opts = ["no-new-privileges:true"]
  init          = true
  memory        = 512
  memory_swap   = 512
  log_driver    = "json-file"
  log_opts      = local.log_opts

  capabilities {
    drop = ["ALL"]
  }

  # Как у API: воркер пишет в ту же схему, а миграции уже применены шагом
  # деплоя. Готовности брокера depends_on не ждёт; если воркер поднялся
  # раньше, он упадёт на подключении и рестарт поднимет его снова.
  depends_on = [
    docker_container.postgres,
    docker_container.rabbitmq,
  ]

  networks_advanced {
    name = docker_network.backend.name
  }

  networks_advanced {
    name = docker_network.egress.name
  }

  # Секрет вебхука воркеру не нужен, но без него не загрузятся общие
  # настройки; убрать его можно, когда настройки API и воркера разделятся.
  # Реквизиты App нужны: сборка контекста довыбирает дифф, `.review/rules.md`
  # и изменённые файлы через VCS-шлюз.
  # Адаптер модели: без LLM_BACKEND воркер не стартует, и деплой падает на
  # проверке устойчивой работы. Eurorouter подключается вторым флагом
  # llm_hosted_fallback или основным при llm_backend = eurorouter: в обоих
  # случаях код проверяемых репозиториев уходит hosted-провайдеру
  # (docs/BACKEND_ARCHITECTURE.md, модель угроз).
  # Телеметрия — local.telemetry_env, как у api выше; service.instance.id —
  # имя экземпляра: ряды метрик экземпляров не сливаются в один.
  env = concat(local.app_env, local.telemetry_env, [
    "OTEL_RESOURCE_ATTRIBUTES=${local.telemetry_resource},service.instance.id=${each.key}",
    "GITHUB_APP_ID=${var.github_app_id}",
    "GITHUB_APP_PRIVATE_KEY=${var.github_app_private_key}",
    # Ссылка из check run на прогон в кабинете (#295): check run ставит в основном воркер.
    "PUBLIC_ORIGIN=${var.public_origin}",
    "LLM_BACKEND=${var.llm_backend}",
    "OLLAMA_BASE_URL=${var.ollama_base_url}",
    "OLLAMA_MODEL=${var.ollama_model}",
    "LLM_HOSTED_FALLBACK=${var.llm_hosted_fallback}",
    "EUROROUTER_BASE_URL=${var.eurorouter_base_url}",
    "EUROROUTER_MODEL=${var.eurorouter_model}",
    "EUROROUTER_API_KEYS=${var.eurorouter_api_keys}",
    # Пусто - Settings читает как «не задано».
    "EUROROUTER_REASONING_EFFORT=${var.eurorouter_reasoning_effort}",
    # Баланс сверяет только воркер, API показывает его и без флага.
    "BILLING_ENABLED=${var.billing_enabled}",
    "INCREMENTAL_REVIEW_ENABLED=${var.incremental_review_enabled}",
  ])
}

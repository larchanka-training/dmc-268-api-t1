# Общие значения стека: ротация логов, окружение процессов из образа
# приложения, телеметрия (экспорт и версия сервиса) и грейс-период остановки
# воркера.

locals {
  # Ротация логов: без неё json-file растёт, пока не кончится диск сервера.
  # Три файла по 10 МБ на контейнер хватает, чтобы разобрать падение после деплоя.
  log_opts = {
    "max-size" = "10m"
    "max-file" = "3"
  }

  # Логи контейнеров без SDK (postgres, его реплика, rabbitmq) при включённом
  # стеке: драйвер fluentd шлёт их в коллектор логов на петле хоста; зачем
  # async — infra/README.md, «Логи контейнеров». Доли секунды сохраняют порядок
  # строк ERROR/DETAIL/STATEMENT одной секунды; из тега коллектор берёт
  # service.name. Буфер в памяти dockerd — 10 000 записей, кэш docker logs —
  # те же потолки, что в log_opts.
  fluentd_log_opts = {
    "fluentd-address"              = "tcp://127.0.0.1:24224"
    "fluentd-async"                = "true"
    "fluentd-sub-second-precision" = "true"
    "fluentd-buffer-limit"         = "10000"
    "cache-max-size"               = "10m"
    "cache-max-file"               = "3"
    "tag"                          = "{{.Name}}"
  }

  # Версия сервиса для телеметрии — тег образа API: deploy.yml публикует образ
  # с тегом по sha коммита, а git внутрь образа не попадает, поэтому версия
  # приходит окружением (OTEL_RESOURCE_ATTRIBUTES). Тег — между последним
  # двоеточием и концом или «@дайджестом»: реестр с портом
  # (localhost:5000/repo:sha) и формат с дайджестом (repo:tag@sha256:hex —
  # после #204) не ломают разбор (замечание ревью PR #130).
  service_version = try(
    regex(":(?P<tag>[^/:@]+)@", var.api_image)["tag"],
    regex(":(?P<tag>[^/:@]+)$", var.api_image)["tag"],
    "unknown",
  )

  # Экспорт телеметрии сервисами приложения (change add-observability-stack):
  # коллектор в той же сети, логи и трейсы с метриками идут по OTLP. Таймаут
  # OTLP меньше окна graceful shutdown API (5 с), чтобы выгрузка спанов при
  # остановке успевала даже при недоступном коллекторе (замечание из #89).
  # Python SDK читает таймаут в СЕКУНДАХ, вопреки спеке OTel (мс).
  # Стек выключен — список пуст: SDK без OTEL_*_EXPORTER ничего не отправляет
  # и в лог ошибок не пишет, а concat в env api и воркера не ломается.
  telemetry_env = var.observability_enabled ? [
    "OTEL_TRACES_EXPORTER=otlp",
    "OTEL_METRICS_EXPORTER=otlp",
    "OTEL_LOGS_EXPORTER=otlp",
    "OTEL_EXPORTER_OTLP_ENDPOINT=http://dmc268-otelcol:4318",
    "OTEL_EXPORTER_OTLP_TIMEOUT=4",
    # Потолки очередей батч-процессоров спанов (BSP) и логов (BLRP). При
    # остановке shutdown_tracing закрывает три провайдера телеметрии
    # последовательно, и у каждого батча свой таймаут 4 с
    # (OTEL_EXPORTER_OTLP_TIMEOUT выше): с очередью по умолчанию недоставленный
    # батч досылается все 4 с, и замер ревью PR #130 при лежащем коллекторе
    # давал 17–18 с — окно stop_timeout = 15 у api рвалось SIGKILL-ом. Очередь
    # 512 записей — 9,5 с на всё: вместе с graceful и закрытием очереди
    # влезает в стоп-окно api (сумма — в infra/app.tf у stop_timeout).
    "OTEL_BSP_MAX_QUEUE_SIZE=512",
    "OTEL_BLRP_MAX_QUEUE_SIZE=512",
  ] : []

  # Страница статуса (GET /api/v1/status, change add-status-page) читает
  # сработавшие алерты у Prometheus стека: он в сети данных вместе с API
  # (observability.tf). Только API — воркеру статус не нужен. Стек выключен —
  # переменной нет, и статус сервиса — unknown без запросов.
  status_env = var.observability_enabled ? [
    "PROMETHEUS_URL=http://dmc268-prometheus:9090",
  ] : []

  # Общая часть OTEL_RESOURCE_ATTRIBUTES; service.instance.id каждый контейнер
  # дописывает своим стабильным именем (см. env ниже): случайный UUID на
  # процесс растил бы в Prometheus серии exported_instance — ресурс
  # конвертируется в лейблы рядов.
  telemetry_resource = "service.version=${local.service_version},deployment.environment.name=${var.deployment_environment_name}"

  # Образы стека наблюдаемости — те же версии, что в docker-compose.yml:
  # конфиги в observability/ общие. Зафиксированы дайджестом манифест-листа
  # (multi-arch, разрешён `docker buildx imagetools inspect <имя:тег>`) —
  # одинаково в обоих местах; тег в комментарии рядом, обновление образа —
  # осознанная замена дайджеста в обоих файлах с чтением breaking changes.
  otelcol_image       = "otel/opentelemetry-collector-contrib@sha256:c5918f78992ee73b0d6f0e599423ac5ec52dd5d9726733114d6eca53d5a32ed5"
  loki_image          = "grafana/loki@sha256:0db216b630ae1f348a1584c67f3cead8b4c1fc839169a39501db664744158e28"
  tempo_image         = "grafana/tempo@sha256:64e2fbd56d9c2b3412a4b430a58ea59e91a670b1e75f920a0c702213ad145044"
  prometheus_image    = "prom/prometheus@sha256:fa3302279710be2f21a8301ec17a8b4f2301fd829bd113839b3b6b02b6f191a2"
  grafana_image       = "grafana/grafana@sha256:dbbc38ea21103cefb50396340cd88afec779c7e070b0a7bf5a75b4ce46651d3f"
  node_exporter_image = "quay.io/prometheus/node-exporter@sha256:d00a542e409ee618a4edc67da14dd48c5da66726bbd5537ab2af9c1dfc442c8a"
  # socket-proxy: доступ otelcol_docker к Docker API без docker.sock — белый список
  # путей в своём шаблоне haproxy (observability/docker-socket-proxy.cfg),
  # минимум прав там же и в комментариях у контейнера в observability.tf.
  docker_socket_proxy_image = "tecnativa/docker-socket-proxy@sha256:3400c429c5f9e1b21d62130fb93b16e2e772d4fb7695bd52fc2b743800b9fe9e"
  # Алерты #100: доставка в Telegram и пробы сервисов (prom/alertmanager:v0.34.2,
  # prom/blackbox-exporter:v0.29.1).
  alertmanager_image = "prom/alertmanager@sha256:39d8bb3966c694a124428a3a88fbcffd40bd069129ecd47c059f8a3f17c55f3b"
  blackbox_image     = "prom/blackbox-exporter@sha256:ea1c7aa3ef3f307cd03e85f34abb604478ccb90b567fc690da0cd9776da76b13"

  # Цель пробы публичного входа (job blackbox-public в prometheus.yml): адрес
  # стенда из public_origin. Без него — пустой список, как в локальном
  # observability/public-targets.yml.
  blackbox_public_targets = var.public_origin == "" ? [] : [{ targets = ["${var.public_origin}/"] }]

  # Экземпляры воркера, которые должны работать (#99): правило записи
  # dmc268:worker_expected — по ряду на имя контейнера из local.worker_names.
  # ContainerDown (alerts.yml) горит по каждому имени без ряда метрик
  # контейнера: сколько воркеров, Prometheus иначе не знает, и пропавший
  # dmc268-worker-2 был бы не виден. Локально и в CI тот же файл —
  # observability/workers.yml с одним dmc268-worker.
  worker_rules = {
    groups = [{
      name = "dmc268-workers"
      rules = [for name in local.worker_names : {
        record = "dmc268:worker_expected"
        expr   = "vector(1)"
        labels = { container_name = name }
      }]
    }]
  }

  # Публичный адрес Grafana (GF_SERVER_ROOT_URL): тот же хост и сертификат,
  # что у кабинета, но свой порт 8443 — значит, свой origin, и XSS в Grafana
  # не читает API кабинета. Порт слушает nginx интерфейса (dmc-268-ui-t1),
  # бэкенд его не публикует — поэтому константа, а не переменная: менять его
  # можно только вместе с фронтом. Слеша на конце и порта у public_origin не
  # бывает — их не пускает проверка переменной. С пустым public_origin
  # root_url — относительный /grafana/, Grafana с ним стартует (проверено на 13.2.4).
  grafana_public_root_url = var.public_origin == "" ? "/grafana/" : "${var.public_origin}:8443/grafana/"

  # Окружение, без которого не загрузятся общие настройки (`load_settings`):
  # его получают оба контейнера из образа приложения — api и worker — и
  # миграции шага деплоя (выход migrate_env). Одно описание вместо трёх копий,
  # чтобы они не разъезжались. Различается только роль в DATABASE_URL:
  # api и worker входят ролью dmc268_app без прав на схему (миграция 0023),
  # миграции — владельцем базы (database_owner_url, выход migrate_env).
  #
  # Хосты — ссылки на контейнеры, а не строки: так migrate_env зависит от базы
  # и брокера, и `tofu apply -target` для них перед миграциями обновляет выход
  # в состоянии. Выход, не зависящий от целевых ресурсов, targeted apply не
  # записывает (проверено на OpenTofu 1.13.2), и миграции получили бы
  # окружение прошлого выката — или никакого на первом.
  database_address   = "${docker_container.postgres.name}:5432/${var.postgres_db}"
  database_owner_url = "postgresql+psycopg://${urlencode(var.postgres_user)}:${urlencode(var.postgres_password)}@${local.database_address}"
  service_env = [
    # %2F — закодированный дефолтный vhost "/": pika разбирает буквальный "//" как пустой vhost.
    "RABBITMQ_URL=amqp://${urlencode(var.rabbitmq_user)}:${urlencode(var.rabbitmq_password)}@${docker_container.rabbitmq.name}:5672/%2F",
    "GITHUB_WEBHOOK_SECRET=${var.github_webhook_secret}",
  ]
  app_env = concat(
    ["DATABASE_URL=postgresql+psycopg://dmc268_app:${urlencode(var.postgres_app_password)}@${local.database_address}"],
    local.service_env,
  )

  # Грейс-период остановки воркера, секунды; обоснование — у docker_container.worker.
  # Очередь review — quorum, и таймаут подтверждения брокера к ней применяется:
  # он задан аргументом потребителя (CONSUMER_TIMEOUT_SECONDS в
  # app/infrastructure/queue/rabbitmq.py, 2 ч) с запасом больше этого грейса,
  # воркер проверяет запас на старте (check_consumer_timeout).
  # Деплой ждёт остановку воркера в `tofu apply`: timeout-minutes job deploy в
  # .github/workflows/deploy.yml обязан быть больше максимума (2460 с) с запасом.
  # Та же формула — у stop_grace_period воркера в docker-compose.yml.
  worker_stop_seconds = 2 * 300 * 2 * (var.llm_hosted_fallback ? 2 : 1) + 60
}

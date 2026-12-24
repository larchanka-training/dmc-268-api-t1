# --- Docker и публикация портов ---

variable "docker_host" {
  type        = string
  description = "URI демона Docker: локально unix:///var/run/docker.sock, для удалённого хоста ssh://user@server."
  default     = "unix:///var/run/docker.sock"
}

variable "bind_ip" {
  type        = string
  description = "Интерфейс, на котором публикуется порт API. Как имя хоста для клиентов не используется."
  default     = "127.0.0.1"

  # Спека backend-delivery: порт API не выходит за пределы сервера. Гарантирует
  # это только петля; ловим ошибку на plan, пока на сервере ничего не изменилось.
  validation {
    condition     = can(regex("^127\\.", var.bind_ip)) || var.bind_ip == "::1"
    error_message = "bind_ip должен быть адресом петли (127.0.0.0/8 или ::1): иначе порт API окажется доступен снаружи."
  }
}

variable "api_port" {
  type        = number
  description = "Порт хоста для HTTP-сервера FastAPI."
  default     = 8000
}

# --- PostgreSQL ---

variable "postgres_user" {
  type        = string
  description = "Пользователь PostgreSQL."
  default     = "dmc268"
}

# Незаданный секрет репозитория приходит в TF_VAR_* пустой строкой. Без
# проверки apply пересоздал бы базу и брокер с пустым паролем, а упал бы
# только минутой позже, на миграциях, — уже со сломанным стендом.
variable "postgres_password" {
  type        = string
  description = "Пароль PostgreSQL. Реальные значения не коммитить."
  sensitive   = true

  validation {
    condition     = var.postgres_password != ""
    error_message = "postgres_password пуст: секрет PG_PASSWORD_DMC268_T1 не задан."
  }
}

# Пароль роли приложения dmc268_app (миграция 0023): под ней api и worker
# входят в базу, миграции — владельцем (postgres_user). Едет в URL
# подключения, поэтому печатный ASCII без пробела (см. infra/README.md, «Смена
# паролей»); дефолта нет — стенд не стартует с локальным паролем.
variable "postgres_app_password" {
  type        = string
  description = "Пароль роли приложения dmc268_app. Реальные значения не коммитить."
  sensitive   = true

  validation {
    condition     = can(regex("^[!-~]{16,}$", var.postgres_app_password))
    error_message = "postgres_app_password пуст, короче 16 символов или с пробелом либо не-ASCII: задайте секрет PG_APP_PASSWORD_DMC268_T1 (openssl rand -hex 24)."
  }
}

variable "postgres_db" {
  type        = string
  description = "Имя базы PostgreSQL."
  default     = "dmc268"
}

# --- Реплика и резервные копии PostgreSQL ---

# Пароль роли replicator. Пустой или короткий — роль без входа, и реплика не
# соберётся; ловим на plan, пока на сервере ничего не изменилось.
variable "postgres_replication_password" {
  type        = string
  description = "Пароль роли replicator, под которой реплика забирает поток с основного сервера. Реальные значения не коммитить."
  sensitive   = true

  validation {
    condition     = length(var.postgres_replication_password) >= 16
    error_message = "postgres_replication_password пуст или короче 16 символов: секрет PG_REPLICATION_PASSWORD_DMC268_T1 не задан."
  }
}

variable "postgres_max_slot_wal_keep_size" {
  type        = string
  description = "Сколько WAL основной сервер держит для отставшей реплики (max_slot_wal_keep_size). Потолок защищает диск от упавшей реплики."
  default     = "2GB"
}

variable "postgres_replica_memory" {
  type        = number
  description = "Потолок памяти реплики, МБ."
  default     = 512
}

variable "backup_keep_days" {
  type        = number
  description = "Сколько суток хранить резервные копии базы."
  default     = 7
}

# --- RabbitMQ ---

variable "rabbitmq_user" {
  type        = string
  description = "Пользователь RabbitMQ."
  default     = "dmc268"
}

variable "rabbitmq_password" {
  type        = string
  description = "Пароль RabbitMQ. Реальные значения не коммитить."
  sensitive   = true

  validation {
    condition     = var.rabbitmq_password != ""
    error_message = "rabbitmq_password пуст: секрет RABBITMQ_PASSWORD_DMC268_T1 не задан."
  }
}

# --- GitHub App, вход пользователей и вебхуки ---

variable "github_app_id" {
  type        = string
  description = "ID GitHub App (GITHUB_APP_ID для контейнеров API и воркера)."
  default     = ""
}

variable "github_app_private_key" {
  type        = string
  description = "Закрытый ключ GitHub App в PEM (GITHUB_APP_PRIVATE_KEY). Реальные значения не коммитить."
  default     = ""
  sensitive   = true
}

variable "github_app_client_id" {
  type        = string
  description = "Client ID GitHub App для входа пользователей (GITHUB_APP_CLIENT_ID). Пустой — вход не работает."
  default     = ""
}

variable "github_app_client_secret" {
  type        = string
  description = "Client secret GitHub App для входа пользователей (GITHUB_APP_CLIENT_SECRET). Не коммитить."
  default     = ""
  sensitive   = true
}

# Без значения по умолчанию и с проверкой формата: стенд без ключа не
# поднимется молча с неработающим входом — apply упадёт здесь же.
variable "user_token_encryption_key" {
  type        = string
  description = "Ключ шифрования токенов пользователя GitHub (USER_TOKEN_ENCRYPTION_KEY): 32 байта в base64, openssl rand -base64 32. Не коммитить."
  sensitive   = true

  validation {
    condition     = can(regex("^[A-Za-z0-9+/]{43}=$", var.user_token_encryption_key))
    error_message = "user_token_encryption_key - 32 байта в base64 (44 символа, openssl rand -base64 32); секрет USER_TOKEN_KEY_DMC268_T1 не задан или битый."
  }
}

# Публичный адрес стенда: на стенде — переменная репозитория PUBLIC_ORIGIN, а
# пока её нет — https://<IP сервера> (deploy.yml, change public-domain-origin).
# Origin браузера — схема и хост без / и пути, сравнение строгое: со слешем
# или путём не совпал бы ни один запрос. Хост — строчными, без точки на конце:
# браузер шлёт Origin в нижнем регистре, и значение должно ровно совпасть с
# https:// + PUBLIC_HOST фронта. Порта нет: Grafana дописывает к хосту свой
# :8443 (local.grafana_public_root_url). Пустой пропускается — локальный apply
# живёт без него; стенду пустой не даёт .github/scripts/deploy/infra.sh.
variable "public_origin" {
  type        = string
  description = "Публичный origin интерфейса https://<хост> строчными, без порта, завершающего / и пути (PUBLIC_ORIGIN): сверка Origin, callback входа и ссылка из check run на прогон. Пустой — изменяющие запросы с сессией получают 403, check run без ссылки."
  default     = ""

  validation {
    condition     = var.public_origin == "" || can(regex("^https://[a-z0-9]([a-z0-9.-]*[a-z0-9])?$", var.public_origin))
    error_message = "public_origin — https://<хост> строчными (домен или IPv4) без порта, точки и / на конце и пути (например https://review.example): переменная репозитория PUBLIC_ORIGIN битая."
  }
}

variable "github_webhook_secret" {
  type        = string
  description = "Общий секрет, которым GitHub подписывает доставки вебхуков (X-Hub-Signature-256). Не коммитить."
  sensitive   = true

  # Пустой секрет — HMAC с ключом, который знает каждый. Приложение такой не
  # примет и не стартует; ловим раньше, на plan.
  validation {
    condition     = var.github_webhook_secret != ""
    error_message = "github_webhook_secret пуст: секрет WEBHOOK_SECRET_DMC268_T1 не задан."
  }
}

# --- Воркеры ---

# Сколько экземпляров воркера забирают задачи из одной очереди (#99): первый —
# dmc268-worker, следующие — dmc268-worker-2, dmc268-worker-3 (local.worker_names
# в app.tf). Потолок 4 — по памяти сервера и соединениям базы: infra/README.md,
# «Масштабирование воркеров».
variable "worker_replicas" {
  type        = number
  description = "Число экземпляров воркера: dmc268-worker, dmc268-worker-2 и далее, от 1 до 4."
  default     = 1
  nullable    = false

  validation {
    condition     = var.worker_replicas >= 1 && var.worker_replicas <= 4 && floor(var.worker_replicas) == var.worker_replicas
    error_message = "worker_replicas — целое от 1 до 4: без воркера ревью не идут, а пятый вышел бы за бюджет памяти сервера и соединений базы (infra/README.md, «Масштабирование воркеров»)."
  }
}

# --- Модель ---

# Без значения по умолчанию: заглушка выбирается только явно, иначе стенд
# молча публиковал бы пустые ревью (спека llm-gateway, «Выбор заглушки явный»).
variable "llm_backend" {
  type        = string
  description = "Адаптер модели воркера (LLM_BACKEND): stub - без похода к модели, ollama - локальная модель, eurorouter - hosted-провайдер основным (код проверяемых репозиториев уходит ему)."

  validation {
    condition     = contains(["stub", "ollama", "eurorouter"], var.llm_backend)
    error_message = "llm_backend - stub, ollama или eurorouter."
  }

  # Зеркало проверки в app/config.py: без реквизитов воркер не стартует, и
  # выкат упал бы уже после пересоздания контейнеров.
  validation {
    # Ключи разбираются так же, как в app/config.py: по запятой, без пустых и пробелов. Адрес
    # только https (иначе код и ключи ушли бы открытым текстом) и не обрезается, как в Settings.
    condition = var.llm_backend != "eurorouter" || (
      startswith(var.eurorouter_base_url, "https://")
      && trimspace(var.eurorouter_model) != ""
      && length([for k in split(",", var.eurorouter_api_keys) : trimspace(k) if trimspace(k) != ""]) > 0
    )
    error_message = "llm_backend = eurorouter требует eurorouter_base_url на https://, непустых eurorouter_model и хотя бы одного ключа в eurorouter_api_keys."
  }
}

# Стенд и есть прод (#97): значение одно и то же у API, воркера и кабинета —
# иначе фильтр по окружению в Grafana разъедется (#108).
variable "deployment_environment_name" {
  type        = string
  description = "deployment.environment.name в OTEL_RESOURCE_ATTRIBUTES сервисов приложения."
  default     = "production"

  validation {
    condition     = var.deployment_environment_name == "production"
    error_message = "Стенд и есть прод (#97): значение должно быть production."
  }
}

# Стек наблюдаемости поднимается только по флагу: локальному apply без него
# хватает памяти, а секреты (пароль админа Grafana, пароль роли мониторинга
# базы) нужны только вместе со стеком — см. валидации у их переменных.
# Деплой стенда включает его (deploy.yml, TF_VAR_observability_enabled).
variable "observability_enabled" {
  type        = bool
  description = "Поднимать стек наблюдаемости: коллектор и его экземпляры метрик и логов контейнеров, Loki, Tempo, Prometheus, Grafana, node-exporter и socket-proxy."
  default     = false
}

# Девять контейнеров стека на VPS — риск из design.md change'а
# add-observability-stack (socket-proxy добавлен позже, cAdvisor заменён
# экземпляром коллектора с docker_stats — #249, коллектор логов — #263);
# потолки памяти без свопа (как у postgres/api выше), прод-размеры поднимаются
# этой переменной.
variable "observability_memory_mb" {
  type = object({
    collector  = number
    loki       = number
    tempo      = number
    prometheus = number
    grafana    = number
    # node_exporter — статический сборщик с фиксированным набором collectors:
    # десятков мегабайт хватает. socket-proxy — haproxy над демоном Docker:
    # несколько соединений receiver docker_stats. collector_docker — экземпляр
    # коллектора только с docker_stats (~15 контейнеров стенда), collector_logs —
    # с приёмом fluentd.
    node_exporter    = number
    docker_proxy     = number
    collector_docker = number
    collector_logs   = number
    # Алерты #100: Alertmanager держит в памяти горящие алерты и тишины,
    # экземпляры blackbox-exporter — по несколько проб раз в 15 с.
    alertmanager    = number
    blackbox        = number
    blackbox_public = number
  })
  description = "Потолки памяти контейнеров стека наблюдаемости, МБ, без свопа."
  default = {
    collector        = 384
    loki             = 768
    tempo            = 768
    prometheus       = 768
    grafana          = 1024
    node_exporter    = 64
    docker_proxy     = 64
    collector_docker = 96
    collector_logs   = 96
    alertmanager     = 64
    blackbox         = 48
    blackbox_public  = 48
  }
}

variable "grafana_port" {
  type        = number
  description = "Порт Grafana на bind_ip для SSH-туннеля (http://localhost:<порт>/grafana/): наружу не публикуется, публичный вход — :8443/grafana/ через nginx интерфейса."
  default     = 3000
}

# Пустой по умолчанию: локальный apply без стека не требует секрета. При
# observability_enabled = true валидация роняет apply — на стенде анонимный
# вход выключен, без учётки Grafana не открыть.
variable "grafana_admin_password" {
  type        = string
  description = "Пароль админа Grafana (GF_SECURITY_ADMIN_PASSWORD). Не коммитить."
  default     = ""
  sensitive   = true

  validation {
    condition     = !var.observability_enabled || length(var.grafana_admin_password) > 0
    error_message = "grafana_admin_password обязателен при observability_enabled = true: анонимный вход в Grafana на стенде выключен (секрет GRAFANA_ADMIN_PASSWORD_DMC268_T1)."
  }
}

# Дефолт — локальные реквизиты compose и дефолт миграции 0013: локальный apply
# поднимается без секрета. Допустим он только при выключенном стеке — при
# observability_enabled = true валидация роняет apply: роль dmc268_monitor
# становится входом в базу, открытым в docker-сети.
variable "postgres_monitor_password" {
  type        = string
  description = "Пароль роли мониторинга базы dmc268_monitor (pg_monitor). Не коммитить."
  default     = "dmc268_monitor"
  sensitive   = true

  validation {
    condition     = length(var.postgres_monitor_password) > 0
    error_message = "postgres_monitor_password не должен быть пустым: миграция 0013 задаёт его роли dmc268_monitor, под ней коллектор снимает метрики базы."
  }

  validation {
    condition     = !var.observability_enabled || var.postgres_monitor_password != "dmc268_monitor"
    error_message = "Дефолт dmc268_monitor допустим только при observability_enabled = false: задайте настоящий пароль (секрет PG_MONITOR_PASSWORD_DMC268_T1)."
  }
}

# Доставка алертов #100 в Telegram. Необязательна: без токена и chat id
# Alertmanager работает и держит алерты, но в Telegram ничего не уходит —
# ошибка доставки только в его логе (infra/README.md, «Алерты»). Заданное
# значение проверяется на формат: опечатка в секрете иначе всплыла бы только
# на первом алерте.
variable "alert_telegram_bot_token" {
  type        = string
  description = "Токен бота Telegram, от имени которого Alertmanager шлёт алерты (bot_token_file); пусто — алерты не доставляются. Не коммитить."
  default     = ""
  sensitive   = true

  validation {
    condition     = var.alert_telegram_bot_token == "" || can(regex("^[0-9]+:[A-Za-z0-9_-]{30,}$", var.alert_telegram_bot_token))
    error_message = "alert_telegram_bot_token — пусто или <id>:<ключ> от @BotFather: секрет TELEGRAM_BOT_TOKEN_DMC268_T1 битый."
  }
}

variable "alert_telegram_chat_id" {
  type        = string
  description = "Chat id канала или группы Telegram для алертов (chat_id_file): число, у групп и каналов отрицательное; пусто — алерты не доставляются."
  default     = ""
  sensitive   = true

  validation {
    condition     = var.alert_telegram_chat_id == "" || can(regex("^-?[0-9]+$", var.alert_telegram_chat_id))
    error_message = "alert_telegram_chat_id — пусто или число: секрет TELEGRAM_CHAT_ID_DMC268_T1 битый."
  }
}

# Dead man's switch алертов (#334): адрес внешнего heartbeat-сервиса, на который
# Alertmanager раз в 5 минут шлёт всегда горящий Watchdog. Необязателен: без него
# стек работает, но падение самого Prometheus или Alertmanager никто не заметит.
# Только https: пинг идёт наружу, а адрес — секрет.
variable "alert_heartbeat_url" {
  type        = string
  description = "URL пинга внешнего heartbeat-сервиса (healthchecks.io и аналоги) для Watchdog (url_file); пусто — пинги не уходят. Не коммитить: по адресу пинг может прислать кто угодно."
  default     = ""
  sensitive   = true

  validation {
    condition     = var.alert_heartbeat_url == "" || can(regex("^https://[^\\s/]+/\\S*$", var.alert_heartbeat_url))
    error_message = "alert_heartbeat_url — пусто или https://<хост>/<путь> без пробелов: секрет ALERT_HEARTBEAT_URL_DMC268_T1 битый."
  }
}

variable "ollama_base_url" {
  type        = string
  description = "Адрес Ollama (OLLAMA_BASE_URL). Контейнер Ollama подключается к сети dmc268-backend — воркер ходит к нему оттуда; к dmc268-egress — только если Ollama сама скачивает модели."
  default     = "http://dmc268-ollama:11434"
}

# Та же проверка есть в настройках приложения (app/config.py), но там она
# срабатывает только на старте воркера — после того как apply пересоздал
# контейнеры. Здесь — на plan, пока на сервере ничего не изменилось.
variable "ollama_model" {
  type        = string
  description = "Модель Ollama (OLLAMA_MODEL); обязательна при llm_backend = ollama."
  default     = ""

  validation {
    condition     = var.llm_backend != "ollama" || var.ollama_model != ""
    error_message = "llm_backend = ollama требует ollama_model."
  }
}

# Зеркало проверки в app/config.py — по той же причине, что у ollama_model. Условие на
# реквизиты Eurorouter то же, что у llm_backend = eurorouter: две копии держать одинаковыми.
variable "llm_hosted_fallback" {
  type        = bool
  description = "Подключить Eurorouter фоллбэком после локальной модели (LLM_HOSTED_FALLBACK). Включение отправляет код проверяемых репозиториев hosted-провайдеру."
  default     = false

  validation {
    condition = !var.llm_hosted_fallback || (
      var.llm_backend == "ollama"
      && startswith(var.eurorouter_base_url, "https://")
      && trimspace(var.eurorouter_model) != ""
      && length([for k in split(",", var.eurorouter_api_keys) : trimspace(k) if trimspace(k) != ""]) > 0
    )
    error_message = "llm_hosted_fallback = true требует llm_backend = ollama, eurorouter_base_url на https://, непустых eurorouter_model и хотя бы одного ключа в eurorouter_api_keys."
  }
}

variable "eurorouter_base_url" {
  type        = string
  description = "Адрес OpenAI-совместимого API Eurorouter (EUROROUTER_BASE_URL)."
  default     = ""
}

variable "eurorouter_model" {
  type        = string
  description = "Модель Eurorouter (EUROROUTER_MODEL)."
  default     = ""
}

# Баланс плательщика перед вызовом модели (review-billing). Без плательщика у
# репозитория прогон получает failure, поэтому включать после назначения плательщиков.
variable "billing_enabled" {
  type        = bool
  description = "Проверять баланс плательщика репозитория перед вызовом модели (BILLING_ENABLED)."
  default     = false
}

# Инкрементальное ревью (change incremental-review): только непроверенные изменения и
# вытеснение прогонов новым push.
variable "incremental_review_enabled" {
  type        = bool
  description = "Инкрементальное ревью у api и воркера (INCREMENTAL_REVIEW_ENABLED)."
  default     = false
}

# Зеркало Literal в app/config.py. Пусто - параметр не уходит в запрос: не каждая
# модель его знает (#267).
variable "eurorouter_reasoning_effort" {
  type        = string
  description = "reasoning_effort в запросе к Eurorouter (EUROROUTER_REASONING_EFFORT); пусто - не отправлять."
  default     = ""

  validation {
    condition     = contains(["", "low", "medium", "high"], var.eurorouter_reasoning_effort)
    error_message = "eurorouter_reasoning_effort - пусто, low, medium или high."
  }
}

# Пополнение баланса через Stripe (change stripe-topup). Пусто — приём оплаты выключен
# (`503 PAYMENTS_DISABLED`), деплой при этом проходит.
variable "stripe_webhook_secret" {
  type        = string
  description = "Signing secret thin-событий Stripe, whsec_... (STRIPE_WEBHOOK_SECRET). Не коммитить."
  default     = ""
  sensitive   = true
}

variable "stripe_api_key" {
  type        = string
  description = "Restricted-ключ Stripe rk_... только на чтение сессий Checkout (STRIPE_API_KEY). Не коммитить."
  default     = ""
  sensitive   = true
}

variable "eurorouter_api_keys" {
  type        = string
  description = "Ключи Eurorouter через запятую (EUROROUTER_API_KEYS). Не коммитить."
  default     = ""
  sensitive   = true
}

# --- Образ API ---

# Digest обязателен: тег перезаписывается, а digest называет ровно тот образ,
# который собрал и проверил этот прогон деплоя. Тег оставлен для читаемости
# лога и summary деплоя (commit sha); контейнеры ссылаются на образ без тега —
# local.api_image_ref в app.tf.
variable "api_image" {
  type        = string
  description = "Ссылка на образ API в реестре с digest: <репозиторий>:<commit sha>@sha256:<digest>."

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.api_image))
    error_message = "api_image должен заканчиваться на @sha256:<64 hex>: образ забирается по digest, а не по тегу."
  }
}

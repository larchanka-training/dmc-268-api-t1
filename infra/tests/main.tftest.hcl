# Логика infra/*.tf и проверки переменных без Docker и без сервера:
# mock-провайдер не ходит к демону, вычисляемые атрибуты он заполняет сам
# (строки — случайные, числа — 0). Запуск: `cd infra && tofu init -backend=false
# && tofu test`.

mock_provider "docker" {}

# Минимальный набор, с которым конфигурация проходит plan. Пароли со
# спецсимволами — чтобы проверка адресов ловила пропущенный urlencode.
variables {
  api_image                     = "ghcr.io/larchanka-training/dmc-268-api-t1:0123abc@sha256:2e0b81d60597f449baa56dc25d355367869d2dca4cd57e866f1e2b52af3eb55f"
  postgres_password             = "p@ss/w:rd"
  postgres_app_password         = "app+p@ss/w:rd-16"
  rabbitmq_password             = "r@bbit#1"
  postgres_replication_password = "repl:ication@pass-16"
  github_webhook_secret         = "webhook-secret"
  user_token_encryption_key     = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
  state_passphrase              = "test-state-passphrase-16+"
  llm_backend                   = "stub"
}

run "app_containers_get_connection_settings" {
  command = plan

  # Хост в адресах — имя контейнера в общей сети: переименование контейнера
  # без правки адреса оставило бы приложение без базы и брокера.
  # api и worker входят ролью приложения без прав на схему (миграция 0023),
  # миграции — владельцем: схему меняют только они.
  assert {
    condition = alltrue([
      for env in concat([docker_container.api.env], [for w in docker_container.worker : w.env]) :
      contains(env, "DATABASE_URL=postgresql+psycopg://dmc268_app:app%2Bp%40ss%2Fw%3Ard-16@${docker_container.postgres.name}:5432/dmc268")
    ])
    error_message = "api и worker должны получать DATABASE_URL роли dmc268_app с закодированным паролем и именем контейнера postgres."
  }

  assert {
    condition = (
      contains(split("\n", output.migrate_env), "DATABASE_URL=postgresql+psycopg://dmc268:p%40ss%2Fw%3Ard@${docker_container.postgres.name}:5432/dmc268")
      && length([for e in split("\n", output.migrate_env) : e if startswith(e, "DATABASE_URL=")]) == 1
    )
    error_message = "Миграции должны получать один DATABASE_URL — владельца базы dmc268."
  }

  # Пароль владельца — только у миграций (и копий с репликой), не у приложения.
  assert {
    condition = alltrue([
      for env in concat([docker_container.api.env], [for w in docker_container.worker : w.env]) :
      length([for e in env : e if strcontains(e, "p%40ss%2Fw%3Ard@") || strcontains(e, "postgresql+psycopg://dmc268:")]) == 0
    ])
    error_message = "Пароль и роль владельца базы не должны попадать в окружение api и worker."
  }

  assert {
    condition = alltrue([
      for env in concat([docker_container.api.env], [for w in docker_container.worker : w.env], [split("\n", output.migrate_env)]) :
      contains(env, "RABBITMQ_URL=amqp://dmc268:r%40bbit%231@${docker_container.rabbitmq.name}:5672/%2F")
    ])
    error_message = "api, worker и миграции должны получать RABBITMQ_URL с закодированным паролем и vhost %2F."
  }

  assert {
    condition = alltrue([
      for env in concat([docker_container.api.env], [for w in docker_container.worker : w.env], [split("\n", output.migrate_env)]) :
      contains(env, "GITHUB_WEBHOOK_SECRET=webhook-secret")
    ])
    error_message = "Без GITHUB_WEBHOOK_SECRET общие настройки приложения не загрузятся."
  }

  # Окружение миграций — общая часть (service_env) плюс свои строки: адрес
  # базы владельцем, телеметрия (трейс деплоя) и пароли ролей.
  assert {
    condition = alltrue([
      for line in local.service_env :
      contains(split("\n", output.migrate_env), line)
    ])
    error_message = "migrate_env должен содержать все строки local.service_env."
  }

  # Шаг паролей ролей не теряется при переносе миграций: пароли едут в
  # migrate_env вместе с миграциями (замечание ревью PR #130).
  assert {
    condition = (
      contains(split("\n", output.migrate_env), "POSTGRES_MONITOR_PASSWORD=${var.postgres_monitor_password}")
      && contains(split("\n", output.migrate_env), "POSTGRES_APP_PASSWORD=${var.postgres_app_password}")
    )
    error_message = "migrate_env должен содержать POSTGRES_MONITOR_PASSWORD и POSTGRES_APP_PASSWORD: шаг паролей ролей едет вместе с миграциями."
  }

  # service.instance.id миграций — стабильное имя dmc268-migrations.
  assert {
    condition = contains(
      split("\n", output.migrate_env),
      "OTEL_RESOURCE_ATTRIBUTES=service.version=0123abc,deployment.environment.name=production,service.instance.id=dmc268-migrations",
    )
    error_message = "migrate_env должен содержать OTEL_RESOURCE_ATTRIBUTES со стабильным service.instance.id миграций."
  }
}

run "secrets_reach_only_their_containers" {
  command = plan

  # Ключ шифрования токенов и client secret нужны только входу в API.
  assert {
    condition = alltrue([
      for env in concat([for w in docker_container.worker : w.env], [split("\n", output.migrate_env)]) : length([
        for e in env : e
        if startswith(e, "USER_TOKEN_ENCRYPTION_KEY=") || startswith(e, "GITHUB_APP_CLIENT_SECRET=")
        || startswith(e, "STRIPE_WEBHOOK_SECRET=") || startswith(e, "STRIPE_API_KEY=")
      ]) == 0
    ])
    error_message = "USER_TOKEN_ENCRYPTION_KEY, GITHUB_APP_CLIENT_SECRET и секреты Stripe не должны попадать в миграции и worker."
  }

  # Без секретов Stripe план проходит, а API получает пустые значения: приём оплаты выключен.
  assert {
    condition = (
      contains(docker_container.api.env, "STRIPE_WEBHOOK_SECRET=")
      && contains(docker_container.api.env, "STRIPE_API_KEY=")
    )
    error_message = "STRIPE_WEBHOOK_SECRET и STRIPE_API_KEY должны доходить до API, пустые - тоже."
  }

  assert {
    condition = (
      contains(docker_container.api.env, "USER_TOKEN_ENCRYPTION_KEY=${var.user_token_encryption_key}")
      && contains(docker_container.worker["dmc268-worker"].env, "LLM_BACKEND=stub")
      && length([for e in docker_container.api.env : e if startswith(e, "LLM_BACKEND=")]) == 0
    )
    error_message = "Ключ токенов — у API, адаптер модели — у воркера, и не наоборот."
  }
}

run "only_api_published_and_only_on_loopback" {
  command = plan

  # Сети по назначению (спека backend-delivery, «Сети стека разделены по
  # назначению»): база, реплика и брокер — только в сети данных, API — во входе
  # и в данных, воркер — в данных и в исходящей. tests/test_infra_isolation.py
  # сверяет то же по тексту; здесь — по плану.
  assert {
    condition = alltrue([
      for c in [
        docker_container.postgres, docker_container.rabbitmq,
        docker_container.replication_setup, docker_container.postgres_replica, docker_container.postgres_backup,
      ] :
      toset([for n in c.networks_advanced : n.name]) == toset([docker_network.backend.name])
    ])
    error_message = "База, реплика, брокер, настройка роли и бэкап — только в сети данных dmc268-backend."
  }

  assert {
    condition = (
      toset([for n in docker_container.api.networks_advanced : n.name]) == toset([docker_network.dmc268.name, docker_network.backend.name])
      && toset([for n in docker_container.worker["dmc268-worker"].networks_advanced : n.name]) == toset([docker_network.backend.name, docker_network.egress.name])
    )
    error_message = "API — во входе dmc268 и в данных; воркер — в данных и в исходящей dmc268-egress, не во входе."
  }

  assert {
    condition     = docker_network.backend.internal == true && docker_network.dmc268.name == "dmc268"
    error_message = "Сеть данных — internal (без выхода наружу); сеть входа сохраняет имя dmc268 — по нему подключается интерфейс."
  }

  assert {
    condition = alltrue([
      for c in concat([
        docker_container.postgres, docker_container.rabbitmq,
        docker_container.replication_setup, docker_container.postgres_replica, docker_container.postgres_backup,
      ], values(docker_container.worker)) :
      length(c.ports) == 0
    ])
    error_message = "Портов на хосте нет ни у кого, кроме API: база и брокер — только во внутренней сети."
  }

  assert {
    condition     = docker_container.api.ports[0].ip == var.bind_ip
    error_message = "API публикуется на bind_ip."
  }

  # Проверка живости ходит на тот порт, который слушает API внутри контейнера.
  assert {
    condition     = strcontains(docker_container.api.healthcheck[0].test[1], "127.0.0.1:${docker_container.api.ports[0].internal}/health")
    error_message = "healthcheck API должен опрашивать /health на внутреннем порту API."
  }
}

run "databases_stop_gracefully" {
  command = plan

  # Без destroy_grace_seconds пересоздание — SIGKILL: база поднимается с
  # восстановлением после аварии, брокер теряет несброшенное.
  assert {
    condition = alltrue([
      for c in [docker_container.postgres, docker_container.rabbitmq, docker_container.postgres_replica] :
      c.stop_timeout == 60 && c.destroy_grace_seconds == 60
    ])
    error_message = "postgres, rabbitmq и реплика останавливаются через SIGTERM: stop_timeout и destroy_grace_seconds по 60 с."
  }
}

run "replica_and_backup_find_their_servers" {
  command = plan

  assert {
    condition = (
      contains(docker_container.postgres_replica.env, "PRIMARY_HOST=${docker_container.postgres.name}")
      && contains(docker_container.postgres_backup.env, "PRIMARY_HOST=${docker_container.postgres.name}")
      && contains(docker_container.postgres_backup.env, "REPLICA_HOST=${docker_container.postgres_replica.name}")
      && contains(docker_container.replication_setup.env, "PGHOST=${docker_container.postgres.name}")
    )
    error_message = "Реплика, бэкап и настройка роли находят серверы по именам контейнеров в сети данных."
  }

  assert {
    condition     = contains(docker_container.postgres.command, "max_slot_wal_keep_size=2GB") && contains(docker_container.postgres.command, "hba_file=/etc/postgresql/pg_hba.conf")
    error_message = "Основной сервер ограничивает WAL под слот реплики и читает pg_hba.conf вне каталога данных."
  }
}

run "replication_password_stays_out_of_commands" {
  command = plan

  # Аргументы видны в `ps` на хосте: пароль реплики — только в окружении.
  assert {
    condition = alltrue([
      for c in [docker_container.replication_setup, docker_container.postgres_replica, docker_container.postgres_backup, docker_container.postgres] :
      length([for a in coalesce(c.command, []) : a if strcontains(a, var.postgres_replication_password)]) == 0
    ])
    error_message = "Пароль роли replicator не должен попадать в аргументы контейнеров."
  }

  assert {
    condition     = contains(docker_container.postgres_replica.env, "REPLICATION_PASSWORD=${var.postgres_replication_password}")
    error_message = "Реплика получает пароль окружением и сама пишет из него passfile."
  }
}

run "worker_grace_covers_one_provider" {
  command = plan

  # 2 вызова × 300 с × 2 попытки × 1 провайдер + 60 с.
  assert {
    condition     = docker_container.worker["dmc268-worker"].stop_timeout == 1260 && docker_container.worker["dmc268-worker"].destroy_grace_seconds == 1260
    error_message = "Без фоллбэка воркер дорабатывает сообщение до 1260 с — и при docker stop, и при пересоздании."
  }
}

run "worker_grace_covers_hosted_fallback" {
  command = plan

  variables {
    llm_backend         = "ollama"
    ollama_model        = "qwen3-coder:30b"
    llm_hosted_fallback = true
    eurorouter_base_url = "https://eurorouter.example/v1"
    eurorouter_model    = "model"
    eurorouter_api_keys = "k1,k2"
  }

  assert {
    condition     = docker_container.worker["dmc268-worker"].stop_timeout == 2460 && docker_container.worker["dmc268-worker"].destroy_grace_seconds == 2460
    error_message = "С фоллбэком провайдеров два, и воркер ждёт до 2460 с."
  }

  assert {
    condition     = contains(docker_container.worker["dmc268-worker"].env, "LLM_HOSTED_FALLBACK=true") && contains(docker_container.worker["dmc268-worker"].env, "OLLAMA_MODEL=qwen3-coder:30b")
    error_message = "Выбор модели доходит до воркера окружением."
  }

  assert {
    condition     = contains(docker_container.worker["dmc268-worker"].env, "BILLING_ENABLED=false")
    error_message = "Без billing_enabled баланс не проверяется."
  }
}

run "incremental_review_is_off_by_default" {
  command = plan

  assert {
    condition     = contains(docker_container.api.env, "INCREMENTAL_REVIEW_ENABLED=false") && contains(docker_container.worker["dmc268-worker"].env, "INCREMENTAL_REVIEW_ENABLED=false")
    error_message = "Без incremental_review_enabled инкрементальное ревью выключено и у api, и у воркера."
  }
}

run "incremental_review_flag_reaches_api_and_worker" {
  command = plan

  variables {
    incremental_review_enabled = true
  }

  assert {
    condition     = contains(docker_container.api.env, "INCREMENTAL_REVIEW_ENABLED=true") && contains(docker_container.worker["dmc268-worker"].env, "INCREMENTAL_REVIEW_ENABLED=true")
    error_message = "incremental_review_enabled доходит до api и воркера окружением."
  }
}

run "billing_flag_reaches_worker" {
  command = plan

  variables {
    billing_enabled = true
  }

  assert {
    condition     = contains(docker_container.worker["dmc268-worker"].env, "BILLING_ENABLED=true")
    error_message = "billing_enabled доходит до воркера окружением."
  }
}

# Масштабирование воркеров (#99). По умолчанию экземпляр один, и у него
# прежнее имя dmc268-worker: на нём держатся алерты, дашборд и состояние стенда
# (moved в app.tf переносит адрес без пересоздания).
run "one_worker_keeps_its_name" {
  command = plan

  assert {
    condition     = toset(keys(docker_container.worker)) == toset(["dmc268-worker"]) && docker_container.worker["dmc268-worker"].name == "dmc268-worker"
    error_message = "По умолчанию воркер один — dmc268-worker, имя первого экземпляра не меняется."
  }

  assert {
    condition     = contains(docker_container.worker["dmc268-worker"].env, "OTEL_RESOURCE_ATTRIBUTES=service.version=0123abc,deployment.environment.name=production,service.instance.id=dmc268-worker")
    error_message = "service.instance.id воркера — имя его контейнера dmc268-worker."
  }
}

# Два экземпляра: первый тот же, второй — dmc268-worker-2. Отличаются только
# именем и service.instance.id; окно остановки, образ, сети и окружение — одни.
run "two_workers_share_everything_but_the_name" {
  command = plan

  variables {
    worker_replicas = 2
  }

  assert {
    condition     = toset(keys(docker_container.worker)) == toset(["dmc268-worker", "dmc268-worker-2"])
    error_message = "worker_replicas = 2 даёт dmc268-worker и dmc268-worker-2."
  }

  assert {
    condition = alltrue([
      for name, c in docker_container.worker :
      c.name == name
      && contains(c.env, "OTEL_RESOURCE_ATTRIBUTES=service.version=0123abc,deployment.environment.name=production,service.instance.id=${name}")
    ])
    error_message = "Имя контейнера и service.instance.id каждого экземпляра — его ключ for_each."
  }

  assert {
    condition = alltrue([
      for c in values(docker_container.worker) :
      c.stop_timeout == 1260 && c.destroy_grace_seconds == 1260
      && c.image == docker_container.worker["dmc268-worker"].image
      && jsonencode(c.command) == jsonencode(["python", "-m", "app.worker"])
      && toset([for n in c.networks_advanced : n.name]) == toset([docker_network.backend.name, docker_network.egress.name])
      && length(c.ports) == 0
      && contains(c.env, "LLM_BACKEND=stub")
    ])
    error_message = "Каждый экземпляр воркера — тот же образ, команда, сети, окно остановки 1260 с и окружение модели, без портов."
  }

  # Окружение отличается только строкой ресурса телеметрии.
  assert {
    condition = (
      setsubtract(docker_container.worker["dmc268-worker"].env, docker_container.worker["dmc268-worker-2"].env)
      == toset(["OTEL_RESOURCE_ATTRIBUTES=service.version=0123abc,deployment.environment.name=production,service.instance.id=dmc268-worker"])
    )
    error_message = "Окружение экземпляров одно, кроме service.instance.id."
  }
}

run "no_workers_rejected" {
  command = plan

  variables {
    worker_replicas = 0
  }

  expect_failures = [var.worker_replicas]
}

# Пятый экземпляр — за бюджетом памяти сервера и соединений базы (README).
run "five_workers_rejected" {
  command = plan

  variables {
    worker_replicas = 5
  }

  expect_failures = [var.worker_replicas]
}

run "fractional_worker_replicas_rejected" {
  command = plan

  variables {
    worker_replicas = 1.5
  }

  expect_failures = [var.worker_replicas]
}

# Контейнеры ссылаются на образ по digest без тега: атрибут image провайдер
# сравнивает строкой, и тег commit sha в ссылке пересоздавал бы api и worker
# на каждом коммите даже при том же digest (#203).
run "app_containers_run_the_api_image_by_digest" {
  command = plan

  assert {
    condition = alltrue([
      for c in concat([docker_container.api], values(docker_container.worker)) :
      c.image == "ghcr.io/larchanka-training/dmc-268-api-t1@sha256:2e0b81d60597f449baa56dc25d355367869d2dca4cd57e866f1e2b52af3eb55f"
    ])
    error_message = "api и worker запускаются из образа api_image по digest, без тега: <репозиторий>@sha256:<digest>."
  }
}

# Ссылка без тега проходит как есть.
run "api_image_without_tag_runs_as_is" {
  command = plan

  variables {
    api_image = "ghcr.io/larchanka-training/dmc-268-api-t1@sha256:2e0b81d60597f449baa56dc25d355367869d2dca4cd57e866f1e2b52af3eb55f"
  }

  assert {
    condition     = docker_container.api.image == var.api_image && docker_container.worker["dmc268-worker"].image == var.api_image
    error_message = "Ссылка <репозиторий>@sha256:<digest> доходит до контейнеров без изменений."
  }
}

# Двоеточие порта реестра — не тег: срезается только тег после последнего «/».
run "registry_port_is_not_a_tag" {
  command = plan

  variables {
    api_image = "localhost:5000/dmc-268-api-t1:0123abc@sha256:2e0b81d60597f449baa56dc25d355367869d2dca4cd57e866f1e2b52af3eb55f"
  }

  assert {
    condition     = docker_container.api.image == "localhost:5000/dmc-268-api-t1@sha256:2e0b81d60597f449baa56dc25d355367869d2dca4cd57e866f1e2b52af3eb55f"
    error_message = "Из localhost:5000/<образ>:<тег>@sha256:<digest> срезается только тег, порт реестра остаётся."
  }
}

# Apply считает API выкаченным, только когда тот healthy: провайдер ждёт
# healthcheck после создания контейнера (wait) и роняет apply по таймауту.
run "api_waits_until_healthy" {
  command = plan

  assert {
    condition     = docker_container.api.wait == true && docker_container.api.wait_timeout == 90
    error_message = "У API нужны wait = true и wait_timeout = 90: иначе apply считает готовым любой запущенный контейнер."
  }

  # Без start_interval первая проверка — через interval (30 с), и wait ждал бы
  # её даже у здорового API. Раз в секунду — healthy через секунду после
  # старта приложения, а не через две (#203).
  assert {
    condition     = docker_container.api.healthcheck[0].start_interval == "1s"
    error_message = "start_interval healthcheck API — 1s: healthy в первую секунду после старта приложения."
  }

  # Длительности — в том виде, в каком провайдер читает их обратно из Docker
  # (time.Duration.String: "2s", "30s", "1m0s"). "1m" или "30000ms" давали бы
  # вечный diff и пересоздание API на каждом деплое: healthcheck — ForceNew.
  assert {
    condition = alltrue([
      for d in [
        docker_container.api.healthcheck[0].interval,
        docker_container.api.healthcheck[0].timeout,
        docker_container.api.healthcheck[0].start_period,
        docker_container.api.healthcheck[0].start_interval,
      ] : can(regex("^(?:[1-5]?[0-9]s|[1-5]?[1-9]m[1-5]?[0-9]s|[1-5]0m[1-5]?[0-9]s|[1-9][0-9]*h[1-5]?[0-9]m[1-5]?[0-9]s)$", d))
    ])
    error_message = "Длительности healthcheck API — в формате Go, как их нормализует провайдер: \"2s\", \"30s\", \"1m0s\"."
  }

  # start_period не короче wait_timeout: всё ожидание выката идёт с проверкой
  # раз в start_interval. Короче — медленный старт у края ожидания ждал бы
  # проверки через interval (30 с), и apply падал бы по таймауту (#214). Формат
  # Go проверен выше: часы, минуты и секунды разбираются из одной строки.
  assert {
    condition = sum([
      for part in regexall("([0-9]+)([hms])", docker_container.api.healthcheck[0].start_period) :
      tonumber(part[0]) * lookup({ h = 3600, m = 60, s = 1 }, part[1])
    ]) >= docker_container.api.wait_timeout
    error_message = "start_period healthcheck API должен быть не короче wait_timeout: иначе медленный старт ждёт проверки через interval у края ожидания."
  }

  # Правку healthcheck провайдер на месте не применяет: API пересоздаётся от
  # terraform_data.api_healthcheck, и описание у них обязано быть одним.
  assert {
    condition = alltrue([
      for k in ["test", "interval", "timeout", "retries", "start_period", "start_interval"] :
      jsonencode(docker_container.api.healthcheck[0][k]) == jsonencode(terraform_data.api_healthcheck.input[k])
    ])
    error_message = "healthcheck API и terraform_data.api_healthcheck должны браться из одного local.api_healthcheck."
  }
}

# Миграции идут сразу после `apply -target` базы: apply обязан вернуться,
# когда база уже отвечает.
run "database_ready_before_migrations" {
  command = plan

  assert {
    condition     = docker_container.postgres.wait == true && length(docker_container.postgres.healthcheck) == 1
    error_message = "У postgres нужны wait = true и healthcheck: без них миграции стартуют против базы, которая ещё не принимает соединения."
  }

  assert {
    condition     = docker_container.rabbitmq.wait == true && length(docker_container.rabbitmq.healthcheck) == 1
    error_message = "У rabbitmq нужны wait = true и healthcheck: без них смена пароля брокера идёт к узлу, который ещё не принимает AMQP."
  }
}

run "public_bind_addresses_rejected" {
  command = plan

  variables {
    bind_ip = "0.0.0.0"
  }

  expect_failures = [var.bind_ip]
}

# Незаданный секрет в CI приходит в TF_VAR_* пустой строкой.
run "empty_secrets_rejected" {
  command = plan

  variables {
    github_webhook_secret         = ""
    postgres_password             = ""
    rabbitmq_password             = ""
    postgres_replication_password = ""
  }

  expect_failures = [var.github_webhook_secret, var.postgres_password, var.rabbitmq_password, var.postgres_replication_password]
}

# Пароль роли приложения: пустой (секрет не задан), короткий или с пробелом —
# отказ на plan; пробел urlencode превратил бы в «+», и API не вошёл бы.
run "empty_app_password_rejected" {
  command = plan

  variables {
    postgres_app_password = ""
  }

  expect_failures = [var.postgres_app_password]
}

run "short_app_password_rejected" {
  command = plan

  variables {
    postgres_app_password = "short-pass-15ch"
  }

  expect_failures = [var.postgres_app_password]
}

run "app_password_with_space_rejected" {
  command = plan

  variables {
    postgres_app_password = "sixteen chars ok"
  }

  expect_failures = [var.postgres_app_password]
}

# Фраза шифрования состояния: пустая (секрет не задан) или короче минимума
# pbkdf2 отклоняется до изменений на сервере.
run "short_state_passphrase_rejected" {
  command = plan

  variables {
    state_passphrase = "short"
  }

  expect_failures = [var.state_passphrase]
}

# Плейсхолдер из terraform.tfvars.example проходит проверку длины, а tfvars
# перекрывает TF_VAR_state_passphrase — отклоняется отдельно.
run "placeholder_state_passphrase_rejected" {
  command = plan

  variables {
    state_passphrase = "CHANGE_ME_STATE_PASSPHRASE_16_PLUS"
  }

  expect_failures = [var.state_passphrase]
}

run "ollama_without_model_rejected" {
  command = plan

  variables {
    llm_backend  = "ollama"
    ollama_model = ""
  }

  expect_failures = [var.ollama_model]
}

run "hosted_fallback_without_eurorouter_rejected" {
  command = plan

  variables {
    llm_backend         = "ollama"
    ollama_model        = "qwen3-coder:30b"
    llm_hosted_fallback = true
    eurorouter_base_url = "https://eurorouter.example/v1"
    eurorouter_model    = "model"
    eurorouter_api_keys = ""
  }

  expect_failures = [var.llm_hosted_fallback]
}

run "eurorouter_primary_without_keys_rejected" {
  command = plan

  variables {
    llm_backend         = "eurorouter"
    eurorouter_base_url = "https://eurorouter.example/v1"
    eurorouter_model    = "model"
    eurorouter_api_keys = ""
  }

  expect_failures = [var.llm_backend]
}

run "eurorouter_primary_without_model_rejected" {
  command = plan

  variables {
    llm_backend         = "eurorouter"
    eurorouter_base_url = "https://eurorouter.example/v1"
    eurorouter_model    = ""
    eurorouter_api_keys = "k1"
  }

  expect_failures = [var.llm_backend]
}

run "eurorouter_primary_with_blank_keys_rejected" {
  command = plan

  variables {
    llm_backend         = "eurorouter"
    eurorouter_base_url = "https://eurorouter.example/v1"
    eurorouter_model    = "model"
    eurorouter_api_keys = " , "
  }

  expect_failures = [var.llm_backend]
}

run "eurorouter_primary_over_plain_http_rejected" {
  command = plan

  variables {
    llm_backend         = "eurorouter"
    eurorouter_base_url = "http://eurorouter.example/v1"
    eurorouter_model    = "model"
    eurorouter_api_keys = "k1"
  }

  expect_failures = [var.llm_backend]
}

# Пробелы разбираются как в Settings: адрес не обрезается, модель обрезается.
run "eurorouter_primary_with_a_space_before_the_address_rejected" {
  command = plan

  variables {
    llm_backend         = "eurorouter"
    eurorouter_base_url = " https://eurorouter.example/v1"
    eurorouter_model    = "model"
    eurorouter_api_keys = "k1"
  }

  expect_failures = [var.llm_backend]
}

run "eurorouter_primary_with_a_blank_model_rejected" {
  command = plan

  variables {
    llm_backend         = "eurorouter"
    eurorouter_base_url = "https://eurorouter.example/v1"
    eurorouter_model    = "   "
    eurorouter_api_keys = "k1"
  }

  expect_failures = [var.llm_backend]
}

run "eurorouter_primary_reaches_the_worker" {
  command = plan

  variables {
    llm_backend         = "eurorouter"
    eurorouter_base_url = "https://eurorouter.example/v1"
    eurorouter_model    = "model"
    eurorouter_api_keys = "k1"
  }

  assert {
    condition     = contains(docker_container.worker["dmc268-worker"].env, "LLM_BACKEND=eurorouter") && contains(docker_container.worker["dmc268-worker"].env, "EUROROUTER_MODEL=model")
    error_message = "Eurorouter основным доходит до воркера окружением."
  }

  assert {
    condition     = docker_container.worker["dmc268-worker"].stop_timeout == 1260
    error_message = "Провайдер один: воркер ждёт столько же, сколько с одной локальной моделью."
  }
}

run "eurorouter_reasoning_effort_reaches_the_worker" {
  command = plan

  variables {
    llm_backend                 = "eurorouter"
    eurorouter_base_url         = "https://eurorouter.example/v1"
    eurorouter_model            = "model"
    eurorouter_api_keys         = "k1"
    eurorouter_reasoning_effort = "low"
  }

  assert {
    condition     = contains(docker_container.worker["dmc268-worker"].env, "EUROROUTER_REASONING_EFFORT=low")
    error_message = "Заданный reasoning_effort доходит до воркера окружением."
  }
}

run "unknown_eurorouter_reasoning_effort_rejected" {
  command = plan

  variables {
    eurorouter_reasoning_effort = "max"
  }

  expect_failures = [var.eurorouter_reasoning_effort]
}

run "api_image_without_digest_rejected" {
  command = plan

  variables {
    api_image = "ghcr.io/larchanka-training/dmc-268-api-t1:0123abc"
  }

  expect_failures = [var.api_image]
}

# Публичный адрес стенда (change public-domain-origin): origin браузера —
# https://<хост> строчными ровно, иначе Origin изменяющих запросов не совпадёт
# ни разу и API ответит 403, а Grafana склеит свой :8443 с чужим портом. IP
# сервера — запасное значение deploy.yml, пока PUBLIC_ORIGIN не задана. Пустой —
# локальный apply, его пропускает переменная; стенду пустой не даёт infra.sh.
run "public_origin_with_domain_passes" {
  command = plan

  variables {
    public_origin = "https://review.example"
  }

  assert {
    condition     = contains(docker_container.api.env, "PUBLIC_ORIGIN=https://review.example")
    error_message = "API получает PUBLIC_ORIGIN ровно таким, как задан."
  }
}

run "public_origin_with_trailing_slash_rejected" {
  command = plan

  variables {
    public_origin = "https://review.example/"
  }

  expect_failures = [var.public_origin]
}

run "public_origin_with_path_rejected" {
  command = plan

  variables {
    public_origin = "https://review.example/app"
  }

  expect_failures = [var.public_origin]
}

run "public_origin_over_http_rejected" {
  command = plan

  variables {
    public_origin = "http://review.example"
  }

  expect_failures = [var.public_origin]
}

run "public_origin_with_port_rejected" {
  command = plan

  variables {
    public_origin = "https://review.example:8443"
  }

  expect_failures = [var.public_origin]
}

run "public_origin_with_server_ip_passes" {
  command = plan

  variables {
    public_origin = "https://62.169.24.237"
  }

  assert {
    condition     = contains(docker_container.api.env, "PUBLIC_ORIGIN=https://62.169.24.237")
    error_message = "IP сервера — запасной public_origin deploy.yml, пока PUBLIC_ORIGIN не задана: проверка его пропускает."
  }
}

run "public_origin_in_upper_case_rejected" {
  command = plan

  variables {
    public_origin = "https://Review.example"
  }

  expect_failures = [var.public_origin]
}

run "public_origin_with_trailing_dot_rejected" {
  command = plan

  variables {
    public_origin = "https://review.example."
  }

  expect_failures = [var.public_origin]
}

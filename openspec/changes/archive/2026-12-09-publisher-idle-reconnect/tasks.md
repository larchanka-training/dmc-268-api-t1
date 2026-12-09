## 1. Воспроизведение

- [x] 1.1 Красный интеграционный тест `tests/queue/test_publisher_idle.py` (`integration`, настоящий RabbitMQ, heartbeat 1 с): после простоя `enqueue` не оставляет записей `pika.*` уровня ERROR, обе задачи в `review_jobs.qq`

## 2. Адаптер

- [x] 2.1 Красные тесты без брокера в `tests/queue/test_channel_liveness.py`, через фоновый поток с коротким heartbeat: поток обслуживает простаивающее соединение (`process_data_events(0)`); пока постановка держит соединение, такты его не трогают; обрыв в такте забывает соединение, поток сам не переподключается, следующий `enqueue` переподключается; отказ такта (`AMQPError` и неожиданное исключение) забывает соединение, а поток живёт; поток стартует с первым соединением, `close()` его останавливает; без heartbeat потока нет; `enqueue` после `close()` отказывает; `close()` не ждёт зависшую постановку дольше таймаута lock; heartbeat издателя по умолчанию; `_drop_connection` не зовёт `close()` у закрытого соединения
- [x] 2.2 `RabbitMQJobQueue` (`app/infrastructure/queue/rabbitmq.py`): `PUBLISHER_HEARTBEAT_SECONDS`, `_service_connection` (отказ `AMQPError` и неожиданный — соединение забыто), поток `_keep_alive` со слабой ссылкой и WARNING на неожиданный отказ, `close()` насовсем с таймаутом lock, `PublisherClosedError`, `_drop_connection` без `close()` закрытого; комментарий у `enqueue`
- [x] 2.3 `Container.aclose` (`app/infrastructure/container.py`) закрывает очередь через `asyncio.to_thread` и в `finally`, тесты в `tests/test_container.py`; интеграционные тесты берут издателя из фикстуры `publisher` (`tests/conftest.py`), которая его закрывает; стенд `tests/e2e/stack.py` закрывает свои контейнеры в фикстуре `stack`

## 3. Завершение

- [x] 3.1 Проверки: `ruff`, `lint-imports`, `PYTEST_FAIL_ON_SKIP=1 pytest` с базой и брокером, `alembic heads`, `openspec validate --all --strict`, экспорт OpenAPI `--check`
- [x] 3.2 Change заархивирован (`openspec archive publisher-idle-reconnect`)

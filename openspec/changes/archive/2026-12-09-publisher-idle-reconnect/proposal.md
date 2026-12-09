## Why

#427: API держит одно `BlockingConnection` с брокером на процесс (`RabbitMQJobQueue`). `BlockingConnection` отвечает на heartbeat брокера, только пока его цикл крутят, а издатель между вебхуками его не крутит. Брокер, пропустив два heartbeat, рвёт простаивающее соединение. Первый `enqueue` после простоя пишет в мёртвый сокет; повтор переподключается и публикует, вебхук получает 202 — но pika до повтора пишет пять записей уровня ERROR (`Socket EOF`, `Transport indicated EOF.`, `connection_lost: StreamLostError`, `Unexpected connection close detected`, `close() called on closed connection`). На основном пути «вебхук → очередь» это шум в Loki и ложные срабатывания алертов по ошибкам.

## What Changes

- Издатель задаёт heartbeat явно (`PUBLISHER_HEARTBEAT_SECONDS`, 60 с), если URL не задаёт свой.
- Фоновый поток-демон раз в половину интервала heartbeat крутит цикл соединения издателя (`process_data_events(0)`) под тем же lock, что и `enqueue`; занятый lock — такт пропускается. Соединение в простое остаётся живым, первая публикация после простоя идёт по нему же. Поток стартует с первым соединением, не держит очередь (слабая ссылка) и останавливается `RabbitMQJobQueue.close()`; контейнер API зовёт его на остановке процесса. `close()` ждёт lock не дольше 3 с и закрывает очередь насовсем: `enqueue` после него отказывает `PublisherClosedError`.
- Обрыв, замеченный потоком (перезапуск брокера, сеть), — настоящий: соединение забывается, следующий `enqueue` открывает новое.
- `_drop_connection` не зовёт `close()` у уже закрытого соединения: pika пишет на это отдельный ERROR, хотя исключение глушится.
- Однократный повтор при обрыве остаётся.

## Capabilities

### New Capabilities

Нет.

### Modified Capabilities

- `job-queue`: требование «Адаптер очереди переживает обрыв соединения» — простаивающее соединение издателя держится живым heartbeat'ами, первая публикация после простоя идёт по нему без записей уровня ERROR.

## Impact

- `app/infrastructure/queue/rabbitmq.py` (`RabbitMQJobQueue`: `_service_connection`, `close`, фоновый поток `_keep_alive`, `_drop_connection`, комментарий у `enqueue`); `app/infrastructure/container.py` (`Container.aclose` закрывает очередь).
- Тесты: `tests/queue/test_channel_liveness.py` (без брокера), `tests/queue/test_publisher_idle.py` (интеграционный, настоящий RabbitMQ); интеграционные тесты закрывают созданные очереди.
- Один поток на процесс API. API, схема базы и формат сообщений не меняются.

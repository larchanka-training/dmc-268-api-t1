"""Адаптер `JobQueue` на RabbitMQ.

Тонкий: `to_wire_message`/`from_wire_message` — чистый перевод сущности в
формат из `docs/SYSTEM_DESIGN.md` §4.2 и обратно, `RabbitMQJobQueue` —
только транспорт и топология (декларация очереди/exchange'ей идемпотентна на
уровне AMQP, это не бизнес-правило). `from_wire_message` использует воркер
(`app/worker/factory.py`), чтобы разобрать сообщение, полученное из очереди,
обратно в `ReviewJob`.

Контекст трассировки (W3C `traceparent`) идёт в заголовках AMQP, а не в теле:
тело — только доменные данные. Обе стороны — здесь: `_publish` кладёт контекст
спана публикации, `consuming_span` воркера достаёт его и продолжает трейс.
Заголовкам нашей очереди доверяем: писать в неё могут только API и воркер. Автоинструментирование
pika не берём: для генератора `channel.consume()` оно закрывает спан приёма сразу и
держит его контекст текущим до следующего сообщения, то есть и на простое цикла.
"""

import contextlib
import json
import logging
import threading
import time
import weakref
from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pika
from opentelemetry import trace
from opentelemetry.trace import SpanKind
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pika import spec
from pika.exceptions import (
    AMQPConnectionError,
    AMQPError,
    ChannelWrongStateError,
    ConnectionBlockedTimeout,
)
from pika.exchange_type import ExchangeType

from app.domain.entities import ReviewJob
from app.infrastructure.telemetry import REVIEW_RUN_ID, error_status_span

# Quorum-очередь (#223): считает неудачные доставки, в том числе смерть
# потребителя с неподтверждённым сообщением, и после `DELIVERY_LIMIT` уводит
# сообщение в DLX. Классическая очередь этого не умеет, и сообщение, убивающее
# воркер на каждой доставке, крутилось бы вечно. Приоритеты 0–31 у quorum-очереди
# (RabbitMQ 4.3+) включены всегда, `x-max-priority` ей не нужен.
QUEUE_NAME = "review_jobs.qq"
DLX_NAME = "review_jobs.dlx"
DLQ_NAME = "review_jobs.dlq"
# Смерть воркера после захвата прогона стоит двух доставок: вторая подтверждается без
# изменений, прогон выметает очистка. Лимит — для смерти до захвата и рестартов при деплое:
# штатная остановка возвращает сообщение `nack`, а он попытку не тратит (`Worker.run`).
DELIVERY_LIMIT = 5
# Таймаут подтверждения: quorum-очередь, в отличие от классической, его
# применяет (по умолчанию у брокера 30 мин). Сообщение дольше таймаута брокер
# забирает у воркера и отдаёт следующему потребителю, пока первый ещё работает.
# Поэтому таймаут — с запасом больше худшего прогона (`check_consumer_timeout`
# на старте воркера). Он задаётся аргументом потребителя, а не очереди: аргумент
# очереди после объявления не поменять, повторное объявление с другим значением
# брокер отвергает (`406 PRECONDITION_FAILED`) — и у воркера, и у API.
CONSUMER_TIMEOUT_SECONDS = 2 * 60 * 60
CONSUMER_ARGUMENTS = {"x-consumer-timeout": CONSUMER_TIMEOUT_SECONDS * 1000}
# Приоритет должен был бы зависеть от тарифа аккаунта, но `accounts` ещё не
# реализован (см. BACKEND_ARCHITECTURE.md, "Спроектированы, но не
# реализованы") — фиксированный дефолт до тех пор, см. design.md
# change'а add-rabbitmq-job-queue.
DEFAULT_PRIORITY = 5

# При алярме памяти или диска брокер перестаёт читать сокет издателя, и
# подтверждение публикации не приходит, пока алярм не снят. Оба таймаута держат
# худший `enqueue` (ожидание lock'а + блокировка) под 10-секундным лимитом
# доставки вебхука GitHub: отказ → прогон в failed → 5xx. Сам GitHub упавшую
# доставку не повторяет — её переотправляет задача #149.
BLOCKED_CONNECTION_TIMEOUT_SECONDS = 3
LOCK_TIMEOUT_SECONDS = 3

# Heartbeat издателя, если URL не задаёт свой: интервал фиксируем мы, а не
# согласование с брокером. `BlockingConnection` отвечает на heartbeat, только
# пока его цикл крутят, поэтому в простое соединение обслуживает фоновый поток —
# раз в половину интервала (#427).
PUBLISHER_HEARTBEAT_SECONDS = 60
# Сколько `close()` ждёт фоновый поток, прежде чем закрыть соединение без него.
KEEPALIVE_JOIN_TIMEOUT_SECONDS = 1

logger = logging.getLogger(__name__)

# Явный пропагатор, а не глобальный: глобальный пуст, чтобы не доверять
# `traceparent` HTTP-клиентов (`app/infrastructure/telemetry.py`).
_PROPAGATOR = TraceContextTextMapPropagator()
_tracer = trace.get_tracer(__name__)

# Атрибуты спанов очереди — semconv messaging для RabbitMQ (статус Development).
# Публикуем в default exchange с routing key = имя очереди: по semconv пустой
# exchange опускается, а у потребителя совпавшие routing key и очередь пишутся
# один раз, поэтому `messaging.destination.name` с обеих сторон — имя очереди.
_MESSAGING_ATTRIBUTES = {
    "messaging.system": "rabbitmq",
    "messaging.destination.name": QUEUE_NAME,
    "messaging.rabbitmq.destination.routing_key": QUEUE_NAME,
}


def to_wire_message(job: ReviewJob) -> dict[str, Any]:
    return {
        "job_id": str(job.id),
        "review_run_id": str(job.review_run_id),
        "event_type": job.event_type,
        "action": job.action,
        "installation_id": job.installation_id,
        "repository": {
            "id": job.repository_provider_id,
            "full_name": job.repository_full_name,
        },
        "pull_request": {
            "number": job.pull_request_number,
            "head_sha": job.head_sha,
            "base_sha": job.base_sha,
        },
    }


def from_wire_message(data: bytes) -> ReviewJob:
    message = json.loads(data)
    return ReviewJob(
        id=UUID(message["job_id"]),
        review_run_id=UUID(message["review_run_id"]),
        event_type=message["event_type"],
        action=message["action"],
        installation_id=message["installation_id"],
        repository_provider_id=message["repository"]["id"],
        repository_full_name=message["repository"]["full_name"],
        pull_request_number=message["pull_request"]["number"],
        head_sha=message["pull_request"]["head_sha"],
        base_sha=message["pull_request"]["base_sha"],
    )


def declare_topology(channel: pika.adapters.blocking_connection.BlockingChannel) -> None:
    """Объявить DLX, DLQ и основную очередь. Идемпотентно, можно звать при каждом подключении."""
    # Игнор ниже — баг в стабах types-pika: `ExchangeType.fanout` там
    # аннотирован как `str`, хотя рантайм-класс — полноценный str-enum.
    channel.exchange_declare(
        exchange=DLX_NAME,
        exchange_type=ExchangeType.fanout,  # type: ignore[arg-type]
        durable=True,
    )
    channel.queue_declare(queue=DLQ_NAME, durable=True)
    channel.queue_bind(queue=DLQ_NAME, exchange=DLX_NAME)
    channel.queue_declare(
        queue=QUEUE_NAME,
        durable=True,
        arguments={
            "x-queue-type": "quorum",
            "x-delivery-limit": DELIVERY_LIMIT,
            "x-dead-letter-exchange": DLX_NAME,
        },
    )


@contextlib.contextmanager
def consuming_span(
    properties: spec.BasicProperties | None, delivery_tag: int, redelivered: bool = False
) -> Iterator[None]:
    """Спан обработки сообщения воркером — продолжение трейса, начатого при публикации.

    Контекст сообщения — родитель спана, а не link: сообщение обрабатывается одно, и
    спан обработки корневой в воркере, semconv это допускает для одиночного сообщения.
    Если трейсы «запрос → прогон» станут неудобно длинными — перейти на link.

    `redelivered` — флаг повторной доставки из `basic.deliver`: после смерти воркера
    брокер возвращает неподтверждённое сообщение, и повторная попытка должна отличаться
    от первой в хранилище трейсов. По semconv атрибут ставится всегда, поэтому по
    умолчанию — `False` (первая попытка).

    Нет заголовка `traceparent` (сообщение старше трассировки, его переложили руками)
    или он битый — спан начинает новый трейс, обработка идёт как обычно. Исключение
    обработки выходит наружу через контекст-менеджер: спан записывает его событием
    `exception` и закрывается со статусом ошибки, в описании — только тип
    (`error_status_span`). `KeyboardInterrupt` и `SystemExit` — тоже.
    """
    headers = (properties.headers if properties is not None else None) or {}
    # pika отдаёт строковый заголовок `str`, а не декодируемый в UTF-8 — `bytes`.
    carrier = {
        key: value.decode("utf-8", "replace") if isinstance(value, bytes) else value
        for key, value in headers.items()
        if isinstance(value, str | bytes)
    }
    with error_status_span(
        _tracer,
        f"process {QUEUE_NAME}",
        context=_PROPAGATOR.extract(carrier),
        kind=SpanKind.CONSUMER,
        attributes={
            **_MESSAGING_ATTRIBUTES,
            "messaging.operation.name": "process",
            "messaging.operation.type": "process",
            "messaging.rabbitmq.message.delivery_tag": delivery_tag,
            "messaging.rabbitmq.message.redelivered": redelivered,
        },
    ):
        yield


class PublisherBlockedError(RuntimeError):
    """Брокер блокирует издателей (алярм памяти или диска): задача не поставлена."""


class PublisherClosedError(RuntimeError):
    """Очередь закрыта `close()` на остановке процесса: задача не поставлена."""


class RabbitMQJobQueue:
    """Реализация порта `JobQueue`.

    Держит одно соединение на весь процесс и переиспользует его между
    вызовами `enqueue`, а не открывает handshake заново на каждый вебхук —
    `enqueue` лежит на синхронном горячем пути HTTP-запроса. Пересоздаёт
    соединение, только если прежнее закрыто (брокер перезапустился, оборвался
    канал). `BlockingConnection` не потокобезопасен, а FastAPI гоняет
    sync-эндпоинты в threadpool, поэтому доступ сериализован локом.

    В простое соединение держит живым фоновый поток: раз в половину интервала
    heartbeat он крутит цикл соединения (`_service_connection`), и pika отвечает
    брокеру. Без этого брокер рвёт простаивающее соединение, и первый `enqueue`
    после простоя оставляет в логе ERROR pika, хотя повтор его переживает.
    Поток запускается с первым соединением и держит очередь слабой ссылкой:
    брошенная очередь не живёт ради него. `close()` останавливает его явно и
    закрывает очередь насовсем, укладываясь в срок даже при зависшем закрытии
    соединения: `enqueue` после него отказывает.
    """

    def __init__(self, url: str) -> None:
        self._url = url
        self._lock = threading.Lock()
        self._connection: pika.BlockingConnection | None = None
        self._channel: pika.adapters.blocking_connection.BlockingChannel | None = None
        self._stop = threading.Event()
        self._keepalive: threading.Thread | None = None

    def _start_keepalive(self, heartbeat: int) -> None:
        # `heartbeat=0` в URL — heartbeat выключен, брокер простаивающее не рвёт.
        if not heartbeat or (self._keepalive is not None and self._keepalive.is_alive()):
            return
        thread = threading.Thread(
            target=_keep_alive,
            args=(weakref.ref(self), self._stop, heartbeat / 2),
            name="rabbitmq-publisher-keepalive",
            daemon=True,
        )
        # Сначала запуск, потом присваивание: `close()` видит только запущенный
        # поток, иначе его `join()` упал бы на не стартовавшем.
        thread.start()
        self._keepalive = thread

    def _service_connection(self) -> None:
        """Один такт фонового потока: дать pika ответить на heartbeat брокера.

        Lock занят — такт пропускается: `enqueue`, который его держит, сам
        обслуживает соединение. Соединение не открывает. Обрыв, замеченный здесь, —
        настоящий (брокер перезапустился, сеть), его ERROR pika уместен: соединение
        забывается, следующий `enqueue` откроет новое.
        """
        if not self._lock.acquire(blocking=False):
            return
        try:
            if self._connection is None or self._connection.is_closed:
                return
            try:
                self._connection.process_data_events(0)
            except AMQPError:
                # Любой отказ pika в такте — соединению больше не верим.
                self._drop_connection()
            except Exception:
                # Неожиданный отказ — тоже: соединение забыть, отказ залогирует цикл потока.
                self._drop_connection()
                raise
        finally:
            self._lock.release()

    def close(self) -> None:
        """Закрыть очередь насовсем на остановке процесса: поток, затем соединение.

        После потока у lock и закрытия соединения один срок на двоих —
        `LOCK_TIMEOUT_SECONDS`: ни постановка, зависшая на полуоткрытом
        соединении, ни `close` соединения, ждущий ответа брокера без сети, не
        должны держать остановку процесса без предела. Худший случай — около 4 с
        (join потока + этот срок): lifespan shutdown uvicorn идёт после окна
        graceful-таймаута и им не ограничен, поэтому эти секунды прибавляются к
        нему и учтены в stop grace контейнера API (20 с, `infra/app.tf`). Lock не взят —
        соединение не трогает, им владеет постановка. Соединение закрывает
        поток-демон: не уложился в срок — дорабатывает или умирает с процессом
        (публичного обрыва транспорта у `BlockingConnection` нет). Поток heartbeat
        в любом случае остановлен, и новых постановок не будет.
        """
        self._stop.set()
        keepalive = self._keepalive
        if keepalive is not None:
            keepalive.join(KEEPALIVE_JOIN_TIMEOUT_SECONDS)
        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        if not self._lock.acquire(timeout=LOCK_TIMEOUT_SECONDS):
            return
        try:
            # Под lock соединение только забираем: после `_stop` его никто не
            # откроет и не тронет, поэтому закрывать можно вне lock.
            connection = self._connection
            self._connection = None
            self._channel = None
        finally:
            self._lock.release()
        if connection is None or connection.is_closed:
            return
        closer = threading.Thread(
            target=_close_quietly,
            args=(connection,),
            name="rabbitmq-publisher-close",
            daemon=True,
        )
        closer.start()
        closer.join(max(0.0, deadline - time.monotonic()))

    def _channel_ready(self) -> pika.adapters.blocking_connection.BlockingChannel:
        # Канал закрывается брокером независимо от соединения (channel-level
        # error: unroutable при `mandatory`, nack, несовпадающий queue_declare),
        # поэтому проверяется и он: иначе живое соединение отдавало бы мёртвый
        # канал, и каждый следующий `enqueue` падал бы до перезапуска процесса.
        if (
            self._connection is None
            or self._connection.is_closed
            or self._channel is None
            or self._channel.is_closed
        ):
            parameters = pika.URLParameters(self._url)
            # Заблокированное брокером дольше таймаута соединение pika рвёт и
            # поднимает `ConnectionBlockedTimeout`; без таймаута ждёт вечно.
            parameters.blocked_connection_timeout = BLOCKED_CONNECTION_TIMEOUT_SECONDS
            if parameters.heartbeat is None:
                parameters.heartbeat = PUBLISHER_HEARTBEAT_SECONDS
            self._connection = pika.BlockingConnection(parameters)
            self._channel = self._connection.channel()
            declare_topology(self._channel)
            # Publisher confirms: без них `basic_publish` на `BlockingConnection`
            # только пишет во внутренний буфер и возвращается, не дожидаясь,
            # чтобы брокер реально принял сообщение — раньше это скрывал
            # `connection.close()` на каждый вызов (его handshake попутно ждал
            # отправки), но при переиспользуемом соединении обращение к
            # соседней очереди сразу после `enqueue` могло не увидеть
            # сообщение. С `confirm_delivery` `basic_publish` блокируется до
            # ack/nack брокера.
            self._channel.confirm_delivery()
            heartbeat = parameters.heartbeat
            # Стаб pika типизирует heartbeat как `int | Callable | None`, но
            # `URLParameters` даёт только число, а `None` заменён выше: assert
            # лишь сужает тип.
            assert not callable(heartbeat)
            self._start_keepalive(heartbeat)
        assert self._channel is not None
        return self._channel

    def _drop_connection(self) -> None:
        # Соединение уже мертво или подозрительно: закрыть без шума и забыть,
        # `_channel_ready` откроет новое.
        if self._connection is not None:
            _close_quietly(self._connection)
        self._connection = None
        self._channel = None

    def _publish(self, job: ReviewJob, headers: dict[str, str]) -> None:
        try:
            self._basic_publish(job, headers)
        except ConnectionBlockedTimeout as exc:
            # Блокировка — не обрыв: повтор на новом соединении упрётся в тот же
            # алярм. `PublisherBlockedError` не `AMQPConnectionError`, поэтому
            # повтор в `enqueue` её не ловит. Соединение pika уже порвал.
            self._drop_connection()
            raise PublisherBlockedError(
                f"брокер блокирует издателей дольше {BLOCKED_CONNECTION_TIMEOUT_SECONDS} с "
                "(алярм памяти или диска)"
            ) from exc

    def _basic_publish(self, job: ReviewJob, headers: dict[str, str]) -> None:
        self._channel_ready().basic_publish(
            exchange="",
            routing_key=QUEUE_NAME,
            body=json.dumps(to_wire_message(job)).encode("utf-8"),
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=spec.PERSISTENT_DELIVERY_MODE,
                priority=DEFAULT_PRIORITY,
                headers=headers,
            ),
            mandatory=True,
        )

    def _refuse_if_closed(self) -> None:
        if self._stop.is_set():
            raise PublisherClosedError("очередь закрыта: процесс останавливается")

    def enqueue(self, job: ReviewJob) -> None:
        # В простое соединение держит живым фоновый поток (`_service_connection`).
        # Обрыв, который он не успел заметить (перезапуск брокера, сеть), `is_closed`
        # узнаёт лишь при следующей записи. GitHub доставку не повторяет, поэтому
        # обрыв соединения переживаем здесь: переподключаемся и публикуем ещё раз,
        # один раз. `UnroutableError`/`NackError` — ответ брокера, а не обрыв,
        # и сюда не попадают.
        # Спан — одна публикация с точки зрения вызывающего, вместе с повтором:
        # обрыв, который пережил повтор, не ошибка, и ERROR спан получает, только
        # если упала и вторая попытка.
        # Lock — с таймаутом: пока одна постановка ждёт заблокированного брокера,
        # остальные не должны копиться за ней и съедать threadpool. Соединение
        # при этом не трогаем — им владеет другой поток.
        # Закрытость проверяется дважды: до lock — чтобы после `close()`, не
        # дождавшегося lock, отказать сразу, а не ждать его и не выдавать отказ за
        # блокировку брокера; под lock — на случай гонки с `close()`.
        self._refuse_if_closed()
        if not self._lock.acquire(timeout=LOCK_TIMEOUT_SECONDS):
            raise PublisherBlockedError(
                f"брокер блокирует издателей: соединение занято другой постановкой "
                f"дольше {LOCK_TIMEOUT_SECONDS} с"
            )
        try:
            self._refuse_if_closed()
            self._publish_with_retry(job)
        finally:
            self._lock.release()

    def _publish_with_retry(self, job: ReviewJob) -> None:
        with _tracer.start_as_current_span(
            f"publish {QUEUE_NAME}",
            kind=SpanKind.PRODUCER,
            attributes={
                **_MESSAGING_ATTRIBUTES,
                "messaging.operation.name": "publish",
                "messaging.operation.type": "send",
                REVIEW_RUN_ID: str(job.review_run_id),
            },
        ):
            headers: dict[str, str] = {}
            _PROPAGATOR.inject(headers)
            try:
                self._publish(job, headers)
            except (AMQPConnectionError, ChannelWrongStateError):
                self._drop_connection()
                self._publish(job, headers)


def _close_quietly(connection: pika.BlockingConnection) -> None:
    # Закрытое не закрываем: pika пишет ERROR на `close()` закрытого соединения,
    # даже если исключение заглушено.
    if connection.is_closed:
        return
    with contextlib.suppress(Exception):  # закрываем заведомо ненужное соединение
        connection.close()


def _keep_alive(
    queue_ref: weakref.ReferenceType[RabbitMQJobQueue], stop: threading.Event, interval: float
) -> None:
    """Цикл фонового потока издателя: такт раз в `interval`, пока не попросили остановиться.

    Очередь — слабой ссылкой: поток не держит брошенную очередь, а выходит, когда её
    собрал сборщик мусора.
    """
    while not stop.wait(interval):
        queue = queue_ref()
        if queue is None:
            return
        try:
            queue._service_connection()
        except Exception:
            # Неожиданный отказ такта не должен гасить поток: без него соединение
            # в простое снова рвётся брокером. Отказы pika такт разбирает сам.
            logger.warning("такт heartbeat издателя упал", exc_info=True)
        del queue

"""Адаптер очереди перепроверяет канал и соединение и держит его живым в простое. Без брокера.

Фейковые параметры подключения — с `heartbeat=0`, чтобы тест не запускал фоновый поток,
если сам его не проверяет.
"""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pika
import pytest

from app.domain.entities import ReviewJob
from app.infrastructure.queue import rabbitmq
from app.infrastructure.queue.rabbitmq import RabbitMQJobQueue

JOB = ReviewJob(
    id=UUID(int=1),
    review_run_id=UUID(int=2),
    event_type="pull_request",
    action="opened",
    installation_id=512804923,
    repository_provider_id="1",
    repository_full_name="o/r",
    pull_request_number=1,
    head_sha="a",
    base_sha="b",
)


class FakeChannel:
    def __init__(self) -> None:
        self.is_closed = False
        self.published = 0

    def confirm_delivery(self) -> None: ...

    def basic_publish(self, **kwargs: Any) -> None:
        self.published += 1


def test_a_closed_channel_on_a_live_connection_is_reopened(monkeypatch) -> None:
    channels: list[FakeChannel] = []

    class FakeConnection:
        is_closed = False

        def channel(self) -> FakeChannel:
            channels.append(FakeChannel())
            return channels[-1]

    monkeypatch.setattr(pika, "BlockingConnection", lambda params: FakeConnection())
    monkeypatch.setattr(rabbitmq, "declare_topology", lambda channel: None)
    monkeypatch.setattr(pika, "URLParameters", lambda url: SimpleNamespace(heartbeat=0))
    queue = RabbitMQJobQueue("amqp://x")

    queue.enqueue(JOB)
    channels[0].is_closed = True  # ошибка уровня канала, соединение живо
    queue.enqueue(JOB)

    assert len(channels) == 2
    assert channels[1].published == 1


def test_a_stale_connection_is_reopened_and_the_publish_retried_once(monkeypatch) -> None:
    connections: list[Any] = []

    class StaleChannel(FakeChannel):
        def basic_publish(self, **kwargs: Any) -> None:
            raise pika.exceptions.StreamLostError("broker closed the idle connection")

    class FakeConnection:
        is_closed = False  # pika узнаёт об обрыве только при записи

        def __init__(self, stale: bool) -> None:
            self.stale = stale
            self.closed_by_us = False
            self.channels: list[FakeChannel] = []

        def channel(self) -> FakeChannel:
            self.channels.append(StaleChannel() if self.stale else FakeChannel())
            return self.channels[-1]

        def close(self) -> None:
            self.closed_by_us = True

    def connect(params: Any) -> FakeConnection:
        connection = FakeConnection(stale=not connections)
        connections.append(connection)
        return connection

    monkeypatch.setattr(pika, "BlockingConnection", connect)
    monkeypatch.setattr(rabbitmq, "declare_topology", lambda channel: None)
    monkeypatch.setattr(pika, "URLParameters", lambda url: SimpleNamespace(heartbeat=0))
    queue = RabbitMQJobQueue("amqp://x")

    queue.enqueue(JOB)

    assert len(connections) == 2
    assert connections[0].closed_by_us
    assert connections[1].channels[0].published == 1


def test_a_second_connection_failure_is_not_swallowed(monkeypatch) -> None:
    class DeadChannel(FakeChannel):
        def basic_publish(self, **kwargs: Any) -> None:
            raise pika.exceptions.StreamLostError("broker is down")

    class FakeConnection:
        is_closed = False

        def channel(self) -> FakeChannel:
            return DeadChannel()

        def close(self) -> None: ...

    monkeypatch.setattr(pika, "BlockingConnection", lambda params: FakeConnection())
    monkeypatch.setattr(rabbitmq, "declare_topology", lambda channel: None)
    monkeypatch.setattr(pika, "URLParameters", lambda url: SimpleNamespace(heartbeat=0))

    with pytest.raises(pika.exceptions.StreamLostError):
        RabbitMQJobQueue("amqp://x").enqueue(JOB)


def test_enqueue_gives_up_when_another_publish_holds_the_connection(monkeypatch) -> None:
    publishing = threading.Event()
    release = threading.Event()
    connections: list[Any] = []

    class StuckChannel(FakeChannel):
        def basic_publish(self, **kwargs: Any) -> None:
            publishing.set()
            release.wait(5)  # подтверждение не приходит: брокер блокирует издателей

    class FakeConnection:
        is_closed = False

        def channel(self) -> FakeChannel:
            return StuckChannel()

    def connect(params: Any) -> FakeConnection:
        connection = FakeConnection()
        connections.append(connection)
        return connection

    monkeypatch.setattr(pika, "BlockingConnection", connect)
    monkeypatch.setattr(rabbitmq, "declare_topology", lambda channel: None)
    monkeypatch.setattr(pika, "URLParameters", lambda url: SimpleNamespace(heartbeat=0))
    monkeypatch.setattr(rabbitmq, "LOCK_TIMEOUT_SECONDS", 0.1)
    queue = RabbitMQJobQueue("amqp://x")
    stuck = threading.Thread(target=queue.enqueue, args=(JOB,))
    stuck.start()
    try:
        assert publishing.wait(5)
        with pytest.raises(rabbitmq.PublisherBlockedError, match="блокирует издателей"):
            queue.enqueue(JOB)
        assert len(connections) == 1  # чужое соединение не тронуто
    finally:
        release.set()
        stuck.join(5)


def test_a_blocked_connection_is_dropped_and_not_retried(monkeypatch) -> None:
    connections: list[Any] = []

    class BlockedChannel(FakeChannel):
        def basic_publish(self, **kwargs: Any) -> None:
            raise pika.exceptions.ConnectionBlockedTimeout("Blocked connection timeout expired.")

    class FakeConnection:
        is_closed = False

        def __init__(self) -> None:
            self.closed_by_us = False

        def channel(self) -> FakeChannel:
            return BlockedChannel()

        def close(self) -> None:
            self.closed_by_us = True

    def connect(params: Any) -> FakeConnection:
        connection = FakeConnection()
        connections.append(connection)
        return connection

    monkeypatch.setattr(pika, "BlockingConnection", connect)
    monkeypatch.setattr(rabbitmq, "declare_topology", lambda channel: None)
    monkeypatch.setattr(pika, "URLParameters", lambda url: SimpleNamespace(heartbeat=0))

    with pytest.raises(rabbitmq.PublisherBlockedError, match="блокирует издателей"):
        RabbitMQJobQueue("amqp://x").enqueue(JOB)

    assert len(connections) == 1
    assert connections[0].closed_by_us


# Интервал heartbeat в тестах потока: такт — раз в 0.05 с.
FAST_HEARTBEAT = 0.1
WAIT_SECONDS = 2


class IdleConnection:
    """Соединение, которое считает свои закрытия и отмечает такты цикла событием."""

    def __init__(self) -> None:
        self.is_closed = False
        self.close_calls = 0
        self.ticked = threading.Event()
        self.channels: list[FakeChannel] = []

    def channel(self) -> FakeChannel:
        self.channels.append(FakeChannel())
        return self.channels[-1]

    def process_data_events(self, time_limit: float = 0) -> None:
        self.ticked.set()

    def close(self) -> None:
        self.close_calls += 1
        if self.is_closed:
            raise pika.exceptions.ConnectionWrongStateError("уже закрыто")
        self.is_closed = True


def _keepalive_queue(
    monkeypatch, heartbeat: float = FAST_HEARTBEAT, first: type[IdleConnection] = IdleConnection
) -> tuple[RabbitMQJobQueue, list[IdleConnection]]:
    connections: list[IdleConnection] = []

    def connect(params: Any) -> IdleConnection:
        connections.append(first() if not connections else IdleConnection())
        return connections[-1]

    monkeypatch.setattr(pika, "BlockingConnection", connect)
    monkeypatch.setattr(rabbitmq, "declare_topology", lambda channel: None)
    monkeypatch.setattr(pika, "URLParameters", lambda url: SimpleNamespace(heartbeat=heartbeat))
    return RabbitMQJobQueue("amqp://x"), connections


def _keepalive_threads() -> set[threading.Thread]:
    return {t for t in threading.enumerate() if t.name == "rabbitmq-publisher-keepalive"}


def test_the_keepalive_thread_lets_pika_answer_the_heartbeat_of_an_idle_connection(
    monkeypatch,
) -> None:
    queue, connections = _keepalive_queue(monkeypatch)
    try:
        queue.enqueue(JOB)

        assert connections[0].ticked.wait(WAIT_SECONDS), "поток не обслужил соединение"
    finally:
        queue.close()


def test_the_keepalive_thread_skips_its_tick_while_a_publish_holds_the_connection(
    monkeypatch,
) -> None:
    publishing = threading.Event()
    release = threading.Event()

    class StuckChannel(FakeChannel):
        def basic_publish(self, **kwargs: Any) -> None:
            publishing.set()
            release.wait(WAIT_SECONDS)

    class StuckConnection(IdleConnection):
        def channel(self) -> FakeChannel:
            return StuckChannel()

    queue, connections = _keepalive_queue(monkeypatch, first=StuckConnection)
    stuck = threading.Thread(target=queue.enqueue, args=(JOB,))
    stuck.start()
    try:
        assert publishing.wait(WAIT_SECONDS)
        # Несколько тактов прошло, но соединение, занятое постановкой, поток не трогает.
        assert not connections[0].ticked.wait(FAST_HEARTBEAT * 3)
        release.set()
        stuck.join(WAIT_SECONDS)
        assert connections[0].ticked.wait(WAIT_SECONDS), "после постановки такты не вернулись"
    finally:
        release.set()
        queue.close()


def test_a_drop_noticed_by_the_keepalive_forgets_the_connection_and_enqueue_reconnects(
    monkeypatch,
) -> None:
    class LostConnection(IdleConnection):
        def process_data_events(self, time_limit: float = 0) -> None:
            self.is_closed = True  # так pika отмечает обрыв перед исключением
            self.ticked.set()
            raise pika.exceptions.StreamLostError("Transport indicated EOF")

    queue, connections = _keepalive_queue(monkeypatch, first=LostConnection)
    try:
        queue.enqueue(JOB)
        assert connections[0].ticked.wait(WAIT_SECONDS)
        time.sleep(FAST_HEARTBEAT * 2)
        assert len(connections) == 1, "поток сам открыл соединение"

        queue.enqueue(JOB)

        assert len(connections) == 2
        assert connections[0].close_calls == 0
        assert connections[1].channels[0].published == 1
    finally:
        queue.close()


@pytest.mark.parametrize(
    "failure",
    [pika.exceptions.ChannelWrongStateError("канал закрыт"), RuntimeError("неожиданное")],
    ids=["amqp", "unexpected"],
)
def test_a_failed_tick_drops_the_connection_and_the_keepalive_thread_survives(
    monkeypatch, failure: Exception
) -> None:
    class FailingConnection(IdleConnection):
        def process_data_events(self, time_limit: float = 0) -> None:
            self.ticked.set()
            raise failure

    before = _keepalive_threads()
    queue, connections = _keepalive_queue(monkeypatch, first=FailingConnection)
    try:
        queue.enqueue(JOB)
        (thread,) = _keepalive_threads() - before
        assert connections[0].ticked.wait(WAIT_SECONDS)
        # Постановка ждёт lock, который такт держит до конца сброса соединения.
        queue.enqueue(JOB)

        assert connections[0].close_calls == 1, "соединению после отказа такта поверили"
        assert thread.is_alive()
        assert connections[1].ticked.wait(WAIT_SECONDS), "новое соединение поток не обслужил"
        assert _keepalive_threads() - before == {thread}
    finally:
        queue.close()


def test_the_keepalive_thread_starts_with_the_first_connection_and_close_stops_it(
    monkeypatch,
) -> None:
    before = _keepalive_threads()
    queue, connections = _keepalive_queue(monkeypatch, heartbeat=60)
    assert _keepalive_threads() - before == set(), "поток без соединения"

    queue.enqueue(JOB)
    (thread,) = _keepalive_threads() - before
    queue.close()

    assert not thread.is_alive()
    assert connections[0].is_closed


def test_no_keepalive_thread_without_heartbeat(monkeypatch) -> None:
    before = _keepalive_threads()
    queue, _ = _keepalive_queue(monkeypatch, heartbeat=0)

    queue.enqueue(JOB)

    assert _keepalive_threads() - before == set()


def test_enqueue_after_close_is_refused_and_opens_nothing(monkeypatch) -> None:
    queue, connections = _keepalive_queue(monkeypatch)
    queue.enqueue(JOB)
    queue.close()

    with pytest.raises(rabbitmq.PublisherClosedError, match="закрыта"):
        queue.enqueue(JOB)

    assert len(connections) == 1


@contextmanager
def _stuck_publish(
    monkeypatch, lock_timeout: float
) -> Iterator[tuple[RabbitMQJobQueue, list[IdleConnection]]]:
    """Постановка в фоне зависла на полуоткрытом соединении и держит lock."""
    publishing = threading.Event()
    release = threading.Event()

    class StuckChannel(FakeChannel):
        def basic_publish(self, **kwargs: Any) -> None:
            publishing.set()
            release.wait(WAIT_SECONDS)  # полуоткрытое соединение: подтверждения нет

    class StuckConnection(IdleConnection):
        def channel(self) -> FakeChannel:
            return StuckChannel()

    monkeypatch.setattr(rabbitmq, "LOCK_TIMEOUT_SECONDS", lock_timeout)
    queue, connections = _keepalive_queue(monkeypatch, first=StuckConnection)
    stuck = threading.Thread(target=queue.enqueue, args=(JOB,))
    stuck.start()
    try:
        assert publishing.wait(WAIT_SECONDS)
        yield queue, connections
    finally:
        release.set()
        stuck.join(WAIT_SECONDS)


def test_close_does_not_wait_past_the_lock_timeout_for_a_stuck_publish(monkeypatch) -> None:
    with _stuck_publish(monkeypatch, lock_timeout=0.1) as (queue, connections):
        started = time.monotonic()
        queue.close()
        elapsed = time.monotonic() - started

        assert elapsed < 0.5, f"close() ждал {elapsed:.2f} с"
        assert connections[0].close_calls == 0, "соединение постановки закрыто из-под неё"


def test_enqueue_after_a_timed_out_close_is_refused_at_once(monkeypatch) -> None:
    # `close()` не дождался lock — очередь всё равно закрыта: постановка отказывает
    # сразу `PublisherClosedError`, а не ждёт lock и не выдаёт себя за блокировку брокера.
    with _stuck_publish(monkeypatch, lock_timeout=0.5) as (queue, _):
        queue.close()

        started = time.monotonic()
        with pytest.raises(rabbitmq.PublisherClosedError, match="закрыта"):
            queue.enqueue(JOB)
        elapsed = time.monotonic() - started

        assert elapsed < 0.25, f"enqueue() ждал lock {elapsed:.2f} с"


def test_close_does_not_wait_past_the_deadline_for_a_hanging_connection_close(
    monkeypatch,
) -> None:
    closing = threading.Event()
    release = threading.Event()

    class HangingConnection(IdleConnection):
        def close(self) -> None:
            # Сеть пропала без FIN/RST: ответа брокера на `connection.close` нет.
            closing.set()
            release.wait(WAIT_SECONDS)
            super().close()

    monkeypatch.setattr(rabbitmq, "LOCK_TIMEOUT_SECONDS", 0.1)
    queue, _ = _keepalive_queue(monkeypatch, first=HangingConnection)
    queue.enqueue(JOB)
    try:
        started = time.monotonic()
        queue.close()
        elapsed = time.monotonic() - started

        assert closing.is_set(), "close() не начал закрывать соединение"
        assert elapsed < 0.5, f"close() ждал зависшее закрытие {elapsed:.2f} с"
    finally:
        release.set()


def test_the_publisher_heartbeat_applies_when_the_url_sets_none(monkeypatch) -> None:
    seen: list[Any] = []

    def connect(params: Any) -> IdleConnection:
        seen.append(params.heartbeat)
        return IdleConnection()

    monkeypatch.setattr(pika, "BlockingConnection", connect)
    monkeypatch.setattr(rabbitmq, "declare_topology", lambda channel: None)
    monkeypatch.setattr(pika, "URLParameters", lambda url: SimpleNamespace(heartbeat=None))
    queue = RabbitMQJobQueue("amqp://x")
    try:
        queue.enqueue(JOB)
    finally:
        queue.close()

    assert seen == [rabbitmq.PUBLISHER_HEARTBEAT_SECONDS]


def test_an_already_closed_connection_is_not_closed_again(monkeypatch) -> None:
    connections: list[IdleConnection] = []

    class LostChannel(FakeChannel):
        def basic_publish(self, **kwargs: Any) -> None:
            connections[0].is_closed = True  # так pika отмечает обрыв перед исключением
            raise pika.exceptions.StreamLostError("Transport indicated EOF")

    class LostConnection(IdleConnection):
        def channel(self) -> FakeChannel:
            return LostChannel()

    def connect(params: Any) -> IdleConnection:
        connections.append(LostConnection() if not connections else IdleConnection())
        return connections[-1]

    monkeypatch.setattr(pika, "BlockingConnection", connect)
    monkeypatch.setattr(rabbitmq, "declare_topology", lambda channel: None)
    monkeypatch.setattr(pika, "URLParameters", lambda url: SimpleNamespace(heartbeat=0))

    RabbitMQJobQueue("amqp://x").enqueue(JOB)

    # pika пишет ERROR на `close()` закрытого соединения, даже если исключение заглушить.
    assert connections[0].close_calls == 0
    assert connections[1].channels[0].published == 1

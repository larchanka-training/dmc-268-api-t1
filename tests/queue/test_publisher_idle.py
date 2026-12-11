"""Издатель после простоя на живом RabbitMQ (#427).

`BlockingConnection` отвечает на heartbeat, только пока его цикл крутят. Без фонового
потока брокер закрывал простаивающее соединение издателя, и следующий `enqueue` узнавал об
этом лишь записью в мёртвый сокет: pika писал ERROR о потерянном соединении, а повтор в
`enqueue` переподключался и публиковал. Задача ставилась, но в логах была ошибка, на которую
срабатывает алерт. Теперь соединение в простое держит живым фоновый поток адаптера: первый
`enqueue` после простоя идёт по тому же соединению и не оставляет ERROR в логах pika.
"""

import logging
import time
from collections.abc import Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

import pika
import pytest

from app.domain.entities import ReviewJob
from app.infrastructure.queue.rabbitmq import (
    DLQ_NAME,
    QUEUE_NAME,
    RabbitMQJobQueue,
    declare_topology,
)

from ..conftest import TEST_RABBITMQ_URL, requires_broker

pytestmark = [pytest.mark.integration, requires_broker]

HEARTBEAT_SECONDS = 1
# Без фонового потока брокер закрывал соединение после 2.5–3 с простоя при heartbeat 1 с.
IDLE_SECONDS = HEARTBEAT_SECONDS * 4


def _job(n: int) -> ReviewJob:
    return ReviewJob(
        id=UUID(int=n),
        review_run_id=UUID(int=n + 100),
        event_type="pull_request",
        action="opened",
        installation_id=512804923,
        repository_provider_id="987654",
        repository_full_name="owner/repo",
        pull_request_number=42,
        head_sha="abc123def",
        base_sha="fed654cba",
    )


@pytest.fixture
def channel() -> Iterator[pika.adapters.blocking_connection.BlockingChannel]:
    assert TEST_RABBITMQ_URL is not None
    connection = pika.BlockingConnection(pika.URLParameters(TEST_RABBITMQ_URL))
    ch = connection.channel()
    declare_topology(ch)
    ch.queue_purge(QUEUE_NAME)
    ch.queue_purge(DLQ_NAME)
    try:
        yield ch
    finally:
        ch.queue_purge(QUEUE_NAME)
        ch.queue_purge(DLQ_NAME)
        connection.close()


def _publisher_url(url: str, heartbeat: int) -> str:
    """URL издателя: короткий heartbeat и `localhost`, разрешённый сразу в IPv4.

    Compose публикует брокер только на `127.0.0.1`, и pika сперва пробует `::1`: каждое
    подключение оставляет ERROR об отказе IPv6, не связанный с простоем. `heartbeat`,
    уже заданный в URL, заменяется, а не дублируется: повтор параметра pika отвергает
    `ValueError`. Остальные параметры остаются как есть.
    """
    parts = urlsplit(url)
    host = "127.0.0.1" if parts.hostname == "localhost" else parts.hostname
    netloc = parts.netloc.replace(f"@{parts.hostname}", f"@{host}", 1)
    params = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != "heartbeat"
    ]
    params.append(("heartbeat", str(heartbeat)))
    return urlunsplit(parts._replace(netloc=netloc, query=urlencode(params)))


def test_enqueue_after_an_idle_logs_no_pika_error(
    channel: pika.adapters.blocking_connection.BlockingChannel,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert TEST_RABBITMQ_URL is not None
    queue = RabbitMQJobQueue(_publisher_url(TEST_RABBITMQ_URL, HEARTBEAT_SECONDS))
    try:
        queue.enqueue(_job(1))

        time.sleep(IDLE_SECONDS)
        with caplog.at_level(logging.WARNING, logger="pika"):
            queue.enqueue(_job(2))
    finally:
        queue.close()

    pika_errors = [
        f"{record.name}: {record.getMessage()}"
        for record in caplog.records
        if record.name.startswith("pika") and record.levelno >= logging.ERROR
    ]
    assert pika_errors == []
    count = channel.queue_declare(QUEUE_NAME, passive=True).method.message_count
    assert count == 2

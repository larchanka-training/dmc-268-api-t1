"""Consume-цикл воркера на фейковом канале: выметание, спан обработки, остановка по сигналу,
параметры соединения.

Без брокера.
"""

import contextlib
import json
import logging
import signal
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pika
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from app.application.review_pipeline import ReviewDeferred, ReviewNotStarted
from app.config import Settings
from app.domain.ids import new_id
from app.domain.llm_errors import LlmTimeoutError
from app.infrastructure.container import Container
from app.infrastructure.queue.rabbitmq import (
    CONSUMER_ARGUMENTS,
    RabbitMQJobQueue,
    to_wire_message,
)
from app.infrastructure.telemetry import OtelStageTracer
from app.worker import factory
from app.worker.factory import (
    StopRequest,
    Worker,
    WorkerConfigError,
    build_review_handler,
)

from ..application.test_review_pipeline import _run, _seed_run
from ..fakes.llm_gateway import ScriptedLlmGateway, spent
from ..fakes.queue import FakeChannel, FakeConnection
from ..fakes.unit_of_work import FakeUnitOfWork
from .test_review_handler import JOB, LIMITS, LLM_LIMITS, TEXTS, _Deps


def _strict(deliveries: list[tuple[Any, Any, Any]]) -> FakeChannel:
    """Канал, в котором nack роняет тест: сообщение не должно уйти в DLQ."""
    return FakeChannel(deliveries, allow_nack=False)


def _worker(channel: FakeChannel, connection: FakeConnection | None = None) -> Worker:
    return Worker(connection=connection or FakeConnection(), channel=channel)  # type: ignore[arg-type]


def test_sweep_runs_on_idle_ticks_and_a_failing_sweep_does_not_stop_consumption() -> None:
    message = (SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")
    channel = _strict([(None, None, None), message])
    calls: list[int] = []

    def sweep() -> None:
        calls.append(1)
        raise RuntimeError("база недоступна")

    _worker(channel).run(lambda body: None, limit=1, sweep=sweep, sweep_interval=0)

    assert calls  # проход был
    assert channel.acked == [1]  # и обработка сообщения продолжилась


def test_sweep_is_throttled_by_the_interval() -> None:
    ticks = [(None, None, None)] * 3 + [(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")]
    channel = _strict(ticks)
    calls: list[int] = []

    _worker(channel).run(
        lambda body: None, limit=1, sweep=lambda: calls.append(1), sweep_interval=3600
    )

    assert calls == [1]  # первый проход сразу, остальные — не раньше интервала


@pytest.mark.parametrize(
    ("body", "review_run_id"),
    [
        # Сообщение не разобрано — прогон неизвестен, атрибута нет.
        pytest.param(b"{not json", None, id="битое сообщение"),
        # Прогона в базе нет — `run_review` падает `LookupError`; id из сообщения известен.
        pytest.param(
            json.dumps(to_wire_message(JOB)).encode("utf-8"),
            str(JOB.review_run_id),
            id="нет прогона",
        ),
    ],
)
def test_a_failed_message_closes_its_span_with_the_error(
    spans: InMemorySpanExporter, body: bytes, review_run_id: str | None
) -> None:
    channel = FakeChannel([(SimpleNamespace(delivery_tag=1, redelivered=False), None, body)])
    handler = build_review_handler(_Deps(FakeUnitOfWork()), LIMITS, LLM_LIMITS, TEXTS)

    _worker(channel).run(handler, limit=1)

    assert channel.nacked == [1]
    (process,) = [s for s in spans.get_finished_spans() if s.kind is SpanKind.CONSUMER]
    assert process.status.status_code is StatusCode.ERROR
    assert [event.name for event in process.events] == ["exception"]
    assert (process.attributes or {}).get("review_run_id") == review_run_id


def test_a_processed_message_closes_its_span_ok(spans: InMemorySpanExporter) -> None:
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])

    _worker(channel).run(lambda body: None, limit=1)

    (process,) = [s for s in spans.get_finished_spans() if s.kind is SpanKind.CONSUMER]
    assert process.status.status_code is StatusCode.UNSET
    assert not process.events


def test_a_stage_of_a_failed_message_does_not_leak_into_the_next_spans(
    spans: InMemorySpanExporter,
) -> None:
    # Первое сообщение падает посреди этапа `analysing`; проход очистки и обработка
    # следующего сообщения обязаны начать свои трейсы, а не стать детьми упавшего этапа.
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateways = iter([ScriptedLlmGateway([spent(LlmTimeoutError("таймаут"), 1)])])

    def handler(body: bytes) -> None:
        if body == b"fail":
            _run(uow, next(gateways), stage_tracer=OtelStageTracer())

    channel = FakeChannel(
        [
            (SimpleNamespace(delivery_tag=1, redelivered=False), None, b"fail"),
            (None, None, None),
            (SimpleNamespace(delivery_tag=2, redelivered=False), None, b"ok"),
        ]
    )

    _worker(channel).run(handler, limit=2, sweep=lambda: None, sweep_interval=0)

    assert channel.nacked == [1] and channel.acked == [2]
    finished = spans.get_finished_spans()
    failed, processed = [s for s in finished if s.kind is SpanKind.CONSUMER]
    (stage,) = [s for s in finished if s.name == "review.analysing"]
    assert stage.status.status_code is StatusCode.ERROR
    assert failed.status.status_code is StatusCode.ERROR
    after_failure = [s for s in finished if s.name == "review.sweep"][1:] + [processed]
    assert after_failure and all(s.parent is None for s in after_failure)


# --- остановка по сигналу ------------------------------------------------------------


def test_a_stop_request_lets_the_current_message_finish_and_takes_no_more() -> None:
    first, second = [(SimpleNamespace(delivery_tag=tag, redelivered=False), None, b"{}") for tag in (1, 2)]
    channel = _strict([first, second])
    connection = FakeConnection()
    stop = StopRequest()

    def handler(body: bytes) -> None:
        stop.requested = True  # сигнал пришёл посреди обработки

    _worker(channel, connection).run(handler, stop=stop)

    # Потребитель снят до подтверждения: пока сообщение держит prefetch=1, брокер
    # второе не выдаст, и возвращать его `basic.reject` с тратой попытки не придётся.
    assert channel.events == ["cancel", "ack 1"]
    assert connection.closed


def test_a_message_delivered_after_a_stop_request_is_not_taken() -> None:
    # Сигнал пришёл на простое или в окно ожидания, и тут же доставлено сообщение.
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])
    connection = FakeConnection()
    handled: list[bytes] = []

    _worker(channel, connection).run(handled.append, stop=StopRequest(requested=True))

    assert handled == []
    # Сначала снять потребителя, потом отпустить: `nack` раньше освободил бы prefetch.
    assert channel.events == ["cancel", "requeue 1"]
    assert connection.closed


def test_a_message_after_a_stop_during_the_sweep_is_not_taken() -> None:
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])
    stop = StopRequest()
    handled: list[bytes] = []

    def sweep() -> None:
        stop.requested = True  # сигнал пришёл посреди прохода очистки

    _worker(channel).run(handled.append, sweep=sweep, sweep_interval=0, stop=stop)

    assert handled == []
    assert channel.events == ["cancel", "requeue 1"]


class IdleChannel(FakeChannel):
    """Пустая очередь: только такты простоя, бесконечно."""

    def __init__(self) -> None:
        super().__init__([], allow_nack=False)
        self.idle_ticks = 0

    def consume(
        self, queue: str, inactivity_timeout: float, arguments: dict[str, Any] | None = None
    ) -> Iterator[Any]:
        while True:
            self.idle_ticks += 1
            assert self.idle_ticks < 100, "цикл не вышел по просьбе остановиться"
            yield (None, None, None)


def test_a_stop_request_ends_the_idle_wait_on_the_next_tick() -> None:
    channel = IdleChannel()
    sweeps: list[int] = []

    _worker(channel).run(
        lambda body: None, sweep=lambda: sweeps.append(1), stop=StopRequest(requested=True)
    )

    assert channel.idle_ticks == 1
    assert sweeps == []  # проход очистки после просьбы остановиться не начинается
    assert channel.cancelled


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_a_stop_signal_stops_the_worker_and_flushes_the_traces(
    monkeypatch: pytest.MonkeyPatch, signum: signal.Signals
) -> None:
    before = signal.getsignal(signum)
    seen: dict[str, bool] = {}
    flushed: list[bool] = []

    class _Worker:
        def run(self, handler: object, *, stop: StopRequest, **kwargs: object) -> None:
            signal.raise_signal(signum)  # процесс не умер: обработчик поставил флаг
            seen["requested"] = stop.requested
            # Второй сигнал действовал бы как обычно: обработчик вернул прежний.
            seen["restored"] = signal.getsignal(signum) == before

    monkeypatch.setattr(factory, "build_worker", lambda settings: _Worker())
    monkeypatch.setattr(factory, "shutdown_tracing", lambda: flushed.append(True))

    settings = Settings(
        database_url="postgresql+psycopg://t:t@localhost/t",
        rabbitmq_url="amqp://guest:guest@localhost//",
        github_webhook_secret="s",
        llm_backend="stub",
    )
    # Настройки — загрузчиком: `run_worker` читает их сам после настройки логов.
    factory.run_worker(lambda: settings)

    assert seen == {"requested": True, "restored": True}
    assert flushed == [True]  # провайдер трейсов закрыт после выхода цикла
    assert signal.getsignal(signum) == before


class _Exit:
    """Порядок остановки `run_worker`: цикл, закрытие контейнера, выгрузка телеметрии."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.events: list[str] = []
        self.loop_error: BaseException | None = None
        self.close_error: Exception | None = None
        self.maintenance: dict[str, Any] = {}
        build_maintenance = factory.build_maintenance

        def recording_maintenance(uow_factory: Any, **kwargs: Any) -> Any:
            self.maintenance = kwargs
            return build_maintenance(uow_factory, **kwargs)

        async def aclose(container: Container) -> None:
            self.events.append("close")
            if self.close_error is not None:
                raise self.close_error

        monkeypatch.setattr(factory, "build_worker", lambda settings: self)
        monkeypatch.setattr(factory, "build_maintenance", recording_maintenance)
        monkeypatch.setattr(factory, "shutdown_tracing", lambda: self.events.append("telemetry"))
        monkeypatch.setattr(Container, "aclose", aclose)
        monkeypatch.setattr(logging.getLogger("app.worker.factory"), "disabled", False)

    def run(self, handler: object, **kwargs: object) -> None:
        self.events.append("loop")
        if self.loop_error is not None:
            raise self.loop_error

    def start(self) -> None:
        settings = Settings(
            database_url="postgresql+psycopg://t:t@localhost/t",
            rabbitmq_url="amqp://guest:guest@localhost//",
            github_webhook_secret="s",
            llm_backend="stub",
        )
        factory.run_worker(lambda: settings)


@pytest.fixture
def worker_exit(monkeypatch: pytest.MonkeyPatch) -> _Exit:
    return _Exit(monkeypatch)


@pytest.mark.parametrize("enabled", [True, False])
def test_the_worker_hands_the_incremental_review_flag_to_the_handler(
    worker_exit: _Exit, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """`INCREMENTAL_REVIEW_ENABLED` доходит от настроек воркера до обработчика сообщений."""
    handed: dict[str, Any] = {}
    build_handler = factory.build_review_handler

    def recording_handler(*args: Any, **kwargs: Any) -> Any:
        handed.update(kwargs)
        return build_handler(*args, **kwargs)

    monkeypatch.setattr(factory, "build_review_handler", recording_handler)
    monkeypatch.setenv("INCREMENTAL_REVIEW_ENABLED", str(enabled).lower())

    worker_exit.start()

    assert handed["incremental_review_enabled"] is enabled


def test_the_worker_hands_the_model_chain_to_the_handler(
    worker_exit: _Exit, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Настроенная цепочка моделей входит в дайджест конфигурации журнала (`incremental-review`)."""
    handed: dict[str, Any] = {}
    build_handler = factory.build_review_handler

    def recording_handler(*args: Any, **kwargs: Any) -> Any:
        handed.update(kwargs)
        return build_handler(*args, **kwargs)

    monkeypatch.setattr(factory, "build_review_handler", recording_handler)

    worker_exit.start()

    assert handed["model_chain"] == ("stub",)


@pytest.mark.parametrize(
    ("backend", "fallback", "effort", "chain"),
    [
        ("ollama", False, "high", ("ollama:local",)),
        ("ollama", True, None, ("ollama:local", "eurorouter:hosted")),
        ("ollama", True, "high", ("ollama:local", "eurorouter:hosted:high")),
        ("eurorouter", False, None, ("eurorouter:hosted",)),
        ("eurorouter", False, "low", ("eurorouter:hosted:low",)),
    ],
)
def test_the_model_chain_is_the_configured_one(
    backend: str, fallback: bool, effort: str | None, chain: tuple[str, ...]
) -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://t:t@localhost/t",
        rabbitmq_url="amqp://guest:guest@localhost//",
        github_webhook_secret="s",
        llm_backend=backend,
        ollama_model="local",
        llm_hosted_fallback=fallback,
        eurorouter_base_url="https://api.example.test/v1",
        eurorouter_model="hosted",
        eurorouter_api_keys="key",
        eurorouter_reasoning_effort=effort,
    )

    assert factory.model_chain(settings) == chain


def test_the_worker_hands_its_publisher_to_the_maintenance_pass(worker_exit: _Exit) -> None:
    """Без очереди выметенный прогон не перезапускается (#224)."""
    worker_exit.start()

    assert isinstance(worker_exit.maintenance["queue"], RabbitMQJobQueue)
    assert worker_exit.maintenance["new_id"] is new_id


def test_the_container_is_closed_after_the_loop_and_before_the_telemetry(worker_exit: _Exit) -> None:
    worker_exit.start()

    assert worker_exit.events == ["loop", "close", "telemetry"]


def test_the_container_is_closed_when_the_loop_raises(worker_exit: _Exit) -> None:
    worker_exit.loop_error = RuntimeError("соединение потеряно")

    with pytest.raises(RuntimeError, match="соединение потеряно"):
        worker_exit.start()

    assert worker_exit.events == ["loop", "close", "telemetry"]


def test_the_container_is_closed_when_the_worker_does_not_start(
    worker_exit: _Exit, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сбой сборки после контейнера. Телеметрию не закрываем: ошибку старта ещё запишет excepthook."""

    def broken(*args: object) -> None:
        raise WorkerConfigError("нет промптов")

    monkeypatch.setattr(factory, "load_checked_prompt_texts", broken)

    with pytest.raises(WorkerConfigError, match="нет промптов"):
        worker_exit.start()

    assert worker_exit.events == ["close"]


@pytest.mark.parametrize("loop_error", [None, RuntimeError("соединение потеряно")], ids=["stop", "crash"])
def test_a_failing_close_hides_neither_the_error_nor_the_telemetry(
    worker_exit: _Exit, loop_error: Exception | None, caplog: pytest.LogCaptureFixture
) -> None:
    worker_exit.loop_error = loop_error
    worker_exit.close_error = OSError("закрытие не удалось")

    with contextlib.nullcontext() if loop_error is None else pytest.raises(RuntimeError, match="соединение потеряно"):
        worker_exit.start()

    assert worker_exit.events == ["loop", "close", "telemetry"]
    (record,) = [r for r in caplog.records if r.name == "app.worker.factory" and r.levelno == logging.ERROR]
    assert record.exc_info is not None and record.exc_info[1] is worker_exit.close_error


def test_worker_connection_has_heartbeat_enabled(monkeypatch) -> None:
    """#157: heartbeat включён — мёртвое соединение брокер видит; живое не рвётся, потому что
    обработчик идёт в своём потоке, а цикл соединения отвечает брокеру."""
    captured: dict[str, Any] = {}

    class FakeBlockingConnection:
        def __init__(self, parameters: pika.URLParameters) -> None:
            captured["heartbeat"] = parameters.heartbeat

        def channel(self) -> Any:
            return SimpleNamespace(
                exchange_declare=lambda **kw: None,
                queue_declare=lambda **kw: None,
                queue_bind=lambda **kw: None,
                basic_qos=lambda **kw: None,
            )

    monkeypatch.setattr(pika, "BlockingConnection", FakeBlockingConnection)

    factory.build_worker(
        Settings(
            database_url="postgresql+psycopg://t:t@localhost/t",
            rabbitmq_url="amqp://guest:guest@localhost//",
            github_webhook_secret="s",
        )
    )

    assert captured["heartbeat"] == factory.WORKER_HEARTBEAT_SECONDS > 0


def test_the_connection_loop_turns_while_the_handler_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Обработчик — в своём потоке, главный крутит цикл соединения: ответ на heartbeat идёт
    и посреди долгой обработки, а ack — из главного потока, когда обработчик закончил."""
    monkeypatch.setattr(factory, "_HANDLER_POLL_SECONDS", 0.01)
    started = threading.Event()
    release = threading.Event()
    connection = FakeConnection()
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])

    def handler(body: bytes) -> None:
        started.set()
        handler_threads.append(threading.current_thread())
        assert release.wait(timeout=5)

    handler_threads: list[threading.Thread] = []
    runner = threading.Thread(target=lambda: _worker(channel, connection).run(handler, limit=1))
    runner.start()
    assert started.wait(timeout=5)
    while connection.polls < 3:
        time.sleep(0.01)
    release.set()
    runner.join(timeout=5)

    assert not runner.is_alive()
    assert handler_threads[0] is not runner
    assert channel.acked == [1]


def test_a_short_handler_is_acked_without_waiting_for_the_loop_tick() -> None:
    """#401: конец обработчика будит цикл соединения, и ack уходит сразу, а не на следующем
    такте в 1 с — иначе обработчик на ~1 с подтверждается через ~2 с."""
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])

    started = time.monotonic()
    _worker(channel).run(lambda body: time.sleep(0.05), limit=1)
    elapsed = time.monotonic() - started

    assert channel.acked == [1]
    assert elapsed < 0.5 < factory._HANDLER_POLL_SECONDS


def test_a_short_sweep_hands_over_to_the_message_without_waiting_for_the_loop_tick() -> None:
    """#401: проход очистки тоже будит цикл, когда закончил, — сообщение этого такта
    не ждёт следующего."""
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])
    swept: list[bool] = []

    def sweep() -> None:
        time.sleep(0.05)
        swept.append(True)

    started = time.monotonic()
    _worker(channel).run(lambda body: None, limit=1, sweep=sweep, sweep_interval=0)
    elapsed = time.monotonic() - started

    assert swept == [True]
    assert channel.acked == [1]
    assert elapsed < 0.5 < factory._HANDLER_POLL_SECONDS


def test_the_wake_up_is_not_lost_while_the_thread_finishes() -> None:
    """Колбэк пробуждения встаёт в очередь раньше, чем `add_callback_threadsafe` вернётся, и
    поток ещё жив, когда главный его выполняет. Цикл ждёт флага конца работы, а не смерти
    потока, — иначе пробуждение съедается и ack ждёт полный такт."""

    class LingeringWake(FakeConnection):
        def add_callback_threadsafe(self, callback: Any) -> None:
            super().add_callback_threadsafe(callback)
            time.sleep(0.2)

    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])

    started = time.monotonic()
    _worker(channel, LingeringWake()).run(lambda body: None, limit=1)
    elapsed = time.monotonic() - started

    assert channel.acked == [1]
    assert elapsed < 0.5 < factory._HANDLER_POLL_SECONDS


@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_closed_connection_does_not_break_the_wake_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """Соединение закрылось, пока шёл обработчик: разбудить цикл нельзя, но поток не падает,
    и главный поток доводит сообщение до конца на своём такте, как раньше."""
    monkeypatch.setattr(factory, "_HANDLER_POLL_SECONDS", 0.01)

    class ClosedConnection(FakeConnection):
        def add_callback_threadsafe(self, callback: Any) -> None:
            raise pika.exceptions.ConnectionWrongStateError("соединение закрыто")

    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])

    _worker(channel, ClosedConnection()).run(lambda body: None, limit=1)

    assert channel.acked == [1]


def test_a_run_not_started_returns_the_message_to_the_queue() -> None:
    """#157: временный сбой до захвата прогона — повтор, а не DLQ; попытка доставки
    тратится, так что после лимита сообщение всё равно уйдёт в DLQ."""
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])

    def handler(body: bytes) -> None:
        raise ReviewNotStarted("база недоступна")

    _worker(channel).run(handler, limit=1)

    assert channel.rejected == [1]
    assert channel.acked == []
    assert channel.events == ["cancel", "reject 1"]


def test_a_run_not_started_waits_before_returning_to_the_queue() -> None:
    """Повтор приходит сразу: без паузы все попытки доставки сгорели бы за секунды. Пауза —
    циклом соединения (`connection.sleep` отвечает на heartbeat), reject — после неё."""
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])

    class LoggedConnection(FakeConnection):
        def sleep(self, duration: float) -> None:
            super().sleep(duration)
            channel.events.append(f"sleep {duration}")

    connection = LoggedConnection()

    def handler(body: bytes) -> None:
        raise ReviewNotStarted("база недоступна")

    _worker(channel, connection).run(handler, limit=1)

    assert sum(connection.slept) == factory.RETRY_DELAY_SECONDS
    assert all(step <= 1 for step in connection.slept)  # шаги не дольше такта цикла
    assert channel.events[-1] == "reject 1"
    assert channel.events[:-1] == ["cancel"] + [f"sleep {step}" for step in connection.slept]


def test_a_stop_request_cuts_the_retry_pause_short() -> None:
    """SIGTERM посреди паузы: сообщение возвращается сразу, а не после всей паузы."""
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])
    stop = StopRequest()

    class StoppedConnection(FakeConnection):
        def sleep(self, duration: float) -> None:
            super().sleep(duration)
            stop.requested = True

    connection = StoppedConnection()

    def handler(body: bytes) -> None:
        raise ReviewNotStarted("база недоступна")

    _worker(channel, connection).run(handler, stop=stop, retry_delay=10)

    assert connection.slept == [1]
    assert channel.rejected == [1]


def test_the_connection_loop_turns_while_the_sweep_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проход очистки ходит в базу и GitHub: он тоже в своём потоке, а главный крутит цикл
    соединения и отвечает на heartbeat."""
    monkeypatch.setattr(factory, "_HANDLER_POLL_SECONDS", 0.01)
    started = threading.Event()
    release = threading.Event()
    connection = FakeConnection()
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])
    sweep_threads: list[threading.Thread] = []

    def sweep() -> None:
        sweep_threads.append(threading.current_thread())
        started.set()
        assert release.wait(timeout=5)

    runner = threading.Thread(
        target=lambda: _worker(channel, connection).run(
            lambda body: None, limit=1, sweep=sweep, sweep_interval=0
        )
    )
    runner.start()
    assert started.wait(timeout=5)
    while connection.polls < 3:
        time.sleep(0.01)
    assert channel.acked == []  # сообщение этого такта ждёт конца прохода
    release.set()
    runner.join(timeout=5)

    assert not runner.is_alive()
    assert sweep_threads[0] is not runner
    assert channel.acked == [1]


def test_a_sweep_killed_by_a_base_exception_stops_the_worker() -> None:
    """`KeyboardInterrupt` из потока очистки — в главный поток, как без потока."""
    channel = FakeChannel([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])

    def sweep() -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _worker(channel).run(lambda body: None, limit=1, sweep=sweep, sweep_interval=0)

    assert channel.acked == []


def test_a_lost_connection_lets_the_handler_finish_before_the_worker_exits() -> None:
    """Соединение оборвалось посреди обработки: прогон доводится до конца, а не обрывается
    выходом процесса; сообщение без подтверждения брокер вернёт."""
    finished: list[bool] = []

    class LostConnection(FakeConnection):
        def process_data_events(self, time_limit: float = 0) -> None:
            raise pika.exceptions.StreamLostError("соединение потеряно")

    def handler(body: bytes) -> None:
        time.sleep(0.05)
        finished.append(True)

    channel = FakeChannel([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])
    with pytest.raises(pika.exceptions.StreamLostError):
        _worker(channel, LostConnection()).run(handler, limit=1)

    assert finished == [True]
    assert channel.acked == []


def test_a_handler_killed_by_a_base_exception_leaves_the_message_unacked() -> None:
    """`KeyboardInterrupt` в потоке обработчика — как раньше в главном: процесс выходит без
    подтверждения, а не подтверждает сообщение молча убитого потока."""
    channel = FakeChannel([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])

    def die(body: bytes) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _worker(channel).run(die, limit=1)

    assert channel.acked == []
    assert channel.nacked == []
    assert channel.rejected == []


def test_a_limited_run_takes_the_consumer_off_before_the_last_ack() -> None:
    channel = FakeChannel([(SimpleNamespace(delivery_tag=tag, redelivered=False), None, b"{}") for tag in (1, 2)])

    _worker(channel).run(lambda body: None, limit=1)

    assert channel.events == ["cancel", "ack 1"]


def test_a_consumer_cancelled_by_the_broker_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """`x-consumer-timeout`: брокер снял потребителя, `consume` кончился сам. Воркер
    выходит не молча и второй раз потребителя не снимает."""
    channel = FakeChannel([(None, None, None)])

    with caplog.at_level(logging.WARNING, logger="app.worker.factory"):
        _worker(channel).run(lambda body: None)

    assert channel.events == []
    assert channel.consumer_arguments == CONSUMER_ARGUMENTS
    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "отменил потребителя" in record.getMessage()


def _deferring(retry_after: float) -> Any:
    def handler(body: bytes) -> None:
        raise ReviewDeferred(retry_after)

    return handler


def test_a_deferred_run_waits_until_the_probe_and_returns_without_spending_a_delivery() -> None:
    """#294: провайдер на паузе — сообщение ждёт до пробы циклом соединения и возвращается
    `nack` с requeue: `basic.reject` потратил бы попытку доставки, а пауза бывает длиннее всех."""
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])
    connection = FakeConnection()

    _worker(channel, connection).run(_deferring(3.0), limit=1)

    assert sum(connection.slept) == 3.0
    assert all(step <= 1 for step in connection.slept)
    assert channel.rejected == [] and channel.acked == []
    assert channel.events == ["cancel", "requeue 1"]


def test_a_long_pause_is_waited_in_slices_of_the_loop() -> None:
    """Пауза breaker'а до 10 минут: сообщение держится не дольше `max_defer`, потом уходит
    в очередь и откладывается снова — очистка и остановка не ждут всю паузу."""
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])
    connection = FakeConnection()

    _worker(channel, connection).run(_deferring(600.0), limit=1)

    assert sum(connection.slept) == factory.MAX_DEFER_SECONDS
    assert channel.events[-1] == "requeue 1"


def test_a_stop_request_cuts_the_defer_pause_short() -> None:
    channel = _strict([(SimpleNamespace(delivery_tag=1, redelivered=False), None, b"{}")])
    stop = StopRequest()

    class StoppedConnection(FakeConnection):
        def sleep(self, duration: float) -> None:
            super().sleep(duration)
            stop.requested = True

    connection = StoppedConnection()

    _worker(channel, connection).run(_deferring(30.0), stop=stop)

    assert connection.slept == [1]
    assert channel.events == ["requeue 1"]

"""Composition root связывает каждый порт ровно один раз — и только он."""

import asyncio
import base64
import inspect
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr

from app.api.dependencies import get_unit_of_work
from app.application import ports
from app.config import Settings
from app.domain.entities import ReviewJob
from app.infrastructure.container import (
    CABINET_VCS_LIMITS,
    WORKER_VCS_LIMITS,
    build_breakers,
    build_container,
    llm_http_timeout,
)
from app.infrastructure.db.run_changes import PostgresRunChanges
from app.infrastructure.llm.fallback import FallbackLlmGateway
from app.infrastructure.llm.openai_compatible import OpenAiCompatibleGateway
from app.infrastructure.llm.stub import StubLlmGateway
from app.infrastructure.queue.rabbitmq import PublisherClosedError

SETTINGS = Settings(
    database_url="postgresql+psycopg://test:test@localhost/test",
    rabbitmq_url="amqp://guest:guest@localhost//",
    github_webhook_secret="test-secret",
)

_JOB = ReviewJob(
    id=UUID(int=1),
    review_run_id=UUID(int=2),
    event_type="pull_request",
    action="opened",
    installation_id=1,
    repository_provider_id="1",
    repository_full_name="o/r",
    pull_request_number=1,
    head_sha="a",
    base_sha="b",
)


@dataclass(frozen=True)
class Adapter:
    """Где живёт адаптер порта: файл внутри infrastructure и имя класса."""

    source: str
    name: str


PORT_TO_ADAPTER: dict[str, Adapter] = {
    "AlertSource": Adapter("monitoring/prometheus.py", "PrometheusAlertSource"),
    "BillingRepo": Adapter("db/repositories.py", "SqlAlchemyBillingRepo"),
    "CacheStore": Adapter("cache/memory.py", "InMemoryCacheStore"),
    "DefinitionExtractor": Adapter(
        "parsing/tree_sitter_extractor.py", "TreeSitterDefinitionExtractor"
    ),
    "ContextPayloadRepo": Adapter(
        "db/repositories.py", "SqlAlchemyContextPayloadRepo"
    ),
    "FindingRepo": Adapter("db/repositories.py", "SqlAlchemyFindingRepo"),
    "InstallationCatalog": Adapter("vcs/github_installations.py", "GitHubInstallationCatalog"),
    "JobQueue": Adapter("queue/rabbitmq.py", "RabbitMQJobQueue"),
    "LlmGateway": Adapter("llm/stub.py", "StubLlmGateway"),
    "MergeRequestRepo": Adapter("db/repositories.py", "SqlAlchemyMergeRequestRepo"),
    "OAuthProvider": Adapter("oauth/github.py", "GitHubOAuthProvider"),
    "ProviderTokenRepo": Adapter("db/repositories.py", "SqlAlchemyProviderTokenRepo"),
    "PublishedCommentRepo": Adapter(
        "db/repositories.py", "SqlAlchemyPublishedCommentRepo"
    ),
    "RepositoryRepo": Adapter("db/repositories.py", "SqlAlchemyRepositoryRepo"),
    "ReviewRunRepo": Adapter("db/repositories.py", "SqlAlchemyReviewRunRepo"),
    "ReviewRunStepRepo": Adapter("db/repositories.py", "SqlAlchemyReviewRunStepRepo"),
    "RunChanges": Adapter("db/run_changes.py", "PostgresRunChanges"),
    "SessionRepo": Adapter("db/repositories.py", "SqlAlchemySessionRepo"),
    "UnitOfWork": Adapter("db/unit_of_work.py", "SqlAlchemyUnitOfWork"),
    "UserRepo": Adapter("db/repositories.py", "SqlAlchemyUserRepo"),
    "VcsGateway": Adapter("vcs/github.py", "GitHubVcsGateway"),
}


def _adapter_source(adapter: Adapter) -> str:
    return (Path("app/infrastructure") / adapter.source).read_text()


def test_every_declared_port_has_an_adapter() -> None:
    """Нет порта без реализации. YAGNI, который можно проверить."""
    assert set(ports.__all__) == set(PORT_TO_ADAPTER), (
        "каждый порт из ports.__all__ должен попасть в PORT_TO_ADAPTER "
        "вместе с адаптером — и наоборот"
    )
    for port, adapter in PORT_TO_ADAPTER.items():
        assert re.search(rf"class {adapter.name}\b", _adapter_source(adapter)), (
            f"{port} has no adapter"
        )


def test_every_adapter_is_wired_in_the_composition_root() -> None:
    """Адаптер собирается только `build_container`: сам или через другой адаптер.

    Репозитории конструируются unit of work, а не контейнером напрямую, поэтому
    проверка транзитивна: достижим из container.py — значится привязанным.
    """
    root = Path("app/infrastructure/container.py").read_text()
    sources = {adapter.name: _adapter_source(adapter) for adapter in PORT_TO_ADAPTER.values()}
    wired = {name for name in sources if re.search(rf"\b{name}\b", root)}
    changed = True
    while changed:
        changed = False
        for name in sources:
            if name in wired:
                continue
            if any(re.search(rf"\b{name}\b", sources[other]) for other in wired):
                wired.add(name)
                changed = True
    assert set(sources) == wired, f"адаптеры вне composition root: {sorted(set(sources) - wired)}"


def test_the_container_is_the_only_place_adapters_are_constructed() -> None:
    """Вызывающий за пределами infrastructure не называет конкретный адаптер."""
    adapter_names = [adapter.name for adapter in PORT_TO_ADAPTER.values()]
    for layer in ("app/api", "app/application", "app/domain"):
        for path in Path(layer).rglob("*.py"):
            text = path.read_text()
            for name in adapter_names:
                assert name not in text, f"{path} names adapter {name} directly"


def test_the_container_hands_out_a_unit_of_work() -> None:
    container = build_container(SETTINGS)
    with container.unit_of_work() as uow:
        for attribute in (
            "repositories",
            "merge_requests",
            "review_runs",
            "context_payloads",
            "findings",
            "published_comments",
            "users",
            "sessions",
        ):
            assert hasattr(uow, attribute)


def test_the_container_hands_out_a_vcs_gateway() -> None:
    """Ленивая выдача: конструирование не касается сети, контракт — порта."""
    container = build_container(SETTINGS)
    gateway = container.vcs_gateway()
    assert callable(gateway.fetch_diff)
    assert callable(gateway.fetch_pr_metadata)
    assert callable(gateway.fetch_file)


def test_the_container_caches_its_lazy_adapters() -> None:
    """Кэш токенов обязан пережить вызов builder'а (D7): иначе каждый вебхук
    получает свежий `GitHubAppAuth` с пустым кэшем и лишним POST к GitHub.
    Удалите `object.__setattr__` в контейнере — тест красный."""
    container = build_container(SETTINGS)
    assert container.vcs_gateway() is container.vcs_gateway()
    assert container.installation_catalog() is container.installation_catalog()


def test_without_a_token_key_the_unit_of_work_refuses_tokens(caplog: pytest.LogCaptureFixture) -> None:
    """Ключ не задан — токены не пишутся (вход откажет). Контейнер собирает и воркер,
    которому ключ не передаётся: предупреждения от контейнера нет."""
    with caplog.at_level(logging.WARNING):
        container = build_container(SETTINGS)
    assert "USER_TOKEN_ENCRYPTION_KEY" not in caplog.text
    assert container.unit_of_work()._cipher is None  # type: ignore[attr-defined]


def test_without_a_token_key_the_api_warns_at_startup(caplog: pytest.LogCaptureFixture) -> None:
    """Вход на таком стенде откажет — это видно в логе старта API."""
    from app.api.factory import create_app

    with caplog.at_level(logging.WARNING, logger="app.api.factory"):
        create_app(SETTINGS)
    assert "USER_TOKEN_ENCRYPTION_KEY не задан" in caplog.text


def test_with_a_token_key_the_unit_of_work_encrypts(caplog: pytest.LogCaptureFixture) -> None:
    key = base64.b64encode(bytes(range(32))).decode()
    with caplog.at_level(logging.WARNING, logger="app.infrastructure.container"):
        container = build_container(SETTINGS.model_copy(update={"user_token_encryption_key": SecretStr(key)}))
    assert "USER_TOKEN_ENCRYPTION_KEY" not in caplog.text
    assert container.unit_of_work()._cipher is not None  # type: ignore[attr-defined]


def test_the_container_hands_out_oauth_providers_by_path_name() -> None:
    container = build_container(SETTINGS)
    github = container.oauth_provider("github")
    assert github is not None
    assert callable(github.exchange_code)
    assert container.oauth_provider("bitbucket") is None


def test_the_container_keeps_one_cache_per_process() -> None:
    """In-process кэш полезен, только если переживает прогон: один объект."""
    container = build_container(SETTINGS)
    assert container.cache_store() is container.cache_store()


def test_the_run_diff_cache_is_its_own_store_kept_per_container() -> None:
    """Диффы прогонов не вытесняют записи видимости: своё хранилище, одно на контейнер."""
    container = build_container(SETTINGS)
    assert container.run_diff_cache() is container.run_diff_cache()
    assert container.run_diff_cache() is not container.cache_store()


def test_the_rules_cache_is_its_own_store_kept_per_container() -> None:
    """Исходы правил кабинета не вытесняют записи видимости: своё хранилище, одно на контейнер."""
    container = build_container(SETTINGS)
    assert container.rules_cache() is container.rules_cache()
    assert container.rules_cache() is not container.cache_store()
    assert container.rules_cache() is not container.run_diff_cache()


def test_the_run_diff_cache_keeps_24_entries() -> None:
    """Объём кэша диффов — число записей: 24 × RUN_DIFF_MAX_BYTES, старшая запись вытесняется."""
    cache = build_container(SETTINGS).run_diff_cache()

    for index in range(25):
        cache.set(f"run-{index}", "дифф", ttl_seconds=100)

    assert cache.get("run-0") is None
    assert all(cache.get(f"run-{index}") == "дифф" for index in range(1, 25))


def test_the_container_builds_the_parser_once() -> None:
    container = build_container(SETTINGS)
    extractor = container.definition_extractor()
    assert callable(extractor.extract)
    assert container.definition_extractor() is extractor


def test_the_container_hands_out_a_job_queue() -> None:
    """Очередь выдаётся лениво: конструирование не открывает соединение с брокером."""
    queue = build_container(SETTINGS).job_queue()
    assert callable(queue.enqueue)


def test_closing_the_container_closes_the_job_queue() -> None:
    """Lifespan API на остановке закрывает очередь: постановка после этого отказывает."""
    container = build_container(SETTINGS)

    asyncio.run(container.aclose())

    with pytest.raises(PublisherClosedError):
        container.job_queue().enqueue(_JOB)


def test_the_job_queue_is_closed_even_when_the_run_listener_fails_to_close(monkeypatch) -> None:
    async def broken_close(self) -> None:
        raise RuntimeError("слушатель не закрылся")

    monkeypatch.setattr(PostgresRunChanges, "close", broken_close)
    container = build_container(SETTINGS)

    with pytest.raises(RuntimeError, match="слушатель"):
        asyncio.run(container.aclose())

    with pytest.raises(PublisherClosedError):
        container.job_queue().enqueue(_JOB)


def test_the_container_hands_out_a_run_outcome_recorder() -> None:
    """Счётчик терминальных исходов — адаптер телеметрии за портом: роуты
    телеметрию не импортируют (гард-тест и спека `observability`)."""
    container = build_container(SETTINGS)
    recorder = container.run_outcome()
    assert callable(recorder.run_finished)


def test_the_fastapi_dependency_is_port_typed() -> None:
    """Зависимость, которую видит router, обещает порт, а не реализацию."""
    signature = inspect.signature(get_unit_of_work)
    annotation = str(signature.return_annotation)
    assert "UnitOfWork" in annotation
    assert "SqlAlchemy" not in annotation


def _model_settings(**overrides: object) -> Settings:
    return Settings(
        database_url="postgresql+psycopg://test:test@localhost/test",
        rabbitmq_url="amqp://guest:guest@localhost//",
        github_webhook_secret="test-secret",
        **overrides,  # type: ignore[arg-type]
    )


LOCAL = {"llm_backend": "ollama", "ollama_model": "qwen2.5-coder:7b"}
HOSTED = {
    "eurorouter_base_url": "https://eurorouter.example/v1",
    "eurorouter_model": "mistral-large-2411",
    "eurorouter_api_keys": "sk-secret-one",
}


def _built_gateway_log(caplog: pytest.LogCaptureFixture, **overrides: object) -> str:
    container = build_container(_model_settings(**overrides))
    # Сборка контейнера пишет своё (например, что ключ токенов не задан) — не о модели.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.infrastructure.container"):
        container.llm_gateway()
    return "\n".join(record.getMessage() for record in caplog.records)


def test_stub_is_handed_out_only_when_chosen() -> None:
    gateway = build_container(_model_settings(llm_backend="stub")).llm_gateway()
    assert isinstance(gateway, StubLlmGateway)


def test_container_without_a_chosen_backend_refuses_to_build_a_gateway() -> None:
    with pytest.raises(RuntimeError, match="LLM_BACKEND"):
        build_container(SETTINGS).llm_gateway()


def test_local_model_alone_keeps_the_code_in_our_network(caplog: pytest.LogCaptureFixture) -> None:
    # Ключи Eurorouter заданы, но без флага фоллбэка провайдер не подключается.
    log = _built_gateway_log(caplog, **LOCAL, **HOSTED)
    assert log == "модель: Ollama (qwen2.5-coder:7b); hosted-фоллбэк выключен"


def test_hosted_provider_is_only_ever_the_second(caplog: pytest.LogCaptureFixture) -> None:
    log = _built_gateway_log(caplog, **LOCAL, **HOSTED, llm_hosted_fallback=True)
    assert log == (
        "модель: Ollama (qwen2.5-coder:7b); фоллбэк - Eurorouter (mistral-large-2411): "
        "при сбое локальной модели код уходит hosted-провайдеру"
    )


def test_eurorouter_backend_is_the_only_provider_and_says_the_code_leaves(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log = _built_gateway_log(caplog, llm_backend="eurorouter", **HOSTED)
    assert log == (
        "модель: Eurorouter (mistral-large-2411, reasoning_effort не задан) основной, без фоллбэка: "
        "код проверяемых репозиториев уходит hosted-провайдеру"
    )
    gateway = build_container(_model_settings(llm_backend="eurorouter", **HOSTED)).llm_gateway()
    assert isinstance(gateway, FallbackLlmGateway)
    assert [name for name, _ in gateway._providers] == ["Eurorouter"]


def test_eurorouter_gets_the_reasoning_effort_from_settings() -> None:
    settings = _model_settings(llm_backend="eurorouter", eurorouter_reasoning_effort="low", **HOSTED)
    gateway = build_container(settings).llm_gateway()
    assert isinstance(gateway, FallbackLlmGateway)
    ((_, eurorouter),) = gateway._providers
    assert isinstance(eurorouter, OpenAiCompatibleGateway)
    assert eurorouter._reasoning_effort == "low"


def test_connection_to_a_model_host_times_out_long_before_the_answer_does() -> None:
    timeout = llm_http_timeout(_model_settings(**LOCAL, llm_timeout_seconds=300))
    assert (timeout.connect, timeout.read) == (10.0, 300)


def test_the_model_gateway_is_built_once() -> None:
    container = build_container(_model_settings(**LOCAL))
    gateway = container.llm_gateway()
    assert isinstance(gateway, FallbackLlmGateway)
    assert container.llm_gateway() is gateway


def test_the_api_vcs_client_keeps_a_short_timeout_and_the_worker_gets_thirty_seconds() -> None:
    """#185: вебхуку GitHub ждёт ответа 10 с - API не ждёт GitHub дольше 5 с и не пережидает
    лимит; воркеру на дифф и публикацию крупного PR - 30 с и минута на лимит."""
    api = build_container(SETTINGS).vcs_gateway()
    worker = build_container(SETTINGS, vcs_limits=WORKER_VCS_LIMITS).vcs_gateway()

    assert api._client.timeout == httpx.Timeout(5.0)
    assert api._rate_limit_budget_seconds == 0.0
    assert worker._client.timeout == httpx.Timeout(30.0, connect=5.0)
    assert worker._rate_limit_budget_seconds == 60.0


def test_the_redelivery_pass_gets_a_gateway_that_does_not_wait_out_rate_limits() -> None:
    """Отказ лимита завершает проход повтора доставок: ждать его в consume-цикле нельзя."""
    gateway = build_container(SETTINGS, vcs_limits=WORKER_VCS_LIMITS).redelivery_vcs_gateway()

    assert gateway._rate_limit_budget_seconds == 0.0  # type: ignore[attr-defined]
    assert gateway._client.timeout == httpx.Timeout(5.0)  # type: ignore[attr-defined]


def test_the_cabinet_gets_its_own_gateway_with_twenty_seconds_and_no_rate_limit_wait() -> None:
    """Дифф прогона в кабинете: 20 с на фазу, подключение 5 с, лимит не пережидается
    (поток threadpool не спит минуту); шлюз API для вебхука остаётся с 5 с."""
    container = build_container(SETTINGS)

    cabinet = container.cabinet_vcs_gateway()

    assert container.cabinet_vcs_gateway() is cabinet
    assert cabinet is not container.vcs_gateway()
    assert CABINET_VCS_LIMITS.timeout == httpx.Timeout(20.0, connect=5.0)
    assert cabinet._client.timeout == httpx.Timeout(20.0, connect=5.0)  # type: ignore[attr-defined]
    assert cabinet._rate_limit_budget_seconds == 0.0  # type: ignore[attr-defined]
    assert container.vcs_gateway()._client.timeout == httpx.Timeout(5.0)


def test_the_service_status_monitor_is_one_per_container_and_follows_prometheus_url() -> None:
    """Кэш оценки статуса живёт, только если монитор один; без адреса — без HTTP-клиента."""
    container = build_container(SETTINGS)
    assert container.service_status() is container.service_status()
    assert container.service_status()._source._client is None  # type: ignore[attr-defined]

    configured = build_container(SETTINGS.model_copy(update={"prometheus_url": "http://dmc268-prometheus:9090"}))
    client = configured.service_status()._source._client  # type: ignore[attr-defined]
    assert isinstance(client, httpx.Client)
    assert str(client.base_url) == "http://dmc268-prometheus:9090"
    assert client.timeout.read == 2.0


@pytest.mark.parametrize(
    ("secret", "key", "enabled"),
    [("whsec_x", "rk_test_x", True), ("whsec_x", "", False), ("", "rk_test_x", False), ("", "", False)],
)
def test_stripe_payments_need_both_the_webhook_secret_and_the_key(secret: str, key: str, enabled: bool) -> None:
    container = build_container(SETTINGS.model_copy(update={"stripe_webhook_secret": SecretStr(secret), "stripe_api_key": SecretStr(key)}))

    assert (container.stripe_client() is not None) is enabled


def test_the_stripe_client_waits_5_seconds_and_does_not_retry() -> None:
    """D3 change stripe-topup: Stripe ждёт ответ на доставку около 10 с, а у SDK по умолчанию 2 повтора."""
    configured = SETTINGS.model_copy(update={"stripe_webhook_secret": SecretStr("whsec_x"), "stripe_api_key": SecretStr("rk_test_x")})
    client = build_container(configured).stripe_client()

    # Публичного чтения настроек у StripeClient нет: смотрим в приватный `_requestor` SDK.
    assert client._requestor._client._timeout == 5  # type: ignore[union-attr]
    assert client._requestor._options.max_network_retries == 0  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ({"llm_backend": "stub"}, []),
        (LOCAL, ["Ollama"]),
        ({**LOCAL, **HOSTED, "llm_hosted_fallback": True}, ["Ollama", "Eurorouter"]),
        ({"llm_backend": "eurorouter", **HOSTED}, ["Eurorouter"]),
    ],
    ids=["stub", "ollama", "ollama-fallback", "eurorouter"],
)
def test_a_breaker_per_provider_a_run_can_reach(model: dict[str, object], expected: list[str]) -> None:
    """#294: GitHub и каждый провайдер фоллбэка, имена — те же, что у провайдеров фоллбэка."""
    breakers = build_breakers(_model_settings(**model))

    assert breakers.vcs.provider == "GitHub"
    assert list(breakers.llm) == expected
    assert [b.provider for b in breakers.all()] == ["GitHub", *expected]


def test_the_worker_gateways_share_the_github_breaker_and_the_api_has_none() -> None:
    """Обработчик и проход очистки зовут один GitHub — состояние общее; API отказ вебхука
    отдаёт GitHub на переотправку и без breaker'а."""
    settings = _model_settings(**LOCAL, **HOSTED, llm_hosted_fallback=True)
    breakers = build_breakers(settings)
    worker = build_container(settings, vcs_limits=WORKER_VCS_LIMITS, breakers=breakers)

    assert worker.vcs_gateway()._breaker is breakers.vcs
    assert worker.redelivery_vcs_gateway()._breaker is breakers.vcs  # type: ignore[attr-defined]
    gateway = worker.llm_gateway()
    assert isinstance(gateway, FallbackLlmGateway)
    assert gateway._breakers == breakers.llm
    assert [name for name, _ in gateway._providers] == list(breakers.llm)
    assert build_container(settings).vcs_gateway()._breaker is None

"""Composition root.

Единственное место, где порт связывается с адаптером. Выше слоя инфраструктуры
его никто не собирает, поэтому подмена реализации — правка здесь и больше
нигде. Все поля контейнера без значений по умолчанию: врывающееся поле с
дефолтом ломает порядок аргументов dataclass при следующем расширении.
"""

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic

import httpx
import stripe
from sqlalchemy import Engine, create_engine

from app.application.circuit_breaker import CircuitBreaker
from app.application.ports import (
    CacheStore,
    DefinitionExtractor,
    RunChanges,
    UnitOfWork,
)
from app.application.ports.installation_catalog import InstallationCatalog
from app.application.ports.job_queue import JobQueue
from app.application.ports.llm_gateway import LlmGateway
from app.application.ports.oauth_provider import OAuthProvider
from app.application.ports.run_outcome import RunOutcomeRecorder
from app.application.ports.vcs_gateway import VcsGateway
from app.application.ports.webhook_deliveries import WebhookDeliveries
from app.application.use_cases.service_status import ServiceStatusMonitor
from app.config import Settings
from app.domain.circuit_breaker import BreakerPolicy
from app.domain.vcs_errors import VcsError
from app.infrastructure.cache.memory import InMemoryCacheStore
from app.infrastructure.db.run_changes import PostgresRunChanges, listen_conninfo
from app.infrastructure.db.token_cipher import TokenCipher
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork, UntracedUnitOfWork
from app.infrastructure.llm.eurorouter_balance import EurorouterBalance
from app.infrastructure.llm.fallback import FallbackLlmGateway
from app.infrastructure.llm.ollama import OllamaGateway
from app.infrastructure.llm.openai_compatible import OpenAiCompatibleGateway
from app.infrastructure.llm.stub import StubLlmGateway
from app.infrastructure.monitoring.prometheus import PrometheusAlertSource
from app.infrastructure.oauth.github import GitHubOAuthProvider
from app.infrastructure.parsing.tree_sitter_extractor import (
    TreeSitterDefinitionExtractor,
)
from app.infrastructure.queue.rabbitmq import RabbitMQJobQueue
from app.infrastructure.telemetry import OtelRunOutcomeRecorder
from app.infrastructure.vcs.cached_installations import CachedInstallationCatalog
from app.infrastructure.vcs.github import GitHubVcsGateway
from app.infrastructure.vcs.github_auth import GitHubAppAuth
from app.infrastructure.vcs.github_deliveries import GitHubWebhookDeliveries
from app.infrastructure.vcs.github_installations import GitHubInstallationCatalog

logger = logging.getLogger(__name__)

_GITHUB_API = "https://api.github.com"
# Запросы от имени пользователя (вход, refresh, отзыв, список репозиториев):
# таймаут на каждую фазу httpx, подключение — короче. Refresh держит
# блокировку строки токена, и худший случай — сумма фаз, а не 10 секунд.
_GITHUB_USER_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


@dataclass(frozen=True, slots=True)
class VcsClientLimits:
    """Таймаут HTTP-клиента VCS-шлюза и бюджет ожидания лимита GitHub на один запрос."""

    timeout: httpx.Timeout
    rate_limit_budget_seconds: float


# API отвечает на вебхук, а GitHub ждёт ответа доставки 10 секунд: таймаут -
# прежнее умолчание httpx, лимит не пережидается. Отказ уходит 5xx, доставку
# переотправит воркер (#149) с паузой не меньше пяти минут.
API_VCS_LIMITS = VcsClientLimits(timeout=httpx.Timeout(5.0), rate_limit_budget_seconds=0.0)
# Воркер: дифф и список комментариев крупного PR, создание ревью с пачкой
# inline дольше 5 секунд. Минута ожидания лимита на запрос - пауза GitHub без
# заголовков; запросов публикации - единицы, и прогон не подходит к
# STALE_RUN_TIMEOUT_SECONDS (по умолчанию 30 минут) без прогресса.
WORKER_VCS_LIMITS = VcsClientLimits(
    timeout=httpx.Timeout(30.0, connect=5.0), rate_limit_budget_seconds=60.0
)
# Чтения кабинета (дифф прогона): крупный compare дольше 5 секунд вебхука, но
# запрос пользователя не ждёт минуту лимита — поток threadpool не спит, отказ
# лимита уходит 502 сразу.
CABINET_VCS_LIMITS = VcsClientLimits(
    timeout=httpx.Timeout(20.0, connect=5.0), rate_limit_budget_seconds=0.0
)
# Сбой `GET /app` для `install_url` помнится минуту: страницы списка, запрошенные
# подряд, не ждут таймаута GitHub каждая и не пишут по предупреждению на страницу.
_APP_SLUG_RETRY_SECONDS = 60.0
# Страница статуса (change add-status-page): Prometheus в сети данных отвечает за
# миллисекунды, а публичная ручка не должна висеть на нём дольше пары секунд — лучше
# `unknown`. Оценка живёт 15 с: один запрос к Prometheus на интервал скрейпа, сколько бы
# ни открывали страницу.
_PROMETHEUS_TIMEOUT = httpx.Timeout(2.0)
SERVICE_STATUS_TTL_SECONDS = 15.0
# Callback входа: путь роутера `/auth`, зарегистрированный в настройках GitHub App.
_OAUTH_CALLBACK_PATH = "/api/v1/auth/{provider}/callback"


# Breaker провайдера (#294): три отказа подряд размыкают на минуту, каждый неудачный
# пробный вызов удваивает паузу до 10 минут. Порог — не один отказ: моргнувший
# провайдер прогоны не откладывает. Потолок паузы много короче порога ждущего прогона
# (`QUEUED_RUN_TIMEOUT_SECONDS`, 6 часов): отложенный прогон успевает пойти.
BREAKER_POLICY = BreakerPolicy(failure_threshold=3, pause_seconds=60.0, max_pause_seconds=600.0)
GITHUB = "GitHub"
OLLAMA = "Ollama"
EUROROUTER = "Eurorouter"


@dataclass(frozen=True, slots=True)
class ProviderBreakers:
    """Breaker'ы процесса: GitHub и каждый провайдер модели по имени из фоллбэка."""

    vcs: CircuitBreaker
    llm: Mapping[str, CircuitBreaker]

    def all(self) -> list[CircuitBreaker]:
        return [self.vcs, *self.llm.values()]


def build_breakers(
    settings: Settings, *, clock: Callable[[], float] = monotonic, policy: BreakerPolicy = BREAKER_POLICY
) -> ProviderBreakers:
    """Breaker на GitHub и на каждого провайдера модели, до которого может дойти вызов.

    У заглушки модели breaker'а нет: она не ходит в сеть.
    """
    names: list[str] = []
    if settings.llm_backend == "ollama":
        names.append(OLLAMA)
    if settings.llm_backend == "eurorouter" or (settings.llm_backend == "ollama" and settings.llm_hosted_fallback):
        names.append(EUROROUTER)
    return ProviderBreakers(
        vcs=CircuitBreaker(GITHUB, policy, clock=clock),
        llm={name: CircuitBreaker(name, policy, clock=clock) for name in names},
    )


@dataclass(frozen=True, slots=True)
class Container:
    """Всё, что можно передать слою приложения."""

    engine: Engine
    settings: Settings
    # Ключ шифрования токенов пользователя; `None` — не задан, и токены не
    # пишутся и не читаются (вход отказывает), остальное работает.
    _token_cipher: TokenCipher | None
    # Один экземпляр на процесс, а не фабрика: `RabbitMQJobQueue` сам держит
    # переиспользуемое AMQP-соединение, и это работает, только если каждый
    # запрос получает один и тот же объект, а не новый на каждый вызов
    # `job_queue()`. Тип — адаптер, а не порт: `aclose` останавливает его
    # фоновый поток heartbeat и закрывает соединение.
    _job_queue: RabbitMQJobQueue
    # Заглушка ленивого адаптера до первого обращения. Кэш installation
    # tokens обязан пережить один вызов builder'а, иначе теряется смысл
    # кэша (design D7): поэтому шлюз создаётся один раз и запоминается
    # в frozen-контейнере через `object.__setattr__`.
    _vcs_gateway: GitHubVcsGateway | None
    # Ленивый шлюз чтений кабинета со своими лимитами (`CABINET_VCS_LIMITS`):
    # свой клиент и свой кэш installation tokens, бюджет вебхука не трогает.
    _cabinet_vcs_gateway: VcsGateway | None
    # Таймаут и ожидание лимита VCS-шлюза: у API и воркера свои.
    _vcs_limits: VcsClientLimits
    # Репозитории, видимые пользователю, — запросы с его токеном; App-реквизиты
    # и кэш installation tokens ему не нужны. Конструирование — без сети.
    _installation_catalog: InstallationCatalog
    # Провайдеры входа по имени из пути `/auth/{provider}`. Конструирование —
    # без сети, поэтому они собираются сразу, а не лениво.
    _oauth_providers: Mapping[str, OAuthProvider]
    # In-process кэш живёт, пока жив процесс, — только если он один на
    # контейнер: фабрика на каждый вызов теряла бы всё между прогонами.
    _cache_store: CacheStore
    # Диффы прогонов кабинета (change review-run-diff, D4) — своё хранилище с
    # малым лимитом записей: в общем они вытесняли бы записи видимости (FIFO по
    # числу) и занимали бы до 1024 × размер диффа.
    _run_diff_cache: CacheStore
    # Исходы `.review/rules.md` для кабинета (change repository-settings, D7) — тоже своё
    # хранилище: запись на каждый новый sha ветки по умолчанию не вытесняет видимость.
    _rules_cache: CacheStore
    # Слушатель изменений прогонов для потока событий API: соединение `LISTEN`
    # открывается при первой подписке, воркеру оно не нужно.
    _run_changes: PostgresRunChanges
    # Ленивый, как VCS-шлюз: процессу API параметры модели не нужны, а
    # HTTP-клиенты провайдеров создаются один раз на процесс.
    _llm_gateway: LlmGateway | None
    # Ленивый, как VCS-шлюз: процессу API парсеры грамматик не нужны.
    _definition_extractor: DefinitionExtractor | None
    # Время `monotonic()`, до которого `app_slug` после сбоя не спрашивает
    # GitHub; `0.0` — сбоя не было.
    _app_slug_retry_at: float
    # Один на процесс: в нём кэш оценки статуса сервиса на SERVICE_STATUS_TTL_SECONDS.
    _service_status: ServiceStatusMonitor
    # Клиент Stripe для приёма оплаты; `None` — приём выключен (`app/config.py`).
    _stripe_client: stripe.StripeClient | None
    # Breaker'ы провайдеров (#294) — у воркера; `None` — без них (API: отказ вебхука
    # GitHub переотправит сам, отложить его некуда).
    _breakers: ProviderBreakers | None

    def unit_of_work(self) -> UnitOfWork:
        return SqlAlchemyUnitOfWork(self.engine, self._token_cipher)

    def stripe_client(self) -> stripe.StripeClient | None:
        return self._stripe_client

    def untraced_unit_of_work(self) -> UnitOfWork:
        """Единица работы без спанов SQL — для опроса в потоке событий."""
        return UntracedUnitOfWork(self.engine, self._token_cipher)

    def job_queue(self) -> JobQueue:
        """Выдать очередь задач; соединение с брокером открывается лениво,
        при первом `enqueue`, — старт без RabbitMQ не падает."""
        return self._job_queue

    def llm_gateway(self) -> LlmGateway:
        """Собрать адаптер модели при первом обращении; конструирование - без сети."""
        gateway = self._llm_gateway
        if gateway is None:
            breakers = self._breakers.llm if self._breakers is not None else None
            gateway = build_llm_gateway(self.settings, breakers=breakers)
            object.__setattr__(self, "_llm_gateway", gateway)
        return gateway

    def vcs_gateway(self) -> GitHubVcsGateway:
        """Собрать VCS-шлюз при первом обращении; конструирование — без сети."""
        gateway = self._vcs_gateway
        if gateway is None:
            gateway = self._build_vcs_gateway(self._vcs_limits)
            object.__setattr__(self, "_vcs_gateway", gateway)
        return gateway

    def app_slug(self) -> str | None:
        """Slug GitHub App для ссылки на экран установки; `None` — узнать не удалось.

        Тот же `GET /app` и тот же кэш шлюза, что у логина бота: запрос один на
        процесс. Без ключа приложения GitHub не спрашиваем; сбой GitHub — `None` и
        предупреждение в лог, а не ошибка списка: список от ключа приложения не зависит.
        После сбоя `_APP_SLUG_RETRY_SECONDS` GitHub не спрашиваем и сразу отдаём `None`.
        """
        if not self.settings.github_app_configured:
            return None
        if monotonic() < self._app_slug_retry_at:
            return None
        try:
            return self.vcs_gateway().app_slug()
        except VcsError:
            object.__setattr__(self, "_app_slug_retry_at", monotonic() + _APP_SLUG_RETRY_SECONDS)
            logger.warning("slug GitHub App не получен: install_url не отдаётся", exc_info=True)
            return None

    def cabinet_vcs_gateway(self) -> VcsGateway:
        """VCS-шлюз чтений кабинета (дифф прогона): 20 с на запрос, лимит не пережидается.

        Не `vcs_gateway()`: у того 5 с — бюджет ответа на вебхук. Собирается при
        первом обращении и живёт с контейнером; конструирование — без сети.
        """
        gateway = self._cabinet_vcs_gateway
        if gateway is None:
            gateway = self._build_vcs_gateway(CABINET_VCS_LIMITS)
            object.__setattr__(self, "_cabinet_vcs_gateway", gateway)
        return gateway

    def redelivery_vcs_gateway(self) -> VcsGateway:
        """VCS-шлюз прохода повтора доставок (#149): лимит GitHub не пережидается.

        Отказ лимита завершает проход (`webhook-intake`), а ожидание общего шлюза
        воркера держало бы consume-цикл дольше бюджета прохода. Свой клиент и
        `GitHubAppAuth`; собирается воркером один раз, конструирование — без сети.
        """
        return self._build_vcs_gateway(API_VCS_LIMITS)

    def _build_vcs_gateway(self, limits: VcsClientLimits) -> GitHubVcsGateway:
        client = httpx.Client(base_url=_GITHUB_API, timeout=limits.timeout)
        auth = GitHubAppAuth(
            self.settings.github_app_id, self.settings.github_app_private_key.get_secret_value(), client
        )
        return GitHubVcsGateway(
            auth,
            client,
            rate_limit_budget_seconds=limits.rate_limit_budget_seconds,
            public_origin=self.settings.public_origin,
            breaker=self._breakers.vcs if self._breakers is not None else None,
        )

    def webhook_deliveries(self) -> WebhookDeliveries:
        """Доставки вебхука GitHub App — для повтора упавших (#149).

        Свой клиент и свой `GitHubAppAuth`: нужен только JWT приложения, кэш
        installation tokens шлюза ни к чему. Собирается воркером один раз;
        конструирование — без сети.
        """
        client = httpx.Client(base_url=_GITHUB_API, timeout=_GITHUB_USER_TIMEOUT)
        auth = GitHubAppAuth(
            self.settings.github_app_id, self.settings.github_app_private_key.get_secret_value(), client
        )
        return GitHubWebhookDeliveries(client, auth)

    def installation_catalog(self) -> InstallationCatalog:
        """Репозитории установок GitHub App, видимые пользователю по его токену."""
        return self._installation_catalog

    def visibility_catalog(self, catalog: InstallationCatalog, *, read: bool = True) -> InstallationCatalog:
        """`catalog` с кэшем списка видимых репозиториев — для видимости прогонов и репозиториев.

        `read=False` — всегда к GitHub, свежий ответ в кэш: возврат с установки
        приложения (Setup URL, change `repositories-one-list`).
        Каталог — аргументом, а не свой: тесты подменяют каталог зависимостью API,
        и кэш должен лечь поверх подменённого.
        """
        return CachedInstallationCatalog(
            catalog,
            self._cache_store,
            self.settings.visible_repositories_cache_ttl_seconds,
            read=read,
        )

    def oauth_provider(self, name: str) -> OAuthProvider | None:
        """Провайдер входа по имени из пути; неизвестное имя — `None`."""
        return self._oauth_providers.get(name)

    def cache_store(self) -> CacheStore:
        return self._cache_store

    def run_diff_cache(self) -> CacheStore:
        """Кэш диффов прогонов по паре коммитов; не `cache_store()`."""
        return self._run_diff_cache

    def rules_cache(self) -> CacheStore:
        """Кэш исходов загрузки правил для кабинета; не `cache_store()`."""
        return self._rules_cache

    def run_changes(self) -> RunChanges:
        return self._run_changes

    def service_status(self) -> ServiceStatusMonitor:
        """Статус сервиса для публичной страницы — с кэшем оценки, один на процесс."""
        return self._service_status

    def run_outcome(self) -> RunOutcomeRecorder:
        """Счётчик терминальных исходов прогонов — адаптер телеметрии.

        Роуты телеметрию не импортируют (гард-тест и спека `observability`):
        порт на адаптер связывает composition root.
        """
        return OtelRunOutcomeRecorder()

    async def aclose(self) -> None:
        """Закрыть то, что живёт до конца процесса: слушатель изменений прогонов,
        соединение очереди с его фоновым потоком heartbeat.

        Очередь закрывается в своём потоке: `close()` ждёт lock постановки до
        нескольких секунд и не должен останавливать event loop. Эти до 4 с
        прибавляются к graceful-таймауту uvicorn — lifespan shutdown идёт после
        него — и учтены в stop grace контейнера API (20 с, `infra/app.tf`). Воркер зовёт
        его после выхода consume-цикла.
        """
        try:
            await self._run_changes.close()
        finally:
            await asyncio.to_thread(self._job_queue.close)

    def definition_extractor(self) -> DefinitionExtractor:
        extractor = self._definition_extractor
        if extractor is None:
            extractor = TreeSitterDefinitionExtractor()
            object.__setattr__(self, "_definition_extractor", extractor)
        return extractor


def build_container(
    settings: Settings,
    *,
    vcs_limits: VcsClientLimits = API_VCS_LIMITS,
    breakers: ProviderBreakers | None = None,
) -> Container:
    # pool_pre_ping: соединение, умершее в простое (перезапуск сервера, idle
    # timeout, NAT сбросил поток), обнаруживается при выдаче из пула и
    # заменяется, а не всплывает OperationalError на следующем запросе.
    # hide_parameters: текст ошибки SQLAlchemy не несёт `[parameters: …]` — в
    # параметрах бывает код из диффа, а текст ошибки попадает в лог и в спан
    # (`record_exception`, статус спана).
    return Container(
        engine=create_engine(
            settings.database_url,
            future=True,
            pool_pre_ping=True,
            hide_parameters=True,
            # Пул — явно из настроек, а не умолчанием диалекта: предел,
            # который публикует `instrument_pool`, обязан совпадать с фактом.
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
        ),
        settings=settings,
        _token_cipher=_token_cipher(settings),
        _job_queue=RabbitMQJobQueue(settings.rabbitmq_url),
        _vcs_gateway=None,
        _cabinet_vcs_gateway=None,
        _vcs_limits=vcs_limits,
        _installation_catalog=_build_installation_catalog(settings),
        _oauth_providers={
            "github": GitHubOAuthProvider(
                settings.github_app_client_id,
                settings.github_app_client_secret.get_secret_value(),
                settings.public_origin + _OAUTH_CALLBACK_PATH.format(provider="github"),
                httpx.Client(timeout=_GITHUB_USER_TIMEOUT),
            ),
        },
        _cache_store=InMemoryCacheStore(),
        # shortcut: 24 × RUN_DIFF_MAX_BYTES: ≈ 48 МиБ ASCII, ≈ 96 МиБ с кириллицей,
        # до ≈ 192 МиБ с символом вне BMP (PEP 393); считать байты, если лимит
        # или число записей поднимут
        _run_diff_cache=InMemoryCacheStore(max_entries=24),
        _rules_cache=InMemoryCacheStore(max_entries=256),
        _run_changes=PostgresRunChanges(listen_conninfo(settings.database_url)),
        _llm_gateway=None,
        _definition_extractor=None,
        _app_slug_retry_at=0.0,
        _service_status=ServiceStatusMonitor(
            _build_alert_source(settings),
            ttl_seconds=SERVICE_STATUS_TTL_SECONDS,
            monotonic=monotonic,
            now=lambda: datetime.now(UTC),
        ),
        _stripe_client=_build_stripe_client(settings),
        _breakers=breakers,
    )


# Запрос сессии идёт внутри доставки, а Stripe ждёт её ответа около 10 с; повтор — дело Stripe
# (доставка с 5xx повторяется), поэтому своих повторов нет (change stripe-topup, D3).
_STRIPE_TIMEOUT_SECONDS = 5


def _build_stripe_client(settings: Settings) -> stripe.StripeClient | None:
    key = settings.stripe_api_key.get_secret_value()
    if not key or not settings.stripe_webhook_secret.get_secret_value():
        return None
    return stripe.StripeClient(
        key, http_client=stripe.RequestsClient(timeout=_STRIPE_TIMEOUT_SECONDS), max_network_retries=0
    )


def _build_alert_source(settings: Settings) -> PrometheusAlertSource:
    """Без `PROMETHEUS_URL` клиента нет: статус — `unknown`, запросов нет. Конструирование — без сети."""
    if not settings.prometheus_url:
        return PrometheusAlertSource(None)
    return PrometheusAlertSource(httpx.Client(base_url=settings.prometheus_url, timeout=_PROMETHEUS_TIMEOUT))


def _build_installation_catalog(settings: Settings) -> GitHubInstallationCatalog:
    """Свой клиент и свой `GitHubAppAuth`: каталогу нужен только JWT приложения
    (проверка установки), кэш installation tokens шлюза ему не нужен.
    Конструирование — без сети."""
    client = httpx.Client(base_url=_GITHUB_API, timeout=_GITHUB_USER_TIMEOUT)
    auth = GitHubAppAuth(settings.github_app_id, settings.github_app_private_key.get_secret_value(), client)
    return GitHubInstallationCatalog(client, auth)


def _token_cipher(settings: Settings) -> TokenCipher | None:
    # Предупреждение о пустом ключе пишет только API (`app/api/factory.py`):
    # контейнер собирает и воркер, а ему ключ не нужен и не передаётся.
    key = settings.user_token_key
    return None if key is None else TokenCipher(key)


# Подключение в нашей сети или к hosted-провайдеру дольше этого - сбой, а не
# медленная модель: выключенный хост Ollama иначе держал бы вызов весь таймаут
# ответа (change `llm-gateway-review-fixes`, design D3).
_LLM_CONNECT_TIMEOUT_SECONDS = 10.0


def llm_http_timeout(settings: Settings) -> httpx.Timeout:
    """Таймауты HTTP к провайдерам модели: ответ - из настроек, подключение - свой."""
    return httpx.Timeout(settings.llm_timeout_seconds, connect=_LLM_CONNECT_TIMEOUT_SECONDS)


def _eurorouter(settings: Settings, timeout: httpx.Timeout) -> tuple[str, LlmGateway]:
    return (
        EUROROUTER,
        OpenAiCompatibleGateway(
            httpx.Client(base_url=settings.eurorouter_base_url, timeout=timeout),
            settings.eurorouter_model,
            settings.eurorouter_keys,
            name="Eurorouter",
            max_attempts=settings.llm_max_attempts,
            reasoning_effort=settings.eurorouter_reasoning_effort,
        ),
    )


# Опрос баланса Eurorouter (#119): не чаще раза в 5 минут, таймаут каждой фазы запроса - 5 с.
_LLM_BALANCE_TTL_SECONDS = 300.0
_LLM_BALANCE_TIMEOUT_SECONDS = 5.0


def build_llm_balance(settings: Settings) -> EurorouterBalance:
    """Остаток баланса Eurorouter по первому ключу. Конструирование - без сети."""
    return EurorouterBalance(
        httpx.Client(base_url=settings.eurorouter_base_url, timeout=_LLM_BALANCE_TIMEOUT_SECONDS),
        settings.eurorouter_keys[0],
        ttl_seconds=_LLM_BALANCE_TTL_SECONDS,
        monotonic=monotonic,
    )


def build_llm_gateway(
    settings: Settings, *, breakers: Mapping[str, CircuitBreaker] | None = None
) -> LlmGateway:
    """Порядок провайдеров не выбирается: локальная модель первая, hosted -
    только вторым и только по флагу (change `add-llm-gateway`, design D3), или
    hosted единственным при `LLM_BACKEND=eurorouter` (change `eurorouter-primary-backend`).

    Итог пишется в лог: по нему видно, может ли код проверяемых
    репозиториев уйти за пределы нашей сети.
    """
    if settings.llm_backend is None:
        raise RuntimeError("LLM_BACKEND не задан: выберите stub, ollama или eurorouter")
    if settings.llm_backend == "stub":
        logger.info("модель: заглушка без похода к модели")
        return StubLlmGateway()
    timeout = llm_http_timeout(settings)
    if settings.llm_backend == "eurorouter":
        logger.info(
            "модель: Eurorouter (%s, reasoning_effort %s) основной, без фоллбэка: код проверяемых репозиториев уходит hosted-провайдеру",
            settings.eurorouter_model,
            settings.eurorouter_reasoning_effort or "не задан",
        )
        return FallbackLlmGateway([_eurorouter(settings, timeout)], breakers=breakers)
    providers: list[tuple[str, LlmGateway]] = [
        (
            OLLAMA,
            OllamaGateway(
                httpx.Client(base_url=settings.ollama_base_url, timeout=timeout),
                settings.ollama_model,
                window_tokens=settings.llm_context_window_tokens,
                max_attempts=settings.llm_max_attempts,
            ),
        )
    ]
    local = f"модель: Ollama ({settings.ollama_model})"
    if not settings.llm_hosted_fallback:
        logger.info("%s; hosted-фоллбэк выключен", local)
        return FallbackLlmGateway(providers, breakers=breakers)
    providers.append(_eurorouter(settings, timeout))
    logger.info(
        "%s; фоллбэк - Eurorouter (%s): при сбое локальной модели код уходит hosted-провайдеру",
        local,
        settings.eurorouter_model,
    )
    return FallbackLlmGateway(providers, breakers=breakers)

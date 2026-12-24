"""Прогон ревью: список, чтение вместе с находками и ручной запуск.

Один связный ответ, не два эндпоинта: прогон без находок бессмысленно
смотреть отдельно от них (design.md change'а add-review-rest-api).

`ReviewJob` — общая модель ответа ручного запуска и приёма вебхука, лежит в
`app/api/schemas.py` вместе с проекцией `review_job`. Правила ручного запуска —
`app/application/use_cases/launch_review.py` (change `manual-review-launch`, #273).
"""

from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, Field, ValidationInfo, field_validator
from pydantic_core import PydanticCustomError

from app.api.dependencies import (
    get_cabinet_vcs_gateway,
    get_installation_catalog,
    get_job_queue,
    get_run_diff_cache,
    get_run_outcome,
    get_settings,
    get_token_provider,
    get_unit_of_work,
    get_unit_of_work_factory,
    get_visibility_catalog,
)
from app.api.errors import (
    ERRORS_403_ORIGIN_OR_MANAGE,
    ERRORS_404_REPOSITORY_OR_NOT_IN_INSTALLATION,
    ERRORS_404_REVIEW,
    ERRORS_404_REVIEW_OR_NOT_IN_INSTALLATION,
    ERRORS_409_DIFF_UNAVAILABLE,
    ERRORS_409_REVIEW_ACTIVE,
    ERRORS_410_COMMIT_NOT_FOUND_OR_DIFF_EXPIRED,
    ERRORS_413_BODY,
    ERRORS_422,
    ERRORS_422_OR_DIFF_TOO_LARGE,
    ERRORS_502_SCM,
    ERRORS_502_SCM_DIFF,
    ERRORS_502_SCM_VISIBILITY,
    ApiError,
)
from app.api.pagination import DEFAULT_LIMIT, Limit, Offset, page_size
from app.api.problems import ErrorCode
from app.api.repositories import as_user, is_visible, user_repositories
from app.api.schemas import (
    FAILED_STAGE_DESCRIPTION,
    FailedStage,
    MergeRequestBase,
    RepositoryBase,
    ReviewJob,
    StrictRequest,
    UtcDatetime,
    UtcDatetimeParam,
    euro_string,
    review_job,
    without_nul,
)
from app.api.session import SESSION_REQUIRED, SESSION_RESPONSES, current_session
from app.application.ports import InstallationCatalog, OAuthProvider, UnitOfWork
from app.application.ports.cache_store import CacheStore
from app.application.ports.job_queue import JobQueue
from app.application.ports.run_outcome import RunOutcomeRecorder
from app.application.ports.vcs_gateway import VcsGateway
from app.application.run_feed_events import visible_repository_ids
from app.application.use_cases.auth import SignedIn
from app.application.use_cases.launch_review import (
    LaunchRefusal,
    LaunchRequest,
    launch_review,
)
from app.application.use_cases.run_diff import (
    RUN_DIFF_MAX_LINES,
    RepositoryNotInstalled,
    RunCommitNotFound,
    RunDiffExpired,
    RunDiffUnavailable,
    load_run_diff,
)
from app.config import Settings
from app.domain.entities import MergeRequest, Repository, ReviewRun, ReviewRunListEntry
from app.domain.enums import (
    CommentKind,
    CoverageReason,
    DiffSide,
    FindingCategory,
    FindingSeverity,
    Provider,
    ReviewRunStatus,
    TriggerSource,
    VerificationOutcome,
)
from app.domain.ids import new_id
from app.domain.llm_usage import LlmUsage
from app.domain.payload_retention import diff_expired_at
from app.domain.provider_links import merge_request_url
from app.domain.run_list import run_list_filter
from app.domain.vcs_errors import DiffTooLargeError, VcsError

# Задача #273, change `manual-review-launch`.
COVERAGE_REASON_DESCRIPTION = (
    "Почему ревью покрыло дифф не полностью: balance — у плательщика репозитория не хватило денег, "
    "прогон завершён без вызова модели, находок нет, на head check run failure «Недостаточно средств»; "
    "null — ревью прошло как обычно, в том числе у инкрементального прогона без непроверенных изменений, "
    "который модель не вызывает."
)
_CREATE_REVIEW_DESCRIPTION = (
    "Требует сессию и `Origin` сервиса; `Origin` проверяется раньше сессии и разбора тела. Запускает "
    "ревью текущего head-коммита запроса на изменение (задача #273): прогон с `trigger = manual` "
    "записывается, коммитится и ставится в очередь — `202` с `ReviewJob`. `trigger` тела принимает "
    "только `manual`, иначе `422 VALIDATION_ERROR` с `where = body.trigger` до запросов к GitHub. "
    "Проверки по порядку: репозиторий по id токеном пользователя мимо кэша видимости "
    "(`GET /repositories/{id}`) — GitHub его не отдаёт или публичный отдан только с правом чтения, "
    "репозиторий не подключён к сервису или выключен — `404 REPOSITORY_NOT_FOUND`, ответ один и тот "
    "же; у пользователя нет роли push, triage, maintain или admin (в том числе read на приватном) — "
    "`403 REPOSITORY_MANAGE_REQUIRED`; приложение не установлено на репозиторий или установка "
    "приостановлена — `404 REPOSITORY_NOT_IN_INSTALLATION`; свежие метаданные PR от имени установки: "
    "PR нет — `404 REPOSITORY_NOT_FOUND` с `detail` про запрос на изменение; PR закрыт или смёржен, "
    "открыт из форка (в том числе удалённого) автором не из `OWNER`, `MEMBER`, `COLLABORATOR` — "
    "`422 VALIDATION_ERROR` с `where = body.pull_request_number`. Повтор ревью уже проверенного "
    "коммита разрешён: завершённый прогон любого источника новому не мешает. Активный прогон на этот "
    "коммит, в том числе выигравший гонку, — `409 REVIEW_ALREADY_ACTIVE`, записей нет. Запуск "
    "работает и при `auto_review_enabled = false` — настройка управляет только автоматическим ревью "
    "по вебхуку; `branch_filter` не применяется. Известное ограничение: вебхук на коммит, уже "
    "проверенный вручную (переотправка доставки), создаёт ещё один прогон — дублем вебхук считает "
    "только прогон по вебхуку. Токен пользователя непригоден — `401 UNAUTHENTICATED`, сессия "
    "закрывается; GitHub не ответил или ответил ошибкой — `502 SCM_UNAVAILABLE`, записей нет. Сбой "
    "постановки в очередь — `500 INTERNAL_ERROR`, прогон переводится в `failed` и следующему запуску "
    "не мешает."
)

# Решения 2 и 4 в dmc-268-ui-t1#37; реализация — #87 (change review-run-diff).
_DIFF_DESCRIPTION = (
    "Требует сессию. Дифф пары коммитов base_sha...head_sha прогона у GitHub (задача #87): все изменённые "
    "файлы в порядке диффа, включая файлы, которые ревью отфильтровало (lock-файлы, сгенерированное). "
    "Видимость прогона — то же правило, что у GET /reviews: невидимый или несуществующий прогон — "
    "404 REVIEW_NOT_FOUND, без запроса установки приложения и диффа к GitHub. Пара коммитов без изменений — "
    "200 с пустым files. 410 DIFF_EXPIRED — дифф прогона удалён по сроку хранения (diff_expired_at прогона "
    "не null): проверяется первым, раньше base_sha, кэша и GitHub. Дифф кэшируется в памяти "
    "API по паре коммитов на час, без привязки к пользователю: видимость проверяется до чтения кэша; "
    "номер установки приложения спрашивается у GitHub на каждом промахе кэша. Отказы не кэшируются: 409 DIFF_UNAVAILABLE — у прогона нет base_sha, "
    "к GitHub не ходили; 404 REPOSITORY_NOT_IN_INSTALLATION — приложение не установлено на репозиторий или "
    "установка приостановлена; 410 COMMIT_NOT_FOUND — GitHub не знает коммит прогона; 422 DIFF_TOO_LARGE — "
    f"дифф больше RUN_DIFF_MAX_BYTES (2 МиБ) или {RUN_DIFF_MAX_LINES} строк, либо GitHub сам отказался его строить "
    "(422 на сравнение); 502 SCM_UNAVAILABLE — прочий сбой GitHub."
)
_STEPS_DESCRIPTION = (
    "Требует сессию. Шаги воркера по порядку начала (при равном начале — по id): этап, статус, начало, "
    "длительность, токены, код ошибки; без запросов и ответов модели. Повтор этапа (новая попытка вызова "
    "модели) — отдельный шаг того же этапа. Прогон, у которого шагов ещё нет, — 200 с пустым items; "
    "404 REVIEW_NOT_FOUND, если прогона нет или он не виден пользователю."
)

# Видимость прогонов — решение А в dmc-268-ui-t1#43: одно правило на список, поток GET /events и
# ручки одного прогона (#127).
VISIBILITY_RULE = (
    "Пользователю видны только прогоны репозиториев, к которым у него есть доступ на GitHub "
    "(любая роль; публичный репозиторий, на котором у пользователя роли нет, не виден), — то же "
    "правило, что у GET /repositories."
)
_LIST_DESCRIPTION = (
    "Требует сессию; параметры запроса проверяются раньше обращения к GitHub. Снимок списка прогонов "
    "ревью, сначала новые — по created_at по убыванию, при равном created_at — по id по убыванию. "
    + VISIBILITY_RULE
    + " Фильтры складываются через «и»: status — один или несколько статусов (параметр повторяется); "
    "active=true — только активные (queued, building_context, analysing, publishing), active=false — "
    "только завершённые (completed, failed, cancelled), вместе со status — пересечение; repository_id — "
    "прогоны одного или нескольких репозиториев (параметр повторяется), невидимый или несуществующий "
    "репозиторий не даёт 404, его прогонов просто нет в списке; "
    "author — точное совпадение логина автора запроса на изменение; q — подстрока без учёта регистра "
    "в заголовке, авторе или исходной ветке запроса на изменение либо точное совпадение номера "
    "(42 или #42). У q и author пустая "
    "строка — без фильтра. created_from (включительно) и created_to (исключительно) — диапазон по "
    "created_at прогона, время с зоной (в ответах — UTC с Z); created_from позже created_to — 422 "
    "VALIDATION_ERROR в query.created_to. Постранично: limit выше 200 не отклоняется, а приводится к "
    "200. total — сколько прогонов подходит под фильтры без учёта limit и offset. findings_count — "
    "то же, что число элементов findings в GET /reviews/{review_run_id}: находки, оставшиеся после "
    "отсева и верификатора, а не опубликованные комментарии. Самих находок и комментариев в строке "
    "нет. Изменения после снимка приходят потоком GET /events; поток фильтры не учитывает, "
    "поэтому при активных фильтрах или не на первой странице клиент на событие перезапрашивает "
    "страницу, а без фильтров на первой странице — делает upsert строки."
)
# Сессия — на весь роутер: исключения видны здесь, а не в middleware.
router = APIRouter(
    prefix="/api/v1/reviews",
    tags=["reviews"],
    dependencies=SESSION_REQUIRED,
    responses=SESSION_RESPONSES,
)


class CreateReviewRequest(StrictRequest):
    """Запрос ручного запуска ревью запроса на изменение."""

    # strict у модели не пропустил бы enum строкой: тело приходит разобранным JSON, а в
    # Python-режиме strict ждёт экземпляр enum. Для enum-полей — точечно строкой из списка.
    provider: Provider = Field(strict=False, description="Хостинг репозитория.", examples=["github"])
    provider_repository_id: str = Field(
        min_length=1,
        max_length=255,
        description="Идентификатор репозитория у провайдера (repositories.provider_id).",
        examples=["123456789"],
    )
    pull_request_number: int = Field(
        ge=1, le=2_147_483_647, description="Номер запроса на изменение у провайдера.", examples=[123]
    )
    # Схема поля — общий `TriggerSource` (её держат типы фронтенда), значение проверяет валидатор:
    # отказ идёт общим путём проверки тела, `where = body.trigger` (D9).
    trigger: TriggerSource = Field(
        strict=False, description="Источник запуска; принимается только manual.", examples=["manual"]
    )

    @field_validator("trigger")
    @classmethod
    def _only_manual(cls, trigger: TriggerSource) -> TriggerSource:
        if trigger is not TriggerSource.MANUAL:
            raise PydanticCustomError("trigger_not_manual", "принимается только manual")
        return trigger


class RuleRefResponse(BaseModel):
    """Пункт правила владельца, по которому выпущена находка."""

    name: str = Field(description="Имя правила из .review/rules.md.", examples=["Error Handling Standards"])
    check: int = Field(description="Номер пункта правила, с 1.", examples=[2])
    check_text: str = Field(description="Текст пункта на момент прогона.")


class FindingResponse(BaseModel):
    """Находка ревью, привязанная к строке диффа."""

    id: UUID
    file_path: str = Field(description="Путь файла от корня репозитория.", examples=["app/main.py"])
    side: DiffSide = Field(description="Сторона диффа, к которой привязана находка.", examples=["new"])
    old_line: int | None = Field(description="Строка в старой версии файла, с 1; null, если находка на новой стороне.")
    new_line: int | None = Field(description="Строка в новой версии файла, с 1; null, если находка на старой стороне.")
    category: FindingCategory = Field(description="Ось ревью, к которой относится находка.", examples=["security"])
    severity: FindingSeverity = Field(description="Насколько находка важна.", examples=["high"])
    message: str = Field(description="Текст замечания.")
    suggestion: str | None = Field(description="Предлагаемая правка; null, если её нет.")
    confidence: float | None = Field(
        description="Уверенность модели в находке, обычно от 0 до 1; null, если модель её не дала."
    )
    rule: RuleRefResponse | None = Field(
        description="Пункт правила владельца, по которому выпущена находка; null - находка по стандартным критериям."
    )
    covered_by_finding_id: UUID | None = Field(
        description=(
            "Находка прошлого прогона того же запроса на изменение, чей тред бота уже говорит об этой "
            "проблеме: своего комментария у находки нет, повтор не публиковался. null - находка "
            "опубликована своим комментарием или прогон её ещё не публиковал."
        )
    )


class RepositorySummary(RepositoryBase):
    """Репозиторий запроса на изменение: ровно то, что нужно, чтобы его назвать и сослаться."""


class MergeRequestSummary(MergeRequestBase):
    """Запрос на изменение, который ревьюит прогон, вместе с его репозиторием."""

    url: str | None = Field(
        description=(
            "Страница запроса на изменение у провайдера; строится из провайдера, полного имени "
            "репозитория и номера. null, если формат ссылки провайдера не поддержан."
        ),
        examples=["https://github.com/octo-org/api/pull/42"],
    )
    repository: RepositorySummary = Field(description="Репозиторий запроса на изменение.")


class PublishedCommentResponse(BaseModel):
    """Комментарий, который прогон опубликовал на хостинге."""

    id: UUID
    finding_id: UUID | None = Field(
        description="Находка, к которой относится комментарий или ответ в тред; null у сводки."
    )
    provider_comment_id: str = Field(description="Идентификатор комментария у провайдера.", examples=["2345678901"])
    kind: CommentKind = Field(
        description="Форма комментария: сводка, комментарий к строке или ответ в тред.", examples=["inline"]
    )
    published_at: UtcDatetime = Field(description="Когда комментарий опубликован.")


class RunUsageResponse(BaseModel):
    """Расход вызовов модели прогона: токены по видам и стоимость у провайдера.

    Сумма по всем ответам модели прогона, включая повторы по схеме, смену ключа и фоллбэк.
    """

    input_tokens: int = Field(ge=0, description="Входные токены всех вызовов модели прогона.")
    output_tokens: int = Field(ge=0, description="Выходные токены всех вызовов модели прогона.")
    cost_eur: str = Field(
        pattern=r"^\d+(\.\d+)?$",
        description=(
            "Стоимость у провайдера в евро — точная десятичная строка без экспоненты и хвостовых нулей "
            "(до 10 знаков после точки, как у баланса Eurorouter); ноль — \"0\". Строкой, а не числом JSON: "
            "число клиент прочёл бы во float. Цена на момент вызова; у локальной модели и провайдера без "
            "стоимости в евро — 0."
        ),
        examples=["0.0000913"],
    )


def _usage_response(usage: LlmUsage | None) -> RunUsageResponse | None:
    if usage is None:
        return None
    return RunUsageResponse(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cost_eur=euro_string(usage.cost_eur),
    )


class ReviewRunResponse(BaseModel):
    """Прогон ревью вместе с его находками."""

    id: UUID
    merge_request_id: UUID = Field(description="Запрос на изменение, к которому относится прогон.")
    merge_request: MergeRequestSummary = Field(description="Запрос на изменение прогона: тот же, что merge_request_id.")
    head_sha: str = Field(
        description="Коммит, который ревьюится.", examples=["a1b2c3d4e5f6789012345678abcdef0123456789"]
    )
    base_sha: str | None = Field(
        description="Коммит, относительно которого считается дифф; null только у прогонов, записанных до появления колонки.",
        examples=["fedcba0987654321fedcba0987654321fedcba09"],
    )
    status: ReviewRunStatus = Field(description="Текущий статус прогона.", examples=["completed"])
    trigger: TriggerSource = Field(description="Что запустило прогон.", examples=["webhook"])
    model: str | None = Field(description=(
        "Модель LLM, которая провела ревью; null до анализа, у прогона без денег и у инкрементального прогона без "
        "непроверенных изменений."
    ))
    tokens_used: int | None = Field(
        description="Токенов LLM потрачено; null до анализа, 0 у прогона биллинга без вызова модели: без денег "
        "(coverage_reason = balance) или с резервом, снятым при сбое или отмене до анализа; 0 и у инкрементального "
        "прогона без непроверенных изменений."
    )
    usage: RunUsageResponse | None = Field(
        description=(
            "Входные и выходные токены и стоимость; их сумма может не совпасть с tokens_used — это итог провайдера."
            " null до анализа и у прогонов, записанных до разбивки; у прогона биллинга без вызова модели (без денег"
            " или с резервом, снятым до анализа) нулевой: 0 токенов и \"0\" €. Нулевой и у инкрементального прогона без"
            " непроверенных изменений."
        )
    )
    rejected_findings: int = Field(ge=0, description="Сколько находок отброшено: привязка вне изменённых строк диффа.")
    verification: VerificationOutcome | None = Field(
        description="Итог второго прохода модели (Reflection Pass); null, пока анализ не завершён.",
        examples=["verified"],
    )
    verifier_dropped_findings: int = Field(ge=0, description="Сколько находок отбросил верификатор.")
    coverage_reason: CoverageReason | None = Field(description=COVERAGE_REASON_DESCRIPTION, examples=["balance"])
    duration_seconds: float | None = Field(description="Длительность прогона в секундах; null, пока не завершён.")
    failure_reason: str | None = Field(description="Почему прогон упал; null, если не падал.")
    failed_stage: FailedStage | None = Field(description=FAILED_STAGE_DESCRIPTION)
    last_progress_at: UtcDatetime = Field(description="Время последнего перехода состояния.")
    diff_expired_at: UtcDatetime | None = Field(
        description=(
            "Когда дифф прогона удалён по сроку хранения (CONTEXT_PAYLOAD_RETENTION_DAYS): время стирания "
            "последнего из его пакетов контекста. null, пока стёрты не все тела пакетов, и у прогона без "
            "пакетов (упал до сборки контекста). Не null — GET /reviews/{review_run_id}/diff отвечает "
            "410 DIFF_EXPIRED."
        )
    )
    created_at: UtcDatetime = Field(description="Когда прогон создан.")
    updated_at: UtcDatetime = Field(description="Когда запись последний раз менялась.")
    findings: list[FindingResponse] = Field(description="Находки прогона: по времени создания, затем по id.")
    published_comments: list[PublishedCommentResponse] = Field(
        description="Комментарии, опубликованные прогоном на хостинге: по времени публикации, затем по id."
    )


class ReviewRunListItem(BaseModel):
    """Прогон ревью строкой списка: без находок и комментариев.

    Те же данные — у каждого события прогона `run.*` в потоке GET /events.
    """

    id: UUID
    status: ReviewRunStatus = Field(description="Текущий статус прогона.", examples=["analysing"])
    trigger: TriggerSource = Field(description="Что запустило прогон.", examples=["webhook"])
    head_sha: str = Field(
        description="Коммит, который ревьюится.", examples=["a1b2c3d4e5f6789012345678abcdef0123456789"]
    )
    created_at: UtcDatetime = Field(description="Когда прогон создан.")
    updated_at: UtcDatetime = Field(
        description=(
            "Когда запись последний раз менялась; из двух версий строки новее та, где оно больше, "
            "при равном — пришедшая позже."
        )
    )
    last_progress_at: UtcDatetime = Field(description="Время последнего перехода состояния.")
    duration_seconds: float | None = Field(description="Длительность прогона в секундах; null, пока не завершён.")
    failed_stage: FailedStage | None = Field(description=FAILED_STAGE_DESCRIPTION)
    coverage_reason: CoverageReason | None = Field(description=COVERAGE_REASON_DESCRIPTION, examples=["balance"])
    findings_count: int = Field(
        ge=0,
        description=(
            "Сколько находок у прогона — столько же, сколько элементов findings в GET /reviews/{review_run_id}: "
            "после отсева и верификатора, не опубликованные комментарии."
        ),
    )
    merge_request: MergeRequestSummary = Field(description="Запрос на изменение, который ревьюит прогон.")


class ReviewRunListResponse(BaseModel):
    """Страница списка прогонов ревью."""

    items: list[ReviewRunListItem] = Field(
        description="Прогоны: по created_at по убыванию, при равном created_at — по id по убыванию."
    )
    total: int = Field(ge=0, description="Сколько прогонов подходит под фильтры, без учёта limit и offset.")


def _optional_text(max_length: int, description: str) -> Any:
    """Текстовый фильтр: пустая строка — без фильтра, как отсутствующий параметр."""
    return Field(default=None, max_length=max_length, description=f"{description} Пустая строка — без фильтра.")


# Предел значений фильтра по репозиториям: каждое уходит в `IN (…)` запроса списка.
REPOSITORY_FILTER_MAX_ITEMS = 50


class ReviewRunListQuery(BaseModel):
    """Параметры запроса списка прогонов.

    Одной моделью, а не отдельными параметрами: проверка диапазона дат смотрит на два поля
    сразу, и её ошибка приходит вместе с ошибками схемы, в `query.created_to`. FastAPI
    раскладывает модель на параметры запроса, в схеме она отдельным компонентом не появляется.
    """

    status: list[ReviewRunStatus] | None = Field(
        default=None, description="Статусы прогона; параметр повторяется: ?status=queued&status=analysing."
    )
    active: bool | None = Field(
        default=None, description="true — только активные прогоны, false — только завершённые; не задан — все."
    )
    repository_id: list[UUID] | None = Field(
        default=None,
        max_length=REPOSITORY_FILTER_MAX_ITEMS,
        description=(
            "Прогоны этих репозиториев; параметр повторяется: ?repository_id=…&repository_id=…, "
            f"не больше {REPOSITORY_FILTER_MAX_ITEMS} значений."
        ),
    )
    author: str | None = _optional_text(255, "Логин автора запроса на изменение, точное совпадение.")
    q: str | None = _optional_text(
        200,
        "Подстрока без учёта регистра в заголовке, авторе или исходной ветке запроса на изменение "
        "либо точное совпадение номера (42 или #42).",
    )
    created_from: UtcDatetimeParam | None = Field(
        default=None, description="Прогоны, созданные не раньше этого времени (включительно); время с зоной."
    )
    created_to: UtcDatetimeParam | None = Field(
        default=None, description="Прогоны, созданные раньше этого времени (исключительно); время с зоной."
    )
    limit: Limit = DEFAULT_LIMIT
    offset: Offset = 0

    @field_validator("author", "q")
    @classmethod
    def _text_fits_postgres(cls, value: str | None) -> str | None:
        """Текст фильтра уходит в SQL параметром: NUL отказал бы в базе ответом 500."""
        return None if value is None else without_nul(value)

    @field_validator("created_to")
    @classmethod
    def _range_is_not_reversed(cls, created_to: datetime | None, info: ValidationInfo) -> datetime | None:
        """Начало диапазона позже конца — ошибка `created_to`; равные границы — пустой диапазон."""
        created_from = info.data.get("created_from")
        if created_to is not None and created_from is not None and created_from > created_to:
            raise PydanticCustomError("range_reversed", "created_from позже created_to")
        return created_to


def visible_run_with_repository(
    review_run_id: Annotated[UUID, Path(description="Идентификатор прогона ревью.")],
    signed_in: SignedIn = Depends(current_session),
    catalog: InstallationCatalog = Depends(get_visibility_catalog),
    oauth: OAuthProvider = Depends(get_token_provider),
    uow_factory: Callable[[], UnitOfWork] = Depends(get_unit_of_work_factory),
) -> tuple[ReviewRun, Repository]:
    """Прогон и его репозиторий, если прогон виден пользователю, — по тому же правилу, что список и поток.

    Невидимый прогон отвечает так же, как несуществующий, `404 REVIEW_NOT_FOUND`. GitHub
    спрашиваем до чтения прогона и при любом id: иначе `502`, `401` или задержка ответа
    выдали бы, что такой id есть. `full_name` репозитория — из ответа GitHub: в базе он тот,
    что был при подключении, а переименованный репозиторий по старому имени отвечает `301`.
    """
    visible = {r.provider_id: r for r in user_repositories(signed_in, catalog, oauth, uow_factory)}
    with uow_factory() as uow:
        run = uow.review_runs.get(review_run_id)
        repository = None if run is None else _repository_of(uow, run)
    if run is None or repository is None or not is_visible(repository, visible):
        raise ApiError(HTTPStatus.NOT_FOUND, ErrorCode.REVIEW_NOT_FOUND, "Прогона ревью с таким id нет.")
    return run, replace(repository, full_name=visible[repository.provider_id].full_name)


def visible_run(
    run_and_repository: tuple[ReviewRun, Repository] = Depends(visible_run_with_repository),
) -> ReviewRun:
    """Прогон, если он виден пользователю; иначе `404 REVIEW_NOT_FOUND`."""
    return run_and_repository[0]


def _repository_of(uow: UnitOfWork, run: ReviewRun) -> Repository:
    """Репозиторий прогона через его запрос на изменение; внешние ключи с RESTRICT — их отсутствие — 500."""
    merge_request = uow.merge_requests.get(run.merge_request_id)
    if merge_request is None:
        raise RuntimeError(f"У прогона {run.id} нет запроса на изменение {run.merge_request_id}.")
    repository = uow.repositories.get(merge_request.repository_id)
    if repository is None:
        raise RuntimeError(f"У запроса на изменение {merge_request.id} нет репозитория {merge_request.repository_id}.")
    return repository


@router.post(
    "",
    status_code=HTTPStatus.ACCEPTED,
    response_model=ReviewJob,
    summary="Запустить ревью вручную",
    response_description="ReviewJob создан и поставлен в очередь.",
    description=_CREATE_REVIEW_DESCRIPTION,
    responses={
        **ERRORS_403_ORIGIN_OR_MANAGE,
        **ERRORS_404_REPOSITORY_OR_NOT_IN_INSTALLATION,
        **ERRORS_409_REVIEW_ACTIVE,
        **ERRORS_413_BODY,
        **ERRORS_422,
        **ERRORS_502_SCM,
    },
)
def create_review(
    body: CreateReviewRequest,
    signed_in: SignedIn = Depends(current_session),
    # Роль — мимо кэша: `user_repository` кэш видимости не читает.
    catalog: InstallationCatalog = Depends(get_visibility_catalog),
    # Без кэша видимости: номер установки меняется при переустановке приложения.
    installations: InstallationCatalog = Depends(get_installation_catalog),
    oauth: OAuthProvider = Depends(get_token_provider),
    vcs: VcsGateway = Depends(get_cabinet_vcs_gateway),
    uow_factory: Callable[[], UnitOfWork] = Depends(get_unit_of_work_factory),
    queue: JobQueue = Depends(get_job_queue),
    run_outcome: RunOutcomeRecorder = Depends(get_run_outcome),
) -> ReviewJob:
    # Синхронная `def`: GitHub, база и брокер блокирующие, FastAPI уводит ручку в threadpool.
    uow = uow_factory()
    request = LaunchRequest(
        provider=body.provider,
        provider_repository_id=body.provider_repository_id,
        pull_request_number=body.pull_request_number,
    )
    outcome = as_user(
        signed_in,
        oauth,
        lambda user: launch_review(
            request,
            catalog=catalog,
            installations=installations,
            vcs=vcs,
            uow=uow,
            queue=queue,
            user=user,
            now=lambda: datetime.now(UTC),
            new_id=new_id,
            run_outcome=run_outcome,
        ),
    )
    if isinstance(outcome, LaunchRefusal):
        raise _launch_refusal(outcome)
    if outcome.run is None or outcome.merge_request is None or outcome.repository is None:
        raise RuntimeError(f"исход {outcome.kind!r} ручного запуска без записей для проекции ReviewJob")
    return review_job(outcome.run, outcome.merge_request, outcome.repository)


def _pull_request_refused(reason: str) -> ApiError:
    """`422` по номеру PR: тело — той же формы, что у проверки тела, `reason` без значения из запроса."""
    return ApiError(
        HTTPStatus.UNPROCESSABLE_CONTENT,
        ErrorCode.VALIDATION_ERROR,
        "Параметры запроса не прошли проверку, ошибок: 1.",
        errors=[{"where": "body.pull_request_number", "reason": reason}],
    )


def _launch_refusal(refusal: LaunchRefusal) -> ApiError:
    """Отказ ручного запуска — существующим кодом (таблица D7 change `manual-review-launch`)."""
    match refusal:
        case LaunchRefusal.REPOSITORY_NOT_FOUND:
            return ApiError(HTTPStatus.NOT_FOUND, ErrorCode.REPOSITORY_NOT_FOUND, "Репозитория с таким id нет.")
        case LaunchRefusal.MANAGE_REQUIRED:
            return ApiError(
                HTTPStatus.FORBIDDEN,
                ErrorCode.REPOSITORY_MANAGE_REQUIRED,
                "Запускать ревью может только пользователь с ролью push, triage, maintain или admin на репозиторий.",
            )
        case LaunchRefusal.NOT_INSTALLED:
            return ApiError(
                HTTPStatus.NOT_FOUND,
                ErrorCode.REPOSITORY_NOT_IN_INSTALLATION,
                "Приложение не установлено на репозиторий или установка приостановлена.",
            )
        case LaunchRefusal.PULL_REQUEST_NOT_FOUND:
            return ApiError(
                HTTPStatus.NOT_FOUND,
                ErrorCode.REPOSITORY_NOT_FOUND,
                "Запроса на изменение с таким номером в репозитории нет.",
            )
        case LaunchRefusal.PULL_REQUEST_NOT_OPEN:
            return _pull_request_refused("запрос на изменение закрыт или смёржен")
        case LaunchRefusal.PULL_REQUEST_UNTRUSTED:
            return _pull_request_refused("запрос на изменение из форка от автора не из участников репозитория")
        case LaunchRefusal.ALREADY_ACTIVE:
            return ApiError(
                HTTPStatus.CONFLICT, ErrorCode.REVIEW_ALREADY_ACTIVE, "По этому коммиту уже идёт прогон ревью."
            )


@router.get(
    "",
    response_model=ReviewRunListResponse,
    summary="Список прогонов ревью",
    response_description="Страница прогонов и общее число подходящих под фильтры.",
    description=_LIST_DESCRIPTION,
    responses={**ERRORS_422, **ERRORS_502_SCM_VISIBILITY},
)
def list_reviews(
    query: Annotated[ReviewRunListQuery, Query()],
    signed_in: SignedIn = Depends(current_session),
    catalog: InstallationCatalog = Depends(get_visibility_catalog),
    oauth: OAuthProvider = Depends(get_token_provider),
    uow_factory: Callable[[], UnitOfWork] = Depends(get_unit_of_work_factory),
) -> ReviewRunListResponse:
    # Видимые репозитории — вызовом, а не зависимостью: зависимость FastAPI выполняется
    # и тогда, когда параметры запроса не прошли проверку, а 422 не должен стоить запроса в GitHub.
    repositories = user_repositories(signed_in, catalog, oauth, uow_factory)
    run_filter = run_list_filter(
        visible=visible_repository_ids(uow_factory(), repositories),
        repository_ids=query.repository_id,
        statuses=query.status,
        active=query.active,
        author=query.author,
        q=query.q,
        created_from=query.created_from,
        created_to=query.created_to,
    )
    with uow_factory() as uow:
        page = uow.review_runs.list_page(run_filter, page_size(query.limit), query.offset)
    return ReviewRunListResponse(items=[review_run_list_item(entry) for entry in page.entries], total=page.total)


@router.get(
    "/{review_run_id}",
    response_model=ReviewRunResponse,
    summary="Прогон ревью вместе с находками",
    response_description="Прогон, его запрос на изменение, находки и опубликованные комментарии.",
    description=(
        "Требует сессию. 404 REVIEW_NOT_FOUND, если прогона нет или он не виден пользователю. Находки — в "
        "стабильном порядке: по времени создания, затем по id. Прогон без находок — 200 с пустым findings. "
        "Опубликованные комментарии — по времени публикации, затем по id; пока прогон ничего не опубликовал — "
        "пустой published_comments. diff_expired_at — когда дифф прогона удалён по сроку хранения: "
        "заполнено, когда стёрты тела всех пакетов контекста прогона; иначе и у прогона без пакетов — null."
    ),
    responses={**ERRORS_404_REVIEW, **ERRORS_422, **ERRORS_502_SCM_VISIBILITY},
)
def get_review(
    run: ReviewRun = Depends(visible_run),
    uow: UnitOfWork = Depends(get_unit_of_work),
) -> ReviewRunResponse:
    findings = uow.findings.list_for_run(run.id)
    comments = uow.published_comments.list_for_run(run.id)
    return ReviewRunResponse.model_validate(
        {
            **asdict(run),
            "usage": _usage_response(run.usage),
            "merge_request": _merge_request_summary(uow, run),
            "diff_expired_at": diff_expired_at(uow.context_payloads.body_expiry_stats_for_run(run.id)),
            "findings": [{**asdict(f), **asdict(f.anchor)} for f in findings],
            "published_comments": [asdict(c) for c in comments],
        }
    )


def _merge_request_summary(uow: UnitOfWork, run: ReviewRun) -> dict[str, Any]:
    """Запрос на изменение прогона с его репозиторием — данные для MergeRequestSummary."""
    # Запрос на изменение и репозиторий держат внешние ключи с RESTRICT: их отсутствие —
    # нарушение целостности базы, а не «не найдено», поэтому 500, а не 404.
    merge_request = uow.merge_requests.get(run.merge_request_id)
    if merge_request is None:
        raise RuntimeError(f"У прогона {run.id} нет запроса на изменение {run.merge_request_id}.")
    repository = uow.repositories.get(merge_request.repository_id)
    if repository is None:
        raise RuntimeError(f"У запроса на изменение {merge_request.id} нет репозитория {merge_request.repository_id}.")
    return _summary(merge_request, repository)


def _summary(merge_request: MergeRequest, repository: Repository) -> dict[str, Any]:
    return {
        **asdict(merge_request),
        "url": merge_request_url(repository.provider, repository.full_name, merge_request.number),
        "repository": asdict(repository),
    }


def review_run_list_item(entry: ReviewRunListEntry) -> ReviewRunListItem:
    """Строка списка из записи, собранной одним запросом на пачку (`list_changed`)."""
    return ReviewRunListItem.model_validate(
        {
            **asdict(entry.run),
            "merge_request": _summary(entry.merge_request, entry.repository),
            "findings_count": entry.findings_count,
        }
    )


class DiffLineResponse(BaseModel):
    """Строка ханка."""

    kind: Literal["added", "removed", "context"] = Field(description="Добавлена, удалена или контекст.")
    old_line: int | None = Field(description="Номер в старой версии файла, с 1; null у добавленной строки.")
    new_line: int | None = Field(description="Номер в новой версии файла, с 1; null у удалённой строки.")
    content: str = Field(description="Текст строки без префикса +, - или пробела.")


class DiffHunkResponse(BaseModel):
    """Ханк unified diff."""

    header: str = Field(description="Заголовок ханка после @@: обычно сигнатура окружающего кода.")
    old_start: int = Field(description="Первая строка ханка в старой версии файла.")
    old_count: int = Field(description="Строк ханка в старой версии файла.")
    new_start: int = Field(description="Первая строка ханка в новой версии файла.")
    new_count: int = Field(description="Строк ханка в новой версии файла.")
    lines: list[DiffLineResponse] = Field(description="Строки ханка по порядку.")


class DiffFileResponse(BaseModel):
    """Изменённый файл запроса на изменение."""

    path: str = Field(description="Путь файла от корня репозитория.", examples=["app/main.py"])
    previous_path: str | None = Field(description="Путь до переименования; null, если файл не переименован.")
    status: Literal["added", "modified", "deleted", "renamed"] = Field(description="Что произошло с файлом.")
    is_binary: bool = Field(description="Бинарный файл: ханков нет.")
    language: str | None = Field(description="Язык для подсветки синтаксиса; null, если не определён.")
    additions: int = Field(ge=0, description="Добавленных строк.")
    deletions: int = Field(ge=0, description="Удалённых строк.")
    hunks: list[DiffHunkResponse] = Field(description="Ханки файла по порядку.")


class ReviewDiffResponse(BaseModel):
    """Дифф запроса на изменение, который ревьюил прогон."""

    files: list[DiffFileResponse] = Field(description="Изменённые файлы, включая файлы без замечаний.")


class ReviewRunStepResponse(BaseModel):
    """Шаг воркера в прогоне."""

    stage: Literal["fetching_diff", "building_context", "analysing", "verifying", "publishing"] = Field(
        description="Этап прогона.", examples=["analysing"]
    )
    status: Literal["running", "completed", "failed"] = Field(description="Состояние шага.")
    started_at: UtcDatetime = Field(description="Когда шаг начался.")
    duration_seconds: float | None = Field(description="Длительность шага; null, пока шаг идёт.")
    tokens_used: int | None = Field(description="Токенов LLM потрачено на шаге; null, если шаг модель не вызывал или расход неизвестен (брошенный шаг).")
    error_code: str | None = Field(description="Код ошибки шага; null, если шаг не падал.", examples=["LLM_TIMEOUT"])


class ReviewRunStepListResponse(BaseModel):
    """Шаги прогона."""

    items: list[ReviewRunStepResponse] = Field(description="Шаги по порядку начала.")


@router.get(
    "/{review_run_id}/diff",
    response_model=ReviewDiffResponse,
    summary="Дифф прогона",
    response_description="Изменённые файлы с ханками.",
    description=_DIFF_DESCRIPTION,
    responses={
        **ERRORS_404_REVIEW_OR_NOT_IN_INSTALLATION,
        **ERRORS_409_DIFF_UNAVAILABLE,
        **ERRORS_410_COMMIT_NOT_FOUND_OR_DIFF_EXPIRED,
        **ERRORS_422_OR_DIFF_TOO_LARGE,
        **ERRORS_502_SCM_DIFF,
    },
)
def get_review_diff(
    run_and_repository: tuple[ReviewRun, Repository] = Depends(visible_run_with_repository),
    # Без кэша видимости: номер установки меняется при переустановке приложения.
    installations: InstallationCatalog = Depends(get_installation_catalog),
    vcs: VcsGateway = Depends(get_cabinet_vcs_gateway),
    cache: CacheStore = Depends(get_run_diff_cache),
    settings: Settings = Depends(get_settings),
    uow_factory: Callable[[], UnitOfWork] = Depends(get_unit_of_work_factory),
) -> ReviewDiffResponse:
    # Синхронная `def`: шлюз и кэш блокирующие, FastAPI уводит ручку в threadpool.
    run, repository = run_and_repository
    # Короткая транзакция: соединение с базой не держится, пока идёт запрос к GitHub.
    with uow_factory() as uow:
        expired_at = diff_expired_at(uow.context_payloads.body_expiry_stats_for_run(run.id))
    try:
        view = load_run_diff(
            run,
            repository,
            installations=installations,
            vcs=vcs,
            cache=cache,
            max_bytes=settings.run_diff_max_bytes,
            diff_expired_at=expired_at,
        )
    except RunDiffExpired:
        raise ApiError(HTTPStatus.GONE, ErrorCode.DIFF_EXPIRED, "Дифф прогона удалён по сроку хранения.") from None
    except RunDiffUnavailable:
        raise ApiError(
            HTTPStatus.CONFLICT, ErrorCode.DIFF_UNAVAILABLE, "У прогона нет базового коммита: дифф построить не из чего."
        ) from None
    except RepositoryNotInstalled:
        raise ApiError(
            HTTPStatus.NOT_FOUND,
            ErrorCode.REPOSITORY_NOT_IN_INSTALLATION,
            "Приложение не установлено на репозиторий прогона или установка приостановлена.",
        ) from None
    except RunCommitNotFound:
        raise ApiError(
            HTTPStatus.GONE, ErrorCode.COMMIT_NOT_FOUND, "GitHub не знает коммиты прогона: дифф больше не получить."
        ) from None
    except DiffTooLargeError:
        raise ApiError(
            HTTPStatus.UNPROCESSABLE_CONTENT,
            ErrorCode.DIFF_TOO_LARGE,
            f"Дифф прогона больше лимита: {settings.run_diff_max_bytes} байт или {RUN_DIFF_MAX_LINES} строк, "
            "либо GitHub отказался его строить.",
        ) from None
    except VcsError as error:
        # После `DiffTooLargeError`: он тоже `VcsError`.
        raise ApiError(
            HTTPStatus.BAD_GATEWAY, ErrorCode.SCM_UNAVAILABLE, "GitHub не ответил или ответил ошибкой."
        ) from error
    return ReviewDiffResponse.model_validate({"files": [asdict(file) for file in view]})


@router.get(
    "/{review_run_id}/steps",
    response_model=ReviewRunStepListResponse,
    summary="Шаги прогона",
    response_description="Шаги воркера по порядку.",
    description=_STEPS_DESCRIPTION,
    responses={**ERRORS_404_REVIEW, **ERRORS_422, **ERRORS_502_SCM_VISIBILITY},
)
def get_review_steps(
    run: ReviewRun = Depends(visible_run),
    uow: UnitOfWork = Depends(get_unit_of_work),
) -> ReviewRunStepListResponse:
    steps = uow.review_run_steps.list_for_run(run.id)
    return ReviewRunStepListResponse.model_validate({"items": [asdict(step) for step in steps]})

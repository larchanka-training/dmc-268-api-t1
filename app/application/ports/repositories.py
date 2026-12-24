"""Что слою приложения позволено знать о хранении.

Структурные протоколы: адаптер никогда не импортирует этот модуль, и у слоя
инфраструктуры нет compile-time зависимости от слоя приложения. Каждая
сигнатура говорит в доменных типах: ниже нет ни сессии, ни engine, ни
SQLAlchemy.
"""

from collections.abc import Collection, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app.domain.analytics import Analytics, AnalyticsFilter
from app.domain.entities import (
    BalanceCredit,
    BotThread,
    ContextPayload,
    Finding,
    MergeRequest,
    OpenReviewThread,
    ProviderToken,
    PublishedComment,
    Repository,
    RepositorySettings,
    ReviewedHunk,
    ReviewRun,
    ReviewRunListEntry,
    ReviewRunStep,
    Session,
    StoredContextPayload,
    User,
)
from app.domain.enums import Provider
from app.domain.llm_usage import LlmUsage
from app.domain.payload_retention import BodyExpiryStats
from app.domain.run_feed import FeedCursor
from app.domain.run_list import RunListFilter, RunListPage


class RepositoryRepo(Protocol):
    def get(self, repository_id: UUID) -> Repository | None: ...

    def find_by_provider(self, provider: Provider, provider_id: str) -> Repository | None: ...

    def list_by_provider_ids(self, provider: Provider, provider_ids: Collection[str]) -> list[Repository]:
        """Зарегистрированные репозитории провайдера из списка его id, выключенные тоже; незарегистрированных нет."""
        ...

    def add(self, repository: Repository) -> bool:
        """Вставить репозиторий; `False` — пара провайдер + id уже занята.

        Два параллельных подключения одного репозитория не должны давать
        ошибку базы: проигравший получает `False` и отвечает конфликтом.
        """
        ...

    def reconnect(self, repository: Repository) -> Repository | None:
        """Включить выключенную запись той же пары провайдер + id: `connected_at`, имя, ветка и
        `updated_at` — из `repository`; прежние `id` и история остаются.

        Вернуть обновлённую запись; `None` — выключенной записи нет (нет вовсе или уже включена,
        в том числе параллельным запросом).
        """
        ...

    def disconnect(self, repository_id: UUID, now: datetime) -> None:
        """Выключить ревью: `connected_at = NULL`; уже выключенный или отсутствующий — без ошибки."""
        ...

    def update_settings(
        self, repository_id: UUID, settings: RepositorySettings, now: datetime
    ) -> Repository | None:
        """Заменить настройки ревью целиком и `updated_at = now`.

        Вернуть записанную запись; `None` — записи нет (в том числе удалили параллельно).
        """
        ...

    def set_payer(self, repository_id: UUID, user_id: UUID, now: datetime) -> Repository | None:
        """Сделать плательщиком `user_id` и `updated_at = now`; `None` — записи нет."""
        ...

    def drop_payer(self, repository_id: UUID, user_id: UUID, now: datetime) -> bool:
        """Снять плательщика, если это `user_id`; `False` — записи нет или платит другой."""
        ...

    def list_paid_by(self, user_id: UUID) -> list[Repository]:
        """Репозитории, где `user_id` — плательщик, по `full_name`."""
        ...


class MergeRequestRepo(Protocol):
    def get(self, merge_request_id: UUID) -> MergeRequest | None: ...

    def lock(self, merge_request_id: UUID) -> None:
        """Заблокировать запрос на изменение до конца транзакции: прогоны одного PR пишут
        журнал по очереди."""
        ...

    def find_by_number(self, repository_id: UUID, number: int) -> MergeRequest | None: ...

    def list_for_repository(
        self, repository_id: UUID, limit: int, offset: int
    ) -> list[MergeRequest]: ...

    def add(self, merge_request: MergeRequest) -> None: ...

    def update(self, merge_request: MergeRequest) -> None: ...


class ReviewRunRepo(Protocol):
    def get(self, run_id: UUID) -> ReviewRun | None: ...

    def find_active(self, merge_request_id: UUID, head_sha: str) -> ReviewRun | None: ...

    def find_reviewed(self, merge_request_id: UUID, head_sha: str) -> ReviewRun | None:
        """Самый поздний прогон по вебхуку на этот коммит в `REVIEWED_STATUSES`."""
        ...

    def find_completed_manual(self, merge_request_id: UUID, head_sha: str) -> ReviewRun | None:
        """Самый поздний ручной прогон на этот коммит в `completed`, сделавший ревью (без
        `coverage_reason`): его gate держит head на паузе авторевью, когда повторный ручной
        прогон ревью не дал: упал, отменён или завершён без денег."""
        ...

    def find_latest(self, merge_request_id: UUID, head_sha: str) -> ReviewRun | None:
        """Самый поздний прогон на этот коммит в любом статусе: им решается, чьё
        ревью сейчас отвечает за merge gate head-коммита."""
        ...

    def count_failed(self, merge_request_id: UUID, head_sha: str) -> int:
        """Сколько прогонов на этот коммит в `failed`: предел автоматических перезапусков."""
        ...

    def list_unfinished(self) -> list[ReviewRun]: ...

    def list_unpublished_failures(self, merge_request_id: UUID) -> list[ReviewRun]:
        """Прогоны PR в `failed` с этапом сбоя `publishing` и без единой записи в
        `published_comments`: их ревью могло остаться на хостинге без следа в базе.

        Только упавшие позже последней записи PR в `published_comments`: прогон,
        упавший до чужой успешной публикации, уже проверяли, и каждый следующий
        прогон не листает ради него ревью PR заново. Сравнивается время падения, а
        не создания: прогон, умерший на `publishing`, выметатель переводит в
        `failed` позже, и прогон, опубликованный тем временем, его не видел."""
        ...

    def list_changed(
        self,
        after: FeedCursor,
        recheck_from: datetime,
        repository_ids: Collection[UUID],
        limit: int,
    ) -> list[ReviewRunListEntry]:
        """Изменённые прогоны репозиториев `repository_ids` — строками списка, одним запросом.

        Две части: до `limit` прогонов новее `after` по `(updated_at, id)` и все прогоны из
        окна перепроверки — `updated_at` позже `recheck_from`, но не новее `after` (окно
        ограничено временем, а не числом строк). Порядок — по `(updated_at, id)`. Пустой
        `repository_ids` — пустой ответ.
        """
        ...

    def analytics(self, analytics_filter: AnalyticsFilter) -> Analytics:
        """Агрегаты дашборда по прогонам `completed`, кроме `coverage_reason = balance`, под фильтром.

        Новые находки (без `covered_by_finding_id`) по UTC-дню прогона, категории и важности; число, средняя и p95 длительности
        прогонов; разбивка по репозиториям с учтёнными прогонами, по `full_name`. Число запросов
        не зависит от объёма данных; пустой `repository_ids` — `EMPTY_ANALYTICS`.
        """
        ...

    def list_page(self, run_filter: RunListFilter, limit: int, offset: int) -> RunListPage:
        """Страница прогонов под фильтром — строками списка — и их общее число.

        Порядок — `created_at` по убыванию, при равном — `id` по убыванию. Число
        запросов к базе не зависит от размера страницы. Пустой `repository_ids` или
        пустой набор статусов — пустая страница и `total = 0`.
        """
        ...

    def add(self, run: ReviewRun) -> None: ...

    def update(self, run: ReviewRun, *, previous: ReviewRun | None = None) -> None:
        """Записать прогон. С `previous` запись условна: если статус или прогресс строки уже
        не как в `previous`, бросает `RunStateConflict`."""
        ...

    def record_cancelled_spend(self, run_id: UUID, usage: LlmUsage) -> None:
        """Записать отменённому прогону расход модели (`tokens_used` и разбивку).

        `update` терминальную строку не пишет; отменённый посреди вызова модели
        прогон всё равно потратил токены и деньги. Меняются только они: статус и
        прочие поля - нет. Прогон не `cancelled` или его нет - ничего.
        """
        ...


class ReviewRunStepRepo(Protocol):
    def list_for_run(self, review_run_id: UUID) -> list[ReviewRunStep]:
        """Шаги прогона по порядку начала; при равном начале - по id."""
        ...

    def add(self, step: ReviewRunStep) -> None: ...

    def update(self, step: ReviewRunStep) -> None: ...


class ContextPayloadRepo(Protocol):
    def list_for_run(self, review_run_id: UUID) -> list[StoredContextPayload]:
        """Сохранённые пакеты прогона по порядку частей; тело стёртого — `None`."""
        ...

    def add(self, payload: ContextPayload) -> None: ...

    def expire_bodies(self, created_before: datetime, now: datetime, limit: int) -> int:
        """Стереть тела самых старых пакетов, записанных раньше `created_before`, не больше
        `limit`; метаданные остаются, `body_expired_at` = `now`. Вернуть число стёртых."""
        ...

    def body_expiry_stats_for_run(self, review_run_id: UUID) -> BodyExpiryStats:
        """Число пакетов прогона, число стёртых тел и самое позднее время стирания; тела не читаются."""
        ...


class ReviewedHunkRepo(Protocol):
    """Журнал проверенных hunk'ов (`incremental-review`). Пишет и удаляет только прогон `completed`."""

    def list_for_config(self, merge_request_id: UUID, config_digest: str) -> list[ReviewedHunk]: ...

    def upsert_many(self, entries: Sequence[ReviewedHunk]) -> None:
        """Записать; запись с тем же ключом получает позиции, причину и прогон новой. Ключи в списке не повторяются."""
        ...

    def delete_files(self, merge_request_id: UUID, config_digest: str, paths: Collection[str]) -> None:
        """Удалить записи файлов при этой конфигурации: у файла исчез проверенный hunk."""
        ...

    def delete_other_files(self, merge_request_id: UUID, keep_paths: Collection[str]) -> None:
        """Удалить при любой конфигурации записи файлов не из `keep_paths`: в PR diff их нет."""
        ...


class FindingRepo(Protocol):
    def list_for_run(self, review_run_id: UUID) -> list[Finding]: ...

    def add(self, finding: Finding) -> None: ...

    def mark_covered(self, finding_id: UUID, covered_by_finding_id: UUID) -> None:
        """Связать находку с находкой, чей тред бота уже о той же проблеме."""
        ...


class PublishedCommentRepo(Protocol):
    def list_for_run(self, review_run_id: UUID) -> list[PublishedComment]: ...

    def list_open_threads_for_merge_request(
        self, merge_request_id: UUID
    ) -> list[OpenReviewThread]: ...

    def list_threads_for_merge_request(self, merge_request_id: UUID) -> list[BotThread]:
        """Все inline-треды бота на PR, открытые и закрытые, в порядке публикации."""
        ...

    def get(self, published_comment_id: UUID) -> PublishedComment | None: ...

    def find_by_provider_comment_id(self, provider_comment_id: str) -> PublishedComment | None: ...

    def add(self, comment: PublishedComment) -> None: ...

    def update(self, comment: PublishedComment) -> None: ...

    def record_feedback(self, provider_comment_id: str, *, positive: bool) -> bool: ...


class UserRepo(Protocol):
    def get(self, user_id: UUID) -> User | None: ...

    def find_by_provider(self, provider: Provider, provider_user_id: str) -> User | None: ...

    def add(self, user: User) -> bool:
        """Вставить пользователя; `False` — пара провайдер + аккаунт уже занята.

        Два параллельных первых входа одного аккаунта не должны давать ошибку
        базы: проигравший получает `False` и обновляет найденную строку.
        """
        ...

    def update(self, user: User) -> None: ...


class SessionRepo(Protocol):
    def find_by_token_hash(self, token_hash: bytes) -> Session | None: ...

    def add(self, session: Session) -> None: ...

    def delete(self, session_id: UUID) -> None:
        """Удалить сессию; отсутствующая — не ошибка: выход идемпотентен."""
        ...

    def delete_expired(self, now: datetime) -> int:
        """Удалить сессии, срок которых истёк к `now`; вернуть их число."""
        ...


class BillingRepo(Protocol):
    """Баланс аккаунтов (`review-billing`): зачисления и расход их прогонов."""

    def lock_payer(self, user_id: UUID) -> None:
        """Держать плательщика до конца транзакции: проверка баланса и резерв одного
        плательщика идут по одной (design D3)."""
        ...

    def balance(self, user_id: UUID) -> Decimal:
        """Зачисления аккаунта минус расход его прогонов: стоимость, а пока её нет, — резерв."""
        ...

    def eur_per_token(self) -> Decimal:
        """Цена токена по последним прогонам с ненулевой стоимостью, любой модели; без них — ноль."""
        ...

    def add_credit(self, credit: BalanceCredit) -> bool:
        """Записать зачисление; `False` — зачисление этой сессии Stripe уже есть, ничего не записано."""
        ...

    def stripe_total(self, user_id: UUID) -> Decimal:
        """Сколько всего зачислено аккаунту через Stripe; ручные зачисления не в счёт."""
        ...


class ProviderTokenRepo(Protocol):
    """Токен пользователя у провайдера при сессии входа.

    Шифрование — дело адаптера: сюда и отсюда токен идёт открытым, в базе —
    только шифротекст. Удаляется вместе с сессией (каскадом): отдельного
    `delete` нет. Нет ключа шифрования или запись под другим ключом —
    `ProviderTokenUnavailable`.
    """

    def get(self, session_id: UUID) -> ProviderToken | None: ...

    def exists(self, session_id: UUID) -> bool:
        """Есть ли у сессии токен — без расшифровки и без ключа: проверка сессии на
        каждом запросе (`authenticate`) не должна зависеть от шифрования."""
        ...

    def get_for_update(self, session_id: UUID) -> ProviderToken | None:
        """Прочитать и держать запись до конца транзакции: refresh одной сессии —
        по одному за раз (design D4)."""
        ...

    def save(self, session_id: UUID, token: ProviderToken) -> None:
        """Записать или заменить токен сессии."""
        ...

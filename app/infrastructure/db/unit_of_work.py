"""Граница транзакции и единственное место, где создаётся сессия."""

from contextlib import ExitStack
from types import TracebackType
from typing import Self

from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.application.ports.repositories import (
    BillingRepo,
    ContextPayloadRepo,
    FindingRepo,
    MergeRequestRepo,
    ProviderTokenRepo,
    PublishedCommentRepo,
    RepositoryRepo,
    ReviewedHunkRepo,
    ReviewRunRepo,
    ReviewRunStepRepo,
    SessionRepo,
    UserRepo,
)
from app.application.ports.unit_of_work import ActiveRunConflict
from app.infrastructure import telemetry
from app.infrastructure.db.repositories import (
    SqlAlchemyBillingRepo,
    SqlAlchemyContextPayloadRepo,
    SqlAlchemyFindingRepo,
    SqlAlchemyMergeRequestRepo,
    SqlAlchemyProviderTokenRepo,
    SqlAlchemyPublishedCommentRepo,
    SqlAlchemyRepositoryRepo,
    SqlAlchemyReviewedHunkRepo,
    SqlAlchemyReviewRunRepo,
    SqlAlchemyReviewRunStepRepo,
    SqlAlchemySessionRepo,
    SqlAlchemyUserRepo,
)
from app.infrastructure.db.token_cipher import TokenCipher

# Частичные уникальные индексы гонки доставок: их отказ переводится в
# портовое исключение, отказ любого другого ограничения идёт наружу как есть.
_RACE_CONSTRAINTS = (
    # два активных прогона на один коммит
    "uq_review_runs_one_active_per_commit",
    # два merge_request на пару репозиторий+номер (гонка первых доставок PR)
    "uq_merge_requests_repo_number",
    # два прогона одновременно подобрали одно ревью упавшего прогона (#222)
    "uq_published_comments_provider_comment_id",
)


class SqlAlchemyUnitOfWork:
    """Открывает сессию на входе и откатывает её, если не был вызван `commit`.

    `cipher` — ключ шифрования токенов пользователя; без него токены не
    пишутся и не читаются (`ProviderTokenUnavailable`), остальное работает.
    """

    def __init__(self, engine: Engine, cipher: TokenCipher | None = None) -> None:
        self._factory = sessionmaker(bind=engine, future=True, expire_on_commit=False)
        self._cipher = cipher
        self._session: Session | None = None

    def __enter__(self) -> Self:
        self._session = self._factory()
        session = self._session
        # Типы — порты, а не конкретные адаптеры: `UnitOfWork` — это
        # `Protocol`, где это обычные (изменяемые) атрибуты, поэтому для
        # структурного совпадения тип самого атрибута должен быть типом порта,
        # а не тем, который mypy иначе вывел бы из адаптера справа.
        self.repositories: RepositoryRepo = SqlAlchemyRepositoryRepo(session)
        self.merge_requests: MergeRequestRepo = SqlAlchemyMergeRequestRepo(session)
        self.review_runs: ReviewRunRepo = SqlAlchemyReviewRunRepo(session)
        self.review_run_steps: ReviewRunStepRepo = SqlAlchemyReviewRunStepRepo(session)
        self.context_payloads: ContextPayloadRepo = SqlAlchemyContextPayloadRepo(session)
        self.findings: FindingRepo = SqlAlchemyFindingRepo(session)
        self.reviewed_hunks: ReviewedHunkRepo = SqlAlchemyReviewedHunkRepo(session)
        self.published_comments: PublishedCommentRepo = SqlAlchemyPublishedCommentRepo(
            session
        )
        self.users: UserRepo = SqlAlchemyUserRepo(session)
        self.sessions: SessionRepo = SqlAlchemySessionRepo(session)
        self.provider_tokens: ProviderTokenRepo = SqlAlchemyProviderTokenRepo(session, self._cipher)
        self.billing: BillingRepo = SqlAlchemyBillingRepo(session)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            self.rollback()
        finally:
            if self._session is not None:
                self._session.close()
                self._session = None

    @property
    def session(self) -> Session:
        if self._session is None:
            raise RuntimeError("unit of work used outside a `with` block")
        return self._session

    def commit(self) -> None:
        try:
            self.session.commit()
        except IntegrityError as error:
            # Сессия после отказа в откате непригодна: гасим транзакцию здесь,
            # чтобы вызывающий после ActiveRunConflict мог перечитать записи
            # победителя гонки по естественному ключу.
            self.rollback()
            violated = next((name for name in _RACE_CONSTRAINTS if name in str(error.orig)), None)
            if violated is not None:
                # Имя ограничения в тексте: гонку доставок PR и подбор одного ревью
                # двумя прогонами при разборе иначе не различить.
                raise ActiveRunConflict(
                    f"параллельная транзакция закоммитила конфликтующую запись раньше: {violated}"
                ) from error
            raise

    def rollback(self) -> None:
        if self._session is not None:
            self._session.rollback()


class UntracedUnitOfWork(SqlAlchemyUnitOfWork):
    """Та же единица работы, но её запросы не дают спанов (`telemetry.untraced`).

    Для опроса базы в потоке событий: он идёт раз в секунду всё время жизни
    соединения, и спаны SQL раздули бы трейс запроса. Сбой запроса при этом
    по-прежнему всплывает исключением и отмечается на спане запроса.
    """

    def __init__(self, engine: Engine, cipher: TokenCipher | None = None) -> None:
        super().__init__(engine, cipher)
        self._quiet = ExitStack()

    def __enter__(self) -> Self:
        self._quiet.enter_context(telemetry.untraced())
        try:
            return super().__enter__()
        except BaseException:
            self._quiet.close()
            raise

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            super().__exit__(exc_type, exc, tb)
        finally:
            self._quiet.close()

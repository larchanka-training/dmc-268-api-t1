"""Оркестрация одного прогона ревью: queued → ... → completed | failed.

Use case уровня application: знает порты (`UnitOfWork`, `LlmGateway`,
`VcsGateway` и порты сборки контекста) и
чистые функции домена (`advance`, отсев замечаний), не знает ни одного
адаптера. Анализ - два прохода модели (спека `review-verification`): ревью,
детерминированный отсев, верификатор, который может только отбросить
замечание. Сбой верификатора прогон не роняет (fail-open). Каждый
переход — свой вход в `with uow:` и свой `commit`, поэтому прогресс,
записанный до сбоя, не откатывается вместе с сбойным шагом: если воркер
упадёт после `analysing`, база уже знает об этом, и `find_stale` сможет
когда-нибудь освободить коммит.

Ход прогона мельче статуса: начало и исход каждого этапа (`fetching_diff`,
`building_context`, `analysing`, `verifying`, `publishing`) пишет
`StepRecorder`, повтор вызова модели — отдельным шагом.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from uuid import UUID

from app.application.context_assembly import SCHEMA, AssembledContext, ContextLimits
from app.application.llm_review import LlmLimits, request_review, request_verification
from app.application.merge_gate_publish import (
    SETTLE_ATTEMPTS,
    settle_merge_gate,
)
from app.application.ports import UnitOfWork
from app.application.ports.cache_store import CacheStore
from app.application.ports.definition_extractor import DefinitionExtractor
from app.application.ports.llm_gateway import LlmGateway, LlmMeter, RetryListener
from app.application.ports.run_outcome import (
    NO_RUN_OUTCOME,
    RUN_REFUSED,
    RunOutcomeRecorder,
)
from app.application.ports.stage_tracer import NO_STAGE_TRACING, StageTracer
from app.application.ports.unit_of_work import RunStateConflict
from app.application.ports.vcs_gateway import VcsGateway
from app.application.publish_review import publish_review, refresh_threads
from app.application.review_journal import RunJournal, complete_run
from app.application.review_run_steps import (
    StepRecorder,
    called_model,
    close_abandoned_steps,
)
from app.application.use_cases.build_review_context import (
    JournalSource,
    build_review_context,
    fetch_review_diff,
)
from app.domain.billing import covers, estimate_run_cost
from app.domain.entities import (
    ContextPayload,
    Finding,
    ReviewedHunk,
    ReviewJob,
    ReviewRun,
    ReviewRunStep,
)
from app.domain.enums import (
    TERMINAL_STATUSES,
    CommitComparison,
    CoverageReason,
    ReviewRunStage,
    ReviewRunStatus,
    TriggerSource,
    VerificationOutcome,
)
from app.domain.lifecycle import advance
from app.domain.llm_errors import LlmError, LlmOutputError
from app.domain.llm_usage import NO_USAGE, LlmUsage
from app.domain.prompt import PromptTexts, build_review_prompt, prompt_tokens
from app.domain.review_scope import config_digest, journal_changes
from app.domain.run_steps import error_code
from app.domain.vcs_errors import VcsError, VcsTransientError
from app.domain.verification import apply_verdicts, screen_findings

logger = logging.getLogger(__name__)


def _transition(
    uow: UnitOfWork, run: ReviewRun, status: ReviewRunStatus, now: datetime
) -> ReviewRun:
    new_run = advance(run, status, now).unwrap()
    with uow:
        uow.review_runs.update(new_run)
        uow.commit()
    return new_run


class ReviewNotStarted(Exception):
    """Сбой до захвата прогона: прочитать или захватить его не удалось, прогон остался `queued`.

    Сообщение стоит повторить, а не отправлять в DLQ: прогон не тронут, а сбой здесь —
    база или соединение (#157). Причина — в `__cause__`. Прогона нет вовсе — не этот случай,
    а `LookupError`: повтор его не найдёт.
    """


class ReviewDeferred(Exception):
    """Провайдер на паузе breaker'а (#294): прогон не захвачен и остался `queued`.

    Не сбой: воркер вернёт сообщение в очередь, не тратя попытку доставки, через
    `retry_after` секунд — к пробному вызову.
    """

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"провайдер на паузе ещё {retry_after:.0f} с")
        self.retry_after = retry_after


def _claim(uow: UnitOfWork, run: ReviewRun, now: datetime) -> ReviewRun | None:
    """Захватить прогон из `queued`; `None` — его уже изменил кто-то другой."""
    claimed = advance(run, ReviewRunStatus.BUILDING_CONTEXT, now).unwrap()
    try:
        with uow:
            uow.review_runs.update(claimed, previous=run)
            uow.commit()
    except RunStateConflict:
        return None
    return claimed


# Где коммит прогона относительно свежего head, чтобы прогон считался вытесненным (design D8
# `incremental-review`). При взятии задачи `diverged` не отменяет: после force-push `GET pulls/{n}`
# может ещё отдавать прежний head, а к публикации отставание чтений пройдёт.
_SUPERSEDED_AT_CLAIM = frozenset({CommitComparison.BEHIND})
_SUPERSEDED_BEFORE_PUBLISHING = frozenset({CommitComparison.BEHIND, CommitComparison.DIVERGED})


def _superseding_head(
    job: ReviewJob, run: ReviewRun, vcs: VcsGateway, superseded: frozenset[CommitComparison]
) -> str | None:
    """Свежий head PR, если он вытеснил коммит прогона; иначе `None`.

    Сбой GitHub - тоже `None`: прогон идёт дальше, сверка его не роняет и не отменяет.
    """
    try:
        head = vcs.fetch_pr_metadata(
            job.repository_full_name, job.pull_request_number, job.installation_id, best_effort=True
        ).head_sha
        if head == run.head_sha:
            return None
        relation = vcs.compare_commits(job.repository_full_name, head, run.head_sha, job.installation_id)
    except VcsError:
        logger.warning("head PR не сверен, прогон продолжается", exc_info=True)
        return None
    if relation not in superseded:
        return None
    logger.info("прогон вытеснен новым head PR (%s)", relation, extra={"fresh_head_sha": head})
    return head


def _cancel_unclaimed(uow: UnitOfWork, run: ReviewRun, now: datetime) -> bool:
    """Отменить вытесненный прогон, ещё не захваченный: из `queued`, не тронутого другими.

    `False` - прогон уже изменил кто-то другой, отмены не было."""
    cancelled = advance(run, ReviewRunStatus.CANCELLED, now).unwrap()
    try:
        with uow:
            uow.review_runs.update(cancelled, previous=run)
            uow.commit()
    except RunStateConflict:
        logger.warning("прогон изменён другим, сообщение подтверждается")
        return False
    except Exception as exc:
        raise ReviewNotStarted(f"прогон {run.id} не отменён") from exc
    return True


def _discard_cancelled(
    uow: UnitOfWork,
    run_id: UUID,
    steps: StepRecorder,
    usage: LlmUsage,
    *,
    last_status: ReviewRunStatus,
    now: Callable[[], datetime],
) -> None:
    """Прогон отменили посреди ревью: это не сбой - открытый шаг брошен, расход модели
    записан, сообщение уходит в ack, а не в DLQ."""
    steps.abandon()
    _record_cancelled_spend(uow, run_id, usage, last_status=last_status)
    logger.info("прогон %s отменён во время ревью, результат отброшен", run_id)
    close_abandoned_steps(uow, run_id, now=now(), known=steps.unwritten)


def _mark_failed(
    uow: UnitOfWork,
    run_id: UUID,
    exc: Exception,
    now: datetime,
    *,
    run_outcome: RunOutcomeRecorder = NO_RUN_OUTCOME,
    usage: LlmUsage = NO_USAGE,
    unwritten_steps: Mapping[UUID, ReviewRunStep] | None = None,
) -> None:
    """Перевести прогон в failed по свежей строке из базы.

    Копия прогона в памяти могла разойтись с базой (строка ушла вперёд), и
    переход от неё бросил бы сам. Терминальный прогон не трогаем. Сбой этой
    записи (например, база недоступна) логируется и не подменяет исходное
    исключение - зависший прогон выметет `sweep_stale_runs`. Затраты прогона -
    `usage`, итог счётчика модели к сбою: он включает и уже записанное, поэтому
    ставится, а не прибавляется; без расхода затраты не трогаются, кроме прогона с
    резервом, не дошедшего до `analysing`: модель он точно не вызывал, и нулевой расход
    снимает оценку с баланса (design D2 change `account-balance`). Позже пустой счётчик
    не значит, что провайдер не списал (таймаут), — оценка остаётся.
    Шаги, оставшиеся `running`, закрываются следом (`close_abandoned_steps`):
    шаг из `unwritten_steps` - своим незаписанным исходом, прочие -
    `REVIEW_RUN_STALE`. Запись в счётчик исходов — только за фактический
    терминальный переход: ранний выход (прогона нет, он уже терминален) и
    сбой записи прогоном не считаются.
    """
    try:
        with uow:
            run = uow.review_runs.get(run_id)
            if run is None or run.status in TERMINAL_STATUSES:
                return
            failed = replace(
                advance(run, ReviewRunStatus.FAILED, now).unwrap(),
                failure_reason=str(exc) or type(exc).__name__,
            )
            if usage != NO_USAGE or _releasable(run.status, run):
                failed = replace(failed, tokens_used=usage.total_tokens, usage=usage)
            uow.review_runs.update(failed)
            uow.commit()
    except Exception:
        logger.exception("не удалось перевести прогон в failed")
        return
    run_outcome.run_finished(ReviewRunStatus.FAILED.value)
    close_abandoned_steps(uow, run_id, now=now, known=unwritten_steps)


def _releasable(last_status: ReviewRunStatus, run: ReviewRun | None) -> bool:
    """Снять ли резерв нулевым расходом: он есть, а прогон не дошёл до `analysing` (D2)."""
    return last_status is ReviewRunStatus.BUILDING_CONTEXT and run is not None and run.estimated_cost_eur is not None


def _record_cancelled_spend(
    uow: UnitOfWork, run_id: UUID, usage: LlmUsage, *, last_status: ReviewRunStatus
) -> None:
    """Дописать отменённому прогону расход модели: провайдер его уже списал.

    Best-effort, как `_mark_failed`: сбой записи - в лог, ход отмены не меняется.
    Ставится итог счётчика, а не прибавка: он включает и уже записанное. Без расхода
    пишется только прогону с резервом, чей последний известный воркеру статус
    (`last_status`; строка уже `cancelled`) — `building_context` (D2).
    """
    try:
        with uow:
            if usage == NO_USAGE and not _releasable(last_status, uow.review_runs.get(run_id)):
                return
            uow.review_runs.record_cancelled_spend(run_id, usage)
            uow.commit()
    except Exception:
        logger.exception("не удалось записать расход отменённого прогона")


def _was_cancelled(uow: UnitOfWork, run_id: UUID) -> bool:
    """Отменён ли прогон по свежей строке из базы. Сбой чтения - `False`: исходное
    исключение тогда уходит наружу, как и без проверки."""
    try:
        with uow:
            run = uow.review_runs.get(run_id)
    except Exception:
        logger.exception("не удалось перечитать статус прогона %s", run_id)
        return False
    return run is not None and run.status is ReviewRunStatus.CANCELLED


def block_head_of_failed_run(
    uow: UnitOfWork,
    vcs: VcsGateway,
    *,
    run_id: UUID,
    head_sha: str,
    repository_full_name: str,
    installation_id: int,
) -> bool:
    """Выставить gate head упавшего прогона или прогона без денег (`settle_merge_gate`), если
    он там последний.

    У прогона без денег это `failure` «Недостаточно средств». У упавшего обычно `failure` «Ревью не удалось», и на первом ревью коммита тоже: иначе на head
    остался бы `in_progress` захвата (#295) или `success` прежнего прогона по старому
    диффу (ревью #225). На паузе - check паузы, после повторного ручного прогона без
    ревью на паузе авторевью - gate завершённого ручного прогона. Прогон, за которым на head уже
    есть новый, gate не трогает: head отвечает тот. Зовут пайплайн и очистка
    (`sweep_stale_runs`). Best-effort, как `_mark_failed`: сбой пишется в лог и не
    подменяет исходное исключение. `False` - GitHub временно недоступен
    (`VcsTransientError`): очистке дальше в проходе к нему не ходить; воркер результат
    не читает.
    """
    try:
        with uow:
            run = uow.review_runs.get(run_id)
            if run is None or (
                run.status is not ReviewRunStatus.FAILED and run.coverage_reason is not CoverageReason.BALANCE
            ):
                return True
            latest = uow.review_runs.find_latest(run.merge_request_id, head_sha)
            merge_request = uow.merge_requests.get(run.merge_request_id)
        if latest is None or latest.id != run.id or merge_request is None:
            return True
        settle_merge_gate(
            uow,
            vcs,
            merge_request_id=run.merge_request_id,
            repo_full_name=repository_full_name,
            head_sha=head_sha,
            installation_id=installation_id,
            repository_id=merge_request.repository_id,
        )
    except VcsTransientError:
        logger.exception(
            "прогон упал или завершён без денег, а check run merge gate на %s не выставлен: GitHub недоступен",
            head_sha,
            extra={"review_run_id": str(run_id)},
        )
        return False
    except Exception:
        logger.exception(
            "прогон упал или завершён без денег, а check run merge gate на %s не выставлен",
            head_sha,
            extra={"review_run_id": str(run_id)},
        )
    return True


def _settle_own_head(
    uow: UnitOfWork,
    vcs: VcsGateway,
    job: ReviewJob,
    run: ReviewRun,
    *,
    failure: str,
    attempts: int = SETTLE_ATTEMPTS,
) -> None:
    """Выставить gate на head прогона (`settle_merge_gate`). Best-effort: сбой - `failure` в лог."""
    try:
        with uow:
            merge_request = uow.merge_requests.get(run.merge_request_id)
        if merge_request is None:
            return
        settle_merge_gate(
            uow,
            vcs,
            merge_request_id=run.merge_request_id,
            repo_full_name=job.repository_full_name,
            head_sha=job.head_sha,
            installation_id=job.installation_id,
            repository_id=merge_request.repository_id,
            attempts=attempts,
        )
    except Exception:
        logger.warning("%s на %s не выставлен", failure, job.head_sha, exc_info=True)


def _journal_entries(uow: UnitOfWork, merge_request_id: UUID, config: str) -> list[ReviewedHunk]:
    """Записи журнала своей короткой транзакцией: дальше прогон ходит в GitHub и модель."""
    with uow:
        return uow.reviewed_hunks.list_for_config(merge_request_id, config)


def _run_journal(
    assembled: AssembledContext,
    run: ReviewRun,
    *,
    findings: Sequence[Finding] = (),
    suppressed_finding_ids: frozenset[UUID] = frozenset(),
    rejected_paths: frozenset[str] = frozenset(),
    now: datetime,
    new_id: Callable[[], UUID],
) -> RunJournal | None:
    """Журнал прогона по его итогам; без инкрементального ревью журнала нет."""
    if assembled.scope is None:
        return None
    return RunJournal(
        scope=assembled.scope,
        config_digest=assembled.config_digest,
        changes=partial(
            journal_changes,
            shown=assembled.hunks,
            findings=findings,
            suppressed_finding_ids=suppressed_finding_ids,
            rejected_paths=rejected_paths,
            rules_unavailable=assembled.rules_unavailable,
            rules_budget_paths=assembled.rules_budget_paths,
            merge_request_id=run.merge_request_id,
            config_digest=assembled.config_digest,
            review_run_id=run.id,
            now=now,
            new_id=new_id,
        ),
    )


def reserve_or_refuse(
    uow: UnitOfWork,
    run: ReviewRun,
    *,
    tokens: int,
    max_output_tokens: int,
    now: datetime,
    duration_seconds: float,
) -> ReviewRun:
    """Проверить баланс плательщика и записать резерв или отказ — одной транзакцией.

    Плательщик — из репозитория в момент проверки (design D6). Под его блокировкой (D3)
    оценка прогона (`estimate_run_cost`, цена — по последним оплаченным прогонам) сверяется с балансом:
    хватает (`covers`) — оценка и плательщик пишутся на прогон резервом, и параллельный
    прогон того же плательщика видит баланс уже без неё. Не хватает или плательщика нет —
    прогон `completed` с причиной `balance`, нулевым расходом и плательщиком, если он есть;
    оценка не пишется (D5).
    """
    with uow:
        merge_request = uow.merge_requests.get(run.merge_request_id)
        repository = uow.repositories.get(merge_request.repository_id) if merge_request else None
        payer = repository.payer_user_id if repository is not None else None
        covered = False
        if payer is not None:
            # Цена — до блокировки: её запрос по прогонам не держит очередь плательщика.
            estimate = estimate_run_cost(tokens, max_output_tokens, uow.billing.eur_per_token())
            uow.billing.lock_payer(payer)
            covered = covers(uow.billing.balance(payer), estimate)
        if covered:
            run = replace(run, payer_user_id=payer, estimated_cost_eur=estimate)
        else:
            run = replace(
                advance(run, ReviewRunStatus.COMPLETED, now).unwrap(),
                payer_user_id=payer,
                coverage_reason=CoverageReason.BALANCE,
                tokens_used=0,
                usage=NO_USAGE,
                duration_seconds=duration_seconds,
            )
        uow.review_runs.update(run)
        uow.commit()
    return run


def run_review(
    job: ReviewJob,
    *,
    uow: UnitOfWork,
    llm_gateway: LlmGateway,
    vcs_gateway: VcsGateway,
    definition_extractor: DefinitionExtractor,
    cache_store: CacheStore,
    context_limits: ContextLimits,
    llm_limits: LlmLimits,
    prompt_texts: PromptTexts,
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
    new_id: Callable[[], UUID],
    stage_tracer: StageTracer = NO_STAGE_TRACING,
    run_outcome: RunOutcomeRecorder = NO_RUN_OUTCOME,
    billing_enabled: bool = False,
    incremental_review_enabled: bool = False,
    model_chain: Sequence[str] = (),
    paused_for: Callable[[], float | None] = lambda: None,
) -> None:
    """Довести прогон до терминального состояния.

    Часы приходят функциями, как `new_id`: каждый переход берёт свой `now()`,
    поэтому `last_progress_at` отражает реальный прогресс (по нему
    `find_stale` отличает зависший прогон от идущего), а `duration_seconds` —
    разность монотонных часов, которую тест проверяет точно. Длительность
    шага — та же разность на его границах.
    `stage_tracer` открывает спан трассировки на каждый шаг; это телеметрия,
    результат прогона от неё не зависит. `run_outcome` пишет исход прогона в
    бизнес-метрики на фактическом терминальном переходе — телеметрия, на
    результат которой прогон тоже не влияет.

    `billing_enabled` — `BILLING_ENABLED` (`review-billing`): после сборки контекста баланс
    плательщика сверяется с оценкой прогона; не хватает — прогон завершается без модели
    (`reserve_or_refuse`).

    Сбой любого шага переводит прогон в `failed` и **пробрасывается**: воркер
    отклоняет сообщение, и оно попадает в DLQ для разбора (`job-queue`). Сбой до
    захвата — чтения или самого захвата — прогон не трогает и бросается
    `ReviewNotStarted`: воркер вернёт сообщение в очередь на повтор (#157).
    `incremental_review_enabled` — `INCREMENTAL_REVIEW_ENABLED`: при взятии задачи и перед
    `publishing` head прогона сверяется со свежим head PR, вытесненный прогон переходит в
    `cancelled` (`_superseding_head`). Ручные прогоны сверяются так же. Модели уходят только
    hunk'и, не покрытые журналом проверенных, и прогон `completed` пополняет журнал
    (`complete_run`); с пустой областью он завершается без модели и без ревью. Ручной прогон
    идёт мимо журнала. `model_chain` — настроенная цепочка моделей для дайджеста конфигурации.

    `paused_for` — сколько ещё ждать провайдеров на паузе breaker'а (`deferral`);
    не `None` — прогон не захватывается, а откладывается `ReviewDeferred` (#294).
    Сбои правил и AST-окружения шагом не считаются — их гасит сборка
    контекста, деградируя пакет (`context-assembly`). Сбой верификатора -
    тоже: публикуются замечания, прошедшие отсев, итог - `unavailable`.
    """
    try:
        with uow:
            run = uow.review_runs.get(job.review_run_id)
    except Exception as exc:
        raise ReviewNotStarted(f"прогон {job.review_run_id} не прочитан") from exc

    if run is None:
        # Прогон коммитится до постановки задачи, поэтому сообщение без
        # строки — аномалия, а не гонка. Подтвердить его значило бы
        # уничтожить единственный след; исключение отправит его в DLQ.
        raise LookupError(f"review run {job.review_run_id} not found")
    if run.status in TERMINAL_STATUSES:
        # Прогон уже завершён — повторная доставка после завершения
        # игнорируется (review-data-model).
        return
    if run.status is not ReviewRunStatus.QUEUED:
        # Чужой прогон в работе: живой ли его воркер, отсюда не узнать. Перехвата нет:
        # на `publishing` он дал бы второе ревью. Брошенный выметет очистка (#169).
        logger.warning("прогон уже в работе (%s), сообщение подтверждается", run.status)
        return
    # До захвата: на паузе прогон ждёт в `queued`, а не падает на таймаутах провайдера.
    if (wait := paused_for()) is not None:
        raise ReviewDeferred(wait)
    # Тоже до захвата: сам воркер не ставит «Идёт ревью» вытесненному прогону. Отмену,
    # случившуюся, пока шла сверка, поймает захват.
    if incremental_review_enabled and _superseding_head(job, run, vcs_gateway, _SUPERSEDED_AT_CLAIM):
        if _cancel_unclaimed(uow, run, now()):
            # «Идёт ревью» мог поставить приём (откат head на коммит с отменённым прогоном):
            # без итога он остался бы навсегда.
            _settle_own_head(uow, vcs_gateway, job, run, failure="check run вытесненного прогона")
        return

    started_at = monotonic()
    # Расход всех вызовов модели прогона: адаптер пишет сюда каждый ответ
    # провайдера, шаги берут из него свои доли, прогон - итог.
    meter = LlmMeter()
    steps = StepRecorder(
        uow, run.id, now=now, monotonic=monotonic, new_id=new_id, meter=meter, tracer=stage_tracer
    )

    try:
        claimed = _claim(uow, run, now())
    except Exception as exc:
        # Захват не записан — прогон `queued`. Пометить его `failed` значило бы потерять ревью:
        # повтор увидел бы терминальный прогон и подтвердил сообщение.
        raise ReviewNotStarted(f"прогон {job.review_run_id} не захвачен") from exc
    if claimed is None:
        logger.warning("прогон изменён другим, сообщение подтверждается")
        return
    run = claimed

    try:
        # `in_progress` на head захваченного прогона (#295): без него прогон идёт дальше, а итог
        # выставит публикация или падение. Одна попытка: повторы поверх повторов адаптера
        # задержали бы старт ревью на минуты, пока GitHub недоступен.
        _settle_own_head(uow, vcs_gateway, job, run, failure="check run «Идёт ревью»", attempts=1)

        steps.start(ReviewRunStage.FETCHING_DIFF)
        diff = fetch_review_diff(job, vcs_gateway, max_bytes=context_limits.diff_max_bytes)
        steps.finish()

        journal_source = None
        if incremental_review_enabled:
            journal_source = JournalSource(
                config_digest=lambda rules_digest: config_digest(
                    prompts=prompt_texts, rules_digest=rules_digest, schema_version=SCHEMA, models=model_chain
                ),
                entries=partial(_journal_entries, uow, run.merge_request_id),
                manual=run.trigger is TriggerSource.MANUAL,
            )

        steps.start(ReviewRunStage.BUILDING_CONTEXT)
        assembled = build_review_context(
            job,
            diff,
            vcs=vcs_gateway,
            extractor=definition_extractor,
            cache=cache_store,
            limits=context_limits,
            review_run_id=run.id,
            now=now(),
            new_id=new_id,
            journal=journal_source,
        )
        context = assembled.payload
        with uow:
            uow.context_payloads.add(context)
            uow.commit()
        # Решает область, а не то, что вошло в пакет. Ни модели, ни резерва: прогон бесплатный.
        if assembled.scope is not None and not assembled.scope.hunks:
            # Вытесненный прогон не трогает ни журнал, ни gate. Набор - как при взятии задачи: модель
            # не вызывалась, и после force-push отставшее чтение отменило бы прогон живого head.
            if _superseding_head(job, run, vcs_gateway, _SUPERSEDED_AT_CLAIM):
                _transition(uow, run, ReviewRunStatus.CANCELLED, now())
                _discard_cancelled(uow, run.id, steps, meter.total, last_status=run.status, now=now)
                _settle_own_head(uow, vcs_gateway, job, run, failure="check run отменённого прогона")
                return
            refresh_threads(job, run, uow=uow, vcs=vcs_gateway, now=now(), new_id=new_id)
            run = replace(run, tokens_used=0, usage=NO_USAGE, duration_seconds=monotonic() - started_at)
            moment = now()
            complete_run(uow, run, moment, _run_journal(assembled, run, now=moment, new_id=new_id))
            steps.finish()
            logger.info("непроверенных изменений нет, прогон завершён без модели")
            run_outcome.run_finished(ReviewRunStatus.COMPLETED.value)
            close_abandoned_steps(uow, run.id, now=moment, known=steps.unwritten)
            _settle_own_head(uow, vcs_gateway, job, run, failure="check run прогона без ревью")
            return
        # Проверка баланса - в шаге сборки контекста: её запись прогона, как любая, внутри шага.
        if billing_enabled:
            run = reserve_or_refuse(
                uow,
                run,
                tokens=prompt_tokens(build_review_prompt(prompt_texts, context.body)),
                max_output_tokens=llm_limits.max_output_tokens,
                now=now(),
                duration_seconds=monotonic() - started_at,
            )
        steps.finish()
        if run.coverage_reason is CoverageReason.BALANCE:
            logger.info("денег или плательщика нет, прогон завершён без модели")
            # Свой исход, не `completed`: в доле упавших отказ прятал бы настоящие сбои.
            run_outcome.run_finished(RUN_REFUSED)
            close_abandoned_steps(uow, run.id, now=now(), known=steps.unwritten)
            block_head_of_failed_run(
                uow,
                vcs_gateway,
                run_id=run.id,
                head_sha=job.head_sha,
                repository_full_name=job.repository_full_name,
                installation_id=job.installation_id,
            )
            return

        # Каждая запись прогона - внутри открытого шага: её сбой падает в шаг
        # с кодом, а не оставляет прогон `failed` при одних `completed`-шагах.
        steps.start(ReviewRunStage.ANALYSING)
        run = _transition(uow, run, ReviewRunStatus.ANALYSING, now())
        result = request_review(
            context,
            prompt_texts,
            llm_gateway,
            limits=llm_limits,
            on_retry=steps.retry,
            meter=meter,
        )
        # Отсев - часть этапа `analysing`: он разбирает ответ модели. Сбой
        # после ответа закрывает шаг с его токенами: исключение отсева - не
        # сбой модели, и `fail` счёл бы шаг не вызывавшим модель.
        try:
            screening = screen_findings(
                result.findings,
                hunks=assembled.hunks,
                shown_rules=assembled.rules,
                review_run_id=run.id,
                now=now(),
                new_id=new_id,
            )
        except Exception as exc:
            steps.finish(used_model=True, error_code=error_code(exc))
            raise
        steps.finish(used_model=True)
        # Два долгих вызова модели подряд не должны выглядеть для `find_stale`
        # одним прогоном без прогресса.
        moment = now()
        steps.start(ReviewRunStage.VERIFYING, at=moment)
        run = _record_progress(uow, run, moment)
        verification = _verify(
            context,
            prompt_texts,
            llm_gateway,
            llm_limits,
            screening.kept,
            run.id,
            on_retry=steps.retry,
            meter=meter,
        )
        steps.finish(used_model=verification.called_model, error_code=verification.error_code)
        if result.findings and not verification.findings:
            # Сводка модели описывает замечания, которых в публикации не будет:
            # публикация возьмёт стандартную.
            result = replace(result, summary=None)
        # До шага `publishing`, чтобы отменённый прогон не записал замечаний.
        if incremental_review_enabled:
            superseded = _superseding_head(job, run, vcs_gateway, _SUPERSEDED_BEFORE_PUBLISHING)
            if superseded:
                # Уже отменённый прогон переход не примет - его разберёт общий обработчик ниже.
                try:
                    _transition(uow, run, ReviewRunStatus.CANCELLED, now())
                except Exception:
                    # Открытого шага здесь нет, а прогон не бывает `failed` при одних
                    # `completed`-шагах: сбой записи падает в `publishing`. Уже отменённый
                    # прогон - не сбой, шаг ему не открывается.
                    if not _was_cancelled(uow, run.id):
                        steps.start(ReviewRunStage.PUBLISHING)
                    raise
            if superseded or _was_cancelled(uow, run.id):
                _discard_cancelled(uow, run.id, steps, meter.total, last_status=run.status, now=now)
                if superseded:
                    # Иначе на прежнем коммите остался бы «Идёт ревью».
                    _settle_own_head(
                        uow, vcs_gateway, job, run, failure="check run отменённого прогона"
                    )
                return
        # Запись замечаний и переход - уже публикация: их сбой - шаг `publishing`.
        steps.start(ReviewRunStage.PUBLISHING)
        # Модель и затраты - вместе с замечаниями: сбой публикации их не стирает.
        run = replace(
            run,
            last_progress_at=now(),
            rejected_findings=run.rejected_findings + screening.rejected,
            verification=verification.outcome,
            verifier_dropped_findings=verification.dropped,
            model=result.model,
            tokens_used=meter.total.total_tokens,
            usage=meter.total,
        )
        with uow:
            for finding in verification.findings:
                uow.findings.add(finding)
            uow.review_runs.update(run)
            uow.commit()

        run = _transition(uow, run, ReviewRunStatus.PUBLISHING, now())
        suppressed = publish_review(
            job,
            run,
            result,
            coverage=assembled.coverage,
            uow=uow,
            vcs=vcs_gateway,
            now=now(),
            new_id=new_id,
            incremental_review_enabled=incremental_review_enabled,
        )
        # С журналом шаг открыт до его записи: её сбой падает в `publishing`, а не оставляет
        # прогон `failed` при одних `completed`-шагах.
        if assembled.scope is None:
            steps.finish()

        run = replace(run, duration_seconds=monotonic() - started_at)
        moment = now()
        complete_run(
            uow,
            run,
            moment,
            _run_journal(
                assembled,
                run,
                findings=verification.findings,
                suppressed_finding_ids=suppressed,
                rejected_paths=screening.rejected_paths,
                now=moment,
                new_id=new_id,
            ),
        )
        if assembled.scope is not None:
            steps.finish()
        run_outcome.run_finished(ReviewRunStatus.COMPLETED.value)
        # Шаг, чей исход не записался, иначе остался бы `running` у завершённого прогона.
        close_abandoned_steps(uow, run.id, now=moment, known=steps.unwritten)
    except Exception as exc:
        if _was_cancelled(uow, job.review_run_id):
            # Ретаргет отменил прогон посреди ревью (`supersede`): переход бросил на
            # терминальном статусе или публикация отказалась. Head отвечает новый прогон.
            _discard_cancelled(uow, job.review_run_id, steps, meter.total, last_status=run.status, now=now)
            return
        steps.fail(exc)
        _mark_failed(
            uow,
            job.review_run_id,
            exc,
            now(),
            run_outcome=run_outcome,
            usage=meter.total,
            unwritten_steps=steps.unwritten,
        )
        block_head_of_failed_run(
            uow,
            vcs_gateway,
            run_id=job.review_run_id,
            head_sha=job.head_sha,
            repository_full_name=job.repository_full_name,
            installation_id=job.installation_id,
        )
        raise
    except BaseException as exc:
        steps.interrupt(exc)
        raise


@dataclass(frozen=True, slots=True)
class _Verification:
    findings: tuple[Finding, ...]
    outcome: VerificationOutcome
    dropped: int
    # Для шага `verifying`: вызывалась ли модель и код сбоя, если второй
    # проход не удался (прогон при этом не падает).
    called_model: bool = False
    error_code: str | None = None


def _verify(
    context: ContextPayload,
    texts: PromptTexts,
    gateway: LlmGateway,
    limits: LlmLimits,
    candidates: Sequence[Finding],
    run_id: UUID,
    *,
    on_retry: RetryListener | None = None,
    meter: LlmMeter | None = None,
) -> _Verification:
    """Второй проход: оставить замечания, которые верификатор подтвердил.

    Без кандидатов модель не вызывается. Сбой вызова или ответ, не покрывающий
    кандидатов ровно по разу, - fail-open: кандидаты публикуются как есть, а
    итог `unavailable` виден в прогоне. Прочие исключения не гасятся.
    """
    if not candidates:
        return _Verification((), VerificationOutcome.NOT_REQUIRED, 0)
    try:
        verdicts = request_verification(
            context, texts, gateway, candidates, limits=limits, on_retry=on_retry, meter=meter
        )
    except LlmError as error:
        # Идентификатор прогона — атрибутом из контекста логов, не в тексте.
        logger.warning(
            "верификатор недоступен, публикуются замечания после отсева",
            exc_info=True,
        )
        return _Verification(
            tuple(candidates),
            VerificationOutcome.UNAVAILABLE,
            0,
            called_model=called_model(error),
            error_code=error.code,
        )
    if not verdicts.ok:
        logger.warning("ответ верификатора не принят: %s", verdicts.error)
        return _Verification(
            tuple(candidates),
            VerificationOutcome.UNAVAILABLE,
            0,
            called_model=True,
            error_code=LlmOutputError.code,
        )
    applied = apply_verdicts(candidates, verdicts.unwrap())
    for finding, reason in applied.dropped:
        logger.info(
            "верификатор отбросил замечание %s (%s/%s): %s",
            _where(finding),
            finding.category,
            finding.severity,
            reason,
        )
    for finding, reason in applied.overruled:
        logger.warning(
            "верификатор хотел отбросить замечание %s (%s/%s), оно оставлено: %s",
            _where(finding),
            finding.category,
            finding.severity,
            reason,
        )
    return _Verification(
        applied.kept,
        VerificationOutcome.VERIFIED,
        len(applied.dropped),
        called_model=True,
    )


def _where(finding: Finding) -> str:
    return f"{finding.anchor.file_path}:{finding.anchor.line}"


def _record_progress(uow: UnitOfWork, run: ReviewRun, now: datetime) -> ReviewRun:
    """Записать `last_progress_at` без смены состояния."""
    run = replace(run, last_progress_at=now)
    with uow:
        uow.review_runs.update(run)
        uow.commit()
    return run

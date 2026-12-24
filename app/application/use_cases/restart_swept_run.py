"""Перезапуск прогона, выметенного очисткой: воркер умер, а нового вебхука не будет (#224).

Новый прогон — на тот же head-коммит, с тем же `trigger` и один на head: предел — единственный
`failed` на head, сам выметенный (D1 change `restart-swept-review`). Проверки — от дешёвого к
дорогому: сначала запись репозитория и база, потом свежие метаданные PR у GitHub. Исключение —
предел у прогона по вебхуку: он сверяется после фильтра веток, потому что check паузы нужен PR и
без попытки. Демо-репозиторий и репозиторий без установки приложения отсеивает вызывающий: номера
установки у них нет.

Пауза авторевью и `branch_filter` касаются только прогона по вебхуку, как при запуске. Если PR
увели из фильтра, а в его записи ещё прежняя ветка, вместо перезапуска ставится check паузы.
Запись и постановка — общий с вебхуком и ручным запуском `start_review_run`.
"""

import logging
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from app.application.ports.job_queue import JobQueue
from app.application.ports.run_outcome import NO_RUN_OUTCOME, RunOutcomeRecorder
from app.application.ports.unit_of_work import UnitOfWork
from app.application.ports.vcs_gateway import VcsGateway
from app.application.review_pipeline import block_head_of_failed_run
from app.application.use_cases.start_review_run import (
    RunLaunch,
    start_review_run,
    upsert_merge_request,
)
from app.domain.entities import PRMetadata, Repository, ReviewJob, ReviewRun
from app.domain.enums import MergeRequestState, TriggerSource
from app.domain.glob import branch_selected
from app.domain.vcs_errors import VcsTransientError
from app.domain.webhook import is_trusted_pull_request

logger = logging.getLogger(__name__)

# `ReviewJob.action` перезапуска: отличает его в DLQ и логах, воркер по нему не ветвится.
RESTART_ACTION = "restart"


class RestartOutcome(StrEnum):
    """Что проходу очистки можно дальше; запущен ли прогон, ему не важно."""

    CONTINUE = "continue"
    # GitHub до конца прохода не спрашивать: ни gate, ни перезапусков.
    GITHUB_DOWN = "github_down"
    # Перезапусков до конца прохода нет, gate ставится.
    QUEUE_DOWN = "queue_down"


class _EnqueueFailed(Exception):
    """Сбой именно постановки: `start_review_run` отдаёт исключение брокера как есть."""


class _RestartQueue:
    """Очередь, чей сбой отличим от сбоя базы или GitHub в том же вызове."""

    def __init__(self, queue: JobQueue) -> None:
        self._queue = queue

    def enqueue(self, job: ReviewJob) -> None:
        try:
            self._queue.enqueue(job)
        except Exception as exc:
            raise _EnqueueFailed(str(exc)) from exc


def restart_swept_run(
    uow: UnitOfWork,
    queue: JobQueue,
    vcs: VcsGateway,
    run: ReviewRun,
    *,
    repository: Repository,
    installation_id: int,
    now: datetime,
    new_id: Callable[[], UUID],
    run_outcome: RunOutcomeRecorder = NO_RUN_OUTCOME,
) -> RestartOutcome:
    """Запустить новый прогон вместо выметенного `run`, если ревью ещё нужно.

    Одна попытка; исключений наружу нет: сбой пишется в лог и не прерывает проход очистки.
    """
    extra = {"review_run_id": str(run.id)}
    try:
        return _restart(
            uow,
            queue,
            vcs,
            run,
            repository=repository,
            installation_id=installation_id,
            now=now,
            new_id=new_id,
            run_outcome=run_outcome,
        )
    except VcsTransientError:
        logger.exception(
            "выметенный прогон не перезапущен: GitHub недоступен, до конца прохода к нему не ходим",
            extra=extra,
        )
        return RestartOutcome.GITHUB_DOWN
    except _EnqueueFailed:
        logger.exception(
            "выметенный прогон не перезапущен: задача не поставлена, перезапусков до конца прохода нет",
            extra=extra,
        )
        return RestartOutcome.QUEUE_DOWN
    except Exception:
        logger.exception("выметенный прогон не перезапущен", extra=extra)
        return RestartOutcome.CONTINUE


def _restart(
    uow: UnitOfWork,
    queue: JobQueue,
    vcs: VcsGateway,
    run: ReviewRun,
    *,
    repository: Repository,
    installation_id: int,
    now: datetime,
    new_id: Callable[[], UUID],
    run_outcome: RunOutcomeRecorder,
) -> RestartOutcome:
    by_webhook = run.trigger is TriggerSource.WEBHOOK
    if repository.connected_at is None or (by_webhook and not repository.auto_review_enabled):
        return RestartOutcome.CONTINUE
    with uow as work:
        latest = work.review_runs.find_latest(run.merge_request_id, run.head_sha)
        failed = work.review_runs.count_failed(run.merge_request_id, run.head_sha)
        merge_request = work.merge_requests.get(run.merge_request_id)
    if merge_request is None or latest is None or latest.id != run.id:
        return RestartOutcome.CONTINUE
    attempt_spent = failed != 1
    if attempt_spent and not by_webhook:
        return RestartOutcome.CONTINUE

    metadata = vcs.fetch_pr_metadata(repository.full_name, merge_request.number, installation_id)
    if not _still_needed(run, metadata):
        return RestartOutcome.CONTINUE
    launch = RunLaunch(
        trigger=run.trigger,
        action=RESTART_ACTION,
        pr_number=merge_request.number,
        head_sha=run.head_sha,
        installation_id=installation_id,
        repository_full_name=repository.full_name,
        repository_provider_id=repository.provider_id,
    )
    if by_webhook and not branch_selected(metadata.target_branch, repository.branch_filter):
        return _pause_filtered_head(uow, vcs, run, launch, metadata, now=now, new_id=new_id)
    if attempt_spent:
        return RestartOutcome.CONTINUE

    def newer_run(work: UnitOfWork, merge_request_id: UUID, head_sha: str) -> ReviewRun | None:
        """Дубль — любой прогон новее выметенного: вебхук или ручной запуск успел раньше."""
        found = work.review_runs.find_latest(merge_request_id, head_sha)
        return None if found is None or found.id == run.id else found

    start = start_review_run(
        uow,
        _RestartQueue(queue),
        vcs,
        repository,
        launch,
        metadata,
        find_duplicate=newer_run,
        now=lambda: now,
        new_id=new_id,
        run_outcome=run_outcome,
    )
    extra = {"review_run_id": str(run.id)}
    if start.kind == "failure" and start.transient:
        logger.warning(
            "выметенный прогон не перезапущен: head не заблокирован, GitHub недоступен, "
            "до конца прохода к нему не ходим",
            extra=extra,
        )
        return RestartOutcome.GITHUB_DOWN
    if start.kind == "failure":
        # Стойкий отказ (403, 422) касается этого репозитория: остальным прогонам GitHub ответит.
        logger.warning(
            "выметенный прогон не перезапущен: GitHub отклонил блокировку head", extra=extra
        )
    if start.kind == "success":
        logger.info("выметенный прогон перезапущен", extra=extra)
    return RestartOutcome.CONTINUE


def _pause_filtered_head(
    uow: UnitOfWork,
    vcs: VcsGateway,
    run: ReviewRun,
    launch: RunLaunch,
    metadata: PRMetadata,
    *,
    now: datetime,
    new_id: Callable[[], UUID],
) -> RestartOutcome:
    """PR вне `branch_filter`: перезапуска нет, на head — check паузы.

    Gate очистки выставлен по ветке из записи PR. Если PR увели из фильтра, а `edited` ещё не
    обработан, это `failure`: свежая ветка записывается, и gate выставляется заново. Более
    поздний прогон на head (ручной запуск, вебхук) отвечает за head сам: ни запись, ни gate
    не трогаем.
    """
    with uow as work:
        merge_request = work.merge_requests.get(run.merge_request_id)
        latest = work.review_runs.find_latest(run.merge_request_id, run.head_sha)
        if (
            merge_request is None
            or merge_request.target_branch == metadata.target_branch
            or latest is None
            or latest.id != run.id
        ):
            return RestartOutcome.CONTINUE
        upsert_merge_request(
            work, merge_request.repository_id, merge_request, launch, metadata, now, new_id
        )
        work.commit()
    github_up = block_head_of_failed_run(
        uow,
        vcs,
        run_id=run.id,
        head_sha=run.head_sha,
        repository_full_name=launch.repository_full_name,
        installation_id=launch.installation_id,
    )
    return RestartOutcome.CONTINUE if github_up else RestartOutcome.GITHUB_DOWN


def _still_needed(run: ReviewRun, metadata: PRMetadata) -> bool:
    """PR открыт, на том же коммите и свой (правило вебхука и ручного запуска)."""
    return (
        metadata.state is MergeRequestState.OPEN
        and metadata.head_sha == run.head_sha
        and is_trusted_pull_request(metadata.from_fork, metadata.author_association)
    )

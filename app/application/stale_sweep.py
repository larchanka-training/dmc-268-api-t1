"""Выметание зависших прогонов.

На коммит допускается не больше одного нетерминального прогона, поэтому
упавший посреди работы воркер (или задача, не дошедшая до очереди) блокирует
коммит навсегда. Ключ в Redis с TTL истёк бы сам; ограничение в базе — нет,
поэтому уборка явная. Выбор прогонов — чистая `find_stale`; здесь только
перевод выбранных в `failed`, закрытие их брошенных шагов, merge gate head и
перезапуск (`restart_swept_run`).
"""

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

from app.application.ports import InstallationCatalog, UnitOfWork
from app.application.ports.job_queue import JobQueue
from app.application.ports.run_outcome import NO_RUN_OUTCOME, RunOutcomeRecorder
from app.application.ports.unit_of_work import RunStateConflict
from app.application.ports.vcs_gateway import VcsGateway
from app.application.review_pipeline import block_head_of_failed_run
from app.application.review_run_steps import close_abandoned_steps
from app.application.use_cases.restart_swept_run import (
    RestartOutcome,
    restart_swept_run,
)
from app.domain.demo import is_demo_repository
from app.domain.entities import Repository, ReviewRun
from app.domain.enums import ReviewRunStatus
from app.domain.lifecycle import advance
from app.domain.llm_usage import NO_USAGE
from app.domain.staleness import find_stale, stale_limit_for
from app.domain.vcs_errors import VcsTransientError

logger = logging.getLogger(__name__)


def sweep_stale_runs(
    uow: UnitOfWork,
    *,
    now: datetime,
    limit: timedelta,
    queued_limit: timedelta,
    run_outcome: RunOutcomeRecorder = NO_RUN_OUTCOME,
    vcs: VcsGateway | None = None,
    installations: InstallationCatalog | None = None,
    queue: JobQueue | None = None,
    new_id: Callable[[], UUID] | None = None,
) -> int:
    """Перевести в `failed` прогоны без прогресса дольше их порога; вернуть их число.

    Порог — `limit`, у прогона в `queued` — `queued_limit` (`stale_limit_for`).

    Запись условна и у каждого прогона в своей транзакции: прогон, который с момента
    чтения продвинул воркер или закрыла другая очистка, пропускается, а остальные
    выметаются. Шаги, которые выметенный прогон оставил `running`, закрываются следом
    (`close_abandoned_steps`) своим коммитом. Переведённый прогон — терминальный исход,
    его пишет `run_outcome`: счётчик считает прогоны, а не обработки сообщений.

    С `vcs` и `installations` выметенный прогон выставляет gate head по правилам
    упавшего (`block_head_of_failed_run`); без них check run не трогается. Проход идёт
    в consume-цикле воркера: после первого временного сбоя GitHub (сеть, лимит) gate
    до конца прохода не ставится, иначе каждый следующий прогон ждал бы таймауты.

    С `queue` и `new_id` прогон после gate ещё и перезапускается (`restart_swept_run`, #224);
    без них — нет. После сбоя очереди перезапусков до конца прохода нет, а gate ставится.
    """
    with uow:
        stale = find_stale(uow.review_runs.list_unfinished(), now, limit, queued_limit=queued_limit)
    swept = 0
    github_up = True
    for run in stale:
        run_limit = stale_limit_for(run, limit, queued_limit=queued_limit)
        failed = replace(
            advance(run, ReviewRunStatus.FAILED, now).unwrap(),
            failure_reason=f"нет прогресса дольше {run_limit}",
        )
        # Резерв прогона, застрявшего до `analysing`, снимается нулевым расходом: переход в
        # `analysing` коммитится до вызова модели, значит модель точно не вызывалась. Позже —
        # оценка остаётся списанной: ответ провайдеру мог и быть (design D2 `account-balance`).
        if run.status is ReviewRunStatus.BUILDING_CONTEXT and run.estimated_cost_eur is not None:
            failed = replace(failed, tokens_used=0, usage=NO_USAGE)
        try:
            with uow:
                uow.review_runs.update(failed, previous=run)
                uow.commit()
        except RunStateConflict:
            logger.info(
                "прогон изменился после чтения, очистка его пропускает",
                extra={"review_run_id": str(run.id)},
            )
            continue
        swept += 1
        run_outcome.run_finished(ReviewRunStatus.FAILED.value)
        close_abandoned_steps(uow, run.id, now=now)
        if not github_up or vcs is None or installations is None:
            continue
        try:
            target = _installed_repository(uow, installations, run)
        except VcsTransientError:
            logger.exception(
                "выметенный прогон: GitHub недоступен, gate до конца прохода не выставляется",
                extra={"review_run_id": str(run.id)},
            )
            github_up = False
            continue
        if target is None:
            continue
        repository, installation_id = target
        github_up = block_head_of_failed_run(
            uow,
            vcs,
            run_id=run.id,
            head_sha=run.head_sha,
            repository_full_name=repository.full_name,
            installation_id=installation_id,
        )
        if not github_up or queue is None or new_id is None:
            continue
        outcome = restart_swept_run(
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
        if outcome is RestartOutcome.GITHUB_DOWN:
            github_up = False
        elif outcome is RestartOutcome.QUEUE_DOWN:
            queue = None
    return swept


def _installed_repository(
    uow: UnitOfWork, installations: InstallationCatalog, run: ReviewRun
) -> tuple[Repository, int] | None:
    """Репозиторий выметенного прогона и номер установки — для gate и перезапуска.

    Номер установки был только в сообщении очереди, поэтому он спрашивается у GitHub по
    репозиторию прогона; у демо-репозитория GitHub не спрашивается. `None` — ни gate, ни
    перезапуска: демо, установки нет или сбой, который записан в лог. Временный сбой GitHub
    (`VcsTransientError`) — вызывающему: дальше в проходе к GitHub не ходить.
    """
    extra = {"review_run_id": str(run.id)}
    try:
        with uow:
            merge_request = uow.merge_requests.get(run.merge_request_id)
            repository = uow.repositories.get(merge_request.repository_id) if merge_request else None
        # Демо-репозитория на GitHub нет, установку не спрашиваем (change `demo-mode`).
        if repository is None or is_demo_repository(repository):
            return None
        installation_id = installations.repository_installation_id(repository.full_name)
    except VcsTransientError:
        raise
    except Exception:
        logger.exception("выметенный прогон: номер установки не получен, gate не выставлен", extra=extra)
        return None
    if installation_id is None:
        logger.warning(
            "выметенный прогон: приложение не установлено или установка приостановлена, "
            "gate не выставлен",
            extra={**extra, "repository_id": str(repository.id)},
        )
        return None
    return repository, installation_id

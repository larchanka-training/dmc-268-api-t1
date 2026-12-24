"""Завершение прогона вместе с записью журнала проверенных hunk'ов (`incremental-review`)."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from app.application.ports.unit_of_work import UnitOfWork
from app.domain.entities import ReviewRun
from app.domain.enums import ReviewRunStatus
from app.domain.lifecycle import advance
from app.domain.review_scope import JournalChanges, Scope, with_fresh_entries


@dataclass(frozen=True, slots=True)
class RunJournal:
    """Что инкрементальный прогон пишет в журнал, завершаясь."""

    scope: Scope
    config_digest: str
    # `journal_changes`, которому не хватает только области.
    changes: Callable[[Scope], JournalChanges]


def complete_run(uow: UnitOfWork, run: ReviewRun, now: datetime, journal: RunJournal | None = None) -> None:
    """Перевести прогон в `completed`; журнал - той же транзакцией.

    Одна транзакция: журнал есть только у завершённого прогона, а сбой его записи не оставляет
    ни половины изменений, ни `completed` без них - прогон уходит в `failed`, и его hunk'и
    проверит следующий. Область считалась по записям на начало прогона, поэтому под
    блокировкой запроса на изменение они перечитываются (`with_fresh_entries`): параллельный
    прогон того же PR ждёт здесь и видит записанное.
    """
    completed = advance(run, ReviewRunStatus.COMPLETED, now).unwrap()
    with uow:
        if journal is not None:
            # Раньше строки прогона: приём вебхука тоже берёт запрос на изменение, потом прогоны.
            uow.merge_requests.lock(run.merge_request_id)
        uow.review_runs.update(completed)
        if journal is not None:
            fresh = uow.reviewed_hunks.list_for_config(run.merge_request_id, journal.config_digest)
            changes = journal.changes(with_fresh_entries(journal.scope, fresh))
            uow.reviewed_hunks.delete_files(run.merge_request_id, journal.config_digest, changes.reverted_files)
            uow.reviewed_hunks.delete_other_files(run.merge_request_id, changes.diff_files)
            uow.reviewed_hunks.upsert_many(changes.upserts)
        uow.commit()

"""Use case приёма вебхука на фейках портов: без базы, брокера и сети.

Каждый тест сверяет исход — ignored / failure / duplicate / conflict /
success — с точными записями и задачей, а не с «чем-то добавилось».
Повторный вызов `run_case` с тем же `uow`/`queue` — это повторная доставка
тем же браузером событий.
"""

import logging
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest

from app.application.merge_gate_publish import (
    AUTO_REVIEW_OFF_CHECK,
    BRANCH_FILTERED_CHECK,
    DISABLED_REVIEW_CHECK,
    build_failed_review_check,
    build_in_progress_check,
)
from app.application.ports.run_outcome import NO_RUN_OUTCOME, RunOutcomeRecorder
from app.application.ports.unit_of_work import ActiveRunConflict
from app.application.use_cases.handle_webhook import (
    WebhookOutcome,
    handle_webhook_event,
)
from app.domain.entities import MergeRequest, RepositorySettings
from app.domain.enums import (
    CoverageReason,
    MergeRequestState,
    Provider,
    ReviewRunStatus,
    TriggerSource,
)
from app.domain.vcs_errors import VcsError

from ..fakes import (
    DIFF,
    INSTALLATION_ID,
    NOW,
    REGISTERED_PROVIDER_ID,
    REPO_FULL_NAME,
    FakeQueue,
    FakeUow,
    FakeVcs,
    a_repository,
    pr_metadata,
    webhook_payload,
)
from ..fakes.run_outcome import RecordingRunOutcome
from ..fakes.unit_of_work import add_manual_run_with_critical_thread

# Приём берёт только метаданные: дифф достаёт воркер с лимитом размера.
EXPECTED_VCS_CALLS = [("metadata", REPO_FULL_NAME, 6, INSTALLATION_ID)]


def run_case(
    action: str = "opened",
    *,
    vcs_error: VcsError | None = None,
    vcs_diff: str = DIFF,
    vcs_meta=None,
    check_error: VcsError | None = None,
    uow: FakeUow | None = None,
    queue: FakeQueue | None = None,
    base_ref: str | None = None,
    run_outcome: RunOutcomeRecorder = NO_RUN_OUTCOME,
    incremental: bool = False,
) -> tuple[WebhookOutcome, FakeUow, FakeVcs, FakeQueue]:
    uow = uow if uow is not None else FakeUow()
    # Повторный вызов с тем же uow — это повторная доставка: репозиторий
    # регистрируется один раз, второй add перезаписал бы его новым id.
    if (Provider.GITHUB, REGISTERED_PROVIDER_ID) not in uow.repositories.stored:
        uow.repositories.add(a_repository())
    vcs = FakeVcs(
        diff=vcs_diff,
        meta=vcs_meta if vcs_meta is not None else pr_metadata(),
        error=vcs_error,
        check_error=check_error,
    )
    queue = queue if queue is not None else FakeQueue()
    outcome = handle_webhook_event(
        webhook_payload(action, base_ref=base_ref),
        uow,
        vcs,
        queue,
        now=lambda: NOW,
        new_id=uuid4,
        run_outcome=run_outcome,
        incremental_review_enabled=incremental,
    )
    return outcome, uow, vcs, queue


def merge_request_of(uow: FakeUow) -> Any:
    repo = uow.repositories.stored[(Provider.GITHUB, REGISTERED_PROVIDER_ID)]
    return uow.merge_requests.by_number[(repo.id, 6)]


def test_opened_creates_merge_request_run_and_job() -> None:
    outcome, uow, vcs, queue = run_case()
    (run,) = uow.review_runs.added
    mr = merge_request_of(uow)
    assert outcome.kind == "success"
    # Сравнение по значению, а не через `is`: identity-ассерт с Any-правой
    # стороной сужает тип переменной до Optional и ломает проверки ниже.
    assert outcome.run == run
    assert outcome.merge_request == mr
    assert vcs.calls == EXPECTED_VCS_CALLS
    assert len(uow.merge_requests.added) == 1
    # Заголовок, автор и ветки — из свежих метаданных, head — из доставки.
    assert (mr.title, mr.author) == (pr_metadata().title, pr_metadata().author)
    assert (mr.source_branch, mr.target_branch) == (
        pr_metadata().source_branch,
        pr_metadata().target_branch,
    )
    assert mr.head_sha == "a1b2c3d4e5f6789012345678abcdef0123456789"
    assert run.merge_request_id == mr.id
    assert run.head_sha == mr.head_sha
    assert run.status is ReviewRunStatus.QUEUED
    assert run.trigger is TriggerSource.WEBHOOK
    assert run.base_sha == pr_metadata().base_sha
    assert (run.created_at, run.last_progress_at) == (NOW, NOW)
    assert uow.commits == 1
    # id задачи — идентификатор сообщения, новый на каждую постановку; прогон
    # указывается review_run_id (§4.2, спека job-queue): две постановки одного
    # прогона различимы в DLQ.
    assert [job.review_run_id for job in queue.jobs] == [run.id]
    assert all(job.id != run.id for job in queue.jobs)


def test_opened_job_message_carries_section_4_2_fields() -> None:
    _, _, _, queue = run_case()
    (job,) = queue.jobs
    assert job.repository_full_name == REPO_FULL_NAME
    assert job.repository_provider_id == REGISTERED_PROVIDER_ID
    assert job.pull_request_number == 6
    assert job.head_sha == "a1b2c3d4e5f6789012345678abcdef0123456789"
    assert job.base_sha == pr_metadata().base_sha
    assert job.action == "opened"
    assert job.event_type == "pull_request"
    # Инсталляция для повторного получения диффа воркером — из payload'а
    # доставленного вебхука, а не из конфигурации.
    assert job.installation_id == INSTALLATION_ID
    # Приоритета в сообщении нет: это метаданное доставки, его выводит
    # адаптер очереди — слой приложения про тарифы знать не должен.
    assert not hasattr(job, "priority")


def test_base_sha_comes_from_metadata_not_from_payload() -> None:
    """D6: base.sha в payload может быть устаревшим — берём из свежих метаданных."""
    fresh_base = "0000fresh0000fresh0000fresh0000fresh0000f"
    _, _, _, queue = run_case(vcs_meta=pr_metadata(base_sha=fresh_base))
    (job,) = queue.jobs
    assert job.base_sha == fresh_base
    assert job.base_sha != webhook_payload()["pull_request"]["base"]["sha"]


def test_merge_request_title_comes_from_metadata_not_from_payload() -> None:
    """Метаданные тем же запросом, что и base_sha: заголовок в базе — их."""
    _, uow, _, _ = run_case()
    mr = merge_request_of(uow)
    assert mr.title != webhook_payload()["pull_request"]["title"]
    assert mr.title == pr_metadata().title


def test_synchronize_shifts_head_sha_of_existing_merge_request() -> None:
    outcome, uow, _, queue = run_case(action="opened")
    (first_run,) = uow.review_runs.added

    outcome, uow, _, queue = run_case(action="synchronize", uow=uow, queue=queue)
    assert outcome.kind == "success"
    mr = merge_request_of(uow)
    assert mr.head_sha == "0987654321abcdef0987654321abcdef09876543"
    assert len(uow.merge_requests.updated) == 1
    new_run = uow.review_runs.added[-1]
    assert new_run.id != first_run.id
    assert new_run.head_sha == mr.head_sha
    assert queue.jobs[-1].head_sha == new_run.head_sha
    assert queue.jobs[-1].action == "synchronize"


def test_reopened_is_ignored_without_any_records() -> None:
    outcome, uow, vcs, queue = run_case(action="reopened")
    assert outcome.kind == "ignored"
    assert vcs.calls == []
    assert uow.merge_requests.added == []
    assert uow.review_runs.added == []
    assert queue.jobs == []
    assert uow.commits == 0


@pytest.mark.parametrize("action", ["closed", "assigned", "ready_for_review"])
def test_unknown_actions_are_ignored(action: str) -> None:
    outcome, uow, _, queue = run_case(action=action)
    assert outcome.kind == "ignored"
    assert uow.commits == 0
    assert queue.jobs == []


@pytest.mark.parametrize("connected", [True, False], ids=["включён", "выключен"])
def test_a_pr_of_an_outside_author_is_ignored_and_logged(
    connected: bool, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Отказ не тихий: в логе связь автора и номер PR, логина нет. У выключенного репозитория
    посторонний тоже не получает проверку «Ревью выключено»: к GitHub запросов нет."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(logging.getLogger("app.application.use_cases.handle_webhook"), "disabled", False)
    payload = webhook_payload()
    payload["pull_request"]["author_association"] = "FIRST_TIME_CONTRIBUTOR"
    payload["pull_request"]["head"]["repo"] = {"id": 1, "full_name": "stranger/dmc-268-api-t1", "fork": True}
    uow = FakeUow()
    uow.repositories.add(a_repository() if connected else replace(a_repository(), connected_at=None))
    vcs = FakeVcs()
    queue = FakeQueue()

    outcome = handle_webhook_event(payload, uow, vcs, queue, now=lambda: NOW, new_id=uuid4)

    assert outcome.kind == "ignored"
    assert (vcs.calls, uow.commits, queue.jobs) == ([], 0, [])
    [record] = [r for r in caplog.records if r.getMessage() == "PR не ревьюится: автор не свой"]
    assert (record.repo_full_name, record.pr_number, record.author_association) == (  # type: ignore[attr-defined]
        "larchanka-training/dmc-268-api-t1",
        6,
        "FIRST_TIME_CONTRIBUTOR",
    )
    assert payload["pull_request"]["user"]["login"] not in caplog.text


def test_unregistered_repository_is_ignored_without_records() -> None:
    """D5: регистрации на лету нет — вебхук чужого репозитория это пустой игнор."""
    uow = FakeUow()  # ни одного репозитория не зарегистрировано
    vcs = FakeVcs()
    queue = FakeQueue()
    outcome = handle_webhook_event(
        webhook_payload(), uow, vcs, queue, now=lambda: NOW, new_id=uuid4
    )
    assert outcome.kind == "ignored"
    assert vcs.calls == []
    assert uow.merge_requests.added == []
    assert uow.review_runs.added == []
    assert queue.jobs == []


def test_intake_does_not_fetch_the_diff() -> None:
    """Дифф любого размера не трогает ответ на доставку: его достаёт воркер."""
    outcome, _, vcs, queue = run_case()

    assert outcome.kind == "success"
    assert [call for call in vcs.calls if call[0] == "diff"] == []
    assert len(queue.jobs) == 1


def test_vcs_error_yields_failure_and_creates_nothing() -> None:
    outcome, uow, vcs, queue = run_case(vcs_error=VcsError("GitHub API: HTTP 502"))
    assert outcome.kind == "failure"
    # Метаданные запросили — и на ошибке VCS обработка прекратилась.
    assert vcs.calls == EXPECTED_VCS_CALLS
    assert uow.merge_requests.added == []
    assert uow.review_runs.added == []
    assert queue.jobs == []
    assert uow.commits == 0


def test_duplicate_delivery_returns_existing_run_and_enqueues_nothing() -> None:
    outcome, uow, _, queue = run_case()
    (existing,) = uow.review_runs.added
    (original_mr,) = uow.merge_requests.added

    outcome, uow, _, queue = run_case(uow=uow, queue=queue)
    assert outcome.kind == "duplicate"
    assert outcome.run is existing
    # Дубль не трогает merge_request: на PR один активный прогон, а
    # обновление без коммита откатилось бы молча при выходе из транзакции.
    assert uow.merge_requests.updated == []
    assert outcome.merge_request is original_mr
    assert len(uow.review_runs.added) == 1
    assert len(queue.jobs) == 1


def test_redelivery_after_a_finished_run_is_a_duplicate() -> None:
    """#75: повтор после завершения не даёт второго прогона и второго ревью.

    GitHub переотправляет доставку с тем же `X-GitHub-Delivery`, а запуск
    ревью — только opened и synchronize: тот же коммит ещё раз — повтор.
    """
    _, uow, _, queue = run_case()
    (finished,) = uow.review_runs.added
    (original_mr,) = uow.merge_requests.added
    object.__setattr__(finished, "status", ReviewRunStatus.COMPLETED)

    outcome, uow, _, queue = run_case(uow=uow, queue=queue)
    assert outcome.kind == "duplicate"
    assert outcome.run is finished
    assert outcome.merge_request is original_mr
    assert uow.merge_requests.updated == []
    assert len(uow.review_runs.added) == 1
    assert len(queue.jobs) == 1


def test_redelivery_after_a_run_without_money_is_a_duplicate() -> None:
    """`review-billing`: прогон без денег — `completed`, повтор доставки нового не создаёт;
    после пополнения ревью запускают push или ручной запуск."""
    _, uow, _, queue = run_case()
    (refused,) = uow.review_runs.added
    object.__setattr__(refused, "status", ReviewRunStatus.COMPLETED)
    object.__setattr__(refused, "coverage_reason", CoverageReason.BALANCE)

    outcome, uow, _, queue = run_case(uow=uow, queue=queue)
    assert outcome.kind == "duplicate"
    assert outcome.run is refused
    assert len(uow.review_runs.added) == 1
    assert len(queue.jobs) == 1


def test_failed_run_on_same_commit_does_not_block_new_one() -> None:
    """`failed` дублем не делает: повтор после сбоя должен дать ревью.

    Фейк фильтрует так же, как `SqlAlchemyReviewRunRepo.find_reviewed`, поэтому
    выдёргивание фильтра из продакшн-запроса красит этот тест.
    """
    _, uow, _, queue = run_case()
    (finished,) = uow.review_runs.added
    object.__setattr__(finished, "status", ReviewRunStatus.FAILED)

    outcome, uow, _, queue = run_case(uow=uow, queue=queue)
    assert outcome.kind == "success"
    assert len(uow.review_runs.added) == 2
    assert len(queue.jobs) == 2


def test_finished_run_of_another_trigger_does_not_make_a_duplicate() -> None:
    """Дублем делает только прогон по вебхуку: явное повторное ревью — не доставка.

    Известное ограничение D4 change `manual-review-launch`: доставка на коммит, уже
    проверенный вручную, создаёт ещё один прогон `webhook`. Сменят правило — тест покажет.
    Head она не блокирует (#309): check ручного прогона описывает тот же дифф."""
    _, uow, _, queue = run_case()
    (finished,) = uow.review_runs.added
    object.__setattr__(finished, "status", ReviewRunStatus.COMPLETED)
    object.__setattr__(finished, "trigger", TriggerSource.MANUAL)

    outcome, uow, vcs, queue = run_case(uow=uow, queue=queue)
    assert outcome.kind == "success"
    assert len(uow.review_runs.added) == 2
    assert outcome.run is not None and outcome.run.trigger is TriggerSource.WEBHOOK
    assert len(queue.jobs) == 2
    assert vcs.checks == []


def test_lost_race_returns_conflict_with_survivor_run(monkeypatch) -> None:
    """Гонка: pre-check победителя не видел, коммит упал на индексе."""
    _, uow, _, queue = run_case()
    (winner,) = uow.review_runs.added

    original_find_active = uow.review_runs.find_active
    seen = {"n": 0}

    def racing(merge_request_id, head_sha):
        seen["n"] += 1
        if seen["n"] == 1:
            return None  # в окне гонки победитель ещё не виден
        return original_find_active(merge_request_id, head_sha)

    monkeypatch.setattr(uow.review_runs, "find_active", racing)
    uow.commit_error = ActiveRunConflict("проигравший гонку")

    outcome, uow, _, queue = run_case(uow=uow, queue=queue)
    assert outcome.kind == "conflict"
    assert outcome.run is winner
    assert uow.rollbacks >= 1


def test_lost_race_without_survivor_reraises() -> None:
    """Отказ коммита без выжившего (чужое ограничение) не глотается."""
    uow = FakeUow()
    uow.commit_error = ActiveRunConflict("нет выжившего")
    with pytest.raises(ActiveRunConflict):
        run_case(uow=uow)


def test_race_with_a_different_commit_retries_the_write() -> None:
    """Гонка первых доставок с разными коммитами (opened и synchronize): у
    победителя нет активного прогона на коммит проигравшего, есть только
    merge_request — запись повторяется поверх его записей, а не отвечает 5xx.
    """
    outcome, uow, _, queue = run_case(action="opened")
    assert outcome.kind == "success"

    uow.commit_errors.append(ActiveRunConflict("проигравший с другим коммитом"))
    outcome, uow, _, queue = run_case(action="synchronize", uow=uow, queue=queue)
    assert outcome.kind == "success"
    mr = merge_request_of(uow)
    assert mr.head_sha == "0987654321abcdef0987654321abcdef09876543"
    (new_run,) = uow.review_runs.added[1:]
    assert new_run.head_sha == mr.head_sha
    assert queue.jobs[-1].review_run_id == new_run.id
    assert queue.jobs[-1].action == "synchronize"


def test_broker_failure_fails_the_run_and_next_delivery_starts_a_new_one() -> None:
    """Сбой брокера после коммита компенсируется сразу, как `_fail_unenqueued`
    в #36: прогон переводится в failed, ошибка идёт дальше — вебхук отвечает
    5xx. GitHub упавшую доставку сам не повторяет — её переотправляют вручную
    или задача #149. Оставленный queued блокировал бы коммит
    от ревью навсегда: повторная доставка до sweep получала бы duplicate и
    задачу больше не ставила."""

    class BrokenQueue(FakeQueue):
        def enqueue(self, job) -> None:
            raise RuntimeError("брокер недоступен")

    uow = FakeUow()
    with pytest.raises(RuntimeError, match="брокер недоступен"):
        run_case(uow=uow, queue=BrokenQueue())
    assert uow.commits == 2  # прогон и его компенсация
    (failed,) = uow.review_runs.runs
    assert failed.status is ReviewRunStatus.FAILED
    assert failed.failure_reason is not None
    assert "брокер недоступен" in failed.failure_reason

    # failed терминален: повторная доставка создаёт новый прогон и задачу.
    outcome, uow, _, queue = run_case(uow=uow, queue=FakeQueue())
    assert outcome.kind == "success"
    assert len(uow.review_runs.added) == 2
    assert len(queue.jobs) == 1


def test_broker_failure_is_counted_as_a_failed_run() -> None:
    """Компенсация «закоммитили, но не поставили» — терминальный переход, его
    пишет `run_outcome`: без записи алерт по доле упавших прогонов слеп именно
    при падении RabbitMQ — пайплайн и выметатель этот переход не делают."""

    class BrokenQueue(FakeQueue):
        def enqueue(self, job) -> None:
            raise RuntimeError("брокер недоступен")

    outcome_recorder = RecordingRunOutcome()
    with pytest.raises(RuntimeError, match="брокер недоступен"):
        run_case(queue=BrokenQueue(), run_outcome=outcome_recorder)

    assert outcome_recorder.statuses == ["failed"]


def test_new_head_after_active_run_starts_new_run() -> None:
    """Активный прогон на старом коммите не блокирует новый на новом коммите."""
    _, uow, _, queue = run_case(action="opened")
    (old_run,) = uow.review_runs.added
    assert old_run.head_sha != "0987654321abcdef0987654321abcdef09876543"

    outcome, uow, _, queue = run_case(action="synchronize", uow=uow, queue=queue)
    assert outcome.kind == "success"
    assert len(uow.review_runs.added) == 2
    assert old_run.head_sha == "a1b2c3d4e5f6789012345678abcdef0123456789"


def test_diff_is_never_persisted() -> None:
    """D3: дифф транзиентен — ни MR, ни прогон, ни задача его не содержат."""
    lock_diff = (
        "diff --git a/package-lock.json b/package-lock.json\n"
        "--- a/package-lock.json\n+++ b/package-lock.json\n"
        "@@ -1 +1 @@\n-old\n+new\n"
    )
    outcome, uow, _, queue = run_case(vcs_diff=lock_diff)
    assert outcome.kind == "success"
    mr = merge_request_of(uow)
    (run,) = uow.review_runs.added
    (job,) = queue.jobs
    for stored in (mr, run, job):
        assert "package-lock.json" not in str(stored)


# --- #222: смена целевой ветки -------------------------------------------------

OLD_BASE = "0" * 40
NEW_BASE = "1" * 40
OLD_TARGET = pr_metadata(OLD_BASE, "main")
NEW_TARGET = pr_metadata(NEW_BASE, "develop")


def reviewed_on_old_target() -> tuple[FakeUow, FakeQueue, Any]:
    _, uow, _, queue = run_case(vcs_meta=OLD_TARGET)
    (reviewed,) = uow.review_runs.added
    object.__setattr__(reviewed, "status", ReviewRunStatus.COMPLETED)
    # Старше прогонов, которые тест создаст следом в `NOW`: «последний» - по времени.
    object.__setattr__(reviewed, "created_at", NOW - timedelta(minutes=1))
    return uow, queue, reviewed


def test_retarget_after_a_completed_review_starts_a_review_of_the_new_diff() -> None:
    """Обход merge gate: ревью на старой ветке не делает дублем смену ветки."""
    uow, queue, _ = reviewed_on_old_target()

    outcome, uow, _, queue = run_case("edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue)

    assert outcome.kind == "success"
    assert outcome.run is not None and outcome.run.base_sha == NEW_BASE
    assert merge_request_of(uow).target_branch == "develop"
    assert [job.base_sha for job in queue.jobs] == [OLD_BASE, NEW_BASE]
    assert [job.action for job in queue.jobs] == ["opened", "edited"]


def test_retarget_during_an_active_review_cancels_it_and_starts_a_new_one() -> None:
    """Прогон на старой ветке ещё идёт: он отменяется, новый ставится в очередь -
    иначе он выставил бы merge gate по диффу, которого в PR больше нет."""
    _, uow, _, queue = run_case(vcs_meta=OLD_TARGET)
    (stale,) = uow.review_runs.added

    outcome, uow, _, queue = run_case("edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue)

    assert outcome.kind == "success"
    cancelled = uow.review_runs.get(stale.id)
    assert cancelled is not None and cancelled.status is ReviewRunStatus.CANCELLED
    assert outcome.run is not None and outcome.run.status is ReviewRunStatus.QUEUED
    assert len(queue.jobs) == 2


def test_redelivery_of_the_retarget_is_a_duplicate() -> None:
    uow, queue, _ = reviewed_on_old_target()
    run_case("edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue)

    outcome, uow, _, queue = run_case("edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue)

    assert outcome.kind == "duplicate"
    assert len(queue.jobs) == 2


def test_redelivery_after_the_target_branch_moved_is_a_duplicate() -> None:
    """Вершина целевой ветки ушла вперёд (влили чужой PR), ветка та же: повтор
    доставки того же head - дубль, а не «целевая ветка сменилась» с новым прогоном."""
    uow, queue, reviewed = reviewed_on_old_target()

    outcome, uow, vcs, queue = run_case(
        vcs_meta=pr_metadata(NEW_BASE, "main"), uow=uow, queue=queue
    )

    assert outcome.kind == "duplicate"
    assert outcome.run is reviewed
    assert vcs.checks == []
    assert len(queue.jobs) == 1


def test_edited_back_after_a_failed_review_of_the_new_target_reviews_again() -> None:
    """A -> B, ревью B упало, B -> A: прогон на A старше упавшего - head не
    проверен, нужен новый прогон с блокировкой, а не дубль прогона на A."""
    uow, queue, _ = reviewed_on_old_target()
    outcome, uow, _, queue = run_case("edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue)
    assert outcome.run is not None
    object.__setattr__(outcome.run, "status", ReviewRunStatus.FAILED)
    object.__setattr__(outcome.run, "created_at", NOW - timedelta(seconds=30))

    outcome, uow, vcs, queue = run_case(
        "edited", vcs_meta=OLD_TARGET, uow=uow, queue=queue, base_ref="main"
    )

    assert outcome.kind == "success"
    assert [check.conclusion for _, check in vcs.checks] == [None]
    assert len(queue.jobs) == 3


def test_redelivery_after_a_failed_review_of_the_new_target_reviews_again() -> None:
    """Последний прогон на head упал после смены ветки: повтор доставки не
    дубль более старого `completed` на прежней ветке."""
    uow, queue, _ = reviewed_on_old_target()
    outcome, uow, _, queue = run_case("edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue)
    assert outcome.run is not None
    object.__setattr__(outcome.run, "status", ReviewRunStatus.FAILED)

    outcome, uow, _, queue = run_case(vcs_meta=NEW_TARGET, uow=uow, queue=queue)

    assert outcome.kind == "success"
    assert len(queue.jobs) == 3


def test_cancelled_latest_run_is_not_a_duplicate() -> None:
    """Отменён - значит, его ревью заменили: если замены нет, повтор доставки ревьюит."""
    _, uow, _, queue = run_case()
    (cancelled,) = uow.review_runs.added
    object.__setattr__(cancelled, "status", ReviewRunStatus.CANCELLED)

    outcome, uow, _, queue = run_case(uow=uow, queue=queue)

    assert outcome.kind == "success"
    assert len(queue.jobs) == 2


def test_retarget_blocks_the_merge_gate_before_the_job_is_enqueued() -> None:
    """Пока новый дифф не проверен, на head висит блокирующий check, а не прежний
    `success`; блокировка - после коммита нового прогона и до задачи."""
    uow, queue, _ = reviewed_on_old_target()
    order: list[str] = []
    commit = uow.commit

    def tracking_commit() -> None:
        order.append("commit")
        commit()

    uow.commit = tracking_commit  # type: ignore[method-assign]
    vcs = FakeVcs(diff=DIFF, meta=NEW_TARGET)
    record_check = vcs.set_merge_gate_check
    enqueue = queue.enqueue

    def tracking_check(*args: Any, **kwargs: Any) -> None:
        order.append("check")
        record_check(*args, **kwargs)

    def tracking_enqueue(job: Any) -> None:
        order.append("enqueue")
        enqueue(job)

    vcs.set_merge_gate_check = tracking_check  # type: ignore[method-assign]
    queue.enqueue = tracking_enqueue  # type: ignore[method-assign]
    outcome = handle_webhook_event(
        webhook_payload("edited"), uow, vcs, queue, now=lambda: NOW, new_id=uuid4
    )

    assert outcome.kind == "success"
    assert outcome.run is not None
    ((head_sha, check),) = vcs.checks
    assert head_sha == outcome.run.head_sha
    assert check == build_in_progress_check()
    assert order == ["commit", "check", "enqueue"]


def test_retarget_whose_job_is_not_enqueued_fails_the_head() -> None:
    """#295: блокировка смены ветки выставлена, а задача не ушла в брокер - `in_progress`
    сменяется `failure`, иначе он висел бы: прогон уже `failed`, воркер его не возьмёт."""

    class BrokenQueue(FakeQueue):
        def enqueue(self, job) -> None:
            raise RuntimeError("брокер недоступен")

    uow, _, _ = reviewed_on_old_target()
    vcs = FakeVcs(diff=DIFF, meta=NEW_TARGET)

    with pytest.raises(RuntimeError, match="брокер недоступен"):
        handle_webhook_event(
            webhook_payload("edited"), uow, vcs, BrokenQueue(), now=lambda: NOW, new_id=uuid4
        )

    assert [check for _, check in vcs.checks] == [
        build_in_progress_check(),
        build_failed_review_check(),
    ]


def test_retarget_whose_gate_cannot_be_blocked_fails_and_the_redelivery_blocks_again() -> None:
    """#309: GitHub недоступен на блокировке gate — 502, задачи нет, новый прогон в `failed`,
    а ветка PR остаётся новой: отката, который мог бы не записаться, больше нет. Повтор
    доставки (#149) смены ветки уже не видит, но видит упавший прогон на head — блокирует
    head снова и только потом ставит задачу, а не ревьюит под прежним `success`."""
    uow, queue, _ = reviewed_on_old_target()

    outcome, uow, _, queue = run_case(
        "edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue, check_error=VcsError("502")
    )

    assert outcome.kind == "failure"
    assert len(queue.jobs) == 1
    (_, attempted) = uow.review_runs.added
    failed = uow.review_runs.get(attempted.id)
    assert failed is not None and failed.status is ReviewRunStatus.FAILED
    assert merge_request_of(uow).target_branch == "develop"
    object.__setattr__(failed, "created_at", NOW - timedelta(seconds=30))

    outcome, uow, vcs, queue = run_case("edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue)

    assert outcome.kind == "success"
    assert [check for _, check in vcs.checks] == [build_in_progress_check()]
    assert len(queue.jobs) == 2
    assert queue.jobs[-1].base_sha == NEW_BASE


def test_redelivery_after_a_failed_run_blocks_the_head_before_the_job() -> None:
    """#309: на head последний прогон упал — на нём `failure` «Ревью не удалось». Повтор
    `synchronize` того же head ставит `in_progress` до задачи, а не ждёт захвата воркером."""
    _, uow, _, queue = run_case("synchronize")
    (first,) = uow.review_runs.added
    object.__setattr__(first, "status", ReviewRunStatus.FAILED)
    object.__setattr__(first, "created_at", NOW - timedelta(minutes=1))

    outcome, uow, vcs, queue = run_case("synchronize", uow=uow, queue=queue)

    assert outcome.kind == "success"
    assert [check for _, check in vcs.checks] == [build_in_progress_check()]
    assert len(queue.jobs) == 2


def test_redelivery_after_a_failed_run_whose_gate_cannot_be_blocked_is_a_failure() -> None:
    """Отказ блокировки на повторе после упавшего прогона — тот же исход, что у смены ветки:
    502, задачи нет, прогон `failed`, следующий повтор снова блокирует head."""
    _, uow, _, queue = run_case("synchronize")
    (first,) = uow.review_runs.added
    object.__setattr__(first, "status", ReviewRunStatus.FAILED)
    object.__setattr__(first, "created_at", NOW - timedelta(minutes=1))

    outcome, uow, _, queue = run_case(
        "synchronize", uow=uow, queue=queue, check_error=VcsError("502")
    )

    assert outcome.kind == "failure"
    assert len(queue.jobs) == 1
    (_, attempted) = uow.review_runs.added
    retried = uow.review_runs.get(attempted.id)
    assert retried is not None and retried.status is ReviewRunStatus.FAILED
    object.__setattr__(retried, "created_at", NOW - timedelta(seconds=30))

    outcome, uow, vcs, queue = run_case("synchronize", uow=uow, queue=queue)

    assert outcome.kind == "success"
    assert [check for _, check in vcs.checks] == [build_in_progress_check()]
    assert len(queue.jobs) == 2


def _stuck_after_a_double_failure() -> tuple[FakeUow, FakeQueue]:
    """Двойной сбой: блокировка смены ветки отвергнута, а перевод прогона в `failed` не
    записался — прогон остался `queued` без задачи, на head `success` прежнего ревью."""
    uow, queue, _ = reviewed_on_old_target()
    outcome, uow, _, queue = run_case(
        "edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue, check_error=VcsError("502")
    )
    assert outcome.kind == "failure"
    (_, attempted) = uow.review_runs.added
    stuck = uow.review_runs.get(attempted.id)
    assert stuck is not None
    object.__setattr__(stuck, "status", ReviewRunStatus.QUEUED)
    object.__setattr__(stuck, "failure_reason", None)
    return uow, queue


def test_redelivery_after_a_double_failure_blocks_the_head_by_the_stuck_run() -> None:
    """#309: повтор доставки получает дублем застрявший `queued` прогон и переставляет по
    нему gate — `in_progress` вместо прежнего `success` до sweep. Задачи не ставит."""
    uow, queue = _stuck_after_a_double_failure()

    outcome, uow, vcs, queue = run_case("edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue)

    assert outcome.kind == "duplicate"
    assert [check for _, check in vcs.checks] == [build_in_progress_check()]
    assert len(queue.jobs) == 1
    assert len(uow.review_runs.added) == 2


def test_redelivery_after_a_double_failure_while_github_is_down_is_still_a_duplicate() -> None:
    """Переблокировка best-effort: сбой GitHub ответ не меняет — 202 дублем, прогон выметет
    sweep."""
    uow, queue = _stuck_after_a_double_failure()

    outcome, uow, _, queue = run_case(
        "edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue, check_error=VcsError("502")
    )

    assert outcome.kind == "duplicate"
    assert len(queue.jobs) == 1
    assert len(uow.review_runs.added) == 2


def test_redelivery_after_a_double_failure_on_a_filtered_head_blocks_the_head() -> None:
    """#394: до смены ветки на head стоял `success` «Ветка не в фильтре ревью», а не ревью.
    Двойной сбой оставил прогон `queued`; повтор доставки всё равно переставляет по нему
    gate, иначе PR мёржился бы без ревью до sweep."""
    uow = FakeUow()
    uow.repositories.add(a_repository())
    _filter_to_main(uow)
    outcome, uow, vcs, queue = run_case(vcs_meta=NEW_TARGET, uow=uow)
    assert outcome.kind == "ignored"
    assert [check for _, check in vcs.checks] == [BRANCH_FILTERED_CHECK]
    outcome, uow, _, queue = run_case(
        "edited", vcs_meta=OLD_TARGET, uow=uow, queue=queue, check_error=VcsError("502")
    )
    assert outcome.kind == "failure"
    (attempted,) = uow.review_runs.added
    stuck = uow.review_runs.get(attempted.id)
    assert stuck is not None
    object.__setattr__(stuck, "status", ReviewRunStatus.QUEUED)
    object.__setattr__(stuck, "failure_reason", None)

    outcome, uow, vcs, queue = run_case("edited", vcs_meta=OLD_TARGET, uow=uow, queue=queue)

    assert outcome.kind == "duplicate"
    assert [check for _, check in vcs.checks] == [build_in_progress_check()]
    assert queue.jobs == []
    assert len(uow.review_runs.added) == 1


def test_first_review_touches_no_gate_and_its_redelivery_blocks_the_head() -> None:
    """Первый прогон на head check run не ставит: его выставит воркер при захвате. Повтор
    доставки, пока прогон `queued`, — дубль и один `in_progress`: ждущий воркера прогон приём
    не отличает от застрявшего после двойного сбоя."""
    outcome, uow, vcs, queue = run_case()
    assert outcome.kind == "success"
    assert vcs.checks == []

    outcome, uow, vcs, queue = run_case(uow=uow, queue=queue)

    assert outcome.kind == "duplicate"
    assert [check for _, check in vcs.checks] == [build_in_progress_check()]
    assert len(queue.jobs) == 1


@pytest.mark.parametrize("status", [ReviewRunStatus.ANALYSING, ReviewRunStatus.COMPLETED])
def test_redelivery_of_a_captured_or_reviewed_run_touches_no_gate(
    status: ReviewRunStatus,
) -> None:
    """Прогон уже захвачен или завершён: gate по нему выставил воркер, повтор его не трогает."""
    _, uow, _, queue = run_case()
    (run,) = uow.review_runs.added
    object.__setattr__(run, "status", status)

    outcome, uow, vcs, queue = run_case(uow=uow, queue=queue)

    assert outcome.kind == "duplicate"
    assert vcs.checks == []
    assert len(queue.jobs) == 1


def test_retarget_of_a_repository_with_auto_review_off_sets_only_the_pause_check() -> None:
    """Пауза ревью важнее смены ветки: прогона и блокировки «Целевая ветка сменилась» нет —
    иначе `failure` висел бы на head, который ревьюить не будут."""
    uow, queue, _ = reviewed_on_old_target()
    (repository,) = uow.repositories.stored.values()
    uow.repositories.update_settings(
        repository.id,
        RepositorySettings(
            auto_review_enabled=False,
            branch_filter=(),
            min_severity=repository.min_severity,
        ),
        NOW,
    )

    outcome, uow, vcs, queue = run_case("edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue)

    assert outcome.kind == "ignored"
    assert [check for _, check in vcs.checks] == [AUTO_REVIEW_OFF_CHECK]
    assert merge_request_of(uow).target_branch == "main"
    assert len(queue.jobs) == 1


@pytest.mark.parametrize("status", [ReviewRunStatus.COMPLETED, ReviewRunStatus.ANALYSING])
def test_pr_event_on_the_head_of_a_manual_run_on_pause_leaves_its_gate(
    status: ReviewRunStatus,
) -> None:
    """D11: на head ручной прогон, авторевью на паузе. Событие PR на тот же head не ставит
    check паузы поверх gate ручного прогона и не запускает автоматическое ревью."""
    _, uow, _, queue = run_case()
    (run,) = uow.review_runs.added
    uow.review_runs.add(replace(run, trigger=TriggerSource.MANUAL, status=status))
    (repository,) = uow.repositories.stored.values()
    uow.repositories.update_settings(
        repository.id,
        RepositorySettings(
            auto_review_enabled=False, branch_filter=(), min_severity=repository.min_severity
        ),
        NOW,
    )

    # Повтор `opened` на тот же head: дублем его не признать — `find_reviewed` видит только вебхуковые.
    outcome, uow, vcs, queue = run_case(uow=uow, queue=queue)

    assert outcome.kind == "ignored"
    assert vcs.checks == []
    assert {r.id for r in uow.review_runs.added} == {run.id} and len(queue.jobs) == 1


def test_pr_event_after_a_failed_manual_re_review_on_pause_leaves_the_earlier_gate() -> None:
    """Ревью #335: на head завершённый ручной прогон, его повтор упал, авторевью на паузе.
    Переотправка события PR на тот же head не ставит check паузы поверх gate завершённого."""
    _, uow, _, queue = run_case()
    (run,) = uow.review_runs.added
    uow.review_runs.add(replace(run, trigger=TriggerSource.MANUAL, status=ReviewRunStatus.COMPLETED))
    later = run.created_at + timedelta(minutes=1)
    relaunch = replace(
        run,
        id=uuid4(),
        trigger=TriggerSource.MANUAL,
        status=ReviewRunStatus.FAILED,
        last_progress_at=later,
        created_at=later,
        updated_at=later,
    )
    uow.review_runs.add(relaunch)
    (repository,) = uow.repositories.stored.values()
    uow.repositories.update_settings(
        repository.id,
        RepositorySettings(
            auto_review_enabled=False, branch_filter=(), min_severity=repository.min_severity
        ),
        NOW,
    )

    # Повтор `opened` на тот же head.
    outcome, uow, vcs, queue = run_case(uow=uow, queue=queue)

    assert outcome.kind == "ignored"
    assert vcs.checks == []
    assert len(queue.jobs) == 1


def _case_with_repository(repository: Any, action: str = "opened", *, vcs_error: VcsError | None = None):
    uow = FakeUow()
    uow.repositories.add(repository)
    return run_case(action, uow=uow, vcs_error=vcs_error)


@pytest.mark.parametrize("action", ["opened", "synchronize"])
def test_auto_review_off_skips_the_run_and_sets_its_own_check(action: str) -> None:
    """`auto_review_enabled = false` (design D5): прогона и задачи нет, на head — своя проверка
    `success` с указанием на настройки в кабинете, а не «Ревью выключено в сервисе»."""
    outcome, uow, vcs, queue = _case_with_repository(
        replace(a_repository(), auto_review_enabled=False), action
    )

    assert outcome.kind == "ignored"
    assert (uow.merge_requests.added, uow.review_runs.added, queue.jobs) == ([], [], [])
    head_sha = webhook_payload(action)["pull_request"]["head"]["sha"]
    assert vcs.calls == [("check", REPO_FULL_NAME, head_sha, "success")]
    ((check_sha, check),) = vcs.checks
    assert check_sha == head_sha
    assert check == AUTO_REVIEW_OFF_CHECK
    assert check.title == "Авторевью выключено в настройках"
    assert "настройках репозитория в кабинете" in check.summary


def test_a_delayed_pause_check_returns_the_gate_of_a_manual_run_launched_meanwhile() -> None:
    """Ревью #335: на head прогона нет — check паузы. Пока GitHub его принимал, ручной
    запуск записал PR и прогон, и тот опубликовал `failure`: после POST gate возвращается."""
    uow = FakeUow()
    uow.repositories.add(replace(a_repository(), auto_review_enabled=False))
    payload = webhook_payload("synchronize")
    head_sha = payload["pull_request"]["head"]["sha"]

    def manual_run_completes() -> None:
        (repository,) = uow.repositories.stored.values()
        merge_request = MergeRequest(
            id=uuid4(),
            repository_id=repository.id,
            number=payload["pull_request"]["number"],
            title="t",
            description="",
            author="a",
            source_branch="feat",
            target_branch="main",
            head_sha=head_sha,
            state=MergeRequestState.OPEN,
            created_at=NOW,
            updated_at=NOW,
        )
        uow.merge_requests.add(merge_request)
        add_manual_run_with_critical_thread(
            uow,
            merge_request_id=merge_request.id,
            head_sha=head_sha,
            status=ReviewRunStatus.COMPLETED,
            at=NOW + timedelta(minutes=1),
        )

    vcs = FakeVcs(during_first_check=manual_run_completes)

    outcome = handle_webhook_event(payload, uow, vcs, FakeQueue(), now=lambda: NOW, new_id=uuid4)

    assert outcome.kind == "ignored"
    assert vcs.checks[0] == (head_sha, AUTO_REVIEW_OFF_CHECK)
    assert [check.conclusion for _, check in vcs.checks] == ["success", "failure"]


@pytest.mark.parametrize("auto_review_enabled", [True, False], ids=["авторевью", "без авторевью"])
def test_disconnected_repository_keeps_the_disabled_check(auto_review_enabled: bool) -> None:
    """Выключение репозитория важнее настройки: при обоих признаках — «Ревью выключено в сервисе»."""
    repository = replace(
        a_repository(), connected_at=None, auto_review_enabled=auto_review_enabled
    )
    outcome, _, vcs, queue = _case_with_repository(repository)

    assert outcome.kind == "ignored" and queue.jobs == []
    assert [check for _, check in vcs.checks] == [DISABLED_REVIEW_CHECK]


def test_auto_review_off_check_failure_still_ignores_the_delivery() -> None:
    """GitHub не принял проверку: ответ всё равно `ignored`, доставка не переотправляется."""
    outcome, uow, vcs, queue = _case_with_repository(
        replace(a_repository(), auto_review_enabled=False), vcs_error=VcsError("502")
    )

    assert outcome.kind == "ignored"
    assert (uow.review_runs.added, queue.jobs, vcs.checks) == ([], [], [])


@pytest.mark.parametrize("action", ["opened", "synchronize"])
def test_pull_request_outside_the_branch_filter_is_not_reviewed(
    action: str, caplog: pytest.LogCaptureFixture
) -> None:
    """PR в `main` при `["release/*"]`: прогона и задачи нет, на head ставится `success`, иначе
    обязательная проверка держала бы PR в ожидании (#313). PR записан: по его ветке
    возврат в фильтр увидит смену ветки."""
    repository = replace(a_repository(), branch_filter=("release/*",))
    with caplog.at_level(logging.INFO):
        outcome, uow, vcs, queue = _case_with_repository(repository, action)

    assert outcome.kind == "ignored"
    assert (uow.review_runs.added, queue.jobs) == ([], [])
    assert merge_request_of(uow).target_branch == "main"
    assert [check for _, check in vcs.checks] == [BRANCH_FILTERED_CHECK]
    (skipped,) = [r for r in caplog.records if "branch_filter" in r.getMessage()]
    assert (skipped.__dict__["repository_id"], skipped.__dict__["pr_number"]) == (
        str(repository.id),
        6,
    )
    assert "main" not in skipped.getMessage()


def test_lost_race_outside_the_branch_filter_still_sets_the_check() -> None:
    """Параллельная доставка записала PR раньше: отказ коммита откатывается, check фильтра
    всё равно ставится, а не 5xx."""
    uow = FakeUow()
    uow.repositories.add(replace(a_repository(), branch_filter=("release/*",)))
    uow.commit_errors = [ActiveRunConflict("проигравший гонку")]

    outcome, uow, vcs, queue = run_case("opened", uow=uow)

    assert outcome.kind == "ignored"
    assert uow.rollbacks >= 1
    assert (uow.review_runs.added, queue.jobs) == ([], [])
    assert [check for _, check in vcs.checks] == [BRANCH_FILTERED_CHECK]


@pytest.mark.parametrize("pattern", ["release/*", "release/**", "release/1.2"])
def test_pull_request_inside_the_branch_filter_is_reviewed(pattern: str) -> None:
    uow = FakeUow()
    uow.repositories.add(replace(a_repository(), branch_filter=(pattern,)))

    outcome, _, vcs, queue = run_case(uow=uow, vcs_meta=pr_metadata(OLD_BASE, "release/1.2"))

    assert outcome.kind == "success"
    assert len(queue.jobs) == 1 and vcs.checks == []


def _filter_to_main(uow: FakeUow) -> None:
    (repository,) = uow.repositories.stored.values()
    uow.repositories.update_settings(
        repository.id,
        RepositorySettings(
            auto_review_enabled=True, branch_filter=("main",), min_severity=repository.min_severity
        ),
        NOW,
    )


def test_retarget_out_of_the_branch_filter_cancels_the_active_run() -> None:
    """PR увели из ветки фильтра: прогон по старой базе отменяется, на head ставится
    `success`. Возврат обрабатывается как обычная смена ветки (#222): head блокируется, ставится новый прогон."""
    _, uow, _, queue = run_case(vcs_meta=OLD_TARGET)
    (active,) = uow.review_runs.added
    # Старше прогона, который создаст возврат в `NOW`: «последний» - по времени.
    object.__setattr__(active, "created_at", NOW - timedelta(minutes=1))
    _filter_to_main(uow)

    outcome, uow, vcs, queue = run_case("edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue)

    assert outcome.kind == "ignored"
    cancelled = uow.review_runs.get(active.id)
    assert cancelled is not None and cancelled.status is ReviewRunStatus.CANCELLED
    assert [check for _, check in vcs.checks] == [BRANCH_FILTERED_CHECK]
    assert len(uow.review_runs.added) == 1 and len(queue.jobs) == 1

    outcome, uow, vcs, queue = run_case("edited", vcs_meta=OLD_TARGET, uow=uow, queue=queue)

    assert outcome.kind == "success"
    assert [check for _, check in vcs.checks] == [build_in_progress_check()]
    assert len(uow.review_runs.added) == 2 and len(queue.jobs) == 2


def test_return_into_the_branch_filter_after_a_completed_review_is_not_a_duplicate() -> None:
    """Ревью на `main` завершено, PR увели из фильтра и вернули: без записанной смены ветки
    повтор счёлся бы дублем завершённого прогона, и на head навсегда остался бы `success`
    фильтра."""
    uow, queue, _ = reviewed_on_old_target()
    _filter_to_main(uow)
    run_case("edited", vcs_meta=NEW_TARGET, uow=uow, queue=queue)

    outcome, uow, vcs, queue = run_case("edited", vcs_meta=OLD_TARGET, uow=uow, queue=queue)

    assert outcome.kind == "success"
    assert [check for _, check in vcs.checks] == [build_in_progress_check()]
    assert len(queue.jobs) == 2


def test_paused_repository_beats_the_branch_filter() -> None:
    """Пауза важнее фильтра: пользователь сначала чинит то, что действительно мешает."""
    repository = replace(a_repository(), auto_review_enabled=False, branch_filter=("release/*",))
    _, _, vcs, _ = _case_with_repository(repository)

    assert [check for _, check in vcs.checks] == [AUTO_REVIEW_OFF_CHECK]


# --- incremental-review: устаревшая доставка (D9) ------------------------------

# Head коммитов из записанных payload'ов `opened` и `synchronize`.
HEAD_A = "a1b2c3d4e5f6789012345678abcdef0123456789"
HEAD_B = "0987654321abcdef0987654321abcdef09876543"


def meta_at(head_sha: str) -> Any:
    return replace(pr_metadata(), head_sha=head_sha)


@pytest.mark.parametrize(
    ("status_of_a", "kind"),
    [
        (ReviewRunStatus.QUEUED, "ignored"),
        (ReviewRunStatus.COMPLETED, "ignored"),
        # Прогона, отвечающего за коммит, нет: откат на него мог бы так же отставать в метаданных.
        (ReviewRunStatus.CANCELLED, "failure"),
        (ReviewRunStatus.FAILED, "failure"),
    ],
)
def test_a_late_delivery_of_a_superseded_push_starts_no_run(status_of_a: ReviewRunStatus, kind: str) -> None:
    """Доставка A после B: прогона нет в любом случае, ответ зависит от последнего прогона A."""
    _, uow, _, queue = run_case(vcs_meta=meta_at(HEAD_A), incremental=True)
    (run_a,) = uow.review_runs.added
    object.__setattr__(run_a, "status", status_of_a)
    run_case("synchronize", vcs_meta=meta_at(HEAD_B), uow=uow, queue=queue, incremental=True)

    outcome, uow, _, queue = run_case(vcs_meta=meta_at(HEAD_B), uow=uow, queue=queue, incremental=True)

    assert outcome.kind == kind
    assert [run.head_sha for run in uow.review_runs.added] == [HEAD_A, HEAD_B]
    assert len(queue.jobs) == 2
    assert merge_request_of(uow).head_sha == HEAD_B


def test_a_lagging_rollback_to_a_cancelled_commit_is_retried() -> None:
    """Force-push назад на A, а метаданные ещё показывают B: `ignored` потерял бы ревью A."""
    _, uow, _, queue = run_case(vcs_meta=meta_at(HEAD_A), incremental=True)
    (run_a,) = uow.review_runs.added
    object.__setattr__(run_a, "status", ReviewRunStatus.CANCELLED)
    run_case("synchronize", vcs_meta=meta_at(HEAD_B), uow=uow, queue=queue, incremental=True)

    outcome, uow, _, queue = run_case(vcs_meta=meta_at(HEAD_B), uow=uow, queue=queue, incremental=True)
    assert outcome.kind == "failure"

    outcome, uow, _, queue = run_case(vcs_meta=meta_at(HEAD_A), uow=uow, queue=queue, incremental=True)
    assert outcome.kind == "success"
    assert [run.head_sha for run in uow.review_runs.added] == [HEAD_A, HEAD_B, HEAD_A]


def test_lagging_metadata_fails_the_delivery_and_the_redelivery_starts_the_run() -> None:
    """`GET pulls/{n}` ещё отдаёт прежний head: `ignored` потерял бы свежий коммит."""
    _, uow, _, queue = run_case(vcs_meta=meta_at(HEAD_A), incremental=True)
    commits = uow.commits

    outcome, uow, _, queue = run_case(
        "synchronize", vcs_meta=meta_at(HEAD_A), uow=uow, queue=queue, incremental=True
    )

    assert outcome.kind == "failure"
    assert uow.commits == commits
    assert merge_request_of(uow).head_sha == HEAD_A

    outcome, uow, _, queue = run_case(
        "synchronize", vcs_meta=meta_at(HEAD_B), uow=uow, queue=queue, incremental=True
    )

    assert outcome.kind == "success"
    assert [run.head_sha for run in uow.review_runs.added] == [HEAD_A, HEAD_B]


def test_a_mismatched_head_of_an_unknown_merge_request_fails_the_delivery() -> None:
    outcome, uow, _, queue = run_case(vcs_meta=meta_at(HEAD_B), incremental=True)

    assert outcome.kind == "failure"
    assert (uow.commits, queue.jobs) == (0, [])


def test_a_stale_delivery_is_checked_before_the_branch_filter() -> None:
    """Запоздавшая доставка не обновляет запись PR и не ставит check паузы на прежний head."""
    uow = FakeUow()
    uow.repositories.add(replace(a_repository(), branch_filter=("release/*",)))

    outcome, uow, vcs, _ = run_case(vcs_meta=meta_at(HEAD_B), uow=uow, incremental=True)

    assert outcome.kind == "failure"
    assert (uow.commits, vcs.checks) == (0, [])


def test_a_retarget_with_a_mismatched_head_is_not_stale() -> None:
    """`edited` не повторяется свежим push'ем: пропустив его, потеряли бы смену ветки (#222)."""
    _, uow, _, queue = run_case(vcs_meta=replace(OLD_TARGET, head_sha=HEAD_A), incremental=True)

    outcome, uow, _, queue = run_case(
        "edited", vcs_meta=replace(NEW_TARGET, head_sha=HEAD_B), uow=uow, queue=queue, incremental=True
    )

    assert outcome.kind == "success"
    assert [job.base_sha for job in queue.jobs] == [OLD_BASE, NEW_BASE]


def test_synchronize_leaves_the_active_run_of_the_previous_head_alone() -> None:
    """Вытеснение — в воркере: приём от порядка доставок отменял бы и свежий прогон (D8)."""
    _, uow, _, queue = run_case(vcs_meta=meta_at(HEAD_A), incremental=True)
    (old_run,) = uow.review_runs.added

    outcome, uow, _, _ = run_case(
        "synchronize", vcs_meta=meta_at(HEAD_B), uow=uow, queue=queue, incremental=True
    )

    assert outcome.kind == "success"
    stored = uow.review_runs.get(old_run.id)
    assert stored is not None and stored.status is ReviewRunStatus.QUEUED


def test_without_the_flag_a_mismatched_head_starts_a_run() -> None:
    outcome, uow, _, _ = run_case("synchronize", vcs_meta=meta_at(HEAD_A))

    assert outcome.kind == "success"
    (run,) = uow.review_runs.added
    assert run.head_sha == HEAD_B

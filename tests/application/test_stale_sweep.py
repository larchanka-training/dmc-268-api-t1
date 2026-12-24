"""Выметание зависших прогонов — фейковый `UnitOfWork`, без БД."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.application.merge_gate_publish import (
    AUTO_REVIEW_OFF_CHECK,
    BRANCH_FILTERED_CHECK,
    build_failed_review_check,
    build_in_progress_check,
)
from app.application.ports.unit_of_work import ActiveRunConflict, RunStateConflict
from app.application.ports.vcs_review import MergeGateCheck
from app.application.stale_sweep import sweep_stale_runs
from app.domain.entities import (
    BalanceCredit,
    MergeRequest,
    PRMetadata,
    Repository,
    RepositorySettings,
    ReviewJob,
    ReviewRun,
)
from app.domain.enums import (
    FindingSeverity,
    MergeRequestState,
    ReviewRunStage,
    ReviewRunStatus,
    ReviewRunStepStatus,
    TriggerSource,
)
from app.domain.llm_usage import NO_USAGE, LlmUsage
from app.domain.run_steps import finish_step, start_step
from app.domain.vcs_errors import VcsError, VcsNotFoundError, VcsTransientError

from ..fakes.installation_catalog import FakeInstallationCatalog
from ..fakes.run_outcome import RecordingRunOutcome
from ..fakes.unit_of_work import FakeUnitOfWork
from ..fakes.vcs_gateway import RecordingVcsGateway
from ..fakes.webhooks import FakeQueue, FakeVcs, a_repository, pr_metadata

NOW = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)
LIMIT = timedelta(minutes=30)
QUEUED_LIMIT = timedelta(hours=6)


def _run(n: int, status: ReviewRunStatus, idle: timedelta) -> ReviewRun:
    moment = NOW - idle
    return ReviewRun(
        id=UUID(int=n),
        merge_request_id=UUID(int=99),
        head_sha=f"sha{n}",
        status=status,
        trigger=TriggerSource.WEBHOOK,
        last_progress_at=moment,
        created_at=moment,
        updated_at=moment,
    )


def test_a_run_without_progress_beyond_the_limit_is_failed() -> None:
    uow = FakeUnitOfWork()
    uow.review_runs.add(_run(1, ReviewRunStatus.BUILDING_CONTEXT, timedelta(hours=1)))

    swept = sweep_stale_runs(uow, now=NOW, limit=LIMIT, queued_limit=QUEUED_LIMIT)

    run = uow.review_runs.get(UUID(int=1))
    assert swept == 1
    assert run is not None
    assert run.status == ReviewRunStatus.FAILED
    assert run.failure_reason
    assert run.last_progress_at == NOW


def test_a_swept_run_keeps_the_stage_it_stalled_in() -> None:
    uow = FakeUnitOfWork()
    uow.review_runs.add(_run(1, ReviewRunStatus.PUBLISHING, timedelta(hours=1)))

    sweep_stale_runs(uow, now=NOW, limit=LIMIT, queued_limit=QUEUED_LIMIT)

    run = uow.review_runs.get(UUID(int=1))
    assert run is not None
    assert run.failed_stage is ReviewRunStatus.PUBLISHING


@pytest.mark.parametrize(
    ("status", "usage"),
    [
        # До `analysing` модель не вызывалась: резерв снимается нулевым расходом.
        (ReviewRunStatus.BUILDING_CONTEXT, NO_USAGE),
        # Позже ответ провайдеру мог быть: оценка остаётся списанной.
        (ReviewRunStatus.ANALYSING, None),
        (ReviewRunStatus.PUBLISHING, None),
    ],
)
def test_a_swept_reserve_is_freed_only_before_the_model(status: ReviewRunStatus, usage: LlmUsage | None) -> None:
    uow = FakeUnitOfWork()
    payer = UUID(int=0xFA1)
    uow.billing.add_credit(BalanceCredit(UUID(int=0xC), payer, Decimal(1), "тест", "admin", NOW))
    uow.review_runs.add(
        replace(_run(1, status, timedelta(hours=1)), payer_user_id=payer, estimated_cost_eur=Decimal("0.05"))
    )

    sweep_stale_runs(uow, now=NOW, limit=LIMIT, queued_limit=QUEUED_LIMIT)

    run = uow.review_runs.get(UUID(int=1))
    assert run is not None and (run.status, run.usage) == (ReviewRunStatus.FAILED, usage)
    assert uow.billing.balance(payer) == (Decimal(1) if usage is not None else Decimal("0.95"))


def test_a_swept_run_without_a_reserve_keeps_no_usage() -> None:
    uow = FakeUnitOfWork()
    uow.review_runs.add(_run(1, ReviewRunStatus.BUILDING_CONTEXT, timedelta(hours=1)))

    sweep_stale_runs(uow, now=NOW, limit=LIMIT, queued_limit=QUEUED_LIMIT)

    run = uow.review_runs.get(UUID(int=1))
    assert run is not None and (run.usage, run.tokens_used) == (None, None)


def test_a_run_within_the_limit_and_a_terminal_run_are_left_alone() -> None:
    uow = FakeUnitOfWork()
    uow.review_runs.add(_run(1, ReviewRunStatus.ANALYSING, timedelta(minutes=5)))
    uow.review_runs.add(_run(2, ReviewRunStatus.COMPLETED, timedelta(hours=5)))

    swept = sweep_stale_runs(uow, now=NOW, limit=LIMIT, queued_limit=QUEUED_LIMIT)

    assert swept == 0
    assert uow.review_runs.get(UUID(int=1)).status == ReviewRunStatus.ANALYSING  # type: ignore[union-attr]
    assert uow.review_runs.get(UUID(int=2)).status == ReviewRunStatus.COMPLETED  # type: ignore[union-attr]


def test_each_swept_run_is_counted_as_failed_once() -> None:
    """Счётчик исходов пишет выметатель: `failed` — по одному на каждый перевод."""
    uow = FakeUnitOfWork()
    uow.review_runs.add(_run(1, ReviewRunStatus.ANALYSING, timedelta(hours=1)))
    uow.review_runs.add(_run(2, ReviewRunStatus.PUBLISHING, timedelta(hours=2)))
    # Свежий и терминальный прогоны выметению не подлежат — записей у них нет.
    uow.review_runs.add(_run(3, ReviewRunStatus.ANALYSING, timedelta(minutes=5)))
    uow.review_runs.add(_run(4, ReviewRunStatus.COMPLETED, timedelta(hours=5)))
    recorder = RecordingRunOutcome()

    swept = sweep_stale_runs(uow, now=NOW, limit=LIMIT, queued_limit=QUEUED_LIMIT, run_outcome=recorder)

    assert swept == 2
    assert recorder.statuses == ["failed", "failed"]


def test_a_swept_run_closes_the_step_its_worker_left_running() -> None:
    uow = FakeUnitOfWork()
    uow.review_runs.add(_run(1, ReviewRunStatus.ANALYSING, timedelta(hours=1)))
    started = NOW - timedelta(hours=1)
    done = finish_step(
        start_step(UUID(int=1), ReviewRunStage.BUILDING_CONTEXT, started_at=started, step_id=UUID(int=10)),
        duration_seconds=2.0,
        tokens_used=None,
    )
    uow.review_run_steps.add(done)
    uow.review_run_steps.add(
        start_step(UUID(int=1), ReviewRunStage.ANALYSING, started_at=started, step_id=UUID(int=11))
    )

    sweep_stale_runs(uow, now=NOW, limit=LIMIT, queued_limit=QUEUED_LIMIT)

    kept, closed = uow.review_run_steps.list_for_run(UUID(int=1))
    assert kept == done
    assert closed.status is ReviewRunStepStatus.FAILED
    assert closed.error_code == "REVIEW_RUN_STALE"
    assert closed.duration_seconds == 3600.0


def test_a_failure_closing_the_steps_does_not_undo_the_sweep() -> None:
    uow = FakeUnitOfWork()
    uow.review_runs.add(_run(1, ReviewRunStatus.ANALYSING, timedelta(hours=1)))
    uow.review_run_steps.add(
        start_step(UUID(int=1), ReviewRunStage.ANALYSING, started_at=NOW, step_id=UUID(int=11))
    )

    def broken(step: object) -> None:
        raise ConnectionError("база недоступна")

    uow.review_run_steps.update = broken  # type: ignore[method-assign]

    assert sweep_stale_runs(uow, now=NOW, limit=LIMIT, queued_limit=QUEUED_LIMIT) == 1
    assert uow.review_runs.get(UUID(int=1)).status == ReviewRunStatus.FAILED  # type: ignore[union-attr]


def test_a_queued_run_is_failed_only_after_the_queued_limit() -> None:
    uow = FakeUnitOfWork()
    uow.review_runs.add(_run(1, ReviewRunStatus.QUEUED, timedelta(hours=1)))
    uow.review_runs.add(_run(2, ReviewRunStatus.QUEUED, timedelta(hours=7)))

    swept = sweep_stale_runs(uow, now=NOW, limit=LIMIT, queued_limit=QUEUED_LIMIT)

    assert swept == 1
    waiting = uow.review_runs.get(UUID(int=1))
    lost = uow.review_runs.get(UUID(int=2))
    assert waiting is not None and waiting.status == ReviewRunStatus.QUEUED
    assert lost is not None and lost.status == ReviewRunStatus.FAILED
    assert lost.failure_reason == "нет прогресса дольше 6:00:00"


def test_a_run_that_moved_after_the_read_is_skipped_and_the_rest_are_swept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Прогон продвинулся между чтением и записью: живой остаётся, остальные выметаются."""
    uow = FakeUnitOfWork()
    moved = _run(1, ReviewRunStatus.ANALYSING, timedelta(hours=1))
    other = _run(2, ReviewRunStatus.ANALYSING, timedelta(hours=1))
    uow.review_runs.add(moved)
    uow.review_runs.add(other)
    read = uow.review_runs.list_unfinished

    def read_then_progress() -> list[ReviewRun]:
        runs = read()
        uow.review_runs.update(replace(moved, last_progress_at=NOW))
        uow.commit()
        return runs

    monkeypatch.setattr(uow.review_runs, "list_unfinished", read_then_progress)
    recorder = RecordingRunOutcome()

    swept = sweep_stale_runs(uow, now=NOW, limit=LIMIT, queued_limit=QUEUED_LIMIT, run_outcome=recorder)

    assert swept == 1
    assert recorder.statuses == ["failed"]
    assert uow.review_runs.get(moved.id).status is ReviewRunStatus.ANALYSING  # type: ignore[union-attr]
    assert uow.review_runs.get(other.id).status is ReviewRunStatus.FAILED  # type: ignore[union-attr]


# Merge gate выметенного прогона (#331): прогоны `_run` - на PR 99 репозитория 9.
REPO_ID = UUID(int=9)


def _seed_pull_request(uow: FakeUnitOfWork, *, provider_id: str | None = None) -> str:
    repository = replace(a_repository(), id=REPO_ID)
    if provider_id is not None:
        repository = replace(repository, provider_id=provider_id, full_name="demo-org/shop")
    uow.repositories.add(repository)
    uow.merge_requests.add(
        MergeRequest(
            id=UUID(int=99),
            repository_id=REPO_ID,
            number=7,
            title="t",
            description="",
            author="a",
            source_branch="feat",
            target_branch="develop",
            head_sha="sha1",
            state=MergeRequestState.OPEN,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    return repository.full_name


def _reviewed_head(uow: FakeUnitOfWork, n: int, *, head: str = "sha1") -> None:
    """Прогон `n` по вебхуку завершил ревью head раньше выметаемого."""
    earlier = _run(n, ReviewRunStatus.COMPLETED, timedelta(hours=3))
    uow.review_runs.add(replace(earlier, head_sha=head))


@dataclass
class _GateTargets(RecordingVcsGateway):
    """Куда ушёл check run: репозиторий, head и номер установки."""

    targets: list[tuple[str, str, int]] = field(default_factory=list)

    def set_merge_gate_check(
        self,
        repo_full_name: str,
        head_sha: str,
        installation_id: int,
        check: MergeGateCheck,
        *,
        run_id: UUID | None = None,
    ) -> None:
        self.targets.append((repo_full_name, head_sha, installation_id))
        super().set_merge_gate_check(repo_full_name, head_sha, installation_id, check, run_id=run_id)


def _sweep(uow: FakeUnitOfWork, vcs: RecordingVcsGateway, installations: FakeInstallationCatalog) -> int:
    return sweep_stale_runs(
        uow, now=NOW, limit=LIMIT, queued_limit=QUEUED_LIMIT, vcs=vcs, installations=installations
    )


def test_a_swept_run_after_an_earlier_review_blocks_the_head() -> None:
    """Воркер умер на head, где уже было ревью: на head мог остаться прежний `success`."""
    uow = FakeUnitOfWork()
    full_name = _seed_pull_request(uow)
    _reviewed_head(uow, 5)
    uow.review_runs.add(_run(1, ReviewRunStatus.ANALYSING, timedelta(hours=1)))
    vcs = _GateTargets()
    installations = FakeInstallationCatalog(installation_ids={full_name: 77})

    assert _sweep(uow, vcs, installations) == 1

    assert vcs.checks == [build_failed_review_check()]
    assert vcs.targets == [(full_name, "sha1", 77)]


def test_a_swept_demo_run_does_not_ask_github_for_an_installation() -> None:
    """Демо-репозитория на GitHub нет (change `demo-mode`): прогон выметается, установку
    не спрашиваем и gate не ставим."""
    uow = FakeUnitOfWork()
    _seed_pull_request(uow, provider_id="demo-1")
    _reviewed_head(uow, 5)
    uow.review_runs.add(_run(1, ReviewRunStatus.ANALYSING, timedelta(hours=1)))
    vcs = RecordingVcsGateway()
    installations = FakeInstallationCatalog()

    assert _sweep(uow, vcs, installations) == 1

    assert uow.review_runs.get(UUID(int=1)).status is ReviewRunStatus.FAILED  # type: ignore[union-attr]
    assert installations.calls == []
    assert vcs.checks == []


def test_a_swept_run_on_pause_sets_the_pause_check() -> None:
    uow = FakeUnitOfWork()
    _seed_pull_request(uow)
    uow.repositories.update_settings(REPO_ID, RepositorySettings(False, (), FindingSeverity.CRITICAL), NOW)
    uow.review_runs.add(_run(1, ReviewRunStatus.ANALYSING, timedelta(hours=1)))
    vcs = RecordingVcsGateway()

    _sweep(uow, vcs, FakeInstallationCatalog())

    assert vcs.checks == [AUTO_REVIEW_OFF_CHECK]


def test_a_swept_first_review_of_the_head_blocks_the_head() -> None:
    """Первое ревью коммита вымела очистка: `in_progress` захвата сменяется `failure` (#295)."""
    uow = FakeUnitOfWork()
    _seed_pull_request(uow)
    uow.review_runs.add(_run(1, ReviewRunStatus.ANALYSING, timedelta(hours=1)))
    vcs = RecordingVcsGateway()

    assert _sweep(uow, vcs, FakeInstallationCatalog()) == 1

    assert vcs.checks == [build_failed_review_check()]


def test_a_swept_run_superseded_on_its_head_sets_no_check() -> None:
    """За head отвечает новый прогон: его gate не трогаем."""
    uow = FakeUnitOfWork()
    _seed_pull_request(uow)
    _reviewed_head(uow, 5)
    uow.review_runs.add(_run(1, ReviewRunStatus.ANALYSING, timedelta(hours=1)))
    uow.review_runs.add(replace(_run(2, ReviewRunStatus.QUEUED, timedelta(minutes=1)), head_sha="sha1"))
    vcs = RecordingVcsGateway()

    assert _sweep(uow, vcs, FakeInstallationCatalog()) == 1

    assert vcs.checks == []


@pytest.mark.parametrize(
    ("installations", "vcs"),
    [
        pytest.param(
            FakeInstallationCatalog(installation_id_error=VcsError("GitHub недоступен")),
            RecordingVcsGateway(),
            id="catalog-error",
        ),
        pytest.param(
            FakeInstallationCatalog(not_installed={a_repository().full_name}),
            RecordingVcsGateway(),
            id="not-installed",
        ),
        pytest.param(
            FakeInstallationCatalog(),
            RecordingVcsGateway(check_error=VcsError("GitHub недоступен")),
            id="check-error",
        ),
    ],
)
def test_a_github_failure_does_not_stop_the_sweep(
    installations: FakeInstallationCatalog, vcs: RecordingVcsGateway
) -> None:
    """Gate - best-effort: прогоны выметаются все, перевод в `failed` не откатывается."""
    uow = FakeUnitOfWork()
    _seed_pull_request(uow)
    _reviewed_head(uow, 5)
    _reviewed_head(uow, 6, head="sha2")
    uow.review_runs.add(_run(1, ReviewRunStatus.ANALYSING, timedelta(hours=1)))
    uow.review_runs.add(_run(2, ReviewRunStatus.PUBLISHING, timedelta(hours=2)))
    recorder = RecordingRunOutcome()

    swept = sweep_stale_runs(
        uow,
        now=NOW,
        limit=LIMIT,
        queued_limit=QUEUED_LIMIT,
        run_outcome=recorder,
        vcs=vcs,
        installations=installations,
    )

    assert swept == 2
    assert recorder.statuses == ["failed", "failed"]
    assert installations.calls == ["repository_installation_id"] * 2
    for n in (1, 2):
        assert uow.review_runs.get(UUID(int=n)).status is ReviewRunStatus.FAILED  # type: ignore[union-attr]
    assert vcs.checks == []


@pytest.mark.parametrize(
    ("installations", "vcs"),
    [
        pytest.param(
            FakeInstallationCatalog(installation_id_error=VcsTransientError("лимит GitHub")),
            RecordingVcsGateway(),
            id="catalog",
        ),
        pytest.param(
            FakeInstallationCatalog(),
            RecordingVcsGateway(check_error=VcsTransientError("вторичный лимит")),
            id="check-run",
        ),
    ],
)
def test_github_down_stops_gate_lookups_for_the_rest_of_the_pass(
    installations: FakeInstallationCatalog, vcs: RecordingVcsGateway
) -> None:
    """Проход идёт в consume-цикле: после временного сбоя GitHub следующие прогоны не
    ждут таймаутов, но выметаются все."""
    uow = FakeUnitOfWork()
    _seed_pull_request(uow)
    _reviewed_head(uow, 5)
    _reviewed_head(uow, 6, head="sha2")
    uow.review_runs.add(_run(1, ReviewRunStatus.ANALYSING, timedelta(hours=1)))
    uow.review_runs.add(_run(2, ReviewRunStatus.PUBLISHING, timedelta(hours=2)))

    assert _sweep(uow, vcs, installations) == 2

    assert installations.calls == ["repository_installation_id"]


# Перезапуск выметенного прогона (#224): два PR с одним head, чтобы одни метаданные подходили обоим.
FIRST, SECOND = UUID(int=1), UUID(int=2)
FAILED_CHECK, IN_PROGRESS_CHECK = build_failed_review_check(), build_in_progress_check()


@dataclass
class _RacingVcs(FakeVcs):
    """Что случилось, пока GitHub отдавал метаданные PR: вызывается один раз."""

    during_metadata: Callable[[], None] | None = None

    def fetch_pr_metadata(
        self, repo_full_name: str, pr_number: int, installation_id: int, *, best_effort: bool = False
    ) -> PRMetadata:
        if self.during_metadata is not None:
            hook, self.during_metadata = self.during_metadata, None
            hook()
        return super().fetch_pr_metadata(repo_full_name, pr_number, installation_id)


class _BrokenQueue(FakeQueue):
    def enqueue(self, job: ReviewJob) -> None:
        super().enqueue(job)
        raise RuntimeError("брокер недоступен")


class _Restart:
    """Проход очистки с очередью: прогоны `FIRST` на PR 7 и, если нужен, `SECOND` на PR 8."""

    def __init__(
        self,
        *,
        runs: int = 1,
        trigger: TriggerSource = TriggerSource.WEBHOOK,
        repository: Repository | None = None,
        vcs: FakeVcs | None = None,
        queue: FakeQueue | None = None,
    ) -> None:
        self.uow = FakeUnitOfWork()
        self.vcs = vcs or FakeVcs()
        self.vcs.meta = replace(pr_metadata(target_branch="develop"), head_sha="sha1")
        self.queue = queue or FakeQueue()
        self.outcome = RecordingRunOutcome()
        self.repository = replace(repository or a_repository(), id=REPO_ID)
        self.installations = FakeInstallationCatalog(installation_ids={self.repository.full_name: 77})
        self.uow.repositories.add(self.repository)
        for run_id, mr_id, number in ((FIRST, UUID(int=99), 7), (SECOND, UUID(int=98), 8))[:runs]:
            self.uow.merge_requests.add(
                MergeRequest(
                    id=mr_id,
                    repository_id=REPO_ID,
                    number=number,
                    title="t",
                    description="",
                    author="a",
                    source_branch="feat",
                    target_branch="develop",
                    head_sha="sha1",
                    state=MergeRequestState.OPEN,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            self.add(ReviewRunStatus.ANALYSING, timedelta(hours=1), id=run_id, merge_request_id=mr_id, trigger=trigger)

    def add(self, status: ReviewRunStatus, idle: timedelta, **fields: object) -> ReviewRun:
        run = replace(_run(1, status, idle), **fields)  # type: ignore[arg-type]
        self.uow.review_runs.add(run)
        return run

    def sweep(self) -> int:
        ids = iter(UUID(int=n) for n in range(1000, 2000))
        return sweep_stale_runs(
            self.uow,
            now=NOW,
            limit=LIMIT,
            queued_limit=QUEUED_LIMIT,
            run_outcome=self.outcome,
            vcs=self.vcs,
            installations=self.installations,
            queue=self.queue,
            new_id=lambda: next(ids),
        )

    def status(self, run_id: UUID) -> ReviewRunStatus:
        run = self.uow.review_runs.get(run_id)
        assert run is not None
        return run.status

    def restarts(self) -> list[ReviewRun]:
        """Прогоны, созданные проходом: их идентификаторы выдал `new_id`."""
        return [run for run in self.uow.review_runs.runs if run.id.int >= 1000]

    @property
    def conclusions(self) -> list[MergeGateCheck]:
        return [check for _, check in self.vcs.checks]

    @property
    def metadata_calls(self) -> list[int]:
        return [call[2] for call in self.vcs.calls if call[0] == "metadata"]


def test_a_swept_run_is_restarted_on_the_same_head() -> None:
    case = _Restart()

    assert case.sweep() == 1

    assert case.status(FIRST) is ReviewRunStatus.FAILED
    (restarted,) = case.restarts()
    assert (restarted.status, restarted.trigger) == (ReviewRunStatus.QUEUED, TriggerSource.WEBHOOK)
    assert (restarted.merge_request_id, restarted.head_sha) == (UUID(int=99), "sha1")
    assert restarted.created_at == NOW
    (job,) = case.queue.jobs
    assert job == ReviewJob(
        id=job.id,
        review_run_id=restarted.id,
        event_type="pull_request",
        action="restart",
        installation_id=77,
        repository_provider_id=case.repository.provider_id,
        repository_full_name=case.repository.full_name,
        pull_request_number=7,
        head_sha="sha1",
        base_sha=case.vcs.meta.base_sha,
    )
    # Сначала `failure` выметенного, потом метаданные и `in_progress` перезапуска.
    assert [call[0] for call in case.vcs.calls] == ["check", "metadata", "check"]
    assert case.conclusions == [FAILED_CHECK, IN_PROGRESS_CHECK]
    assert case.installations.calls == ["repository_installation_id"]
    assert case.outcome.statuses == ["failed"]


def test_a_swept_manual_run_ignores_pause_and_branch_filter() -> None:
    paused = replace(a_repository(), auto_review_enabled=False, branch_filter=("release/*",))
    case = _Restart(trigger=TriggerSource.MANUAL, repository=paused)

    assert case.sweep() == 1

    (restarted,) = case.restarts()
    assert restarted.trigger is TriggerSource.MANUAL
    assert [job.action for job in case.queue.jobs] == ["restart"]


def test_a_run_swept_from_the_queue_is_restarted() -> None:
    case = _Restart()
    # `_run(1)` — тот же id, что у `FIRST`: прогон ждёт в очереди вместо анализа.
    case.add(ReviewRunStatus.QUEUED, timedelta(hours=7))

    assert case.sweep() == 1

    assert len(case.queue.jobs) == 1


def _with_repository(**fields: object) -> _Restart:
    return _Restart(repository=replace(a_repository(), **fields))  # type: ignore[arg-type]


def _with_metadata(**fields: object) -> _Restart:
    case = _Restart()
    case.vcs.meta = replace(case.vcs.meta, **fields)  # type: ignore[arg-type]
    return case


def _with_another_run(status: ReviewRunStatus, idle: timedelta) -> _Restart:
    case = _Restart()
    case.add(status, idle, id=SECOND)
    return case


def _not_installed() -> _Restart:
    case = _Restart()
    case.installations = FakeInstallationCatalog(not_installed={case.repository.full_name})
    return case


@pytest.mark.parametrize(
    ("build", "asks_github"),
    [
        pytest.param(lambda: _with_repository(connected_at=None), False, id="disconnected"),
        pytest.param(lambda: _with_repository(provider_id="demo-1"), False, id="demo"),
        pytest.param(_not_installed, False, id="not-installed"),
        pytest.param(lambda: _with_repository(auto_review_enabled=False), False, id="auto-review-off"),
        pytest.param(lambda: _with_repository(branch_filter=("main",)), True, id="branch-filtered"),
        pytest.param(
            lambda: _with_another_run(ReviewRunStatus.QUEUED, timedelta(minutes=1)), False, id="superseded"
        ),
        pytest.param(
            lambda: _with_another_run(ReviewRunStatus.FAILED, timedelta(hours=2)), True, id="failed-before"
        ),
        pytest.param(lambda: _with_metadata(state=MergeRequestState.CLOSED), True, id="closed"),
        pytest.param(lambda: _with_metadata(state=MergeRequestState.MERGED), True, id="merged"),
        pytest.param(lambda: _with_metadata(head_sha="sha2"), True, id="head-moved"),
        pytest.param(
            lambda: _with_metadata(from_fork=True, author_association="NONE"), True, id="untrusted"
        ),
    ],
)
def test_a_swept_run_is_not_restarted_when_the_review_is_not_needed(
    build: Callable[[], _Restart], asks_github: bool
) -> None:
    """Условия из базы проверяются до запроса метаданных у GitHub, кроме предела попыток у прогона
    по вебхуку: и без попытки PR вне фильтра ждёт check паузы."""
    case = build()

    assert case.sweep() == 1

    assert case.status(FIRST) is ReviewRunStatus.FAILED
    assert case.restarts() == []
    assert case.queue.jobs == []
    assert case.metadata_calls == ([7] if asks_github else [])


def _retargeted_out_of_the_filter(**fields: object) -> _Restart:
    """PR увели из `develop` в `main`, а `edited` ещё не обработан: в записи PR прежняя ветка."""
    case = _Restart(repository=replace(a_repository(), branch_filter=("develop",)), **fields)  # type: ignore[arg-type]
    case.vcs.meta = replace(case.vcs.meta, target_branch="main")
    return case


def _stored_branch(case: _Restart) -> str:
    merge_request = case.uow.merge_requests.get(UUID(int=99))
    assert merge_request is not None
    return merge_request.target_branch


def test_a_pull_request_retargeted_out_of_the_filter_gets_the_pause_check() -> None:
    """Gate по прежней ветке — `failure`: без свежей ветки PR остался бы заблокирован."""
    case = _retargeted_out_of_the_filter()

    assert case.sweep() == 1

    assert case.restarts() == []
    assert case.queue.jobs == []
    assert _stored_branch(case) == "main"
    assert case.conclusions == [FAILED_CHECK, BRANCH_FILTERED_CHECK]


def test_a_retargeted_pull_request_gets_the_pause_check_after_the_attempt_is_spent() -> None:
    """Попытка на head израсходована: перезапуска не было бы и в фильтре, а пауза нужна."""
    case = _retargeted_out_of_the_filter()
    case.add(ReviewRunStatus.FAILED, timedelta(hours=2), id=SECOND)

    assert case.sweep() == 1

    assert case.restarts() == []
    assert case.queue.jobs == []
    assert _stored_branch(case) == "main"
    assert case.conclusions == [FAILED_CHECK, BRANCH_FILTERED_CHECK]


def test_a_second_failure_inside_the_filter_keeps_the_head_blocked() -> None:
    case = _with_another_run(ReviewRunStatus.FAILED, timedelta(hours=2))

    assert case.sweep() == 1

    assert case.restarts() == []
    assert case.conclusions == [FAILED_CHECK]


def test_a_manual_run_with_the_attempt_spent_does_not_ask_github() -> None:
    case = _Restart(trigger=TriggerSource.MANUAL)
    case.add(ReviewRunStatus.FAILED, timedelta(hours=2), id=SECOND, trigger=TriggerSource.MANUAL)

    assert case.sweep() == 1

    assert case.restarts() == []
    assert case.metadata_calls == []


def test_a_stored_branch_outside_the_filter_sets_the_pause_check_once() -> None:
    case = _with_repository(branch_filter=("main",))

    assert case.sweep() == 1

    assert case.conclusions == [BRANCH_FILTERED_CHECK]


def test_a_manual_run_started_meanwhile_keeps_the_head_of_a_retargeted_pull_request() -> None:
    """Пока GitHub отдавал метаданные, PR запустили вручную: за head отвечает тот прогон."""
    vcs = _RacingVcs()
    case = _retargeted_out_of_the_filter(vcs=vcs)

    def someone_starts() -> None:
        case.add(ReviewRunStatus.QUEUED, timedelta(0), id=UUID(int=3), trigger=TriggerSource.MANUAL)

    vcs.during_metadata = someone_starts

    assert case.sweep() == 1

    assert case.restarts() == []
    assert _stored_branch(case) == "develop"
    assert case.conclusions == [FAILED_CHECK]


def test_github_down_on_the_pause_check_stops_github_for_the_rest_of_the_pass() -> None:
    case = _retargeted_out_of_the_filter(runs=2)

    def github_goes_down() -> None:
        case.vcs.check_error = VcsTransientError("вторичный лимит")

    case.vcs.during_first_check = github_goes_down

    assert case.sweep() == 2

    assert [case.status(FIRST), case.status(SECOND)] == [ReviewRunStatus.FAILED] * 2
    assert case.metadata_calls == [7]
    assert case.installations.calls == ["repository_installation_id"]


def test_a_run_another_sweep_has_failed_is_not_restarted(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _Restart()

    def lost(run: ReviewRun, previous: ReviewRun | None = None) -> None:
        raise RunStateConflict("прогон закрыла другая очистка")

    monkeypatch.setattr(case.uow.review_runs, "update", lost)

    assert case.sweep() == 0

    assert case.vcs.calls == []
    assert case.queue.jobs == []


def _logged_runs(caplog: pytest.LogCaptureFixture) -> list[str | None]:
    return [
        getattr(record, "review_run_id", None)
        for record in caplog.records
        if record.name == "app.application.use_cases.restart_swept_run" and record.levelno >= logging.WARNING
    ]


def test_github_down_on_metadata_stops_github_for_the_rest_of_the_pass(
    caplog: pytest.LogCaptureFixture,
) -> None:
    case = _Restart(runs=2, vcs=FakeVcs(metadata_errors={7: VcsTransientError("лимит GitHub")}))

    assert case.sweep() == 2

    assert [case.status(FIRST), case.status(SECOND)] == [ReviewRunStatus.FAILED] * 2
    assert case.restarts() == []
    assert case.conclusions == [FAILED_CHECK]
    assert case.installations.calls == ["repository_installation_id"]
    assert _logged_runs(caplog) == [str(FIRST)]


def test_github_down_on_the_gate_leaves_the_pass_without_restarts() -> None:
    case = _Restart(runs=2, vcs=FakeVcs(check_error=VcsTransientError("вторичный лимит")))

    assert case.sweep() == 2

    assert case.restarts() == []
    assert case.metadata_calls == []
    assert case.installations.calls == ["repository_installation_id"]


def test_github_down_on_the_head_lock_stops_github_for_the_rest_of_the_pass(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`failure` очистки GitHub принял, а на `in_progress` перезапуска временно отказал."""
    case = _Restart(runs=2)

    def github_goes_down() -> None:
        case.vcs.check_error = VcsTransientError("вторичный лимит")

    case.vcs.during_first_check = github_goes_down

    assert case.sweep() == 2

    (restarted,) = case.restarts()
    assert restarted.status is ReviewRunStatus.FAILED
    assert case.queue.jobs == []
    assert case.metadata_calls == [7]
    assert case.installations.calls == ["repository_installation_id"]
    assert case.outcome.statuses == ["failed"] * 3
    assert _logged_runs(caplog) == [str(FIRST)]


def test_a_refused_head_lock_does_not_stop_the_pass(caplog: pytest.LogCaptureFixture) -> None:
    """Стойкий отказ (403 без права на checks) — дело одного репозитория: прогон другого
    получает gate и перезапуск."""
    case = _Restart(runs=2)
    other = replace(case.repository, id=UUID(int=8), provider_id="other", full_name="acme/other")
    case.uow.repositories.add(other)
    second = case.uow.merge_requests.get(UUID(int=98))
    assert second is not None
    case.uow.merge_requests.update(replace(second, repository_id=other.id))
    case.vcs.check_errors[case.repository.full_name] = VcsError("403")

    assert case.sweep() == 2

    refused, restarted = case.restarts()
    assert (refused.merge_request_id, refused.status) == (UUID(int=99), ReviewRunStatus.FAILED)
    assert (restarted.merge_request_id, restarted.status) == (UUID(int=98), ReviewRunStatus.QUEUED)
    assert [(job.repository_full_name, job.review_run_id) for job in case.queue.jobs] == [
        (other.full_name, restarted.id)
    ]
    assert case.conclusions == [FAILED_CHECK, IN_PROGRESS_CHECK]
    assert _logged_runs(caplog) == [str(FIRST)]


def test_a_refused_gate_does_not_cancel_the_restart() -> None:
    """Gate — best-effort: отказ GitHub, который не временный, перезапуск не отменяет."""
    case = _Restart(trigger=TriggerSource.MANUAL, vcs=FakeVcs(check_error=VcsError("422")))

    assert case.sweep() == 1

    assert len(case.restarts()) == 1
    assert len(case.queue.jobs) == 1


def test_a_broken_queue_stops_restarts_but_not_gates(caplog: pytest.LogCaptureFixture) -> None:
    case = _Restart(runs=2, queue=_BrokenQueue())

    assert case.sweep() == 2

    (restarted,) = case.restarts()
    assert restarted.status is ReviewRunStatus.FAILED
    assert restarted.failure_reason is not None and "брокер недоступен" in restarted.failure_reason
    assert len(case.queue.jobs) == 1
    assert case.metadata_calls == [7]
    # Первый прогон: gate, блокировка перезапуска и `failure` после сбоя очереди; второй — только gate.
    assert case.conclusions == [FAILED_CHECK, IN_PROGRESS_CHECK, FAILED_CHECK, FAILED_CHECK]
    assert _logged_runs(caplog) == [str(FIRST)]


@pytest.mark.parametrize("race", ["duplicate", "conflict"])
def test_a_run_started_by_someone_else_is_a_no_op(
    race: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Пока GitHub отдавал метаданные, вебхук или ручной запуск создал свой прогон."""
    vcs = _RacingVcs()
    case = _Restart(runs=2, vcs=vcs)
    winner_id = UUID(int=3)

    def someone_starts() -> None:
        case.add(ReviewRunStatus.QUEUED, timedelta(0), id=winner_id, trigger=TriggerSource.MANUAL)
        if race == "conflict":
            # Победителя видно только после отказа индекса: чтение дубля его не застало.
            original = case.uow.review_runs.find_latest

            def before_the_winner(merge_request_id: UUID, head_sha: str) -> ReviewRun | None:
                found = original(merge_request_id, head_sha)
                hidden = found is not None and found.id == winner_id
                return case.uow.review_runs.get(FIRST) if hidden else found

            monkeypatch.setattr(case.uow.review_runs, "find_latest", before_the_winner)
            case.uow.commit_errors.append(ActiveRunConflict("проигравший гонку"))

    vcs.during_metadata = someone_starts

    assert case.sweep() == 2

    assert case.status(winner_id) is ReviewRunStatus.QUEUED
    assert [run.merge_request_id for run in case.restarts()] == [UUID(int=98)]
    assert [job.pull_request_number for job in case.queue.jobs] == [8]
    assert _logged_runs(caplog) == []


@pytest.mark.parametrize("error", [VcsNotFoundError("PR не найден"), RuntimeError("ошибка в коде")])
def test_any_other_failure_is_logged_and_the_next_run_is_restarted(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    case = _Restart(runs=2, vcs=FakeVcs(metadata_errors={7: error}))  # type: ignore[dict-item]

    assert case.sweep() == 2

    assert case.status(FIRST) is ReviewRunStatus.FAILED
    assert [run.merge_request_id for run in case.restarts()] == [UUID(int=98)]
    assert [job.pull_request_number for job in case.queue.jobs] == [8]
    assert _logged_runs(caplog) == [str(FIRST)]

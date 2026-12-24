"""Прогоны и журнал проверенных hunk'ов (change `incremental-review`): конвейер целиком.

Каждый сценарий идёт дважды - на PostgreSQL и на `FakeUnitOfWork`: настоящий `run_review`,
фейковые VCS и модель.
"""

import datetime as dt
import hashlib
import threading
from collections.abc import Sequence
from dataclasses import replace
from itertools import count
from typing import Any
from uuid import UUID

import pytest
from pydantic import BaseModel

from app.application import review_pipeline
from app.application.context_assembly import ContextLimits
from app.application.llm_review import LlmLimits
from app.application.merge_gate_publish import build_merge_gate_check
from app.application.ports.llm_gateway import LlmRequest, LlmResponse
from app.application.ports.unit_of_work import UnitOfWork
from app.application.ports.vcs_review import (
    PullRequestReviewPublication,
    ReviewThreadState,
)
from app.application.review_journal import RunJournal, complete_run
from app.application.review_pipeline import run_review
from app.domain.entities import (
    MergeRequest,
    Repository,
    ReviewedHunk,
    ReviewJob,
    ReviewRun,
    ReviewRunStep,
)
from app.domain.enums import (
    CommitComparison,
    FindingSeverity,
    MergeRequestState,
    Provider,
    RecheckReason,
    ReviewRunStage,
    ReviewRunStatus,
    ReviewRunStepStatus,
    TriggerSource,
)
from app.domain.ids import new_id
from app.domain.llm_errors import LlmTimeoutError
from app.domain.llm_usage import NO_USAGE
from app.domain.prompt import PromptTexts
from app.domain.review_scope import JournalChanges, Scope
from app.domain.vcs_errors import VcsError
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork

from ..conftest import requires_db
from ..fakes import llm_gateway as llm_fakes
from ..fakes.context import FakeCache, FakeExtractor
from ..fakes.llm_gateway import (
    Scripted,
    ScriptedLlmGateway,
    finding_json,
    review_response,
    verification_response,
)
from ..fakes.run_outcome import RecordingRunOutcome
from ..fakes.unit_of_work import FakeUnitOfWork
from ..fakes.vcs_gateway import RecordingVcsGateway

NOW = dt.datetime(2026, 12, 24, 12, 0, tzinfo=dt.UTC)
LIMITS = ContextLimits(32_000, 4_000, 32_768, 60, 20, 262_144, 1_000, diff_max_bytes=5_242_880, diff_file_max_bytes=262_144)
LLM_LIMITS = LlmLimits(window_tokens=65_536, max_output_tokens=4_096)
TEXTS = PromptTexts(review_system="ревью", verifier_system="верификация")
BASE = "b" * 40
RULES = ".review/rules.md"
_OWNER_RULES = "## Api\n\n- pattern: **\n\n" + "".join(f"{n}. {'проверка ' * 20}\n" for n in range(1, 10))

_SQL = pytest.param("sql", marks=[pytest.mark.integration, requires_db])

AUTHORIZE = "@@ -1,2 +1,3 @@\n def delete(u):\n+    authorize(u)\n     drop(u)"
ROUTE = "@@ -20,2 +21,3 @@\n app = App()\n+app.route('/x', delete)\n run()"


def _file(path: str, *hunks: str) -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n" + "".join(f"{h}\n" for h in hunks)


def _one(path: str, marker: str = "y") -> str:
    return _file(path, f"@@ -1,2 +1,3 @@\n x = 1\n+{marker} = 2\n z = 3")


TWO_FILES = _one("a.py") + _one("b.py")


class _Vcs(RecordingVcsGateway):
    """Id комментариев уникальны по прогону, как у хостинга."""

    def publish_pull_request_review(self, *args: Any, review_run_id: UUID) -> PullRequestReviewPublication:
        published = super().publish_pull_request_review(*args, review_run_id=review_run_id)
        return PullRequestReviewPublication(
            summary_provider_comment_id=f"summary-{review_run_id}",
            inline_comments=tuple(
                replace(c, provider_comment_id=f"{review_run_id}-{c.file_path}-{c.line}")
                for c in published.inline_comments
                if c is not None
            ),
        )


class _Model(ScriptedLlmGateway):
    """Пока модель думает над первым запросом, происходит `meanwhile`."""

    meanwhile: Any = None

    def complete[T: BaseModel](self, request: LlmRequest[T]) -> LlmResponse[T]:
        if self.meanwhile is not None:
            meanwhile, self.meanwhile = self.meanwhile, None
            meanwhile()
        return super().complete(request)


def _answers(*findings: dict[str, object], verdicts: Sequence[str] | None = None) -> _Model:
    script: list[Scripted | LlmResponse[Any] | Exception] = [review_response(*findings)]
    verdicts = ["keep"] * len(findings) if verdicts is None else verdicts
    if verdicts:
        script.append(verification_response(*((f"F{n}", v) for n, v in enumerate(verdicts, start=1))))
    return _Model(script)


class _Pr:
    """Один PR: каждый прогон - новый head."""

    def __init__(self, uow: UnitOfWork) -> None:
        self.uow = uow
        self.ticks = count()
        self.heads = count(1)
        self.repository = Repository(
            id=new_id(), provider=Provider.GITHUB, provider_id="1", full_name="acme/api", default_branch="main",
            auto_review_enabled=True, created_at=NOW, updated_at=NOW, connected_at=NOW,
        )
        self.merge_request = MergeRequest(
            new_id(), self.repository.id, 7, "t", "", "a", "feat", "main", "0" * 40,
            MergeRequestState.OPEN, NOW, NOW,
        )
        with uow:
            uow.repositories.add(self.repository)
            uow.merge_requests.add(self.merge_request)
            uow.commit()
        self.vcs = _Vcs()

    def now(self) -> dt.datetime:
        return NOW + dt.timedelta(seconds=next(self.ticks))

    def queue(self, *, trigger: TriggerSource = TriggerSource.WEBHOOK) -> ReviewJob:
        head = f"{next(self.heads):040d}"
        created = self.now()
        run = ReviewRun(
            id=new_id(), merge_request_id=self.merge_request.id, head_sha=head, status=ReviewRunStatus.QUEUED,
            trigger=trigger, last_progress_at=created, created_at=created, updated_at=created, base_sha=BASE,
        )
        with self.uow:
            self.uow.review_runs.add(run)
            self.uow.commit()
        return ReviewJob(
            id=new_id(), review_run_id=run.id, event_type="pull_request", action="synchronize", installation_id=1,
            repository_provider_id="1", repository_full_name="acme/api", pull_request_number=7,
            head_sha=head, base_sha=BASE,
        )

    def work(self, job: ReviewJob, diff: str, model: ScriptedLlmGateway, **overrides: Any) -> ReviewRun:
        self.vcs.diff, self.vcs.pr_head = diff, job.head_sha
        kwargs: dict[str, Any] = {
            "uow": self.uow, "llm_gateway": model, "vcs_gateway": self.vcs, "definition_extractor": FakeExtractor(),
            "cache_store": FakeCache(), "context_limits": LIMITS, "llm_limits": LLM_LIMITS, "prompt_texts": TEXTS,
            "now": self.now, "monotonic": lambda: float(next(self.ticks)), "new_id": new_id,
            "incremental_review_enabled": True, "model_chain": ("stub",),
        }
        run_review(job, **(kwargs | overrides))
        return self.run(job)

    def review(self, diff: str, *findings: dict[str, object], **overrides: Any) -> ReviewRun:
        return self.work(self.queue(), diff, _answers(*findings), **overrides)

    def run(self, job: ReviewJob) -> ReviewRun:
        with self.uow:
            run = self.uow.review_runs.get(job.review_run_id)
        assert run is not None
        return run

    def shown(self, run: ReviewRun) -> list[tuple[str, str]]:
        """Пути и тексты hunk'ов, ушедших модели этим прогоном."""
        with self.uow:
            [payload] = self.uow.context_payloads.list_for_run(run.id)
        assert payload.body is not None
        return [(item["path"], item["hunk"]) for item in payload.body["diff"]]

    def paths(self, run: ReviewRun) -> list[str]:
        return [path for path, _ in self.shown(run)]

    def journal(self) -> list[ReviewedHunk]:
        with self.uow:
            # Дайджест конфигурации сценарий не знает - берёт все, что записали прогоны.
            digests = dict.fromkeys(e.config_digest for e in self._all())
            return [e for d in digests for e in self.uow.reviewed_hunks.list_for_config(self.merge_request.id, d)]

    def _all(self) -> list[ReviewedHunk]:
        if isinstance(self.uow, FakeUnitOfWork):
            return list(self.uow.reviewed_hunks.snapshot().values())
        from sqlalchemy import select

        from app.infrastructure.db import mappers
        from app.infrastructure.db.models import ReviewedHunkRow

        session = self.uow.reviewed_hunks._session  # type: ignore[attr-defined]
        return [mappers.reviewed_hunk_to_domain(row) for row in session.scalars(select(ReviewedHunkRow))]

    def reasons(self) -> list[tuple[str, RecheckReason | None]]:
        return sorted(((e.path, e.recheck_reason) for e in self.journal()), key=str)


@pytest.fixture(params=["fake", _SQL])
def pr(request: pytest.FixtureRequest) -> _Pr:
    if request.param == "fake":
        return _Pr(FakeUnitOfWork())
    return _Pr(SqlAlchemyUnitOfWork(request.getfixturevalue("clean_db")))


def test_a_completed_run_records_the_shown_hunks(pr: _Pr) -> None:
    run = pr.review(TWO_FILES)

    assert run.status is ReviewRunStatus.COMPLETED
    assert pr.reasons() == [("a.py", None), ("b.py", None)]
    assert {e.review_run_id for e in pr.journal()} == {run.id}


def test_the_next_push_sends_only_the_changed_file(pr: _Pr) -> None:
    pr.review(TWO_FILES)

    run = pr.review(_one("a.py") + _one("b.py", "changed"))

    assert pr.paths(run) == ["b.py"]
    assert "Проверены раньше" in pr.vcs.publications[-1][0]


def test_without_the_flag_the_journal_is_not_touched(pr: _Pr) -> None:
    pr.review(TWO_FILES, incremental_review_enabled=False)
    run = pr.review(TWO_FILES, incremental_review_enabled=False)

    assert pr.journal() == []
    assert pr.paths(run) == ["a.py", "b.py"]


@pytest.mark.parametrize("change", [{"model_chain": ("other",)}, {"prompt_texts": PromptTexts("новое", "верификация")}])
def test_a_new_configuration_reviews_everything_again(pr: _Pr, change: dict[str, Any]) -> None:
    pr.review(TWO_FILES)

    run = pr.review(TWO_FILES, **change)

    assert pr.paths(run) == ["a.py", "b.py"]


def test_a_failed_run_leaves_the_journal_as_it_was(pr: _Pr) -> None:
    pr.review(TWO_FILES)
    before = pr.journal()
    job = pr.queue()

    with pytest.raises(LlmTimeoutError):
        pr.work(job, _one("c.py"), ScriptedLlmGateway([LlmTimeoutError("молчит")]))

    assert pr.run(job).status is ReviewRunStatus.FAILED
    assert pr.journal() == before


def test_a_cancelled_run_leaves_the_journal_as_it_was(pr: _Pr) -> None:
    pr.review(TWO_FILES)
    before = pr.journal()
    job, model = pr.queue(), _answers()

    def cancel() -> None:
        with pr.uow:
            run = pr.uow.review_runs.get(job.review_run_id)
            assert run is not None
            pr.uow.review_runs.update(replace(run, status=ReviewRunStatus.CANCELLED))
            pr.uow.commit()

    model.meanwhile = cancel

    assert pr.work(job, _one("c.py"), model).status is ReviewRunStatus.CANCELLED
    assert pr.journal() == before


def test_a_failed_journal_write_fails_the_run_and_writes_nothing(pr: _Pr, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ревью уже опубликовано: прогон `failed` на `publishing`, журнал прежний - следующий
    прогон проверит эти hunk'и снова."""
    pr.review(TWO_FILES)
    before = pr.journal()

    def broken(*_: Any) -> None:
        raise RuntimeError("база не приняла журнал")

    with pr.uow:
        repository_type = type(pr.uow.reviewed_hunks)
    monkeypatch.setattr(repository_type, "upsert_many", broken)
    job = pr.queue()

    with pytest.raises(RuntimeError):
        pr.work(job, _one("c.py"), _answers())

    run = pr.run(job)
    assert (run.status, run.failed_stage) == (ReviewRunStatus.FAILED, ReviewRunStatus.PUBLISHING)
    assert len(pr.vcs.publications) == 2
    assert pr.journal() == before


def test_a_rejected_candidate_marks_only_its_file(pr: _Pr) -> None:
    pr.review(TWO_FILES, finding_json("a.py", 99, "мимо диффа"))

    assert pr.reasons() == [("a.py", RecheckReason.REJECTED), ("b.py", None)]


def test_a_candidate_outside_the_diff_marks_nothing(pr: _Pr) -> None:
    run = pr.work(pr.queue(), TWO_FILES, _answers(finding_json("zzz.py", 2, "чужой файл"), verdicts=[]))

    assert run.rejected_findings == 1
    assert pr.reasons() == [("a.py", None), ("b.py", None)]


def test_a_finding_dropped_by_the_verifier_marks_nothing(pr: _Pr) -> None:
    pr.work(pr.queue(), TWO_FILES, _answers(finding_json("a.py", 2, "показалось"), verdicts=["drop"]))

    assert pr.reasons() == [("a.py", None), ("b.py", None)]


def test_a_finding_keeps_its_hunk_in_scope(pr: _Pr) -> None:
    pr.review(TWO_FILES, finding_json("a.py", 2, "дыра"))

    run = pr.review(TWO_FILES)

    assert pr.paths(run) == ["a.py"]
    assert pr.reasons() == [("a.py", None), ("b.py", None)]


@pytest.mark.parametrize(
    ("severity", "reason"), [("high", None), ("critical", RecheckReason.FINDING)]
)
def test_a_finding_on_a_thread_closed_by_a_human(pr: _Pr, severity: str, reason: RecheckReason | None) -> None:
    finding = finding_json("a.py", 2, "дыра", severity=severity)
    first = pr.review(_one("a.py"), finding)
    pr.vcs.thread_states[f"{first.id}-a.py-2"] = ReviewThreadState(resolved=True, line=2)

    job = pr.queue()
    pr.work(job, _one("a.py"), _answers(finding), prompt_texts=PromptTexts("новое", "верификация"))

    assert [e.recheck_reason for e in pr.journal() if e.review_run_id == job.review_run_id] == [reason]


def test_a_finding_on_an_open_thread_still_marks_the_hunk(pr: _Pr) -> None:
    finding = finding_json("a.py", 2, "дыра", severity="high")
    first = pr.review(_one("a.py"), finding)
    pr.vcs.thread_states[f"{first.id}-a.py-2"] = ReviewThreadState(resolved=False, line=2)

    job = pr.queue()
    pr.work(job, _one("a.py"), _answers(finding), prompt_texts=PromptTexts("новое", "верификация"))

    assert [e.recheck_reason for e in pr.journal() if e.review_run_id == job.review_run_id] == [RecheckReason.FINDING]


def test_unread_rules_keep_the_shown_hunks_for_recheck(pr: _Pr) -> None:
    class BrokenRules(_Vcs):
        def fetch_file(self, repo_full_name: str, path: str, sha: str, installation_id: int, *, max_bytes: int) -> str | None:
            if path == RULES:
                raise VcsError("нет связи")
            return super().fetch_file(repo_full_name, path, sha, installation_id, max_bytes=max_bytes)

    pr.vcs = BrokenRules()
    pr.review(TWO_FILES)

    assert pr.reasons() == [("a.py", RecheckReason.RULES_UNAVAILABLE), ("b.py", RecheckReason.RULES_UNAVAILABLE)]


def _big(path: str) -> str:
    return _file(path, "@@ -1 +1,2 @@\n x = 1\n+" + "y" * 1_500)


# Бюджета хватает на один из двух больших hunk'ов.
ONE_HUNK_LIMITS = replace(LIMITS, max_tokens=700)


def test_a_manual_run_of_a_big_pr_keeps_the_records_of_omitted_hunks(pr: _Pr) -> None:
    diff = _big("a.py") + _big("b.py")
    pr.review(diff, context_limits=ONE_HUNK_LIMITS)
    pr.review(diff, context_limits=ONE_HUNK_LIMITS)
    assert pr.reasons() == [("a.py", None), ("b.py", None)]

    manual = pr.work(
        pr.queue(trigger=TriggerSource.MANUAL), diff, _answers(), context_limits=ONE_HUNK_LIMITS
    )

    assert pr.paths(manual) == ["a.py"]
    assert pr.reasons() == [("a.py", None), ("b.py", None)]
    assert [e.review_run_id == manual.id for e in sorted(pr.journal(), key=lambda e: e.path)] == [True, False]


def test_a_manual_run_on_a_covered_head_calls_the_model(pr: _Pr) -> None:
    pr.review(TWO_FILES)

    run = pr.work(pr.queue(trigger=TriggerSource.MANUAL), TWO_FILES, _answers())

    assert pr.paths(run) == ["a.py", "b.py"]
    assert {e.review_run_id for e in pr.journal()} == {run.id}


def test_an_omitted_hunk_stays_in_scope_after_code_is_removed(pr: _Pr) -> None:
    """Коммит убрал `authorize`, а hunk роута в пакет не вошёл: чистой записи у него не остаётся."""
    big_route = ROUTE.replace("'/x'", "'/" + "x" * 1_500 + "'")
    pr.review(_file("a.py", AUTHORIZE, big_route))
    assert len(pr.journal()) == 2

    removed = _file("a.py", big_route)
    pr.review(_big("0.py") + removed, context_limits=ONE_HUNK_LIMITS)
    assert [e.path for e in pr.journal()] == ["0.py"]

    run = pr.review(_big("0.py") + removed)

    assert pr.paths(run) == ["a.py"]


def test_a_reverted_and_restored_hunk_is_reviewed_again(pr: _Pr) -> None:
    pr.review(_file("a.py", AUTHORIZE))
    pr.review(_one("b.py"))

    run = pr.review(_file("a.py", AUTHORIZE))

    assert pr.paths(run) == ["a.py"]


# --- пустая область -------------------------------------------------------------------------


def test_an_empty_scope_completes_without_the_model(pr: _Pr) -> None:
    pr.review(TWO_FILES)
    published = len(pr.vcs.publications)

    # Баланс пуст и плательщика нет: бесплатному прогону это не мешает.
    run = pr.work(pr.queue(), TWO_FILES, ScriptedLlmGateway([]), billing_enabled=True)

    assert (run.status, run.tokens_used, run.usage, run.coverage_reason, run.model) == (
        ReviewRunStatus.COMPLETED, 0, NO_USAGE, None, None,
    )
    assert run.duration_seconds is not None and run.estimated_cost_eur is None
    assert len(pr.vcs.publications) == published
    with pr.uow:
        steps = pr.uow.review_run_steps.list_for_run(run.id)
    assert [(s.stage, s.status.value) for s in steps] == [
        (ReviewRunStage.FETCHING_DIFF, "completed"),
        (ReviewRunStage.BUILDING_CONTEXT, "completed"),
    ]
    assert pr.vcs.checks[-1] == build_merge_gate_check((), FindingSeverity.CRITICAL)


def test_an_empty_scope_gate_counts_open_threads_synced_with_the_host(pr: _Pr) -> None:
    first = pr.review(TWO_FILES, finding_json("a.py", 2, "дыра", severity="critical"))
    pr.review(TWO_FILES)
    root = f"{first.id}-a.py-2"
    diff = _one("b.py")

    pr.vcs.thread_states[root] = ReviewThreadState(resolved=False, line=None)
    pr.work(pr.queue(), diff, ScriptedLlmGateway([]))
    assert pr.vcs.checks[-1].conclusion == "failure"

    pr.vcs.thread_states[root] = ReviewThreadState(resolved=True, line=None)
    pr.work(pr.queue(), diff, ScriptedLlmGateway([]))
    assert pr.vcs.checks[-1].conclusion == "success"


def test_a_diff_of_a_lock_file_only_drops_the_journal(pr: _Pr) -> None:
    pr.review(TWO_FILES)

    run = pr.work(pr.queue(), _one("uv.lock"), ScriptedLlmGateway([]))

    assert run.status is ReviewRunStatus.COMPLETED
    assert pr.journal() == []


def test_a_failed_gate_of_an_empty_scope_does_not_fail_the_run(pr: _Pr) -> None:
    pr.review(TWO_FILES)
    pr.vcs.check_error = VcsError("check run не принят")

    run = pr.work(pr.queue(), TWO_FILES, ScriptedLlmGateway([]))

    assert run.status is ReviewRunStatus.COMPLETED


class _PushDuringDiff(_Vcs):
    """Пока прогон `job` читает дифф, PR начинает отдавать другой head."""

    def __init__(self, job: ReviewJob, relation: CommitComparison) -> None:
        super().__init__()
        self.job, self.relation = job, relation

    def fetch_diff(self, *args: Any, **kwargs: Any) -> str:
        self.pr_head = "f" * 40
        self.comparisons = {("f" * 40, self.job.head_sha): self.relation}
        return super().fetch_diff(*args, **kwargs)


def test_a_superseded_run_with_an_empty_scope_is_cancelled(pr: _Pr) -> None:
    pr.review(TWO_FILES)
    before = pr.journal()
    job = pr.queue()
    pr.vcs = _PushDuringDiff(job, CommitComparison.BEHIND)

    run = pr.work(job, _one("uv.lock"), ScriptedLlmGateway([]))

    assert run.status is ReviewRunStatus.CANCELLED
    assert pr.journal() == before
    # «Идёт ревью» на head отменённого прогона сменяется итогом.
    assert pr.vcs.checks[-1].conclusion == "failure"
    with pr.uow:
        statuses = [s.status.value for s in pr.uow.review_run_steps.list_for_run(run.id)]
    assert "running" not in statuses


def test_a_lagging_head_after_a_force_push_does_not_cancel_an_empty_scope(pr: _Pr) -> None:
    """Между двумя сверками нет вызова модели: отставшее чтение отдаёт прежний head, и `diverged`
    отменил бы прогон живого head."""
    pr.review(TWO_FILES)
    job = pr.queue()
    pr.vcs = _PushDuringDiff(job, CommitComparison.DIVERGED)

    assert pr.work(job, TWO_FILES, ScriptedLlmGateway([])).status is ReviewRunStatus.COMPLETED


# --- путь без модели и порядок записи -----------------------------------------------------------


def test_a_scope_that_did_not_fit_is_not_an_empty_scope(pr: _Pr) -> None:
    """Ничего не вошло в пакет - не то же, что проверять нечего: прогон идёт к модели."""
    model = _answers()

    run = pr.work(pr.queue(), _big("a.py"), model, context_limits=replace(LIMITS, max_tokens=300))

    assert pr.shown(run) == []
    assert len(model.requests) == 1 and run.model is not None
    assert len(pr.vcs.publications) == 1


def test_an_empty_scope_adopts_the_review_of_a_failed_run(pr: _Pr) -> None:
    pr.review(TWO_FILES)
    orphan = pr.queue()
    with pr.uow:
        stored = pr.uow.review_runs.get(orphan.review_run_id)
        assert stored is not None
        pr.uow.review_runs.update(
            replace(stored, status=ReviewRunStatus.FAILED, failed_stage=ReviewRunStatus.PUBLISHING, last_progress_at=pr.now())
        )
        pr.uow.commit()

    pr.work(pr.queue(), TWO_FILES, ScriptedLlmGateway([]))

    assert pr.vcs.found_review_requests[-1:] == [orphan.review_run_id]


def test_an_empty_scope_counts_its_outcome_and_closes_left_over_steps(pr: _Pr) -> None:
    """Шаг `running` остался от умершей попытки того же прогона."""
    pr.review(TWO_FILES)
    job, outcome = pr.queue(), RecordingRunOutcome()
    with pr.uow:
        pr.uow.review_run_steps.add(
            ReviewRunStep(new_id(), job.review_run_id, ReviewRunStage.ANALYSING, ReviewRunStepStatus.RUNNING, pr.now())
        )
        pr.uow.commit()

    run = pr.work(job, TWO_FILES, ScriptedLlmGateway([]), run_outcome=outcome)

    assert outcome.statuses == ["completed"]
    with pr.uow:
        assert "running" not in [s.status.value for s in pr.uow.review_run_steps.list_for_run(run.id)]


def test_the_publishing_step_fails_with_the_journal_write(pr: _Pr, monkeypatch: pytest.MonkeyPatch) -> None:
    """Шаг закрывается после записи журнала: иначе у `failed` прогона все этапы успешны."""

    def broken(*_: Any) -> None:
        raise RuntimeError("база не приняла журнал")

    with pr.uow:
        repository_type = type(pr.uow.reviewed_hunks)
    monkeypatch.setattr(repository_type, "upsert_many", broken)
    job = pr.queue()

    with pytest.raises(RuntimeError):
        pr.work(job, TWO_FILES, _answers())

    with pr.uow:
        steps = {s.stage: s.status.value for s in pr.uow.review_run_steps.list_for_run(job.review_run_id)}
    assert steps[ReviewRunStage.PUBLISHING] == "failed"


def test_a_reverted_file_keeps_the_entries_of_what_is_left(pr: _Pr) -> None:
    """Сначала удаление записей файла, потом запись показанного: наоборот файл остался бы без записей."""
    pr.review(_file("a.py", AUTHORIZE, ROUTE))

    pr.review(_file("a.py", ROUTE))

    assert pr.reasons() == [("a.py", None)]


# --- что входит в конфигурацию и причины перепроверки --------------------------------------------


def test_new_rules_review_everything_again(pr: _Pr) -> None:
    pr.review(TWO_FILES)
    pr.vcs.files[(RULES, BASE)] = _OWNER_RULES

    assert pr.paths(pr.review(TWO_FILES)) == ["a.py", "b.py"]


def test_a_new_context_schema_reviews_everything_again(pr: _Pr, monkeypatch: pytest.MonkeyPatch) -> None:
    pr.review(TWO_FILES)
    monkeypatch.setattr(review_pipeline, "SCHEMA", "context-next")

    assert pr.paths(pr.review(TWO_FILES)) == ["a.py", "b.py"]


def test_a_rule_that_did_not_fit_keeps_its_files_for_recheck(pr: _Pr) -> None:
    pr.vcs.files[(RULES, BASE)] = _OWNER_RULES

    pr.review(TWO_FILES, context_limits=replace(LIMITS, rules_max_tokens=10))

    assert pr.reasons() == [("a.py", RecheckReason.RULES_BUDGET), ("b.py", RecheckReason.RULES_BUDGET)]


# --- длинные пути ----------------------------------------------------------------------------


@pytest.mark.parametrize("cyrillic", [False, True])
def test_a_path_too_long_for_the_index_is_not_journaled_and_is_reviewed_again(pr: _Pr, cyrillic: bool) -> None:
    """Ключ btree не длиннее 2704 байт: без предела запись журнала падала бы после публикации на
    каждом push. Путь случайный - повторы PostgreSQL сжал бы."""
    long = "src/" + "/".join(hashlib.sha256(str(n).encode()).hexdigest() for n in range(48)) + ".py"
    if cyrillic:
        # Предел ключа - в байтах: символов меньше 2048, а байт больше.
        long = long[:1_800].translate(str.maketrans("0123456789abcdef", "абвгдежзиклмнопр"))
    assert len(long.encode()) > 3_000 and (len(long) < 2_048) is cyrillic
    diff = _one(long) + _one("b.py")

    first = pr.review(diff)

    assert first.status is ReviewRunStatus.COMPLETED
    assert [entry.path for entry in pr.journal()] == ["b.py"]
    assert pr.paths(pr.review(diff)) == [long]


# --- сводка ----------------------------------------------------------------------------------


def test_the_summary_names_open_blocking_threads(pr: _Pr, monkeypatch: pytest.MonkeyPatch) -> None:
    """Находок в новых изменениях нет, а тред открыт: сводка модели, не видящей тред, не идёт в PR."""
    pr.review(TWO_FILES, finding_json("a.py", 2, "дыра", severity="critical"))
    pr.vcs.thread_states = {root: ReviewThreadState(resolved=False, line=None) for root in _roots(pr)}

    texts = ("Критичных проблем не обнаружено.", "Исправление точечное.", "Мерж без доработки.")
    clean = {"problem": texts[0], "positives": [texts[1]], "effort": texts[2]}
    monkeypatch.setattr(llm_fakes, "SUMMARY", clean)
    pr.review(_one("a.py") + _one("b.py", "changed"))

    body = pr.vcs.publications[-1][0]
    assert "остаются незакрытые треды уровня critical и выше: 1" in body
    assert "В новых изменениях замечаний нет." in body
    assert not any(text in body for text in texts)


@pytest.mark.parametrize("open_thread", [True, False])
def test_the_default_summary_does_not_deny_open_threads(pr: _Pr, open_thread: bool) -> None:
    pr.review(TWO_FILES, finding_json("a.py", 2, "дыра", severity="critical"))
    pr.vcs.thread_states = {root: ReviewThreadState(resolved=not open_thread, line=None) for root in _roots(pr)}

    # Единственный кандидат отброшен верификатором: сводку модели заменяет стандартная.
    model = _answers(finding_json("b.py", 2, "показалось"), verdicts=["drop"])
    pr.work(pr.queue(), _one("a.py") + _one("b.py", "changed"), model)

    body = pr.vcs.publications[-1][0]
    assert ("В новых изменениях замечаний нет." in body) is open_thread
    assert ("Критичных проблем в диффе не обнаружено." in body) is not open_thread


@pytest.mark.parametrize(("severity", "kept"), [("critical", True), ("high", False)])
def test_the_model_summary_stays_only_with_new_blocking_findings(
    pr: _Pr, monkeypatch: pytest.MonkeyPatch, severity: str, kept: bool
) -> None:
    """Порог репозитория - `critical`: при новых находках ниже порога «проблем нет» тоже спорит с gate."""
    pr.review(TWO_FILES, finding_json("a.py", 2, "дыра", severity="critical"))
    pr.vcs.thread_states = {root: ReviewThreadState(resolved=False, line=None) for root in _roots(pr)}
    monkeypatch.setattr(llm_fakes, "SUMMARY", {"problem": "СВОДКА МОДЕЛИ", "positives": [], "effort": "час"})

    pr.review(_one("a.py") + _one("b.py", "changed"), finding_json("b.py", 2, "новое", severity=severity))

    assert ("СВОДКА МОДЕЛИ" in pr.vcs.publications[-1][0]) is kept


def _roots(pr: _Pr) -> list[str]:
    with pr.uow:
        return [t.root_provider_comment_id for t in pr.uow.published_comments.list_threads_for_merge_request(pr.merge_request.id)]


# --- два прогона одного PR -------------------------------------------------------------------


def test_a_run_completing_later_keeps_what_the_earlier_one_recorded(pr: _Pr) -> None:
    """Второй прогон начался и завершился, пока первый ждал модель: его причина переживает
    позднюю запись первого."""
    pr.review(TWO_FILES)
    first, model = pr.queue(), _answers()
    diff = _one("a.py") + _one("b.py", "changed")

    def second() -> None:
        pr.work(pr.queue(trigger=TriggerSource.MANUAL), diff, _answers(finding_json("a.py", 2, "дыра")))
        pr.vcs.pr_head = first.head_sha

    model.meanwhile = second

    assert pr.work(first, diff, model).status is ReviewRunStatus.COMPLETED

    assert ("a.py", RecheckReason.FINDING) in pr.reasons()


def _route(name: str) -> str:
    return ROUTE.replace("'/x'", f"'/{name}'")


def _overlap(pr: _Pr, first: ReviewJob, diff: str, meanwhile: Any, **overrides: Any) -> None:
    """Прогон `first` ждёт модель, пока идёт `meanwhile`; сверка head перед этим уже его."""
    model = _answers()

    def other() -> None:
        meanwhile()
        pr.vcs.pr_head = first.head_sha

    model.meanwhile = other
    assert pr.work(first, diff, model, **overrides).status is ReviewRunStatus.COMPLETED


def test_a_later_completion_does_not_record_a_route_without_its_guard(pr: _Pr) -> None:
    """Прогон нового head опирался на запись `authorize`, а прогон прежнего head записал свой
    вариант роута: запись `authorize` снимается, и роут без неё проверенным не считается."""
    pr.review(_file("a.py", AUTHORIZE))
    older, newer = pr.queue(), pr.queue()
    _overlap(
        pr, newer, _file("a.py", AUTHORIZE, _route("two")),
        lambda: pr.work(older, _file("a.py", AUTHORIZE, _route("one")), _answers()),
    )
    model = _answers()

    pr.work(pr.queue(), _file("a.py", _route("two")), model)

    assert model.requests, "охрану убрали, а роут без неё модели не ушёл"


def test_an_older_completion_does_not_restore_a_route_after_its_guard_is_gone(pr: _Pr) -> None:
    """Обратный порядок: прогон нового head снял записи файла, а роут в пакет не вошёл; прогон
    прежнего head, опиравшийся на `authorize`, роут не записывает."""
    big_route = _route("x" * 1_500)
    pr.review(_file("a.py", AUTHORIZE))
    older, newer = pr.queue(), pr.queue()
    removed = _file("a.py", big_route)
    _overlap(
        pr, older, _file("a.py", AUTHORIZE, big_route),
        lambda: pr.work(newer, _big("0.py") + removed, _answers(), context_limits=ONE_HUNK_LIMITS),
    )

    run = pr.review(removed)

    assert pr.paths(run) == ["a.py"]


@pytest.mark.integration
@requires_db
def test_two_completions_of_one_merge_request_write_the_journal_in_turn(clean_db: Any) -> None:
    pr = _Pr(SqlAlchemyUnitOfWork(clean_db))
    runs = [pr.run(pr.queue()) for _ in range(2)]
    for run in runs:
        with pr.uow:
            pr.uow.review_runs.update(replace(run, status=ReviewRunStatus.BUILDING_CONTEXT))
            pr.uow.commit()
    holding, release, finished = threading.Event(), threading.Event(), threading.Event()
    seen: list[Scope] = []

    def entry(run: ReviewRun, path: str) -> ReviewedHunk:
        return ReviewedHunk(new_id(), pr.merge_request.id, path, "h", "c", run.id, None, (0,), NOW, NOW)

    def complete(run: ReviewRun, path: str, *, hold: bool) -> None:
        def changes(scope: Scope) -> JournalChanges:
            seen.append(scope)
            if hold:
                holding.set()
                assert release.wait(10)
            return JournalChanges(frozenset(), frozenset({"a.py", "b.py"}), (entry(run, path),))

        journal = RunJournal(
            scope=Scope((), frozenset(), (), frozenset(), frozenset(), {("a.py", "h"): (0,)}, {}),
            config_digest="c",
            changes=changes,
        )
        current = replace(run, status=ReviewRunStatus.BUILDING_CONTEXT)
        complete_run(SqlAlchemyUnitOfWork(clean_db), current, NOW, journal)
        if not hold:
            finished.set()

    first = threading.Thread(target=complete, args=(runs[0], "a.py"), kwargs={"hold": True})
    second = threading.Thread(target=complete, args=(runs[1], "b.py"), kwargs={"hold": False})
    first.start()
    assert holding.wait(10)
    second.start()
    assert not finished.wait(0.5), "второй прогон не ждёт блокировку запроса на изменение"
    release.set()
    first.join(10)
    second.join(10)

    assert finished.is_set()
    # Второй считал изменения уже по записи первого.
    assert ("a.py", "h") in seen[1].entries
    assert sorted(e.path for e in pr.journal()) == ["a.py", "b.py"]

"""Оркестрация одного прогона ревью — фейковый `UnitOfWork`, без БД и брокера."""

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from typing import Any, NoReturn
from uuid import UUID

import httpx
import pytest
from pydantic import BaseModel, SecretStr

from app.application.circuit_breaker import CircuitBreaker
from app.application.context_assembly import ContextLimits
from app.application.llm_review import LlmLimits
from app.application.merge_gate_publish import (
    AUTO_REVIEW_OFF_CHECK,
    BRANCH_FILTERED_CHECK,
    DISABLED_REVIEW_CHECK,
    build_failed_review_check,
    build_in_progress_check,
    build_unpaid_check,
)
from app.application.ports.llm_gateway import LlmRequest, LlmResponse, LlmTask
from app.application.ports.vcs_review import MergeGateCheck
from app.application.review_pipeline import ReviewDeferred, ReviewNotStarted, run_review
from app.application.stale_sweep import sweep_stale_runs
from app.application.use_cases.build_review_context import REVIEW_DIFF_MAX_LINES
from app.domain.circuit_breaker import BreakerPolicy
from app.domain.entities import (
    BalanceCredit,
    MergeRequest,
    RepositorySettings,
    ReviewJob,
    ReviewRun,
    ReviewRunStep,
    RuleRef,
)
from app.domain.enums import (
    CommitComparison,
    CoverageReason,
    FindingSeverity,
    MergeRequestState,
    ReviewRunStage,
    ReviewRunStatus,
    ReviewRunStepStatus,
    TriggerSource,
    VerificationOutcome,
)
from app.domain.lifecycle import advance
from app.domain.llm_errors import (
    LlmError,
    LlmOutputError,
    LlmRateLimitedError,
    LlmTimeoutError,
    PromptTooLargeError,
)
from app.domain.llm_usage import NO_USAGE, LlmUsage
from app.domain.prompt import PromptTexts
from app.domain.run_steps import start_step
from app.domain.vcs_errors import DiffTooLargeError, VcsError, VcsTransientError
from app.infrastructure.llm.fallback import FallbackLlmGateway
from app.infrastructure.llm.openai_compatible import OpenAiCompatibleGateway
from app.infrastructure.vcs.errors import VcsNotFoundError
from app.infrastructure.vcs.github import GitHubVcsGateway
from app.infrastructure.vcs.github_auth import GitHubAppAuth

from ..fakes.context import FakeCache, FakeExtractor
from ..fakes.github_api import APP_ID, FakeGitHub, NetworkFault, app_private_key
from ..fakes.llm_gateway import (
    Scripted,
    ScriptedLlmGateway,
    finding_json,
    review_response,
    spent,
    verification_response,
)
from ..fakes.run_outcome import RecordingRunOutcome
from ..fakes.unit_of_work import FakeUnitOfWork, add_manual_run_with_critical_thread
from ..fakes.vcs_gateway import RecordingVcsGateway
from ..fakes.webhooks import FakeVcs, a_repository, diff_of_lines

# Дифф фейкового VCS меняет первую строку `app/main.py`.
CHANGED_FILE = "app/main.py"
LIMITS = ContextLimits(32_000, 4_000, 32_768, 60, 20, 262_144, 1_000, diff_max_bytes=5_242_880, diff_file_max_bytes=262_144)
LLM_LIMITS = LlmLimits(window_tokens=65_536, max_output_tokens=4_096)
TEXTS = PromptTexts(review_system="ревью", verifier_system="верификация")

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)

JOB = ReviewJob(
    id=UUID(int=1),
    review_run_id=UUID(int=2),
    event_type="pull_request",
    action="opened",
    installation_id=512804923,
    repository_provider_id="987654",
    repository_full_name="owner/repo",
    pull_request_number=42,
    head_sha="abc123def",
    base_sha="fed654cba",
)


MR_ID = UUID(int=3)


def _seed_run(
    uow: FakeUnitOfWork,
    *,
    status: ReviewRunStatus = ReviewRunStatus.QUEUED,
    trigger: TriggerSource = TriggerSource.WEBHOOK,
    payer: UUID | None = None,
) -> None:
    # Запись репозитория PR: без неё merge gate не прочитает порог.
    uow.repositories.add(replace(a_repository(), id=UUID(int=9), payer_user_id=payer))
    uow.merge_requests.add(
        MergeRequest(
            id=MR_ID,
            repository_id=UUID(int=9),
            number=JOB.pull_request_number,
            title="t",
            description="",
            author="a",
            source_branch="feat",
            target_branch="develop",
            head_sha=JOB.head_sha,
            state=MergeRequestState.OPEN,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    uow.review_runs.add(
        ReviewRun(
            id=JOB.review_run_id,
            merge_request_id=MR_ID,
            head_sha=JOB.head_sha,
            status=status,
            trigger=trigger,
            last_progress_at=NOW,
            created_at=NOW,
            updated_at=NOW,
        )
    )


class _Clock:
    """Часы, идущие на секунду при каждом чтении: переходы различимы по времени."""

    def __init__(self) -> None:
        self.reads = 0

    def now(self) -> datetime:
        self.reads += 1
        return NOW + timedelta(seconds=self.reads)


class _Monotonic:
    """Монотонные часы, идущие на `step` секунд при каждом чтении; показания записываются."""

    def __init__(self, step: float = 0.5) -> None:
        self._step = step
        self.readings: list[float] = []

    def __call__(self) -> float:
        reading = len(self.readings) * self._step
        self.readings.append(reading)
        return reading


def _run(uow: FakeUnitOfWork, gateway: object, **overrides: object) -> None:
    kwargs: dict[str, object] = {
        "uow": uow,
        "llm_gateway": gateway,
        "vcs_gateway": RecordingVcsGateway(),
        "definition_extractor": FakeExtractor(),
        "cache_store": FakeCache(),
        "context_limits": LIMITS,
        "llm_limits": LLM_LIMITS,
        "prompt_texts": TEXTS,
        "now": _Clock().now,
        "monotonic": _Monotonic(),
        "new_id": _new_id(),
    }
    kwargs.update(overrides)
    run_review(JOB, **kwargs)  # type: ignore[arg-type]


def _new_id() -> Callable[[], UUID]:
    counter = count(100)
    return lambda: UUID(int=next(counter))


def test_successful_run_reaches_completed_with_model_and_tokens() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway([review_response(model="stub-llm")])
    monotonic = _Monotonic()

    _run(uow, gateway, monotonic=monotonic)

    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    assert run.status == ReviewRunStatus.COMPLETED
    assert run.model == "stub-llm"
    assert run.tokens_used == 0
    # Первое показание - начало прогона, последнее - его конец.
    assert run.duration_seconds == monotonic.readings[-1] - monotonic.readings[0]
    assert uow.context_payloads.list_for_run(JOB.review_run_id)


def test_a_claimed_run_shows_in_progress_until_its_review_and_links_to_itself() -> None:
    """#295: плашка проходит «Идёт ревью» → итог, обе ведут на этот прогон."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = RecordingVcsGateway()

    _run(uow, ScriptedLlmGateway([review_response()]), vcs_gateway=vcs)

    assert [c.conclusion for c in vcs.checks] == [None, "success"]
    assert vcs.checks[0] == build_in_progress_check()
    assert vcs.check_links == [JOB.review_run_id, JOB.review_run_id]


def test_github_down_at_claim_does_not_stop_the_run(caplog: pytest.LogCaptureFixture) -> None:
    """`in_progress` не дошёл: прогон идёт дальше, сбой - в лог."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = RecordingVcsGateway(check_error=VcsTransientError("GitHub API: HTTP 502"))

    with caplog.at_level(logging.WARNING, logger="app.application.review_pipeline"):
        _run(uow, ScriptedLlmGateway([review_response()]), vcs_gateway=vcs)

    assert _completed(uow).status is ReviewRunStatus.COMPLETED
    assert any("Идёт ревью" in r.getMessage() for r in caplog.records)
    # Захват пробует один раз: повторы поверх повторов адаптера задержали бы старт.
    assert vcs.attempted_checks.count(build_in_progress_check()) == 1


def test_context_is_built_from_the_real_diff() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    _run(uow, ScriptedLlmGateway([review_response()]))

    (payload,) = uow.context_payloads.list_for_run(JOB.review_run_id)
    assert payload.file_paths == (CHANGED_FILE,)
    assert payload.body is not None
    assert payload.body["schema"] == "context-payload/v1"
    assert "+new" in payload.body["diff"][0]["hunk"]


# --- счётчик исходов: терминальный переход, а не обработка сообщения -----------------


def test_a_completed_run_is_counted_once() -> None:
    """Доведённый до терминального статуса прогон — ровно одна запись `completed`."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    recorder = RecordingRunOutcome()

    _run(uow, ScriptedLlmGateway([review_response()]), run_outcome=recorder)

    assert recorder.statuses == ["completed"]


def test_a_failed_run_is_counted_once() -> None:
    """Упавший прогон — ровно одна запись `failed`, даже при повторных коммитах."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    recorder = RecordingRunOutcome()

    with pytest.raises(LlmTimeoutError):
        _run(
            uow,
            ScriptedLlmGateway([spent(LlmTimeoutError("таймаут"), 1)]),
            run_outcome=recorder,
        )

    assert recorder.statuses == ["failed"]
    assert uow.review_runs.get(JOB.review_run_id).status is ReviewRunStatus.FAILED  # type: ignore[union-attr]


def test_a_failed_translation_is_not_counted() -> None:
    """Сбой записи перевода в failed — записи в счётчике нет: прогон ещё не терминален."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    commit = uow.commit

    def fail_after_the_claim() -> None:
        # Захват записан, дальше база отказывает — и шагам, и переводу в failed.
        commit()
        uow.commit_error = RuntimeError("база недоступна")

    uow.commit = fail_after_the_claim  # type: ignore[method-assign]
    recorder = RecordingRunOutcome()

    with pytest.raises(RuntimeError, match="база недоступна"):
        _run(uow, ScriptedLlmGateway([review_response()]), run_outcome=recorder)

    assert recorder.statuses == []


def test_a_failed_claim_leaves_the_run_queued_for_a_retry() -> None:
    """#157: захват не записан — прогон `queued`, а не `failed`: сбой — `ReviewNotStarted`,
    воркер вернёт сообщение в очередь, и повтор доведёт прогон до конца."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    uow.commit_errors = [RuntimeError("база недоступна")]
    recorder = RecordingRunOutcome()

    with pytest.raises(ReviewNotStarted) as error:
        _run(uow, ScriptedLlmGateway([review_response()]), run_outcome=recorder)

    assert isinstance(error.value.__cause__, RuntimeError)
    assert uow.review_runs.get(JOB.review_run_id).status is ReviewRunStatus.QUEUED  # type: ignore[union-attr]
    assert recorder.statuses == []

    _run(uow, ScriptedLlmGateway([review_response()]), run_outcome=recorder)

    assert uow.review_runs.get(JOB.review_run_id).status is ReviewRunStatus.COMPLETED  # type: ignore[union-attr]


def test_a_run_that_cannot_be_read_is_not_started() -> None:
    """#157: база недоступна уже на чтении прогона — `ReviewNotStarted`, а не DLQ."""
    uow = FakeUnitOfWork()
    _seed_run(uow)

    def unavailable(run_id: Any) -> None:
        raise RuntimeError("база недоступна")

    uow.review_runs.get = unavailable  # type: ignore[method-assign]

    with pytest.raises(ReviewNotStarted):
        _run(uow, ScriptedLlmGateway([review_response()]))


def test_a_redelivered_terminal_run_is_not_counted() -> None:
    """Повторная доставка терминального прогона возвращается молча — счётчик не растёт."""
    uow = FakeUnitOfWork()
    _seed_run(uow, status=ReviewRunStatus.COMPLETED)
    recorder = RecordingRunOutcome()

    _run(uow, ScriptedLlmGateway([review_response()]), run_outcome=recorder)

    assert recorder.statuses == []


def test_a_message_without_a_run_is_not_counted() -> None:
    """Прогона нет (`LookupError`) — считать нечего: это не исход прогона."""
    uow = FakeUnitOfWork()
    recorder = RecordingRunOutcome()

    with pytest.raises(LookupError):
        _run(uow, ScriptedLlmGateway([review_response()]), run_outcome=recorder)

    assert recorder.statuses == []


def test_diff_failure_marks_the_run_failed_and_reraises() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway([review_response()])

    with pytest.raises(VcsError, match="GitHub недоступен"):
        _run(uow, gateway, vcs_gateway=FakeVcs(error=VcsError("GitHub недоступен")))

    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    assert run.status == ReviewRunStatus.FAILED
    assert run.failure_reason == "GitHub недоступен"


def test_rules_failure_does_not_fail_the_run() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = FakeVcs(file_errors={".review/rules.md": VcsError("403")})

    _run(uow, ScriptedLlmGateway([review_response()]), vcs_gateway=vcs)

    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    assert run.status == ReviewRunStatus.COMPLETED
    (payload,) = uow.context_payloads.list_for_run(JOB.review_run_id)
    assert payload.body is not None
    assert payload.body["rules"]["status"] == "unavailable"


def test_a_finding_anchored_in_the_diff_is_persisted() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway(
        [
            review_response(finding_json(CHANGED_FILE, 1, "находка в диффе"), tokens=5),
            verification_response(("F1", "keep")),
        ]
    )

    _run(uow, gateway)

    findings = uow.findings.list_for_run(JOB.review_run_id)
    assert len(findings) == 1
    assert findings[0].message == "находка в диффе"


def test_llm_failure_marks_the_run_failed_with_a_reason_and_reraises() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    with pytest.raises(RuntimeError, match="модель недоступна"):
        _run(uow, ScriptedLlmGateway([RuntimeError("модель недоступна")]))

    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    assert run.status == ReviewRunStatus.FAILED
    assert run.failure_reason == "модель недоступна"
    assert run.failed_stage is ReviewRunStatus.ANALYSING


def test_missing_run_raises_so_the_message_goes_to_the_dlq() -> None:
    uow = FakeUnitOfWork()
    gateway = ScriptedLlmGateway([review_response()])

    with pytest.raises(LookupError):
        _run(uow, gateway)

    assert uow.review_runs.get(JOB.review_run_id) is None


def test_last_progress_at_follows_the_clock_on_every_transition() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    seen: list[datetime] = []
    original = uow.review_runs.update

    def recording_update(run: ReviewRun, *, previous: ReviewRun | None = None) -> None:
        seen.append(run.last_progress_at)
        original(run, previous=previous)

    uow.review_runs.update = recording_update  # type: ignore[method-assign]
    gateway = ScriptedLlmGateway([review_response()])

    _run(uow, gateway)

    # building_context, analysing, отметка после ревью, итог анализа, publishing, completed
    assert len(seen) == 6
    assert seen == sorted(seen)
    assert len(set(seen)) == 6


def test_progress_is_recorded_between_the_review_and_the_verifier() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    clock = _Clock()
    scripted = ScriptedLlmGateway(
        [
            review_response(finding_json(CHANGED_FILE, 1, "находка")),
            verification_response(("F1", "keep")),
        ]
    )
    progress_at_call: list[datetime] = []
    reads_at_call: list[int] = []

    class _Watching:
        def complete[T: BaseModel](self, request: LlmRequest[T]) -> LlmResponse[T]:
            progress_at_call.append(_completed(uow).last_progress_at)
            reads_at_call.append(clock.reads)
            return scripted.complete(request)

    _run(uow, _Watching(), now=clock.now)

    at_review, at_verify = progress_at_call
    # Отметка перед верификатором - последнее показание часов до его вызова,
    # то есть после ответа на ревью, а не переход в analysing.
    assert at_verify > at_review
    assert at_verify == NOW + timedelta(seconds=reads_at_call[1])


def test_a_rejected_anchor_keeps_the_other_findings_and_the_count() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    gateway = ScriptedLlmGateway(
        [
            review_response(
                finding_json(CHANGED_FILE, 1, "внутри диффа"),
                finding_json("вне/диффа.py", 1, "вне диффа"),
                finding_json(CHANGED_FILE, 1, "тоже внутри", category="security"),
            ),
            verification_response(("F1", "keep"), ("F2", "keep")),
        ]
    )

    _run(uow, gateway)

    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    assert run.status == ReviewRunStatus.COMPLETED
    assert run.rejected_findings == 1
    assert {f.message for f in uow.findings.list_for_run(JOB.review_run_id)} == {
        "внутри диффа",
        "тоже внутри",
    }


def test_a_failure_while_marking_failed_does_not_mask_the_original_error() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    def broken_update(run: ReviewRun) -> None:
        if run.status == ReviewRunStatus.FAILED:
            raise ConnectionError("база недоступна")

    real_update = uow.review_runs.update

    def update(run: ReviewRun, *, previous: ReviewRun | None = None) -> None:
        broken_update(run)
        real_update(run, previous=previous)

    uow.review_runs.update = update  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="модель недоступна"):
        _run(uow, ScriptedLlmGateway([RuntimeError("модель недоступна")]))


def test_marking_failed_reads_the_fresh_row_not_the_stale_copy() -> None:
    """Выметатель уже перевёл строку в failed — вторая запись не падает и не затирает причину."""
    uow = FakeUnitOfWork()
    _seed_run(uow)

    class SweptGateway:
        def complete(self, request: object) -> object:
            current = uow.review_runs.get(JOB.review_run_id)
            assert current is not None
            swept = replace(current, status=ReviewRunStatus.FAILED, failure_reason="выметен")
            uow.review_runs.update(swept)
            raise RuntimeError("сбой после выметания")

    with pytest.raises(RuntimeError, match="сбой после выметания"):
        _run(uow, SweptGateway())

    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    assert run.status == ReviewRunStatus.FAILED
    assert run.failure_reason == "выметен"


def test_already_terminal_run_is_left_untouched() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow, status=ReviewRunStatus.COMPLETED)
    gateway = ScriptedLlmGateway([review_response()])

    _run(uow, gateway)

    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    assert run.status == ReviewRunStatus.COMPLETED
    assert run.model is None


def _completed(uow: FakeUnitOfWork) -> ReviewRun:
    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    return run


def test_review_output_error_fails_the_run_at_analysing_without_findings() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway([LlmOutputError("findings.0.severity: Field required")])

    with pytest.raises(LlmOutputError):
        _run(uow, gateway)

    run = _completed(uow)
    assert run.status is ReviewRunStatus.FAILED
    assert run.failed_stage is ReviewRunStatus.ANALYSING
    assert "severity" in (run.failure_reason or "")
    assert uow.findings.list_for_run(JOB.review_run_id) == []


def test_review_over_the_model_window_fails_the_run_at_analysing() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway([])

    with pytest.raises(PromptTooLargeError):
        _run(uow, gateway, llm_limits=LlmLimits(window_tokens=100, max_output_tokens=50))

    run = _completed(uow)
    assert run.status is ReviewRunStatus.FAILED
    assert run.failed_stage is ReviewRunStatus.ANALYSING
    assert "больше окна 100" in (run.failure_reason or "")
    assert gateway.requests == []


def test_verification_over_the_model_window_is_fail_open() -> None:
    # Запрос ревью мал, а кандидат длиной ~75 тысяч токенов выводит запрос
    # верификатора за окно 65 536.
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway([review_response(finding_json(CHANGED_FILE, 1, "x" * 300_000))])

    _run(uow, gateway)

    run = _completed(uow)
    assert run.status is ReviewRunStatus.COMPLETED
    assert run.verification is VerificationOutcome.UNAVAILABLE
    assert [r.task for r in gateway.requests] == [LlmTask.REVIEW]
    assert len(uow.findings.list_for_run(JOB.review_run_id)) == 1


def test_empty_review_skips_the_verifier() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway([review_response()])

    _run(uow, gateway)

    assert [r.task for r in gateway.requests] == [LlmTask.REVIEW]
    assert _completed(uow).verification is VerificationOutcome.NOT_REQUIRED


def test_verifier_drops_one_of_three_and_the_others_keep_their_text() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway(
        [
            review_response(
                finding_json(CHANGED_FILE, 1, "первое", category="security"),
                finding_json(CHANGED_FILE, 1, "второе", category="correctness"),
                finding_json(CHANGED_FILE, 1, "третье", category="performance"),
            ),
            verification_response(("F1", "keep"), ("F2", "drop"), ("F3", "keep")),
        ]
    )

    _run(uow, gateway)

    run = _completed(uow)
    assert run.verification is VerificationOutcome.VERIFIED
    assert run.verifier_dropped_findings == 1
    assert [f.message for f in uow.findings.list_for_run(JOB.review_run_id)] == ["первое", "третье"]


def test_verifier_failure_is_fail_open() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway(
        [
            review_response(finding_json(CHANGED_FILE, 1, "находка")),
            LlmError("таймаут провайдера"),
        ]
    )

    _run(uow, gateway)

    run = _completed(uow)
    assert run.status is ReviewRunStatus.COMPLETED
    assert run.verification is VerificationOutcome.UNAVAILABLE
    assert run.verifier_dropped_findings == 0
    assert [f.message for f in uow.findings.list_for_run(JOB.review_run_id)] == ["находка"]


def test_verifier_that_skips_a_finding_is_treated_as_unavailable() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway(
        [
            review_response(
                finding_json(CHANGED_FILE, 1, "a", category="security"),
                finding_json(CHANGED_FILE, 1, "b", category="correctness"),
                tokens=10,
            ),
            verification_response(("F1", "drop"), tokens=3),
        ]
    )

    _run(uow, gateway)

    run = _completed(uow)
    assert run.verification is VerificationOutcome.UNAVAILABLE
    assert len(uow.findings.list_for_run(JOB.review_run_id)) == 2
    assert run.tokens_used == 13


def test_tokens_of_a_verifier_that_never_answered_by_the_schema_are_counted() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway(
        [
            review_response(finding_json(CHANGED_FILE, 1, "находка"), tokens=1000),
            spent(LlmOutputError("verdicts: Field required"), 300),
        ]
    )

    _run(uow, gateway)

    run = _completed(uow)
    assert run.status is ReviewRunStatus.COMPLETED
    assert run.verification is VerificationOutcome.UNAVAILABLE
    assert run.tokens_used == 1300


def test_tokens_of_a_review_that_never_answered_by_the_schema_are_counted() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway([spent(LlmOutputError("findings: Field required"), 700)])

    with pytest.raises(LlmOutputError):
        _run(uow, gateway)

    run = _completed(uow)
    assert run.status is ReviewRunStatus.FAILED
    assert run.tokens_used == 700


def _eurorouter(*answers: tuple[str, dict[str, Any]]) -> OpenAiCompatibleGateway:
    """Настоящий адаптер Eurorouter над записанными ответами `/chat/completions`: текст и `usage`."""
    queue = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        text, usage = queue.pop(0)
        choice = {"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
        return httpx.Response(200, json={"model": "glm-5.3", "choices": [choice], "usage": usage})

    client = httpx.Client(base_url="https://eurorouter.test/v1", transport=httpx.MockTransport(handler))
    return OpenAiCompatibleGateway(client, "glm-5.3", [SecretStr("k")], name="Eurorouter", max_attempts=2)


def _usage(prompt: int, completion: int, cost_eur: float, *, cached: int = 0, reasoning: int = 0) -> dict[str, Any]:
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "prompt_tokens_details": {"cached_tokens": cached},
        "completion_tokens_details": {"reasoning_tokens": reasoning},
        "cost": cost_eur,
        "cost_currency": "EUR",
        "cost_eur": cost_eur,
    }


def test_a_review_retried_by_the_schema_stores_the_tokens_and_cost_of_both_answers() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    valid = review_response().answer.content.model_dump_json(by_alias=True)  # type: ignore[union-attr]
    gateway = _eurorouter(
        ("не json", _usage(1000, 200, 0.0003, cached=400)),
        (valid, _usage(1100, 150, 0.00032, cached=100, reasoning=40)),
    )

    _run(uow, gateway)

    run = _completed(uow)
    assert run.status is ReviewRunStatus.COMPLETED
    assert run.usage == LlmUsage(
        input_tokens=2100,
        output_tokens=350,
        cached_tokens=500,
        reasoning_tokens=40,
        total_tokens=2450,
        cost_eur=Decimal("0.00062"),
    )
    assert run.tokens_used == 2450
    # Шаги делят тот же расход по попыткам.
    assert [tokens for _, _, tokens, _ in _steps(uow)[2:4]] == [1200, 1250]


def test_a_failed_review_stores_the_usage_spent_before_the_failure() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    usage = LlmUsage(input_tokens=600, output_tokens=100, total_tokens=700, cost_eur=Decimal("0.00025"))
    gateway = ScriptedLlmGateway([spent(LlmOutputError("findings: Field required"), usage=usage)])

    with pytest.raises(LlmOutputError):
        _run(uow, gateway)

    run = _completed(uow)
    assert run.status is ReviewRunStatus.FAILED
    assert (run.usage, run.tokens_used) == (usage, 700)


def test_a_run_failing_before_the_model_keeps_no_usage() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    with pytest.raises(PromptTooLargeError):
        _run(uow, ScriptedLlmGateway([]), llm_limits=LlmLimits(window_tokens=100, max_output_tokens=50))

    run = _completed(uow)
    assert (run.usage, run.tokens_used) == (None, None)


class _FailingPublication(RecordingVcsGateway):
    def publish_pull_request_review(self, *args: object, **kwargs: object) -> NoReturn:
        raise VcsError("GitHub недоступен")


def test_a_publication_failure_keeps_the_model_and_the_tokens() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway(
        [
            review_response(finding_json(CHANGED_FILE, 1, "x"), tokens=1000, model="qwen"),
            verification_response(("F1", "keep"), tokens=400),
        ]
    )

    with pytest.raises(VcsError):
        _run(uow, gateway, vcs_gateway=_FailingPublication())

    run = _completed(uow)
    assert run.status is ReviewRunStatus.FAILED
    assert run.failed_stage is ReviewRunStatus.PUBLISHING
    assert (run.model, run.tokens_used) == ("qwen", 1400)


class _RetargetDuringPublication(RecordingVcsGateway):
    """Смена целевой ветки приходится на POST ревью: приём переводит прогон в
    `cancelled`, как `supersede` в `start_review_run`."""

    def __init__(self, uow: FakeUnitOfWork) -> None:
        super().__init__()
        self._uow = uow

    def publish_pull_request_review(self, *args: Any, **kwargs: Any) -> Any:
        current = self._uow.review_runs.get(JOB.review_run_id)
        assert current is not None
        self._uow.review_runs.update(replace(current, status=ReviewRunStatus.CANCELLED))
        self._uow.review_runs.add(
            replace(
                current,
                id=UUID(int=77),
                status=ReviewRunStatus.QUEUED,
                created_at=current.created_at + timedelta(seconds=1),
            )
        )
        return super().publish_pull_request_review(*args, **kwargs)


def test_a_run_cancelled_by_a_retarget_is_acked_not_dead_lettered(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Блокер ревью #225: переход отменённого прогона бросает `cancelled is terminal`.
    Воркер не пробрасывает его - иначе сообщение уходит в DLQ - и не трогает gate:
    head отвечает новый прогон."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = _RetargetDuringPublication(uow)

    with caplog.at_level(logging.INFO, logger="app.application.review_pipeline"):
        _run(uow, ScriptedLlmGateway([review_response()]), vcs_gateway=vcs)

    run = _completed(uow)
    assert run.status is ReviewRunStatus.CANCELLED
    # Head отвечает новый прогон: на head его `in_progress`, а не `failure` отменённого.
    assert vcs.checks[-1] == build_in_progress_check()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert all(
        step.status is not ReviewRunStepStatus.RUNNING
        for step in uow.review_run_steps.list_for_run(JOB.review_run_id)
    )


def test_a_run_cancelled_before_its_review_is_posted_leaves_the_step_abandoned() -> None:
    """Отмена между переходом в `publishing` и POST ревью: ревью не публикуется, а шаг
    публикации не выглядит завершённым - его исхода нет."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    update = uow.review_runs.update

    def retarget_on_publishing(run: ReviewRun, *, previous: ReviewRun | None = None) -> None:
        update(run, previous=previous)
        if run.status is ReviewRunStatus.PUBLISHING:
            update(replace(run, status=ReviewRunStatus.CANCELLED))

    uow.review_runs.update = retarget_on_publishing  # type: ignore[method-assign]
    vcs = RecordingVcsGateway()
    _run(uow, ScriptedLlmGateway([review_response()]), vcs_gateway=vcs)

    assert _completed(uow).status is ReviewRunStatus.CANCELLED
    # Отменённый прогон после `in_progress` захвата gate не ставит: head отвечает новый.
    assert (vcs.publications, vcs.checks) == ([], [build_in_progress_check()])
    (publishing,) = [
        step
        for step in uow.review_run_steps.list_for_run(JOB.review_run_id)
        if step.stage is ReviewRunStage.PUBLISHING
    ]
    assert (publishing.status, publishing.error_code) == (
        ReviewRunStepStatus.FAILED,
        "REVIEW_RUN_STALE",
    )


def test_a_run_cancelled_while_the_model_answers_is_acked() -> None:
    """Отмена чаще приходится на вызов модели: следующий переход прогона тоже бросает,
    и сообщение тоже не уходит в DLQ."""
    uow = FakeUnitOfWork()
    _seed_run(uow)

    class RetargetedGateway:
        def complete(self, request: object) -> NoReturn:
            current = uow.review_runs.get(JOB.review_run_id)
            assert current is not None
            uow.review_runs.update(replace(current, status=ReviewRunStatus.CANCELLED))
            raise LlmTimeoutError("модель не ответила")

    vcs = RecordingVcsGateway()
    _run(uow, RetargetedGateway(), vcs_gateway=vcs)

    assert _completed(uow).status is ReviewRunStatus.CANCELLED
    assert vcs.publications == []


def test_a_run_superseded_after_the_model_answered_keeps_its_spend() -> None:
    """Отмена после ответа модели: прогон остаётся `cancelled`, но токены и деньги вызова
    на нём - их уже списал провайдер."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    usage = LlmUsage(input_tokens=900, output_tokens=100, total_tokens=1000, cost_eur=Decimal("0.0003"))
    scripted = ScriptedLlmGateway([review_response(finding_json(CHANGED_FILE, 1, "находка"), usage=usage)])

    class RetargetedAfterAnswer:
        def complete[T: BaseModel](self, request: LlmRequest[T]) -> LlmResponse[T]:
            response = scripted.complete(request)
            current = uow.review_runs.get(JOB.review_run_id)
            assert current is not None
            uow.review_runs.update(replace(current, status=ReviewRunStatus.CANCELLED))
            return response

    _run(uow, RetargetedAfterAnswer())

    run = _completed(uow)
    assert run.status is ReviewRunStatus.CANCELLED
    assert (run.tokens_used, run.usage) == (1000, usage)


def test_a_run_cancelled_before_the_model_keeps_no_usage() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    class RetargetedGateway:
        def complete(self, request: object) -> NoReturn:
            current = uow.review_runs.get(JOB.review_run_id)
            assert current is not None
            uow.review_runs.update(replace(current, status=ReviewRunStatus.CANCELLED))
            raise LlmTimeoutError("модель не ответила")

    _run(uow, RetargetedGateway())

    assert (_completed(uow).tokens_used, _completed(uow).usage) == (None, None)


DEFAULT_SUMMARY = "Критичных проблем в диффе не обнаружено."


def test_summary_is_the_default_one_when_the_verifier_dropped_everything() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = RecordingVcsGateway()
    gateway = ScriptedLlmGateway(
        [
            review_response(finding_json(CHANGED_FILE, 1, "выдуманное")),
            verification_response(("F1", "drop")),
        ]
    )

    _run(uow, gateway, vcs_gateway=vcs)

    ((summary, inline),) = vcs.publications
    assert inline == ()
    assert DEFAULT_SUMMARY in summary
    assert "Есть замечания." not in summary


def test_summary_of_the_model_stays_when_some_findings_survive() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = RecordingVcsGateway()
    gateway = ScriptedLlmGateway(
        [
            review_response(
                finding_json(CHANGED_FILE, 1, "первое", category="correctness"),
                finding_json(CHANGED_FILE, 1, "второе", category="performance"),
            ),
            verification_response(("F1", "keep"), ("F2", "drop")),
        ]
    )

    _run(uow, gateway, vcs_gateway=vcs)

    ((summary, inline),) = vcs.publications
    assert len(inline) == 1
    assert "Есть замечания." in summary


def test_tokens_add_up_and_the_model_comes_from_the_review() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway(
        [
            review_response(finding_json(CHANGED_FILE, 1, "x"), tokens=1000, model="qwen-review"),
            verification_response(("F1", "keep"), tokens=400, model="qwen-verify"),
        ]
    )

    _run(uow, gateway)

    run = _completed(uow)
    assert run.tokens_used == 1400
    assert run.model == "qwen-review"


RULES_MD = """\
## Error Handling Standards

- pattern: `app/**/*.py`

1. Отказ - значение Result
2. Текст ошибки воспроизводим
"""


def test_rule_reference_is_stored_and_published_with_the_attribution_prefix() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = RecordingVcsGateway(files={(".review/rules.md", JOB.base_sha): RULES_MD})
    gateway = ScriptedLlmGateway(
        [
            review_response(
                finding_json(CHANGED_FILE, 1, "Ошибка глотается.", rule=("Error Handling Standards", 2)),
                finding_json(
                    CHANGED_FILE, 1, "По правилу из PR.", rule=("No Comments Allowed", 1), category="security"
                ),
            ),
            verification_response(("F1", "keep")),
        ]
    )

    _run(uow, gateway, vcs_gateway=vcs)

    (finding,) = uow.findings.list_for_run(JOB.review_run_id)
    assert finding.rule == RuleRef("Error Handling Standards", 2, "Текст ошибки воспроизводим")
    assert _completed(uow).rejected_findings == 1
    ((_, inline),) = vcs.publications
    assert (
        "Согласно пользовательскому правилу «Error Handling Standards» "
        "(пункт 2: Текст ошибки воспроизводим): Ошибка глотается."
    ) in inline[0].body


# --- шаги прогона ---------------------------------------------------------

STAGES = [
    ReviewRunStage.FETCHING_DIFF,
    ReviewRunStage.BUILDING_CONTEXT,
    ReviewRunStage.ANALYSING,
    ReviewRunStage.VERIFYING,
    ReviewRunStage.PUBLISHING,
]


def _steps(uow: FakeUnitOfWork) -> list[tuple[ReviewRunStage, ReviewRunStepStatus, int | None, str | None]]:
    return [
        (s.stage, s.status, s.tokens_used, s.error_code)
        for s in uow.review_run_steps.list_for_run(JOB.review_run_id)
    ]


class _RetryingOnce:
    """Модель, которая перед ответом на ревью один раз повторила вызов (40 токенов)."""

    def __init__(self, scripted: ScriptedLlmGateway, error: LlmError) -> None:
        self._scripted = scripted
        self._error = error
        self._retried = False

    def complete[T: BaseModel](self, request: LlmRequest[T]) -> LlmResponse[T]:
        if not self._retried:
            self._retried = True
            assert request.on_retry is not None and request.meter is not None
            request.meter.record(LlmUsage(input_tokens=40, total_tokens=40))
            request.on_retry(self._error)
        return self._scripted.complete(request)


def test_a_successful_run_records_every_stage_completed_in_order() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway(
        [
            review_response(finding_json(CHANGED_FILE, 1, "находка"), tokens=5),
            verification_response(("F1", "keep"), tokens=7),
        ]
    )

    _run(uow, gateway)

    assert _steps(uow) == [
        (ReviewRunStage.FETCHING_DIFF, ReviewRunStepStatus.COMPLETED, None, None),
        (ReviewRunStage.BUILDING_CONTEXT, ReviewRunStepStatus.COMPLETED, None, None),
        (ReviewRunStage.ANALYSING, ReviewRunStepStatus.COMPLETED, 5, None),
        (ReviewRunStage.VERIFYING, ReviewRunStepStatus.COMPLETED, 7, None),
        (ReviewRunStage.PUBLISHING, ReviewRunStepStatus.COMPLETED, None, None),
    ]
    steps = uow.review_run_steps.list_for_run(JOB.review_run_id)
    # Каждый шаг - между двумя показаниями монотонных часов, идущих на 0.5 с.
    assert [s.duration_seconds for s in steps] == [0.5] * 5
    started = [s.started_at for s in steps]
    assert started == sorted(started) and len(set(started)) == 5


def test_the_verifying_step_starts_at_the_progress_mark_before_the_verifier() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    seen: list[datetime] = []
    original = uow.review_runs.update

    def recording_update(run: ReviewRun, *, previous: ReviewRun | None = None) -> None:
        seen.append(run.last_progress_at)
        original(run, previous=previous)

    uow.review_runs.update = recording_update  # type: ignore[method-assign]
    gateway = ScriptedLlmGateway(
        [review_response(finding_json(CHANGED_FILE, 1, "находка")), verification_response(("F1", "keep"))]
    )

    _run(uow, gateway)

    # building_context, analysing, отметка после ревью - третья запись прогона.
    progress_mark = seen[2]
    (verifying,) = [
        s for s in uow.review_run_steps.list_for_run(JOB.review_run_id) if s.stage is ReviewRunStage.VERIFYING
    ]
    assert verifying.started_at == progress_mark


def test_a_verifier_that_was_not_needed_is_a_completed_step_without_tokens() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    _run(uow, ScriptedLlmGateway([review_response(tokens=5)]))

    assert [stage for stage, *_ in _steps(uow)] == STAGES
    assert _steps(uow)[3] == (ReviewRunStage.VERIFYING, ReviewRunStepStatus.COMPLETED, None, None)


def test_a_diff_failure_fails_the_fetching_step_with_its_code() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    with pytest.raises(VcsError):
        _run(uow, ScriptedLlmGateway([]), vcs_gateway=FakeVcs(error=VcsError("GitHub недоступен")))

    assert _steps(uow) == [
        (ReviewRunStage.FETCHING_DIFF, ReviewRunStepStatus.FAILED, None, "SCM_UNAVAILABLE"),
    ]
    (step,) = uow.review_run_steps.list_for_run(JOB.review_run_id)
    assert step.duration_seconds == 0.5


def test_a_diff_over_the_limit_fails_the_run_without_a_review() -> None:
    """Дифф больше лимита — прогон `failed` с понятной причиной, шаг
    `fetching_diff` с `DIFF_TOO_LARGE`; модель не вызывается, на PR ничего."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway([])
    vcs = RecordingVcsGateway(diff="+" * 1_001)

    with pytest.raises(DiffTooLargeError):
        _run(uow, gateway, vcs_gateway=vcs, context_limits=replace(LIMITS, diff_max_bytes=1_000))

    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    assert run.status == ReviewRunStatus.FAILED
    assert run.failure_reason == "дифф PR больше лимита 1000 байт или GitHub не строит такой большой дифф: ревью не выполняется"
    assert _steps(uow) == [
        (ReviewRunStage.FETCHING_DIFF, ReviewRunStepStatus.FAILED, None, "DIFF_TOO_LARGE"),
    ]
    assert gateway.requests == []
    assert vcs.publications == []
    # Первое ревью коммита: `in_progress` захвата сменяется `failure`, а не висит (#295).
    assert vcs.checks == [build_in_progress_check(), build_failed_review_check()]
    assert uow.context_payloads.list_for_run(JOB.review_run_id) == []


def test_a_diff_over_the_line_limit_fails_the_run_without_a_review() -> None:
    """Дифф в байтовом лимите, но длиннее `REVIEW_DIFF_MAX_LINES` строк — прогон `failed`,
    шаг `fetching_diff` с `DIFF_TOO_LARGE`; дифф не разбирается, модель не вызывается."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway([])
    vcs = RecordingVcsGateway(diff=diff_of_lines(REVIEW_DIFF_MAX_LINES + 1))

    with pytest.raises(DiffTooLargeError):
        _run(uow, gateway, vcs_gateway=vcs)

    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    assert run.status == ReviewRunStatus.FAILED
    assert run.failure_reason == f"дифф PR больше лимита {REVIEW_DIFF_MAX_LINES} строк: ревью не выполняется"
    assert _steps(uow) == [
        (ReviewRunStage.FETCHING_DIFF, ReviewRunStepStatus.FAILED, None, "DIFF_TOO_LARGE"),
    ]
    assert gateway.requests == []
    assert vcs.publications == []
    assert uow.context_payloads.list_for_run(JOB.review_run_id) == []


def test_a_missing_diff_fails_the_fetching_step_as_pr_not_found() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    missing = VcsNotFoundError("GitHub API: HTTP 404 на GET /repos/owner/repo/compare/...")

    with pytest.raises(VcsNotFoundError):
        _run(uow, ScriptedLlmGateway([]), vcs_gateway=FakeVcs(error=missing))

    assert _steps(uow) == [
        (ReviewRunStage.FETCHING_DIFF, ReviewRunStepStatus.FAILED, None, "PR_NOT_FOUND"),
    ]


def test_a_rate_limited_review_fails_the_analysing_step_with_its_code() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    with pytest.raises(LlmRateLimitedError):
        _run(uow, ScriptedLlmGateway([LlmRateLimitedError("лимит запросов на всех ключах")]))

    assert _steps(uow)[-1] == (ReviewRunStage.ANALYSING, ReviewRunStepStatus.FAILED, 0, "LLM_RATE_LIMITED")


def test_a_model_failure_fails_the_analysing_step_with_its_code_and_tokens() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    with pytest.raises(LlmTimeoutError):
        _run(uow, ScriptedLlmGateway([spent(LlmTimeoutError("таймаут"), 30)]))

    assert _steps(uow)[2:] == [
        (ReviewRunStage.ANALYSING, ReviewRunStepStatus.FAILED, 30, "LLM_TIMEOUT"),
    ]
    assert _completed(uow).failed_stage is ReviewRunStatus.ANALYSING


def test_a_program_error_fails_the_step_as_internal() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    with pytest.raises(RuntimeError):
        _run(uow, ScriptedLlmGateway([RuntimeError("ошибка программы")]))

    assert _steps(uow)[-1] == (ReviewRunStage.ANALYSING, ReviewRunStepStatus.FAILED, None, "INTERNAL_ERROR")


def test_a_review_over_the_window_fails_the_step_without_tokens() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    with pytest.raises(PromptTooLargeError):
        _run(uow, ScriptedLlmGateway([]), llm_limits=LlmLimits(window_tokens=100, max_output_tokens=50))

    assert _steps(uow)[-1] == (ReviewRunStage.ANALYSING, ReviewRunStepStatus.FAILED, None, "PROMPT_TOO_LARGE")


def test_a_retried_review_is_a_failed_step_and_a_new_step_of_the_same_stage() -> None:
    # Расход ответа — свой у каждой попытки: 40 у повтора, 60 у ответа.
    uow = FakeUnitOfWork()
    _seed_run(uow)
    scripted = ScriptedLlmGateway([review_response(tokens=60)])

    _run(uow, _RetryingOnce(scripted, LlmOutputError("findings.0.severity: missing")))

    assert _steps(uow)[2:4] == [
        (ReviewRunStage.ANALYSING, ReviewRunStepStatus.FAILED, 40, "LLM_INVALID_OUTPUT"),
        (ReviewRunStage.ANALYSING, ReviewRunStepStatus.COMPLETED, 60, None),
    ]
    first, second = uow.review_run_steps.list_for_run(JOB.review_run_id)[2:4]
    assert second.started_at > first.started_at
    assert _completed(uow).tokens_used == 100


def test_a_retried_review_that_fails_again_records_both_attempts() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    scripted = ScriptedLlmGateway([spent(LlmOutputError("всё ещё не по схеме"), 50)])

    with pytest.raises(LlmOutputError):
        _run(uow, _RetryingOnce(scripted, LlmOutputError("не по схеме")))

    assert _steps(uow)[2:] == [
        (ReviewRunStage.ANALYSING, ReviewRunStepStatus.FAILED, 40, "LLM_INVALID_OUTPUT"),
        (ReviewRunStage.ANALYSING, ReviewRunStepStatus.FAILED, 50, "LLM_INVALID_OUTPUT"),
    ]


def test_a_failed_verifier_is_a_failed_step_but_the_run_goes_on() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway(
        [
            review_response(finding_json(CHANGED_FILE, 1, "находка"), tokens=5),
            spent(LlmError("модель недоступна"), 3),
        ]
    )

    _run(uow, gateway)

    assert _steps(uow)[3:] == [
        (ReviewRunStage.VERIFYING, ReviewRunStepStatus.FAILED, 3, "LLM_UNAVAILABLE"),
        (ReviewRunStage.PUBLISHING, ReviewRunStepStatus.COMPLETED, None, None),
    ]
    assert _completed(uow).status is ReviewRunStatus.COMPLETED


def test_verdicts_not_covering_the_candidates_fail_the_verifying_step() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway(
        [
            review_response(finding_json(CHANGED_FILE, 1, "находка")),
            verification_response(("F9", "keep"), tokens=4),
        ]
    )

    _run(uow, gateway)

    assert _steps(uow)[3] == (ReviewRunStage.VERIFYING, ReviewRunStepStatus.FAILED, 4, "LLM_INVALID_OUTPUT")
    assert _completed(uow).verification is VerificationOutcome.UNAVAILABLE


def test_a_failure_while_closing_the_step_does_not_mask_the_original_error() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    real_update = uow.review_run_steps.update

    def update(step) -> None:
        if step.status is ReviewRunStepStatus.FAILED:
            raise ConnectionError("база недоступна")
        real_update(step)

    uow.review_run_steps.update = update  # type: ignore[method-assign]

    with pytest.raises(LlmError, match="модель недоступна"):
        _run(uow, ScriptedLlmGateway([LlmError("модель недоступна")]))

    assert _completed(uow).status is ReviewRunStatus.FAILED
    assert _steps(uow)[-1][:2] == (ReviewRunStage.ANALYSING, ReviewRunStepStatus.RUNNING)


def _failing_step_writes(
    uow: FakeUnitOfWork, fails: Callable[[ReviewRunStep], bool]
) -> list[ReviewRunStep]:
    """Первая запись шага, для которой `fails` истинно, падает как сбой базы; такие шаги — в списке.

    Сбой разовый, как у кратковременного сбоя базы: повторная запись того же
    шага в том же виде проходит.
    """
    failed: list[ReviewRunStep] = []
    real_add, real_update = uow.review_run_steps.add, uow.review_run_steps.update

    def guarded(write: Callable[[ReviewRunStep], None]) -> Callable[[ReviewRunStep], None]:
        def wrapper(step: ReviewRunStep) -> None:
            if fails(step) and step not in failed:
                failed.append(step)
                raise ConnectionError("база недоступна")
            write(step)

        return wrapper

    uow.review_run_steps.add = guarded(real_add)  # type: ignore[method-assign,assignment]
    uow.review_run_steps.update = guarded(real_update)  # type: ignore[method-assign,assignment]
    return failed


def _fallback(
    local: list[Scripted | LlmResponse[Any] | Exception], hosted: list[Scripted | LlmResponse[Any] | Exception]
) -> FallbackLlmGateway:
    return FallbackLlmGateway(
        [("local", ScriptedLlmGateway(local)), ("hosted", ScriptedLlmGateway(hosted))]
    )


def test_a_failed_retry_write_hands_the_review_to_the_next_provider() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    failed = _failing_step_writes(
        uow, lambda s: s.stage is ReviewRunStage.ANALYSING and s.status is ReviewRunStepStatus.FAILED
    )
    gateway = _fallback(
        [spent(LlmError("локальная модель недоступна"), 10)],
        [review_response(tokens=5)],
    )

    _run(uow, gateway)

    assert [s.error_code for s in failed] == ["LLM_UNAVAILABLE"]
    run = _completed(uow)
    assert run.status is ReviewRunStatus.COMPLETED
    assert run.tokens_used == 15
    # Исход неудавшейся попытки не записался сразу - его пишет завершение прогона;
    # повтор записан своим шагом.
    assert _steps(uow)[2:] == [
        (ReviewRunStage.ANALYSING, ReviewRunStepStatus.FAILED, 10, "LLM_UNAVAILABLE"),
        (ReviewRunStage.ANALYSING, ReviewRunStepStatus.COMPLETED, 5, None),
        (ReviewRunStage.VERIFYING, ReviewRunStepStatus.COMPLETED, None, None),
        (ReviewRunStage.PUBLISHING, ReviewRunStepStatus.COMPLETED, None, None),
    ]


def test_a_failed_retry_start_write_keeps_the_review_going() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    analysing_adds = 0

    def second_analysing_start(step: ReviewRunStep) -> bool:
        nonlocal analysing_adds
        if step.stage is not ReviewRunStage.ANALYSING or step.status is not ReviewRunStepStatus.RUNNING:
            return False
        analysing_adds += 1
        return analysing_adds == 2

    _failing_step_writes(uow, second_analysing_start)
    gateway = _fallback([spent(LlmError("локальная модель недоступна"), 10)], [review_response(tokens=5)])

    _run(uow, gateway)

    assert _completed(uow).status is ReviewRunStatus.COMPLETED
    # Начало повтора не записалось — закрывать нечего; следующие этапы пишутся как обычно.
    assert _steps(uow)[2:] == [
        (ReviewRunStage.ANALYSING, ReviewRunStepStatus.FAILED, 10, "LLM_UNAVAILABLE"),
        (ReviewRunStage.VERIFYING, ReviewRunStepStatus.COMPLETED, None, None),
        (ReviewRunStage.PUBLISHING, ReviewRunStepStatus.COMPLETED, None, None),
    ]


def test_a_failed_retry_write_hands_the_verifier_to_the_next_provider() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    failed = _failing_step_writes(
        uow, lambda s: s.stage is ReviewRunStage.VERIFYING and s.status is ReviewRunStepStatus.FAILED
    )
    gateway = _fallback(
        [
            review_response(finding_json(CHANGED_FILE, 1, "находка"), tokens=5),
            spent(LlmError("локальная модель недоступна"), 2),
        ],
        [verification_response(("F1", "keep"), tokens=7)],
    )

    _run(uow, gateway)

    assert [s.error_code for s in failed] == ["LLM_UNAVAILABLE"]
    run = _completed(uow)
    assert run.status is ReviewRunStatus.COMPLETED
    # Верификатор ответил через резервного провайдера: fail-open не понадобился.
    assert run.verification is VerificationOutcome.VERIFIED
    assert run.tokens_used == 5 + 2 + 7
    assert _steps(uow)[3:] == [
        (ReviewRunStage.VERIFYING, ReviewRunStepStatus.FAILED, 2, "LLM_UNAVAILABLE"),
        (ReviewRunStage.VERIFYING, ReviewRunStepStatus.COMPLETED, 7, None),
        (ReviewRunStage.PUBLISHING, ReviewRunStepStatus.COMPLETED, None, None),
    ]


def test_a_failed_step_commit_after_publishing_does_not_fail_the_run() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = RecordingVcsGateway()
    failed = _failing_step_writes(
        uow, lambda s: s.stage is ReviewRunStage.PUBLISHING and s.status is ReviewRunStepStatus.COMPLETED
    )
    gateway = ScriptedLlmGateway(
        [review_response(finding_json(CHANGED_FILE, 1, "находка")), verification_response(("F1", "keep"))]
    )

    _run(uow, gateway, vcs_gateway=vcs)

    assert len(failed) == 1
    assert vcs.publications
    run = _completed(uow)
    assert run.status is ReviewRunStatus.COMPLETED
    assert run.failure_reason is None
    # Исход шага не записался сразу: его пишет завершение прогона, и шагов
    # `running` у завершённого прогона нет.
    assert _steps(uow)[-1] == (ReviewRunStage.PUBLISHING, ReviewRunStepStatus.COMPLETED, None, None)
    assert all(s[1] is not ReviewRunStepStatus.RUNNING for s in _steps(uow))


def test_failed_step_starts_do_not_fail_the_run() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    _failing_step_writes(uow, lambda s: s.status is ReviewRunStepStatus.RUNNING)

    _run(uow, ScriptedLlmGateway([review_response(tokens=5)]))

    assert _completed(uow).status is ReviewRunStatus.COMPLETED
    assert _steps(uow) == []


def test_a_screening_failure_keeps_the_review_tokens_on_the_analysing_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    def broken_screening(*args: object, **kwargs: object) -> NoReturn:
        raise RuntimeError("отсев сломан")

    monkeypatch.setattr("app.application.review_pipeline.screen_findings", broken_screening)

    with pytest.raises(RuntimeError, match="отсев сломан"):
        _run(uow, ScriptedLlmGateway([review_response(tokens=25)]))

    # Отсев - часть этапа: шаг один, упавший, с токенами ответа модели.
    assert _steps(uow)[2:] == [
        (ReviewRunStage.ANALYSING, ReviewRunStepStatus.FAILED, 25, "INTERNAL_ERROR"),
    ]
    assert _completed(uow).status is ReviewRunStatus.FAILED


def test_a_redelivered_run_in_work_is_left_to_its_worker(caplog: pytest.LogCaptureFixture) -> None:
    """Решение команды (#169): чей-то прогон в работе не трогаем, сообщение подтверждается.
    Живой он или брошенный, отсюда не отличить: брошенный выметет очистка."""
    uow = FakeUnitOfWork()
    _seed_run(uow, status=ReviewRunStatus.ANALYSING)
    step = start_step(JOB.review_run_id, ReviewRunStage.ANALYSING, started_at=NOW, step_id=UUID(int=50))
    uow.review_run_steps.add(step)
    model = ScriptedLlmGateway([review_response()])

    with caplog.at_level(logging.WARNING):
        _run(uow, model)

    assert model.requests == []
    assert _completed(uow).status is ReviewRunStatus.ANALYSING
    assert uow.review_run_steps.list_for_run(JOB.review_run_id) == [step]
    assert "уже в работе" in caplog.text


class _SweptDuringTheModelCall(ScriptedLlmGateway):
    """Воркер жив, но вызов модели длиннее порога: очистка выметает его прогон."""

    def __init__(self, uow: FakeUnitOfWork, outcome: RecordingRunOutcome) -> None:
        super().__init__([review_response()])
        self._uow = uow
        self._outcome = outcome

    def complete(self, request: Any) -> Any:
        answer = super().complete(request)
        sweep_stale_runs(
            self._uow,
            now=NOW + timedelta(days=1),
            limit=timedelta(minutes=30),
            queued_limit=timedelta(hours=6),
            run_outcome=self._outcome,
        )
        return answer


def test_a_live_worker_whose_run_was_swept_fails_like_any_failed_run() -> None:
    """Поверх терминального статуса записи нет, поэтому условие на записях воркера не нужно.
    Очистка здесь без шлюза: gate упавшего прогона выставляет сам воркер."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    _seed_earlier_review(uow, run_id=UUID(int=55), at=NOW - timedelta(minutes=5))
    vcs = RecordingVcsGateway()
    outcome = RecordingRunOutcome()

    with pytest.raises(ValueError, match="terminal"):
        _run(uow, _SweptDuringTheModelCall(uow, outcome), vcs_gateway=vcs, run_outcome=outcome)

    run = _completed(uow)
    assert run.status is ReviewRunStatus.FAILED
    assert run.failure_reason is not None and "нет прогресса" in run.failure_reason
    assert vcs.publications == []
    assert vcs.checks == [build_in_progress_check(), build_failed_review_check()]
    assert outcome.statuses == ["failed"]


def test_a_lost_claim_leaves_the_run_to_the_winner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Два воркера прочитали `queued`: проигравший захват не роняет прогон и не вызывает модель."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    model = ScriptedLlmGateway([review_response()])
    read = uow.review_runs.get

    def read_then_lose_the_race(run_id: UUID) -> ReviewRun | None:
        stale = read(run_id)
        assert stale is not None
        monkeypatch.setattr(uow.review_runs, "get", read)
        uow.review_runs.update(advance(stale, ReviewRunStatus.BUILDING_CONTEXT, NOW).unwrap())
        uow.commit()
        return stale

    monkeypatch.setattr(uow.review_runs, "get", read_then_lose_the_race)

    _run(uow, model)

    assert model.requests == []
    assert _completed(uow).status is ReviewRunStatus.BUILDING_CONTEXT
    assert _steps(uow) == []


def test_a_failed_run_closes_its_step_with_the_known_code_when_the_outcome_write_failed() -> None:
    """Исход упавшего шага не записался - перевод прогона в failed пишет его с настоящим кодом."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    writes = {"failed": 0}
    real_update = uow.review_run_steps.update

    def update(step: ReviewRunStep) -> None:
        if step.status is ReviewRunStepStatus.FAILED and not writes["failed"]:
            writes["failed"] += 1
            raise ConnectionError("база недоступна")
        real_update(step)

    uow.review_run_steps.update = update  # type: ignore[method-assign]

    with pytest.raises(LlmError):
        _run(uow, ScriptedLlmGateway([LlmError("модель недоступна")]))

    assert _completed(uow).status is ReviewRunStatus.FAILED
    assert _steps(uow)[-1] == (
        ReviewRunStage.ANALYSING,
        ReviewRunStepStatus.FAILED,
        0,
        "LLM_UNAVAILABLE",
    )


def test_a_failure_saving_the_findings_fails_the_publishing_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    def broken_add(finding: object) -> NoReturn:
        raise RuntimeError("нарушено ограничение")

    monkeypatch.setattr(uow.findings, "add", broken_add)
    gateway = ScriptedLlmGateway(
        [
            review_response(finding_json(CHANGED_FILE, 1, "находка"), tokens=5),
            verification_response(("F1", "keep"), tokens=7),
        ]
    )

    with pytest.raises(RuntimeError, match="нарушено ограничение"):
        _run(uow, gateway)

    assert _steps(uow)[3:] == [
        (ReviewRunStage.VERIFYING, ReviewRunStepStatus.COMPLETED, 7, None),
        (ReviewRunStage.PUBLISHING, ReviewRunStepStatus.FAILED, None, "INTERNAL_ERROR"),
    ]
    run = _completed(uow)
    assert run.status is ReviewRunStatus.FAILED
    # Токены ответов, не дошедшие до прогона вместе с замечаниями, не теряются.
    assert run.tokens_used == 12


def test_a_failed_transition_to_analysing_fails_the_analysing_step() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    real_update = uow.review_runs.update

    def update(run: ReviewRun, *, previous: ReviewRun | None = None) -> None:
        if run.status is ReviewRunStatus.ANALYSING:
            raise ConnectionError("база недоступна")
        real_update(run, previous=previous)

    uow.review_runs.update = update  # type: ignore[method-assign]

    with pytest.raises(ConnectionError):
        _run(uow, ScriptedLlmGateway([review_response()]))

    assert _steps(uow)[-1] == (
        ReviewRunStage.ANALYSING,
        ReviewRunStepStatus.FAILED,
        None,
        "INTERNAL_ERROR",
    )
    assert _completed(uow).status is ReviewRunStatus.FAILED


def test_a_screening_failure_counts_the_review_tokens_in_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    def broken_screening(*args: object, **kwargs: object) -> NoReturn:
        raise RuntimeError("отсев сломан")

    monkeypatch.setattr("app.application.review_pipeline.screen_findings", broken_screening)

    with pytest.raises(RuntimeError):
        _run(uow, ScriptedLlmGateway([review_response(tokens=25)]))

    assert _completed(uow).tokens_used == 25


def _seed_earlier_review(uow: FakeUnitOfWork, *, run_id: UUID, at: datetime) -> None:
    """Прогон на тот же head рядом с текущим: `completed` раньше или новый позже."""
    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    uow.review_runs.add(
        replace(run, id=run_id, status=ReviewRunStatus.COMPLETED, created_at=at, updated_at=at)
    )


def test_a_failed_review_after_an_earlier_one_blocks_the_head() -> None:
    """Ревью #225: после смены ветки поправка gate не дошла, на head `success` прежнего
    прогона по старому диффу - упавший новый прогон выставляет `failure`."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    _seed_earlier_review(uow, run_id=UUID(int=55), at=NOW - timedelta(minutes=5))
    vcs = RecordingVcsGateway(diff="+" * 1_001)

    with pytest.raises(DiffTooLargeError):
        _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, context_limits=replace(LIMITS, diff_max_bytes=1_000))

    assert vcs.checks == [build_in_progress_check(), build_failed_review_check()]


def _turn_auto_review_off(uow: FakeUnitOfWork) -> None:
    uow.repositories.update_settings(
        UUID(int=9), RepositorySettings(False, (), FindingSeverity.CRITICAL), NOW
    )


def _disconnect(uow: FakeUnitOfWork) -> None:
    uow.repositories.disconnect(UUID(int=9), NOW)


def _filter_out_the_target_branch(uow: FakeUnitOfWork) -> None:
    uow.repositories.update_settings(
        UUID(int=9), RepositorySettings(True, ("main",), FindingSeverity.CRITICAL), NOW
    )


@pytest.mark.parametrize(
    ("pause_review", "earlier_review", "expected"),
    [
        pytest.param(_turn_auto_review_off, True, AUTO_REVIEW_OFF_CHECK, id="auto-review-off"),
        pytest.param(_disconnect, True, DISABLED_REVIEW_CHECK, id="disconnected"),
        pytest.param(_turn_auto_review_off, False, AUTO_REVIEW_OFF_CHECK, id="first-review"),
        pytest.param(
            _filter_out_the_target_branch, True, BRANCH_FILTERED_CHECK, id="branch-filtered"
        ),
    ],
)
def test_a_failed_review_on_a_paused_repository_sets_the_pause_check(
    pause_review: Callable[[FakeUnitOfWork], None], earlier_review: bool, expected: MergeGateCheck
) -> None:
    """#325: прогон начался до паузы: его падение не блокирует PR, а первый прогон
    не оставляет обязательную проверку без check."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    if earlier_review:
        _seed_earlier_review(uow, run_id=UUID(int=55), at=NOW - timedelta(minutes=5))
    pause_review(uow)
    vcs = RecordingVcsGateway(diff="+" * 1_001)

    with pytest.raises(DiffTooLargeError):
        _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, context_limits=replace(LIMITS, diff_max_bytes=1_000))

    # Захват на паузе ставит check паузы, падение - его же.
    assert vcs.checks == [expected, expected]


def test_a_failed_first_manual_review_on_auto_review_pause_sets_the_pause_check() -> None:
    """D11: упавший ручной прогон на паузе авторевью без завершённого ручного до него —
    check паузы `success`, а не `failure`: PR, который авторевью не ждёт, не держится."""
    uow = FakeUnitOfWork()
    _seed_run(uow, trigger=TriggerSource.MANUAL)
    _turn_auto_review_off(uow)
    vcs = RecordingVcsGateway(diff="+" * 1_001)

    with pytest.raises(DiffTooLargeError):
        _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, context_limits=replace(LIMITS, diff_max_bytes=1_000))

    # Живой ручной прогон на паузе авторевью ставит свой gate (D11), упавший - check паузы.
    assert vcs.checks == [build_in_progress_check(), AUTO_REVIEW_OFF_CHECK]


def test_a_failed_manual_re_review_on_auto_review_pause_keeps_the_gate_of_the_earlier_one() -> None:
    """Ревью #335: на паузе авторевью повторный ручной прогон упал — на head gate
    завершённого ручного прогона до него, а не check паузы."""
    uow = FakeUnitOfWork()
    _seed_run(uow, trigger=TriggerSource.MANUAL)
    _seed_earlier_review(uow, run_id=UUID(int=55), at=NOW - timedelta(minutes=5))
    _turn_auto_review_off(uow)
    vcs = RecordingVcsGateway(diff="+" * 1_001)

    with pytest.raises(DiffTooLargeError):
        _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, context_limits=replace(LIMITS, diff_max_bytes=1_000))

    in_progress, check = vcs.checks
    assert in_progress == build_in_progress_check()
    assert (check.conclusion, check.title) == ("success", "Ревью пройдено")


def test_a_failed_manual_re_review_on_auto_review_pause_keeps_the_critical_blocking() -> None:
    """Ревью #335: прежний ручной прогон оставил незакрытый `critical` — повтор упал, а
    мердж по-прежнему заблокирован его `failure`."""
    uow = FakeUnitOfWork()
    _seed_run(uow, trigger=TriggerSource.MANUAL)
    add_manual_run_with_critical_thread(
        uow,
        merge_request_id=MR_ID,
        head_sha=JOB.head_sha,
        status=ReviewRunStatus.COMPLETED,
        at=NOW - timedelta(minutes=5),
    )
    _turn_auto_review_off(uow)
    vcs = RecordingVcsGateway(diff="+" * 1_001)

    with pytest.raises(DiffTooLargeError):
        _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, context_limits=replace(LIMITS, diff_max_bytes=1_000))

    in_progress, check = vcs.checks
    assert in_progress == build_in_progress_check()
    assert (check.conclusion, check.title) == (
        "failure",
        "Есть незакрытые замечания уровня critical и выше",
    )


def test_a_delayed_pause_check_of_a_failed_manual_run_returns_the_gate_of_its_relaunch() -> None:
    """Ревью #335: ручной прогон упал на паузе авторевью, check паузы задержан, а
    перезапущенный руками прогон успел опубликовать `failure` — его gate возвращается."""
    uow = FakeUnitOfWork()
    _seed_run(uow, trigger=TriggerSource.MANUAL)
    _turn_auto_review_off(uow)

    def relaunch_completes() -> None:
        add_manual_run_with_critical_thread(
            uow,
            merge_request_id=MR_ID,
            head_sha=JOB.head_sha,
            status=ReviewRunStatus.COMPLETED,
            at=NOW + timedelta(hours=1),
        )

    vcs = RecordingVcsGateway(diff="+" * 1_001)
    # Первый check - `in_progress` захвата; перезапуск приходится на POST check паузы.
    vcs.during_first_check = lambda: setattr(vcs, "during_first_check", relaunch_completes)

    with pytest.raises(DiffTooLargeError):
        _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, context_limits=replace(LIMITS, diff_max_bytes=1_000))

    assert vcs.checks[1] == AUTO_REVIEW_OFF_CHECK
    assert [c.conclusion for c in vcs.checks] == [None, "success", "failure"]


def test_a_failed_review_superseded_on_the_head_leaves_the_gate_alone() -> None:
    """За head отвечает уже более поздний прогон - упавший старый gate не трогает."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    _seed_earlier_review(uow, run_id=UUID(int=55), at=NOW + timedelta(minutes=5))
    vcs = RecordingVcsGateway(diff="+" * 1_001)

    with pytest.raises(DiffTooLargeError):
        _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, context_limits=replace(LIMITS, diff_max_bytes=1_000))

    # Захват ставит gate того, кто отвечает за head; упавший старый прогон его не трогает.
    assert [c.conclusion for c in vcs.checks] == ["success"]


def test_a_failed_gate_of_a_failed_review_does_not_hide_the_failure() -> None:
    """GitHub не принял `failure`: в логе сбой, наружу - исходное исключение прогона."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    _seed_earlier_review(uow, run_id=UUID(int=55), at=NOW - timedelta(minutes=5))
    vcs = RecordingVcsGateway(diff="+" * 1_001)
    vcs.check_error = VcsTransientError("GitHub API: HTTP 502")

    with pytest.raises(DiffTooLargeError):
        _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, context_limits=replace(LIMITS, diff_max_bytes=1_000))

    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    assert run.status == ReviewRunStatus.FAILED


# --- биллинг (`review-billing`) ---------------------------------------------------

PAYER = UUID(int=0xFA1)
# Дорогая модель: оценка любого прогона — тысячи евро.
EXPENSIVE = LlmUsage(input_tokens=1, total_tokens=1, cost_eur=Decimal(1))
# Дешёвая: 0.000001 € за токен, оценка прогона — центы.
CHEAP = LlmUsage(input_tokens=1_000_000, total_tokens=1_000_000, cost_eur=Decimal(1))


def _billed(uow: FakeUnitOfWork, *, credit: str, price: LlmUsage | None = CHEAP, payer: UUID | None = PAYER) -> None:
    """Прогон в очереди на репозитории с плательщиком `payer`, у которого `credit` €; цена
    токена — из прошлого оплаченного прогона с расходом `price`."""
    _seed_run(uow, payer=payer)
    if payer is not None:
        uow.billing.add_credit(BalanceCredit(UUID(int=0xC), payer, Decimal(credit), "тест", "admin", NOW))
    if price is not None:
        uow.review_runs.add(
            ReviewRun(
                id=UUID(int=0x51),
                merge_request_id=MR_ID,
                head_sha="old",
                status=ReviewRunStatus.COMPLETED,
                trigger=TriggerSource.WEBHOOK,
                last_progress_at=NOW,
                created_at=NOW - timedelta(days=1),
                updated_at=NOW,
                model="m",
                usage=price,
                tokens_used=price.total_tokens,
            )
        )


def _stages(uow: FakeUnitOfWork) -> list[ReviewRunStage]:
    return [step.stage for step in uow.review_run_steps.list_for_run(JOB.review_run_id)]


def test_a_payer_with_enough_money_reserves_the_estimate_and_gets_a_review() -> None:
    uow = FakeUnitOfWork()
    _billed(uow, credit="1")
    usage = LlmUsage(input_tokens=900, output_tokens=100, total_tokens=1000, cost_eur=Decimal("0.0003"))
    reserved: list[ReviewRun] = []

    class Gateway:
        def complete[T: BaseModel](self, request: LlmRequest[T]) -> LlmResponse[T]:
            reserved.append(_completed(uow))
            return ScriptedLlmGateway([review_response(usage=usage)]).complete(request)

    _run(uow, Gateway(), billing_enabled=True)

    [before_model] = reserved
    assert before_model.payer_user_id == PAYER
    assert before_model.estimated_cost_eur is not None and Decimal(0) < before_model.estimated_cost_eur < Decimal(1)
    assert uow.billing.locked == [PAYER]
    run = _completed(uow)
    assert (run.status, run.coverage_reason, run.usage) == (ReviewRunStatus.COMPLETED, None, usage)
    # Записан факт: в балансе он, а не оценка.
    assert uow.billing.balance(PAYER) == Decimal("0.9997")


def test_a_payer_without_enough_money_gets_no_model_call() -> None:
    uow = FakeUnitOfWork()
    _billed(uow, credit="0.01", price=EXPENSIVE)
    gateway = ScriptedLlmGateway([])
    vcs = RecordingVcsGateway()
    outcome = RecordingRunOutcome()

    _run(uow, gateway, vcs_gateway=vcs, billing_enabled=True, run_outcome=outcome)

    run = _completed(uow)
    assert (run.status, run.coverage_reason, run.payer_user_id, run.estimated_cost_eur) == (
        ReviewRunStatus.COMPLETED,
        CoverageReason.BALANCE,
        PAYER,
        None,
    )
    assert (run.model, run.tokens_used, run.usage) == (None, 0, NO_USAGE)
    assert run.duration_seconds is not None
    assert gateway.requests == []
    assert ReviewRunStage.ANALYSING not in _stages(uow)
    assert uow.findings.list_for_run(run.id) == [] and vcs.publications == []
    assert vcs.checks[-1] == build_unpaid_check(has_payer=True)
    # Отдельный исход: в доле упавших отказ прятал бы сбои, без ряда не виден массовый отказ.
    assert outcome.statuses == ["refused"]
    assert uow.billing.balance(PAYER) == Decimal("0.01")
    assert all(step.status is ReviewRunStepStatus.COMPLETED for step in uow.review_run_steps.list_for_run(run.id))


def test_a_repository_without_a_payer_gets_no_model_call() -> None:
    uow = FakeUnitOfWork()
    _billed(uow, credit="0", payer=None)
    vcs = RecordingVcsGateway()

    _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, billing_enabled=True)

    run = _completed(uow)
    assert (run.status, run.coverage_reason, run.payer_user_id) == (
        ReviewRunStatus.COMPLETED,
        CoverageReason.BALANCE,
        None,
    )
    assert uow.billing.locked == []
    assert vcs.checks[-1] == build_unpaid_check(has_payer=False)


def test_without_price_history_a_positive_balance_is_enough() -> None:
    uow = FakeUnitOfWork()
    _billed(uow, credit="0.01", price=None)

    _run(uow, ScriptedLlmGateway([review_response()]), billing_enabled=True)

    run = _completed(uow)
    assert (run.coverage_reason, run.estimated_cost_eur, run.model) == (None, Decimal(0), "m")


def test_without_price_history_an_empty_balance_is_refused() -> None:
    uow = FakeUnitOfWork()
    _billed(uow, credit="0", price=None)

    _run(uow, ScriptedLlmGateway([]), billing_enabled=True)

    assert _completed(uow).coverage_reason is CoverageReason.BALANCE


def test_with_billing_off_nothing_is_checked_or_reserved() -> None:
    uow = FakeUnitOfWork()
    _billed(uow, credit="0", payer=None)

    _run(uow, ScriptedLlmGateway([review_response()]))

    run = _completed(uow)
    assert (run.status, run.payer_user_id, run.estimated_cost_eur, run.coverage_reason) == (
        ReviewRunStatus.COMPLETED,
        None,
        None,
        None,
    )
    assert uow.billing.locked == []


def test_a_run_failing_after_the_reserve_before_analysing_frees_the_estimate() -> None:
    """D2: до перехода в `analysing` модель не вызывалась — нулевой расход снимает оценку."""
    uow = FakeUnitOfWork()
    _billed(uow, credit="1")
    update = uow.review_runs.update

    def database_down_on_analysing(run: ReviewRun, *, previous: ReviewRun | None = None) -> None:
        if run.status is ReviewRunStatus.ANALYSING:
            raise RuntimeError("база недоступна")
        update(run, previous=previous)

    uow.review_runs.update = database_down_on_analysing  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        _run(uow, ScriptedLlmGateway([]), billing_enabled=True)

    run = _completed(uow)
    assert (run.status, run.usage, run.tokens_used) == (ReviewRunStatus.FAILED, NO_USAGE, 0)
    assert run.estimated_cost_eur is not None and run.estimated_cost_eur > 0
    assert uow.billing.balance(PAYER) == Decimal(1)


def test_a_run_timing_out_in_analysing_keeps_the_estimate() -> None:
    """Пустой счётчик после таймаута не значит, что провайдер не списал: оценка остаётся."""
    uow = FakeUnitOfWork()
    _billed(uow, credit="1")

    with pytest.raises(LlmTimeoutError):
        _run(uow, ScriptedLlmGateway([LlmTimeoutError("модель не ответила")]), billing_enabled=True)

    run = _completed(uow)
    assert (run.status, run.usage) == (ReviewRunStatus.FAILED, None)
    assert run.estimated_cost_eur is not None
    assert uow.billing.balance(PAYER) == Decimal(1) - run.estimated_cost_eur


def test_a_run_cancelled_after_the_reserve_before_analysing_frees_the_estimate() -> None:
    uow = FakeUnitOfWork()
    _billed(uow, credit="1")
    add_step = uow.review_run_steps.add

    def retarget_when_analysing_starts(step: ReviewRunStep) -> None:
        add_step(step)
        if step.stage is ReviewRunStage.ANALYSING:
            current = uow.review_runs.get(JOB.review_run_id)
            assert current is not None
            uow.review_runs.update(replace(current, status=ReviewRunStatus.CANCELLED))

    uow.review_run_steps.add = retarget_when_analysing_starts  # type: ignore[method-assign]
    gateway = ScriptedLlmGateway([])
    _run(uow, gateway, billing_enabled=True)

    run = _completed(uow)
    assert (run.status, run.usage) == (ReviewRunStatus.CANCELLED, NO_USAGE)
    assert gateway.requests == []
    assert uow.billing.balance(PAYER) == Decimal(1)


def test_a_run_cancelled_during_analysing_without_an_answer_keeps_the_estimate() -> None:
    uow = FakeUnitOfWork()
    _billed(uow, credit="1")

    class RetargetedGateway:
        def complete(self, request: object) -> NoReturn:
            current = uow.review_runs.get(JOB.review_run_id)
            assert current is not None
            uow.review_runs.update(replace(current, status=ReviewRunStatus.CANCELLED))
            raise LlmTimeoutError("модель не ответила")

    _run(uow, RetargetedGateway(), billing_enabled=True)

    run = _completed(uow)
    assert (run.status, run.usage) == (ReviewRunStatus.CANCELLED, None)
    assert run.estimated_cost_eur is not None
    assert uow.billing.balance(PAYER) == Decimal(1) - run.estimated_cost_eur


def test_a_run_superseded_before_the_balance_check_reserves_nothing() -> None:
    """Смена целевой ветки отменила прогон после захвата, до проверки баланса: оценка не
    пишется, сообщение уходит в ack, gate отвечает новый прогон."""
    uow = FakeUnitOfWork()
    _billed(uow, credit="1")

    class RetargetDuringDiff(RecordingVcsGateway):
        def fetch_diff(self, *args: Any, **kwargs: Any) -> Any:
            current = uow.review_runs.get(JOB.review_run_id)
            assert current is not None
            uow.review_runs.update(replace(current, status=ReviewRunStatus.CANCELLED))
            return super().fetch_diff(*args, **kwargs)

    vcs = RetargetDuringDiff()
    gateway = ScriptedLlmGateway([])
    _run(uow, gateway, vcs_gateway=vcs, billing_enabled=True)

    run = _completed(uow)
    assert (run.status, run.estimated_cost_eur, run.coverage_reason) == (ReviewRunStatus.CANCELLED, None, None)
    assert gateway.requests == []
    assert vcs.checks == [build_in_progress_check()]
    assert uow.billing.balance(PAYER) == Decimal(1)


def test_a_paused_provider_defers_the_run_before_the_claim() -> None:
    """#294: провайдер на паузе breaker'а — прогон не захвачен и ждёт в `queued`, модель и GitHub
    не вызваны; после паузы тот же прогон доходит до конца."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    gateway = ScriptedLlmGateway([review_response()])
    vcs = RecordingVcsGateway()

    with pytest.raises(ReviewDeferred) as deferred:
        _run(uow, gateway, vcs_gateway=vcs, paused_for=lambda: 42.0)

    assert deferred.value.retry_after == 42.0
    assert not isinstance(deferred.value, ReviewNotStarted)
    assert uow.review_runs.get(JOB.review_run_id).status is ReviewRunStatus.QUEUED  # type: ignore[union-attr]
    assert gateway.requests == []
    assert vcs.attempted_checks == [] and vcs.publications == []

    _run(uow, gateway, paused_for=lambda: None)

    assert uow.review_runs.get(JOB.review_run_id).status is ReviewRunStatus.COMPLETED  # type: ignore[union-attr]


@pytest.mark.parametrize("status", [ReviewRunStatus.COMPLETED, ReviewRunStatus.ANALYSING])
def test_a_run_that_is_not_queued_is_not_deferred(status: ReviewRunStatus) -> None:
    """Завершённый или чужой прогон подтверждается как раньше: откладывать нечего."""
    uow = FakeUnitOfWork()
    _seed_run(uow, status=status)

    _run(uow, ScriptedLlmGateway([]), paused_for=lambda: 42.0)


# --- incremental-review: вытеснение прогона новым push (D8) --------------------

FRESH_HEAD = "f" * 40


def _superseded_vcs(relation: CommitComparison, *, head: str = FRESH_HEAD) -> RecordingVcsGateway:
    return RecordingVcsGateway(pr_head=head, comparisons={(head, JOB.head_sha): relation})


class _NoDiffVcs(RecordingVcsGateway):
    def fetch_diff(self, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("дифф вытесненного прогона не запрашивается")


class _PushDuringDiff(RecordingVcsGateway):
    """Push, пока прогон работает: после диффа PR отдаёт `pushed_head`."""

    pushed_head = FRESH_HEAD

    def fetch_diff(self, *args: Any, **kwargs: Any) -> str:
        self.pr_head = self.pushed_head
        return super().fetch_diff(*args, **kwargs)


def _answers_with_a_finding() -> list[Scripted | LlmResponse[Any] | Exception]:
    return [
        review_response(finding_json(CHANGED_FILE, 1, "ошибка"), tokens=30),
        verification_response(("F1", "keep"), tokens=12),
    ]


def _stored_run(uow: FakeUnitOfWork) -> ReviewRun:
    run = uow.review_runs.get(JOB.review_run_id)
    assert run is not None
    return run


@pytest.mark.parametrize("trigger", [TriggerSource.WEBHOOK, TriggerSource.MANUAL])
def test_a_queued_run_of_a_previous_head_is_cancelled_without_fetching_the_diff(
    trigger: TriggerSource, caplog: pytest.LogCaptureFixture
) -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow, trigger=trigger)
    vcs = _NoDiffVcs(pr_head=FRESH_HEAD, comparisons={(FRESH_HEAD, JOB.head_sha): CommitComparison.BEHIND})

    with caplog.at_level(logging.INFO, logger="app.application.review_pipeline"):
        _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, incremental_review_enabled=True)

    assert _stored_run(uow).status is ReviewRunStatus.CANCELLED
    assert vcs.compare_requests == [(FRESH_HEAD, JOB.head_sha)]
    # «Идёт ревью» захват не ставил, а поставленное приёмом сменил бы итог отмены.
    assert vcs.publications == []
    assert vcs.attempted_checks == [build_failed_review_check()]
    assert uow.review_run_steps.list_for_run(JOB.review_run_id) == []
    assert [r.fresh_head_sha for r in caplog.records if hasattr(r, "fresh_head_sha")] == [FRESH_HEAD]


@pytest.mark.parametrize("relation", [CommitComparison.AHEAD, CommitComparison.IDENTICAL])
def test_a_lagging_head_does_not_cancel_the_run(relation: CommitComparison) -> None:
    """`GET pulls/{n}` отстаёт от доставки: свежий head — предок коммита прогона."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = _superseded_vcs(relation)

    _run(uow, ScriptedLlmGateway(_answers_with_a_finding()), vcs_gateway=vcs, incremental_review_enabled=True)

    assert _stored_run(uow).status is ReviewRunStatus.COMPLETED
    assert len(vcs.publications) == 1


def test_a_diverged_head_at_claim_is_left_to_the_check_before_publishing() -> None:
    """Force-push и отставшие метаданные: при взятии `diverged`, к публикации head уже свой."""
    uow = FakeUnitOfWork()
    _seed_run(uow)

    class CaughtUp(_PushDuringDiff):
        pushed_head = JOB.head_sha

    vcs = CaughtUp(pr_head=FRESH_HEAD, comparisons={(FRESH_HEAD, JOB.head_sha): CommitComparison.DIVERGED})

    _run(uow, ScriptedLlmGateway(_answers_with_a_finding()), vcs_gateway=vcs, incremental_review_enabled=True)

    assert _stored_run(uow).status is ReviewRunStatus.COMPLETED
    assert len(vcs.publications) == 1


@pytest.mark.parametrize("relation", [CommitComparison.BEHIND, CommitComparison.DIVERGED])
def test_a_push_during_analysis_cancels_the_run_before_publishing(relation: CommitComparison) -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = _PushDuringDiff(pr_head=JOB.head_sha, comparisons={(FRESH_HEAD, JOB.head_sha): relation})

    _run(uow, ScriptedLlmGateway(_answers_with_a_finding()), vcs_gateway=vcs, incremental_review_enabled=True)

    run = _stored_run(uow)
    assert (run.status, run.tokens_used) == (ReviewRunStatus.CANCELLED, 42)
    assert vcs.publications == []
    assert uow.findings.list_for_run(run.id) == []
    # «Идёт ревью» захвата сменил итог отменённого прогона.
    assert vcs.checks == [build_in_progress_check(), build_failed_review_check()]
    steps = uow.review_run_steps.list_for_run(run.id)
    assert ReviewRunStage.PUBLISHING not in [step.stage for step in steps]
    assert ReviewRunStepStatus.RUNNING not in [step.status for step in steps]


def test_a_failed_gate_after_supersede_does_not_fail_the_run() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = _PushDuringDiff(pr_head=JOB.head_sha, comparisons={(FRESH_HEAD, JOB.head_sha): CommitComparison.BEHIND})
    vcs.check_error = VcsError("check run не принят")

    _run(uow, ScriptedLlmGateway(_answers_with_a_finding()), vcs_gateway=vcs, incremental_review_enabled=True)

    assert _stored_run(uow).status is ReviewRunStatus.CANCELLED


@pytest.mark.parametrize("failing", ["metadata_error", "compare_error"])
def test_a_failed_head_check_publishes_the_answer_of_the_model(failing: str) -> None:
    """Сбой `GET pulls/{n}` или compare — не повод выбрасывать оплаченный ответ."""
    uow = FakeUnitOfWork()
    _seed_run(uow)

    class BrokenCheck(RecordingVcsGateway):
        def fetch_diff(self, *args: Any, **kwargs: Any) -> str:
            self.pr_head = FRESH_HEAD
            setattr(self, failing, VcsError("GitHub не ответил"))
            return super().fetch_diff(*args, **kwargs)

    vcs = BrokenCheck(pr_head=JOB.head_sha)

    _run(uow, ScriptedLlmGateway(_answers_with_a_finding()), vcs_gateway=vcs, incremental_review_enabled=True)

    assert _stored_run(uow).status is ReviewRunStatus.COMPLETED
    assert len(vcs.publications) == 1


def test_a_run_cancelled_during_analysis_stores_no_findings() -> None:
    """Статус перечитывается и при прежнем head: отменённый прогон не доходит до `publishing`."""
    uow = FakeUnitOfWork()
    _seed_run(uow)

    class CancelledDuringDiff(RecordingVcsGateway):
        def fetch_diff(self, *args: Any, **kwargs: Any) -> str:
            uow.review_runs.update(replace(_stored_run(uow), status=ReviewRunStatus.CANCELLED))
            return super().fetch_diff(*args, **kwargs)

    vcs = CancelledDuringDiff(pr_head=JOB.head_sha)
    # Отмену после захвата замечает переход в `analysing`: дальше модель не идёт.
    _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, incremental_review_enabled=True)

    assert _stored_run(uow).status is ReviewRunStatus.CANCELLED
    assert (uow.findings.list_for_run(JOB.review_run_id), vcs.publications) == ([], [])


def test_a_run_cancelled_after_verification_stores_no_findings() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    class CancellingGateway(ScriptedLlmGateway):
        def complete[T: BaseModel](self, request: LlmRequest[T]) -> LlmResponse[T]:
            response = super().complete(request)
            if not self.answers:
                uow.review_runs.update(replace(_stored_run(uow), status=ReviewRunStatus.CANCELLED))
            return response

    vcs = RecordingVcsGateway(pr_head=JOB.head_sha)

    _run(uow, CancellingGateway(_answers_with_a_finding()), vcs_gateway=vcs, incremental_review_enabled=True)

    run = _stored_run(uow)
    assert (run.status, run.tokens_used) == (ReviewRunStatus.CANCELLED, 42)
    assert (uow.findings.list_for_run(run.id), vcs.publications) == ([], [])
    stages = [step.stage for step in uow.review_run_steps.list_for_run(run.id)]
    assert ReviewRunStage.PUBLISHING not in stages


def test_a_failed_cancellation_write_fails_the_publishing_step() -> None:
    """Сбой записи отмены перед публикацией: прогон не бывает `failed` при одних
    `completed`-шагах (спека `review-pipeline`)."""
    uow = FakeUnitOfWork()
    _seed_run(uow)
    update = uow.review_runs.update

    def rejecting_cancel(run: ReviewRun, **kwargs: Any) -> None:
        if run.status is ReviewRunStatus.CANCELLED:
            raise RuntimeError("база не приняла отмену")
        update(run, **kwargs)

    uow.review_runs.update = rejecting_cancel  # type: ignore[method-assign]
    vcs = _PushDuringDiff(pr_head=JOB.head_sha, comparisons={(FRESH_HEAD, JOB.head_sha): CommitComparison.BEHIND})

    with pytest.raises(RuntimeError):
        _run(uow, ScriptedLlmGateway(_answers_with_a_finding()), vcs_gateway=vcs, incremental_review_enabled=True)

    assert _stored_run(uow).status is ReviewRunStatus.FAILED
    last = uow.review_run_steps.list_for_run(JOB.review_run_id)[-1]
    assert (last.stage, last.status, last.error_code) == (
        ReviewRunStage.PUBLISHING,
        ReviewRunStepStatus.FAILED,
        "INTERNAL_ERROR",
    )


def test_a_run_retargeted_and_superseded_at_once_is_an_ordinary_cancellation() -> None:
    """Прогон уже отменён сменой ветки, а head тоже другой: шага `publishing` нет, ack."""
    uow = FakeUnitOfWork()
    _seed_run(uow)

    class RetargetAndPush(_PushDuringDiff):
        def compare_commits(self, *args: Any) -> CommitComparison:
            uow.review_runs.update(replace(_stored_run(uow), status=ReviewRunStatus.CANCELLED))
            return super().compare_commits(*args)

    vcs = RetargetAndPush(pr_head=JOB.head_sha, comparisons={(FRESH_HEAD, JOB.head_sha): CommitComparison.BEHIND})

    _run(uow, ScriptedLlmGateway(_answers_with_a_finding()), vcs_gateway=vcs, incremental_review_enabled=True)

    run = _stored_run(uow)
    assert (run.status, run.tokens_used) == (ReviewRunStatus.CANCELLED, 42)
    stages = [step.stage for step in uow.review_run_steps.list_for_run(run.id)]
    assert ReviewRunStage.PUBLISHING not in stages


def test_a_run_cancelled_while_its_head_was_compared_is_acknowledged() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)

    class CancelledDuringCompare(RecordingVcsGateway):
        def compare_commits(self, *args: Any) -> CommitComparison:
            uow.review_runs.update(replace(_stored_run(uow), status=ReviewRunStatus.CANCELLED))
            return super().compare_commits(*args)

    vcs = CancelledDuringCompare(
        pr_head=FRESH_HEAD, comparisons={(FRESH_HEAD, JOB.head_sha): CommitComparison.BEHIND}
    )

    _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, incremental_review_enabled=True)

    assert _stored_run(uow).status is ReviewRunStatus.CANCELLED
    assert vcs.attempted_checks == []


def test_a_failed_gate_after_the_first_check_still_acknowledges() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = _superseded_vcs(CommitComparison.BEHIND)
    vcs.check_error = VcsError("check run не принят")

    _run(uow, ScriptedLlmGateway([]), vcs_gateway=vcs, incremental_review_enabled=True)

    assert _stored_run(uow).status is ReviewRunStatus.CANCELLED


def test_a_database_error_at_the_first_check_leaves_the_run_queued() -> None:
    """Отмену записать не удалось — сообщение стоит повторить (`ReviewNotStarted`, #157)."""
    uow = FakeUnitOfWork()
    _seed_run(uow)

    def broken(*_: Any, **__: Any) -> NoReturn:
        raise RuntimeError("база недоступна")

    uow.review_runs.update = broken  # type: ignore[method-assign]

    with pytest.raises(ReviewNotStarted):
        _run(
            uow,
            ScriptedLlmGateway([]),
            vcs_gateway=_superseded_vcs(CommitComparison.BEHIND),
            incremental_review_enabled=True,
        )

    assert _stored_run(uow).status is ReviewRunStatus.QUEUED


def test_without_the_flag_the_head_is_not_checked() -> None:
    uow = FakeUnitOfWork()
    _seed_run(uow)
    vcs = _superseded_vcs(CommitComparison.BEHIND)

    _run(uow, ScriptedLlmGateway(_answers_with_a_finding()), vcs_gateway=vcs)

    assert _stored_run(uow).status is ReviewRunStatus.COMPLETED
    assert vcs.compare_requests == []
    assert len(vcs.publications) == 1


def test_a_failed_head_check_does_not_open_the_breaker_before_publishing() -> None:
    """Настоящий адаптер с breaker'ом: два файла не прочитаны из-за обрывов (ревью это переживает),
    затем обрывается сверка head. Её отказ не должен стать третьим и закрыть публикацию."""
    github = FakeGitHub(JOB.repository_full_name, JOB.installation_id, app_private_key())
    github.open_pull(
        JOB.pull_request_number,
        base_sha=JOB.base_sha,
        head_sha=JOB.head_sha,
        head_files={"app/a.py": "a = 1\n", "app/b.py": "b = 1\n"},
    )
    down = httpx.ConnectError("обрыв")
    github.network_faults = [
        # Первый `contents` - правила на базе, следующие два - файлы на head.
        NetworkFault("GET", r".*/contents/.*", down, passes=1),
        NetworkFault("GET", r".*/contents/.*", down),
        # Первые два чтения PR - сверка при взятии задачи и метаданные контекста.
        NetworkFault("GET", r".*/pulls/\d+", down, passes=2),
    ]
    client = github.client()
    breaker = CircuitBreaker("github", BreakerPolicy(3, 60.0, 60.0), clock=lambda: 0.0)
    vcs = GitHubVcsGateway(
        GitHubAppAuth(APP_ID, github.private_key, client), client, sleep=lambda _: None, breaker=breaker
    )
    uow = FakeUnitOfWork()
    _seed_run(uow)

    _run(uow, ScriptedLlmGateway([review_response()]), vcs_gateway=vcs, incremental_review_enabled=True)

    assert github.network_faults == []
    assert _stored_run(uow).status is ReviewRunStatus.COMPLETED
    assert len(github.reviews_of(JOB.pull_request_number)) == 1

"""Регрессия инкрементального ревью: новый коммит не дублирует замечания к неизменённым строкам (#222).

Подписанный вебхук → API → база → очередь → воркер → модель → GitHub, несколько
push в один PR. Каждый push меняет код в другом месте: строка со старым
замечанием остаётся прежней, но может сдвинуться. Модель на каждом прогоне
снова находит старую проблему - как настоящая модель, которая видит файл целиком.
GitHub переносит тред на новую строку (`FakeGitHub.moved_threads`), отсев по
треду сверяет текущую строку треда с GitHub.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.application.ports.llm_gateway import LlmRequest, LlmResponse
from app.domain.entities import ReviewJob
from app.domain.enums import ReviewRunStatus, TriggerSource
from app.domain.ids import new_id
from app.domain.llm_usage import NO_USAGE
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.infrastructure.queue.rabbitmq import DLQ_NAME

from ..conftest import requires_broker, requires_db
from ..fakes.github_api import (
    INSTALLATION_ID,
    REPO_FULL_NAME,
    REPO_PROVIDER_ID,
    PullRequest,
)
from ..fakes.llm_gateway import (
    Scripted,
    ScriptedLlmGateway,
    finding_json,
    review_response,
    verification_response,
)
from .stack import Stack, deliver

pytestmark = [pytest.mark.integration, requires_db, requires_broker]

BASE = "e0" * 20
PR = 31
PATH = "app/payments.py"
OLD_PROBLEM = "Отказ бросается исключением."

# Коммит 1: проблема на строке 3.
V1 = """\
def charge(amount, balance):
    if amount > balance:
        raise ValueError("недостаточно средств")
    return balance - amount
"""
# Коммит 2: над функцией добавлены импорт и пустая строка - строка с raise
# не изменилась, но съехала на 5.
V2 = """\
import logging

def charge(amount, balance):
    if amount > balance:
        raise ValueError("недостаточно средств")
    return balance - amount
"""
# Коммит 3: ниже добавлена новая функция с новой проблемой (строка 9).
V3 = V2 + """\

def refund(amount):
    return float(amount) * 1.0
"""


def _push(stack: Stack, head_sha: str, code: str) -> PullRequest:
    return stack.github.open_pull(PR, base_sha=BASE, head_sha=head_sha, head_files={PATH: code})


def _old(line: int, severity: str = "critical") -> dict[str, object]:
    return finding_json(PATH, line, OLD_PROBLEM, category="correctness", severity=severity)


def _review(stack: Stack, pull: PullRequest, action: str, *findings: dict[str, object]) -> str:
    response = deliver(TestClient(stack.api()), pull, action=action)
    assert response.status_code == 202, response.text
    run_id: str = response.json()["id"]
    verdicts = [(f"F{i}", "keep") for i in range(1, len(findings) + 1)]
    stack.work(ScriptedLlmGateway([review_response(*findings), verification_response(*verdicts)]), 1)
    assert stack.run(run_id).status is ReviewRunStatus.COMPLETED
    assert stack.queue_depth(DLQ_NAME) == 0
    return run_id


def _comments(stack: Stack) -> list[list[tuple[str, int]]]:
    """Inline-комментарии каждого ревью PR по порядку."""
    return [[(c.path, c.line) for c in r.comments] for r in stack.github.reviews_of(PR)]


def _move_first_thread(stack: Stack, line: int) -> None:
    (first, *_) = stack.github.reviews_of(PR)
    (comment,) = first.comments
    stack.github.moved_threads[f"T_{comment.id}"] = line


def test_commit_that_shifts_an_unchanged_line_does_not_repeat_its_finding(stack: Stack) -> None:
    """Строку с замечанием сдвинул коммит выше по файлу: второго комментария нет, gate - `failure`."""
    first_run = _review(stack, _push(stack, "e1" * 20, V1), "opened", _old(3))
    _move_first_thread(stack, 5)

    second_run = _review(stack, _push(stack, "e2" * 20, V2), "synchronize", _old(5))

    assert _comments(stack) == [[(PATH, 3)], []]
    (covered,) = stack.findings(second_run)
    (original,) = stack.findings(first_run)
    assert covered.covered_by_finding_id == original.id
    # На каждом push «Идёт ревью», затем итог.
    assert [c.conclusion for c in stack.github.check_runs] == [None, "failure", None, "failure"]


def test_new_problem_in_a_later_commit_is_published_alone(stack: Stack) -> None:
    """Третий коммит добавил новую проблему: публикуется только она, старая - ни разу больше."""
    _review(stack, _push(stack, "e1" * 20, V1), "opened", _old(3))
    _move_first_thread(stack, 5)
    _review(stack, _push(stack, "e2" * 20, V2), "synchronize", _old(5))

    new_problem = finding_json(PATH, 9, "Деньги во float.", category="correctness", severity="high")
    _review(stack, _push(stack, "e3" * 20, V3), "synchronize", _old(5), new_problem)

    assert _comments(stack) == [[(PATH, 3)], [], [(PATH, 9)]]


def test_lower_severity_restatement_of_the_old_finding_is_not_a_new_comment(stack: Stack) -> None:
    """Модель на новом коммите оценила ту же проблему мягче: комментарий не повторяется."""
    _review(stack, _push(stack, "e1" * 20, V1), "opened", _old(3))
    _move_first_thread(stack, 5)

    _review(stack, _push(stack, "e2" * 20, V2), "synchronize", _old(5, severity="medium"))

    assert _comments(stack) == [[(PATH, 3)], []]


def test_finding_on_a_line_the_commit_did_change_is_published_again(stack: Stack) -> None:
    """Контроль: строку с замечанием изменили (тред устарел) - замечание к новой версии строки
    публикуется, отсев не прячет проблему, которую не исправили."""
    _review(stack, _push(stack, "e1" * 20, V1), "opened", _old(3))
    (first,) = stack.github.reviews_of(PR)
    stack.github.outdated_threads.add(f"T_{first.comments[0].id}")
    changed = V1.replace('ValueError("недостаточно средств")', 'RuntimeError("мало денег")')

    _review(stack, _push(stack, "e2" * 20, changed), "synchronize", _old(3))

    assert _comments(stack) == [[(PATH, 3)], [(PATH, 3)]]


# --- вытеснение новым push (change `incremental-review`) ----------------------


@dataclass
class _PushingLlmGateway(ScriptedLlmGateway):
    """Модель, пока которая думает над первым запросом, в PR пушат новые коммиты."""

    push: Callable[[], None] | None = None

    def complete[T: BaseModel](self, request: LlmRequest[T]) -> LlmResponse[T]:
        if self.push is not None:
            push, self.push = self.push, None
            push()
        return super().complete(request)


def test_three_pushes_during_analysis_publish_only_the_last_head(stack: Stack) -> None:
    """E2E-03: пока прогон первого коммита ждёт модель, приходят ещё два push. Приём прогоны не
    отменяет, воркер отменяет оба прежних, ревью публикует только последний."""
    stack.settings = stack.settings.model_copy(update={"incremental_review_enabled": True})
    client = TestClient(stack.api())
    heads = ("e1" * 20, "e2" * 20, "e3" * 20)
    for parent, head in zip((BASE, *heads), heads, strict=False):
        stack.github.commit(head, parent=parent)
    run_ids: list[str] = []

    def push(head: str, code: str, action: str) -> None:
        response = deliver(client, _push(stack, head, code), action=action)
        assert response.status_code == 202, response.text
        run_ids.append(response.json()["id"])

    def push_two_more() -> None:
        push(heads[1], V2, "synchronize")
        push(heads[2], V3, "synchronize")
        # Приём прогон прежнего head не отменил.
        assert stack.run(run_ids[0]).status is ReviewRunStatus.ANALYSING

    push(heads[0], V1, "opened")
    llm = _PushingLlmGateway(
        [
            review_response(_old(3)),
            verification_response(("F1", "keep")),
            review_response(_old(5)),
            verification_response(("F1", "keep")),
        ],
        push=push_two_more,
    )

    stack.work(llm, 3)

    assert [stack.run(run_id).status for run_id in run_ids] == [
        ReviewRunStatus.CANCELLED,
        ReviewRunStatus.CANCELLED,
        ReviewRunStatus.COMPLETED,
    ]
    assert [review.commit_id for review in stack.github.reviews_of(PR)] == [heads[2]]
    assert _comments(stack) == [[(PATH, 5)]]
    assert len(llm.requests) == 4
    assert stack.steps(run_ids[1]) == []
    last = {check.head_sha: check.status for check in stack.github.check_runs}
    assert last == dict.fromkeys(heads, "completed")
    assert stack.queue_depth(DLQ_NAME) == 0


def test_deliveries_of_two_pushes_in_reverse_order_keep_the_run_of_the_last_head(stack: Stack) -> None:
    """Доставка B получила метаданные до push C, а прогон записала позже прогона C: приём C не
    отменяет, воркер отменяет B, check run на head C ставит прогон C."""
    stack.settings = stack.settings.model_copy(update={"incremental_review_enabled": True})
    client = TestClient(stack.api())
    head_b, head_c = "e1" * 20, "e2" * 20
    stack.github.commit(head_b, parent=BASE)
    stack.github.commit(head_c, parent=head_b)
    response_c = deliver(client, _push(stack, head_c, V2), action="synchronize")
    pull_c = stack.github.pulls[PR]
    # Метаданные, прочитанные доставкой B до push C.
    response_b = deliver(client, _push(stack, head_b, V1), action="synchronize")
    stack.github.pulls[PR] = pull_c
    assert (response_c.status_code, response_b.status_code) == (202, 202)
    run_c, run_b = response_c.json()["id"], response_b.json()["id"]

    stack.work(ScriptedLlmGateway([review_response(_old(5)), verification_response(("F1", "keep"))]), 2)

    assert stack.run(run_c).status is ReviewRunStatus.COMPLETED
    assert stack.run(run_b).status is ReviewRunStatus.CANCELLED
    assert [review.commit_id for review in stack.github.reviews_of(PR)] == [head_c]
    assert [(c.head_sha, c.conclusion) for c in stack.github.check_runs] == [
        (head_c, None),
        (head_c, "failure"),
        (head_b, "failure"),
    ]
    assert stack.queue_depth(DLQ_NAME) == 0


def test_a_rollback_read_with_a_lag_does_not_leave_the_check_in_progress(stack: Stack) -> None:
    """Push A, push B, force-push назад на A: приём ставит на A «Идёт ревью», а отставший
    `GET pulls/{n}` воркера ещё отдаёт B - прогон отменён, и check получает итог."""
    stack.settings = stack.settings.model_copy(update={"incremental_review_enabled": True})
    client = TestClient(stack.api())
    head_a, head_b = "e1" * 20, "e2" * 20
    stack.github.commit(head_a, parent=BASE)
    stack.github.commit(head_b, parent=head_a)
    response_a = deliver(client, _push(stack, head_a, V1), action="opened")
    response_b = deliver(client, _push(stack, head_b, V2), action="synchronize")
    assert (response_a.status_code, response_b.status_code) == (202, 202)
    pull_b = stack.github.pulls[PR]
    stack.work(ScriptedLlmGateway([review_response()]), 2)
    assert stack.run(response_a.json()["id"]).status is ReviewRunStatus.CANCELLED

    rollback = deliver(client, _push(stack, head_a, V1), action="synchronize")
    assert rollback.status_code == 202, rollback.text
    assert stack.github.check_runs[-1].status == "in_progress"
    stack.github.pulls[PR] = pull_b
    stack.work(ScriptedLlmGateway([]), 1)

    assert stack.run(rollback.json()["id"]).status is ReviewRunStatus.CANCELLED
    last = stack.github.check_runs[-1]
    assert (last.head_sha, last.status, last.conclusion) == (head_a, "completed", "failure")
    assert stack.queue_depth(DLQ_NAME) == 0


# --- только непроверенные hunk'и (change `incremental-review`) -----------------

OTHER = "app/refunds.py"
REFUND = "def refund(amount):\n    return amount\n"


def _incremental(stack: Stack) -> None:
    stack.settings = stack.settings.model_copy(update={"incremental_review_enabled": True})


def _push_files(stack: Stack, head_sha: str, files: dict[str, str]) -> PullRequest:
    return stack.github.open_pull(PR, base_sha=BASE, head_sha=head_sha, head_files=files)


def _run_once(stack: Stack, pull: PullRequest, action: str, *findings: dict[str, object]) -> tuple[str, ScriptedLlmGateway]:
    """Доставка и один проход воркера; модель без ответов - значит, звать её не должны."""
    response = deliver(TestClient(stack.api()), pull, action=action)
    assert response.status_code == 202, response.text
    run_id: str = response.json()["id"]
    script: list[Scripted | LlmResponse[Any] | Exception] = [review_response(*findings)]
    if findings:
        script.append(verification_response(*((f"F{i}", "keep") for i in range(1, len(findings) + 1))))
    llm = ScriptedLlmGateway(script)
    stack.work(llm, 1)
    assert stack.run(run_id).status is ReviewRunStatus.COMPLETED
    assert stack.queue_depth(DLQ_NAME) == 0
    return run_id, llm


def _shown_paths(stack: Stack, run_id: str) -> list[str]:
    return [item["path"] for item in stack.context_body(run_id)["diff"]]


def test_a_push_of_a_lock_file_only_skips_the_model_and_keeps_the_gate(stack: Stack) -> None:
    _incremental(stack)
    _run_once(stack, _push_files(stack, "e1" * 20, {PATH: V1}), "opened", _old(3))
    # Находка держит hunk на перепроверке, пока модель не пройдёт его без неё.
    _run_once(stack, _push_files(stack, "e2" * 20, {PATH: V1}), "synchronize")

    pull = _push_files(stack, "e3" * 20, {PATH: V1, "uv.lock": "version = 1\n"})
    run_id, llm = _run_once(stack, pull, "synchronize")

    assert llm.requests == []
    assert stack.run(run_id).tokens_used == 0
    assert len(stack.github.reviews_of(PR)) == 2
    last = stack.github.check_runs[-1]
    assert (last.head_sha, last.conclusion) == ("e3" * 20, "failure")


def test_a_push_changing_one_file_sends_the_model_only_that_file(stack: Stack) -> None:
    _incremental(stack)
    _run_once(stack, _push_files(stack, "e1" * 20, {PATH: V1, OTHER: REFUND}), "opened")

    pull = _push_files(stack, "e2" * 20, {PATH: V1, OTHER: REFUND + "\nLIMIT = 10\n"})
    run_id, _ = _run_once(stack, pull, "synchronize")

    assert _shown_paths(stack, run_id) == [OTHER]


def test_a_reverted_file_is_reviewed_again_when_it_comes_back(stack: Stack) -> None:
    _incremental(stack)
    _run_once(stack, _push_files(stack, "e1" * 20, {PATH: V1, OTHER: REFUND}), "opened")
    _, llm = _run_once(stack, _push_files(stack, "e2" * 20, {PATH: V1}), "synchronize")
    assert llm.requests == []

    run_id, _ = _run_once(stack, _push_files(stack, "e3" * 20, {PATH: V1, OTHER: REFUND}), "synchronize")

    assert _shown_paths(stack, run_id) == [OTHER]


def test_a_manual_run_on_a_covered_head_reviews_the_whole_diff(stack: Stack) -> None:
    _incremental(stack)
    head = "e1" * 20
    first_run, _ = _run_once(stack, _push_files(stack, head, {PATH: V1, OTHER: REFUND}), "opened")
    first = stack.run(first_run)
    now = datetime.now(UTC)
    manual = replace(
        first, id=new_id(), trigger=TriggerSource.MANUAL, status=ReviewRunStatus.QUEUED,
        created_at=now, updated_at=now, last_progress_at=now,
    )
    manual = replace(manual, model=None, tokens_used=None, usage=NO_USAGE, duration_seconds=None)
    with SqlAlchemyUnitOfWork(stack.engine) as work:
        work.review_runs.add(manual)
        work.commit()
    assert first.base_sha is not None
    stack.container().job_queue().enqueue(
        ReviewJob(
            id=new_id(), review_run_id=manual.id, event_type="pull_request", action="opened",
            installation_id=INSTALLATION_ID, repository_provider_id=REPO_PROVIDER_ID,
            repository_full_name=REPO_FULL_NAME, pull_request_number=PR, head_sha=head, base_sha=first.base_sha,
        )
    )
    llm = ScriptedLlmGateway([review_response()])

    stack.work(llm, 1)

    assert stack.run(manual.id).status is ReviewRunStatus.COMPLETED
    assert sorted(_shown_paths(stack, str(manual.id))) == [PATH, OTHER]

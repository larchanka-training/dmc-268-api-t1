"""Эндпоинт `POST /api/v1/webhooks/{provider}` на TestClient с фейками в контейнере.

Контейнеры подменяются целиком: `app.state.container` получает заглушку с
фейковыми портами, поэтому тесты отвечают на вопрос «что делает HTTP-слой» —
подпись, коды ответов, маппинг исходов use case в ответы ручки —
и не трогают базу и брокер. Подписи считаются здесь независимо
(hmac + hashlib), а не функцией `verify_hmac`, чтобы тест не сверял
реализацию с ней же.
"""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, replace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from httpx2 import Client, Response
from pydantic import ValidationError

from app.api.factory import create_app
from app.api.schemas import UTC_DATETIME_PATTERN, ReviewJob
from app.config import Settings
from app.domain.entities import MergeRequest, PublishedComment, ReviewRun
from app.domain.enums import (
    CommentKind,
    MergeRequestState,
    Provider,
    ReviewRunStatus,
    TriggerSource,
)
from app.domain.vcs_errors import VcsError

from ..fakes import (
    NOW,
    REGISTERED_PROVIDER_ID,
    FakeQueue,
    FakeUow,
    FakeVcs,
    webhook_payload,
)
from ..fakes.run_outcome import RecordingRunOutcome

SECRET = "test-webhook-secret"
SIGNATURE_HEADER = "X-Hub-Signature-256"
EVENT_HEADER = "X-GitHub-Event"


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@dataclass
class StubContainer:
    """Тот же интерфейс, что у `Container`, но с фейками вместо адаптеров."""

    settings: Settings
    uow: FakeUow
    vcs: FakeVcs
    queue: FakeQueue
    outcome: RecordingRunOutcome

    def unit_of_work(self) -> FakeUow:
        return self.uow

    def vcs_gateway(self) -> FakeVcs:
        return self.vcs

    def job_queue(self) -> FakeQueue:
        return self.queue

    def run_outcome(self) -> RecordingRunOutcome:
        return self.outcome


def make_client(
    uow: FakeUow | None = None,
    vcs: FakeVcs | None = None,
    queue: FakeQueue | None = None,
    outcome: RecordingRunOutcome | None = None,
    secret: str = SECRET,
    registered: bool = True,
    incremental: bool = False,
) -> tuple[TestClient, StubContainer]:
    settings = Settings(
        database_url="postgresql+psycopg://test:test@localhost/test",
        rabbitmq_url="amqp://guest:guest@localhost//",
        github_webhook_secret=secret,
        incremental_review_enabled=incremental,
    )
    uow = uow if uow is not None else FakeUow()
    if registered:
        from app.domain.enums import Provider

        from ..fakes import REGISTERED_PROVIDER_ID, a_repository

        uow.repositories.add(a_repository())
        assert (Provider.GITHUB, REGISTERED_PROVIDER_ID) in uow.repositories.stored
    container = StubContainer(
        settings=settings,
        uow=uow,
        vcs=vcs if vcs is not None else FakeVcs(),
        queue=queue if queue is not None else FakeQueue(),
        outcome=outcome if outcome is not None else RecordingRunOutcome(),
    )
    app = create_app(settings)
    app.state.container = container
    return TestClient(app), container


def post_webhook(
    client: Client,
    action: str = "opened",
    *,
    signature: str | None = "auto",
    body: bytes | None = None,
    provider: str = "github",
    event: str | None = "pull_request",
) -> Response:
    if body is None:
        body = json.dumps(webhook_payload(action)).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if signature == "auto":
        headers[SIGNATURE_HEADER] = sign(body)
    elif signature is not None:
        headers[SIGNATURE_HEADER] = signature
    if event is not None:
        headers[EVENT_HEADER] = event
    return client.post(f"/api/v1/webhooks/{provider}", content=body, headers=headers)


def test_valid_opened_returns_202_with_review_job_projection() -> None:
    client, container = make_client()
    response = post_webhook(client, "opened")
    assert response.status_code == 202
    (run,) = container.uow.review_runs.added
    job = response.json()
    assert job["id"] == str(run.id)
    assert job["provider"] == "github"
    assert job["status"] == "queued"
    assert job["trigger"] == "webhook"
    assert job["head_commit_sha"] == run.head_sha
    # Тело — модель ReviewJob целиком: все поля, время в UTC с `Z`.
    assert set(job) == set(ReviewJob.model_fields)
    assert ReviewJob.model_validate(job).id == run.id
    for key in ("created_at", "updated_at", "last_progress_at"):
        assert re.fullmatch(UTC_DATETIME_PATTERN, job[key]), job[key]
    assert container.uow.commits == 1
    assert len(container.queue.jobs) == 1


def test_valid_synchronize_returns_202_and_enqueues_job() -> None:
    client, container = make_client()
    response = post_webhook(client, "synchronize")
    assert response.status_code == 202
    assert container.queue.jobs[-1].action == "synchronize"


def test_duplicate_delivery_returns_202_with_existing_review_job() -> None:
    """Контракт: «ReviewJob создан или найден существующий»."""
    client, container = make_client()
    first = post_webhook(client, "opened")
    (existing,) = container.uow.review_runs.added

    second = post_webhook(client, "opened")
    assert second.status_code == 202
    assert second.json()["id"] == str(existing.id)
    assert second.json()["id"] == first.json()["id"]
    assert len(container.uow.review_runs.added) == 1
    assert len(container.queue.jobs) == 1


def test_missing_signature_is_rejected_with_401() -> None:
    client, container = make_client()
    response = post_webhook(client, "opened", signature=None)
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "WEBHOOK_SIGNATURE_INVALID"
    assert container.uow.review_runs.added == []
    assert container.queue.jobs == []


def test_wrong_signature_is_rejected_with_401() -> None:
    client, container = make_client()
    response = post_webhook(client, "opened", signature=sign(b"other body"))
    assert response.status_code == 401
    assert container.uow.review_runs.added == []
    assert container.queue.jobs == []


def test_signature_without_sha256_prefix_is_rejected_with_401() -> None:
    client, _ = make_client()
    body = json.dumps(webhook_payload()).encode("utf-8")
    response = post_webhook(client, signature=sign(body)[len("sha256=") :], body=body)
    assert response.status_code == 401


def test_signature_is_checked_before_the_body_is_parsed() -> None:
    """Неверная подпись + тело не JSON — 401, а не ошибка разбора."""
    client, container = make_client()
    response = post_webhook(client, signature=sign(b"wrong key"), body=b"not json at all")
    assert response.status_code == 401
    assert container.queue.jobs == []


def test_valid_signature_with_non_json_body_is_ignored() -> None:
    client, container = make_client()
    response = post_webhook(client, body=b"not json at all")
    assert response.status_code == 202
    assert response.json() == {"status": "ignored"}
    assert container.uow.review_runs.added == []


def test_valid_signature_with_non_dict_json_is_ignored() -> None:
    client, _ = make_client()
    response = post_webhook(client, body=b"[1, 2, 3]")
    assert response.status_code == 202
    assert response.json() == {"status": "ignored"}


def test_signed_delivery_of_another_event_type_is_ignored() -> None:
    """Тип события — заголовок, а не форма payload'а: тело `pull_request_target`
    неотличимо от `pull_request`, но прогон создаёт только `pull_request`."""
    client, container = make_client()
    response = post_webhook(client, "opened", event="pull_request_target")
    assert response.status_code == 202
    assert response.json() == {"status": "ignored"}
    assert container.uow.review_runs.added == []
    assert container.queue.jobs == []


def test_delivery_without_event_header_is_ignored() -> None:
    client, container = make_client()
    response = post_webhook(client, "opened", event=None)
    assert response.status_code == 202
    assert response.json() == {"status": "ignored"}
    assert container.uow.review_runs.added == []
    assert container.queue.jobs == []


def test_foreign_event_is_ignored_before_the_body_is_parsed() -> None:
    """Чужое событие отсекается до разбора: не-JSON тело всё равно ignored."""
    client, container = make_client()
    response = post_webhook(client, event="issue_comment", body=b"not json at all")
    assert response.status_code == 202
    assert response.json() == {"status": "ignored"}
    assert container.queue.jobs == []


def test_reopened_returns_202_ignored_without_records() -> None:
    client, container = make_client()
    response = post_webhook(client, "reopened")
    assert response.status_code == 202
    assert response.json() == {"status": "ignored"}
    assert container.uow.merge_requests.added == []
    assert container.uow.review_runs.added == []
    assert container.queue.jobs == []


def test_unregistered_repository_returns_202_ignored() -> None:
    client, container = make_client(registered=False)
    response = post_webhook(client, "opened")
    assert response.status_code == 202
    assert response.json() == {"status": "ignored"}
    assert container.uow.review_runs.added == []
    assert container.queue.jobs == []
    # Записи нет — репозиторий не наш: проверку на его PR не ставим.
    assert container.vcs.calls == []


@pytest.mark.parametrize("action", ["opened", "synchronize"])
def test_disconnected_repository_returns_202_ignored_and_passes_the_merge_gate(action: str) -> None:
    """Выключенный `DELETE /repositories/{id}` — запись осталась, ревью нет. На head одна
    проверка `success`: обязательная проверка в ruleset не держит PR в «Expected»."""
    from ..fakes import REPO_FULL_NAME, a_repository

    uow = FakeUow()
    disconnected = replace(a_repository(), connected_at=None)
    uow.repositories.add(disconnected)
    client, container = make_client(uow=uow, registered=False)

    response = post_webhook(client, action)

    assert response.status_code == 202
    assert response.json() == {"status": "ignored"}
    assert container.uow.merge_requests.added == []
    assert container.uow.review_runs.added == []
    assert container.queue.jobs == []
    head_sha = webhook_payload(action)["pull_request"]["head"]["sha"]
    assert container.vcs.calls == [("check", REPO_FULL_NAME, head_sha, "success")]
    assert [check.title for _, check in container.vcs.checks] == ["Ревью выключено в сервисе"]
    assert list(container.uow.repositories.stored.values()) == [disconnected]


def test_a_github_failure_on_the_disabled_check_is_still_202_ignored(caplog) -> None:
    """Проверка выключенного — best-effort: сбой GitHub не даёт 502 и переотправки доставки."""
    from ..fakes import a_repository

    uow = FakeUow()
    uow.repositories.add(replace(a_repository(), connected_at=None))
    client, container = make_client(uow=uow, registered=False, vcs=FakeVcs(error=VcsError("HTTP 503")))

    response = post_webhook(client, "opened")

    assert response.status_code == 202
    assert response.json() == {"status": "ignored"}
    assert [call[0] for call in container.vcs.calls] == ["check"]
    assert container.uow.review_runs.added == []
    assert "check run паузы ревью репозитория" in caplog.text


def test_vcs_failure_returns_502_without_records() -> None:
    client, container = make_client(
        uow=FakeUow(), vcs=FakeVcs(error=VcsError("HTTP 502"))
    )
    response = post_webhook(client, "opened")
    assert response.status_code == 502
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "SCM_UNAVAILABLE"
    assert container.uow.review_runs.added == []
    assert container.queue.jobs == []


def test_unsupported_provider_returns_501() -> None:
    """GitLab приёмником ещё не поддержан: маршрут контрактный, адаптера нет."""
    client, container = make_client()
    response = post_webhook(client, "opened", provider="gitlab")
    assert response.status_code == 501
    assert response.json()["code"] == "PROVIDER_NOT_SUPPORTED"
    assert container.uow.review_runs.added == []
    assert container.queue.jobs == []


def test_empty_secret_does_not_reach_the_endpoint() -> None:
    """Пустой секрет отклоняется на старте настроек: приложение без секрета
    не поднимается, «валидная» подпись с пустым ключом невозможна by design."""
    with pytest.raises(ValidationError):
        Settings(
            database_url="postgresql+psycopg://test:test@localhost/test",
            rabbitmq_url="amqp://guest:guest@localhost//",
            github_webhook_secret="",
        )


# --- pull_request_review_thread: отметка закрытия треда ---------------------------

ROOT_COMMENT_ID = "77"


def thread_payload(action: str = "resolved") -> dict[str, object]:
    """Тред с комментарием, который опубликовал сервис, в PR из `webhook_payload`."""
    pull_request_event = webhook_payload("opened")
    return {
        "action": action,
        "thread": {"comments": [{"id": int(ROOT_COMMENT_ID)}]},
        "pull_request": pull_request_event["pull_request"],
        "repository": pull_request_event["repository"],
        "installation": pull_request_event["installation"],
    }


def with_published_thread(uow: FakeUow) -> PublishedComment:
    """Запрос на изменение и корневой inline-комментарий сервиса в нём."""
    repository = uow.repositories.find_by_provider(Provider.GITHUB, REGISTERED_PROVIDER_ID)
    assert repository is not None
    pull_request = webhook_payload("opened")["pull_request"]
    merge_request_id = uuid4()
    uow.merge_requests.add(
        MergeRequest(
            id=merge_request_id,
            repository_id=repository.id,
            number=pull_request["number"],
            title="t",
            description="",
            author="a",
            source_branch="s",
            target_branch="t",
            head_sha=pull_request["head"]["sha"],
            state=MergeRequestState.OPEN,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    # Тред оставил завершённый прогон на текущем head: по нему пересчитывается gate (#222).
    run = ReviewRun(
        id=uuid4(),
        merge_request_id=merge_request_id,
        head_sha=pull_request["head"]["sha"],
        status=ReviewRunStatus.COMPLETED,
        trigger=TriggerSource.WEBHOOK,
        last_progress_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    uow.review_runs.add(run)
    # Прогон - состояние до вебхука, а не запись приёма: тесты сверяют `added` с приёмом.
    uow.review_runs.added.clear()
    comment = PublishedComment(
        id=uuid4(),
        review_run_id=run.id,
        provider_comment_id=ROOT_COMMENT_ID,
        kind=CommentKind.INLINE,
        published_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    uow.published_comments.add(comment)
    return comment


def post_thread_event(client: Client, action: str = "resolved") -> Response:
    body = json.dumps(thread_payload(action)).encode("utf-8")
    return post_webhook(client, body=body, event="pull_request_review_thread")


def test_thread_resolved_on_github_is_acknowledged_and_recorded() -> None:
    """Сценарий «Тред закрыт вручную на GitHub» (webhook-intake)."""
    client, container = make_client()
    comment = with_published_thread(container.uow)

    response = post_thread_event(client, "resolved")

    assert response.status_code == 202
    assert response.json() == {"status": "acknowledged"}
    stored = container.uow.published_comments.get(comment.id)
    assert stored is not None and stored.thread_resolved is True
    assert container.uow.review_runs.added == []
    assert container.queue.jobs == []


def test_thread_event_with_vcs_failure_is_502_scm_unavailable() -> None:
    client, container = make_client(vcs=FakeVcs(error=VcsError("HTTP 502")))
    with_published_thread(container.uow)

    response = post_thread_event(client, "resolved")

    assert response.status_code == 502
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "SCM_UNAVAILABLE"


@pytest.mark.parametrize(("incremental", "status"), [(True, 502), (False, 202)])
def test_the_incremental_review_flag_reaches_the_intake(incremental: bool, status: int) -> None:
    """Метаданные отстают от `synchronize` (D9): с флагом — 502 для повтора, без него — приём."""
    client, container = make_client(incremental=incremental)
    body = json.dumps(webhook_payload("synchronize")).encode()

    response = client.post(
        "/api/v1/webhooks/github",
        content=body,
        headers={SIGNATURE_HEADER: sign(body), EVENT_HEADER: "pull_request"},
    )

    assert response.status_code == status, response.text
    assert len(container.queue.jobs) == (0 if incremental else 1)

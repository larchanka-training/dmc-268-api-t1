"""Шлюз к системе контроля версий.

Структурный протокол: адаптер никогда не импортирует этот модуль, и у слоя
инфраструктуры нет compile-time зависимости от слоя приложения. Каждая
сигнатура говорит в доменных типах: ниже нет ни httpx, ни GitHub.

Каждый метод принимает `installation_id` из payload'а вебхука: один сервис
работает с любым числом репозиториев без настройки инсталляции в конфигурации
(design `add-webhook-intake-and-vcs-gateway`, решение D2). Метода
`request_reviewer` нет и не будет: бот никогда не назначается нашей системой.

`VcsError` — общая шапка сбоев VCS, которую ловит вызывающий (по спеке вебхук
отвечает 502 на любой сбой VCS). Живёт в домене (`app.domain.vcs_errors`):
оттуда её импортируют и слой приложения, и адаптеры, не завися друг от друга.
"""

from typing import Protocol
from uuid import UUID

from app.application.ports.vcs_review import (
    InlineCommentDraft,
    MergeGateCheck,
    PullRequestReviewPublication,
    ReviewThreadState,
)
from app.domain.entities import PRMetadata
from app.domain.enums import CommitComparison

CHECK_RUN_NAME = "dmc-268-ai-review"


class VcsGateway(Protocol):
    def fetch_diff(
        self, repo_full_name: str, base_sha: str, head_sha: str, installation_id: int, *, max_bytes: int
    ) -> str:
        """Unified diff пары коммитов base...head как есть, строкой.

        Пара SHA берётся из сообщения задачи, а не актуальный head `/pulls/{n}`:
        между доставкой вебхука и обработкой мог прийти `synchronize` — воркер
        обязан ревьюить тот коммит, для которого создан прогон.

        Размер диффа задаёт автор PR, поэтому лимит `max_bytes` соблюдается во
        время загрузки: тело больше лимита не дочитывается —
        `VcsFileTooLargeError`. Достаёт дифф только воркер; приём вебхука его не
        запрашивает.
        """
        ...

    def fetch_pr_metadata(
        self, repo_full_name: str, pr_number: int, installation_id: int, *, best_effort: bool = False
    ) -> PRMetadata:
        """Свежие метаданные; базовый коммит берётся только отсюда.

        `best_effort` — вызывающий переживает сбой: отказ не идёт в счёт breaker'а, чтобы
        необязательный запрос не разомкнул его перед обязательным.
        """
        ...

    def compare_commits(
        self, repo_full_name: str, base_sha: str, head_sha: str, installation_id: int
    ) -> CommitComparison:
        """Где `head_sha` относительно `base_sha` (compare `base...head`).

        `BEHIND` — `head_sha` предок `base_sha`, `AHEAD` — наоборот, `DIVERGED` — истории
        разошлись (force-push). Коммита нет — `VcsNotFoundError`; прочие сбои и
        непонятный ответ — `VcsError`. Сравнение необязательно для ревью: отказ не идёт в
        счёт breaker'а.
        """
        ...

    def fetch_pr_commit_messages(
        self, repo_full_name: str, pr_number: int, installation_id: int
    ) -> tuple[str, ...]:
        """Сообщения коммитов PR от нового к старому - не больше, чем отдаёт VCS.

        GitHub отдаёт не больше 250 коммитов PR, и это самые старые: на более
        длинном PR новые коммиты не приходят. Крайний случай, не обходится.

        Текст автора PR: в пакет контекста он попадает только блоком
        недоверенных данных (change `add-llm-gateway`).
        """
        ...

    def fetch_file(
        self, repo_full_name: str, path: str, sha: str, installation_id: int, *, max_bytes: int
    ) -> str | None:
        """Содержимое файла на коммите `sha` или `None`, если файла там нет.

        Отсутствие — штатный исход (у репозитория нет `.review/rules.md`), а не
        сбой: `VcsError` означает, что VCS ответить не смогла. Путь и размер
        файла задаёт автор PR, поэтому лимит `max_bytes` соблюдается во время
        загрузки, а не после: тело больше лимита не дочитывается —
        `VcsFileTooLargeError`.
        """
        ...

    def resolve_branch_sha(self, repo_full_name: str, branch: str, installation_id: int) -> str:
        """Sha коммита, на который сейчас указывает ветка `branch`.

        Кэш правил репозитория ключуется коммитом, а не веткой: так видно,
        изменился ли файл. Репозитория нет или он недоступен установке —
        `VcsNotFoundError`; ветки нет и прочие сбои — `VcsError`.
        """
        ...

    def publish_pull_request_review(
        self,
        repo_full_name: str,
        pr_number: int,
        head_sha: str,
        installation_id: int,
        summary_body: str,
        inline_comments: tuple[InlineCommentDraft, ...],
        *,
        review_run_id: UUID,
    ) -> PullRequestReviewPublication:
        """Один review на прогон: сводка и пакет инлайн-комментариев.

        Без дублей: ответ на создание не пришёл - адаптер ищет ревью прогона
        `review_run_id` на хостинге и создаёт заново, только если его нет;
        попытки кончились - `VcsError`. id сводки возвращается, как только ревью создано; id
        inline-комментария, который хостинг не отдал, - `None`.
        """
        ...

    def find_published_review(
        self,
        repo_full_name: str,
        pr_number: int,
        installation_id: int,
        inline_comments: tuple[InlineCommentDraft, ...],
        *,
        review_run_id: UUID,
    ) -> PullRequestReviewPublication | None:
        """Ревью прогона `review_run_id`, уже опубликованное ботом на хостинге; `None` - его нет.

        Inline-комментарии ревью сопоставляются с черновиками по файлу, стороне и
        строке, как при публикации; черновик без пары - `None`. Сбой хостинга - `VcsError`.
        """
        ...

    def fetch_review_threads_state(
        self,
        repo_full_name: str,
        pr_number: int,
        installation_id: int,
        provider_comment_ids: frozenset[str],
    ) -> dict[str, ReviewThreadState]:
        """Состояние треда на хостинге по id его корневого комментария.

        Все треды PR - одним запросом с пагинацией. Комментария, которого
        хостинг не нашёл (удалён), в ответе нет.
        """
        ...

    def set_merge_gate_check(
        self,
        repo_full_name: str,
        head_sha: str,
        installation_id: int,
        check: MergeGateCheck,
        *,
        run_id: UUID | None = None,
    ) -> None:
        """Check run на head коммита — блокировка мерджа при conclusion=failure.

        `conclusion` `None` — ревью идёт (`in_progress`). `run_id` — прогон, по которому
        выставлен check: на его экран в кабинете ведёт ссылка из check run.
        """
        ...

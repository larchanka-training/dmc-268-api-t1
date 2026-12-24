"""Песочница воркера: входы, модели и CLI.

Без инфраструктуры и сети: модель - оракул, сценарий или заглушка, GitHub -
`FakeGitHub`. Идут под обычным `uv run pytest`.
"""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from pydantic import BaseModel

from app.application.ports.llm_gateway import LlmRequest, LlmResponse
from app.domain.entities import ReviewJob, ReviewRun
from app.domain.enums import ReviewRunStatus
from app.infrastructure.prompts import DEFAULT_PROMPTS_DIR
from app.infrastructure.queue.rabbitmq import to_wire_message
from app.infrastructure.vcs.github import GitHubVcsGateway
from app.infrastructure.vcs.github_auth import GitHubAppAuth
from app.worker.factory import (
    Worker,
    build_review_handler,
    context_limits,
    llm_limits,
    load_checked_prompt_texts,
)

from ..eval.rules.corpus import CORPUS_DIR, load_case
from ..eval.rules.oracle import OracleLlmGateway
from ..fakes.github_api import (
    APP_ID,
    INSTALLATION_ID,
    REPO_FULL_NAME,
    FakeGitHub,
    app_private_key,
)
from ..fakes.llm_gateway import (
    Scripted,
    ScriptedLlmGateway,
    finding_json,
    load_llm_script,
    review_response,
    verification_response,
)
from ..fakes.queue import FakeChannel, FakeConnection
from ..fakes.unit_of_work import FakeUnitOfWork
from .__main__ import main
from .inputs import from_case, from_git, load_case_file
from .worker import (
    SandboxConfig,
    _Delivery,
    _Deps,
    _seed_repository,
    build_settings,
    run_sandbox,
    seed_case,
)

REPO_ROOT = Path(__file__).parents[2]
EXAMPLES = Path(__file__).parent / "examples"
SCRIPT = EXAMPLES / "llm-script.json"
CASE_FILE = EXAMPLES / "case.yaml"
SQL_CASE = CORPUS_DIR / "04-users-sql-injection.yaml"


# --- модели -----------------------------------------------------------------


def test_the_oracle_publishes_exactly_the_marked_issues() -> None:
    case = load_case(SQL_CASE)
    (result,) = run_sandbox(
        [from_case(case)], SandboxConfig(llm="oracle"), llm=OracleLlmGateway([case])
    ).cases

    assert (result.status, result.acked, result.nacked) == ("completed", True, False)
    comments = {
        (c.path, c.line): c.body for review in result.reviews for c in review.comments
    }
    assert set(comments) == {
        ("app/repositories/users.py", 7),
        ("app/repositories/users.py", 12),
    }
    assert set(comments) == {(issue.path, issue.line) for issue in result.expected}
    # Пункт правила виден оракулу, только если `.review/rules.md` попал в базу PR.
    assert {f.line: f.rule for f in result.findings} == {7: None, 12: "Logging#1"}
    assert "правилу «Logging» (пункт 1" in comments[("app/repositories/users.py", 12)]


def test_the_example_script_drops_f1_and_keeps_f2() -> None:
    (result,) = run_sandbox(
        [load_case_file(CASE_FILE)],
        SandboxConfig(llm="script"),
        llm=load_llm_script(SCRIPT),
    ).cases

    assert result.status == "completed"
    comments = [c for review in result.reviews for c in review.comments]
    published = [(c.path, c.line) for c in comments]
    assert published == [("app/billing/discount.py", 7)]
    assert published == [(issue.path, issue.line) for issue in result.expected]


def test_a_model_error_on_review_fails_the_run(tmp_path: Path) -> None:
    script = tmp_path / "script.json"
    script.write_text(json.dumps([{"error": "output"}]), encoding="utf-8")

    (result,) = run_sandbox(
        [load_case_file(CASE_FILE)],
        SandboxConfig(llm="script"),
        llm=load_llm_script(script),
    ).cases

    assert result.status == "failed"
    assert result.failure_reason
    assert result.reviews == ()


# --- PR из git ----------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "user.name=t", "-c", "user.email=t@t",
            "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
    )


def test_from_git_takes_both_sides_of_the_range(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "gone.py").write_text("y = 2\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "база")
    (tmp_path / "keep.py").write_text("x = 3\n", encoding="utf-8")
    (tmp_path / "new.py").write_text("z = 4\n", encoding="utf-8")
    (tmp_path / "gone.py").unlink()
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "feat: правка\n\nОписание PR.")

    pr = from_git("HEAD~1..HEAD", tmp_path)

    assert pr.base_files == {"keep.py": "x = 1\n", "gone.py": "y = 2\n"}
    assert pr.head_files == {"keep.py": "x = 3\n", "new.py": "z = 4\n", "gone.py": None}
    assert (pr.pr_title, pr.pr_description) == ("feat: правка", "Описание PR.")
    assert pr.expected == ()


def test_pr_with_a_python_file_over_256_lines_completes(tmp_path: Path) -> None:
    """PR с Python-файлом длиннее 256 строк проходит до конца (#226).

    Прогон в дочернем процессе, как `test_large_file_does_not_crash_interpreter`:
    segfault tree-sitter в процессе pytest убил бы весь прогон, а не один тест.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "база")
    (repo / "scripts").mkdir()
    # Тот же генератор, что в #227: 300 функций - больше 256 строк, на 0.26.0 процесс падал.
    source = "".join(f"def f{i}():\n    return {i}\n\n" for i in range(300))
    (repo / "scripts" / "deploy_report.py").write_text(source, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feat: отчёт деплоя")
    out = tmp_path / "out.json"

    result = subprocess.run(
        [
            sys.executable, "-X", "faulthandler", "-m", "tests.sandbox",
            "--llm", "stub", "--from-git", "HEAD~1..HEAD",
            "--repo", str(repo), "--json", str(out),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )  # fmt: skip

    assert result.returncode == 0, result.stderr
    (case,) = json.loads(out.read_text(encoding="utf-8"))["cases"]
    assert (case["status"], case["acked"]) == ("completed", True)


# --- CLI ----------------------------------------------------------------------


def test_cli_runs_the_script_and_writes_json(tmp_path: Path) -> None:
    out = tmp_path / "out.json"

    code = main(
        [
            "--llm", "script", "--llm-script", str(SCRIPT),
            "--case-file", str(CASE_FILE), "--json", str(out),
        ]
    )  # fmt: skip

    assert code == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    (case,) = data["cases"]
    assert case["status"] == "completed"
    assert [c["line"] for c in case["reviews"][0]["comments"]] == [7]


def test_cli_exit_code_is_1_when_a_pr_run_fails(tmp_path: Path) -> None:
    script = tmp_path / "script.json"
    script.write_text(json.dumps([{"error": "output"}]), encoding="utf-8")

    code = main(
        ["--llm", "script", "--llm-script", str(script), "--case-file", str(CASE_FILE)]
    )

    assert code == 1


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--llm", "script"], "--llm-script"),
        (["--llm", "stub", "--llm-script", "x.json"], "--llm-script"),
        (["--llm", "stub", "--case-file", "missing.yaml"], "missing.yaml"),
        (["--llm", "oracle", "--case", "03-clean-refund", "--case", "03-clean-refund"],
         "app/domain/refunds.py"),
    ],
)
def test_cli_rejects_bad_input_with_exit_code_2(
    argv: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == 2
    assert message in capsys.readouterr().err


def test_cli_rejects_a_non_positive_max_output_tokens() -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--llm", "stub", "--max-output-tokens", "0"])

    assert exit_info.value.code == 2


def test_cli_passes_max_output_tokens_to_the_worker(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Потолок ответа доходит до проверки окна воркера: больше окна - отказ."""
    code = main(
        ["--llm", "stub", "--case", "03-clean-refund", "--window", "8192",
         "--max-output-tokens", "100000"]
    )  # fmt: skip

    assert code == 2
    assert "--max-output-tokens" in capsys.readouterr().err


# --- doctor -------------------------------------------------------------------

DOCTOR = REPO_ROOT / "scripts" / "sandbox-doctor.sh"
# Всё, что вызывает скрипт, кроме uv и ollama: их наличие и проверяют тесты.
DOCTOR_TOOLS = ("bash", "git", "curl", "uname", "awk", "df", "grep", "dirname")
# Порт, на котором никто не слушает: curl к Ollama отказывает сразу.
DEAD_OLLAMA_URL = "http://127.0.0.1:9"


def _doctor(
    *,
    path: str | None = None,
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    full_env = dict(os.environ)
    if path is not None:
        full_env["PATH"] = path
    full_env.update(env or {})
    return subprocess.run(
        [str(DOCTOR)],
        cwd=cwd,
        env=full_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _trimmed_path(tmp_path: Path, *tools: str) -> str:
    """Каталог со ссылками только на эти программы: системный `/usr/bin` может
    содержать и `uv`, и `ollama`, если их поставил пакетный менеджер."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in tools:
        found = shutil.which(tool)
        assert found is not None, tool
        (bin_dir / tool).symlink_to(found)
    return str(bin_dir)


def _fake_tool(path: str, name: str, script: str) -> None:
    """Подменяет программу в урезанном PATH shell-скриптом."""
    tool = Path(path) / name
    tool.unlink(missing_ok=True)
    tool.write_text(f"#!/bin/sh\n{script}\n")
    tool.chmod(0o755)


# Так отвечает `ollama --version`, когда сервер Ollama не запущен: обе строки в stdout.
OLLAMA_NOT_RUNNING = (
    'if [ "$1" = --version ]; then\n'
    "  echo 'Warning: could not connect to a running Ollama instance'\n"
    "  echo 'Warning: client version is 0.40.14'\n"
    "fi"
)


def test_doctor_without_uv_fails_with_hint(tmp_path: Path) -> None:
    result = _doctor(path=_trimmed_path(tmp_path, *DOCTOR_TOOLS))

    assert result.returncode == 1, result.stdout
    assert "✗ uv не установлен" in result.stdout
    assert "astral.sh/uv" in result.stdout
    assert "Окружение не готово" in result.stdout


def test_doctor_without_ollama_fails_with_hint(tmp_path: Path) -> None:
    """`uv` есть, `ollama` нет: ✗ с подсказкой установки; к Ollama doctor не ходит."""
    result = _doctor(path=_trimmed_path(tmp_path, *DOCTOR_TOOLS, "uv"))

    assert result.returncode == 1, result.stdout
    assert "✗ ollama не установлена" in result.stdout
    assert "ollama.com" in result.stdout
    assert "✓ uv " in result.stdout
    assert "Ollama отвечает" not in result.stdout


def test_doctor_reads_ollama_version_when_the_server_is_down(tmp_path: Path) -> None:
    """Без сервера `ollama --version` пишет два предупреждения - версия из второго."""
    path = _trimmed_path(tmp_path, *DOCTOR_TOOLS)
    _fake_tool(path, "ollama", OLLAMA_NOT_RUNNING)

    result = _doctor(path=path, env={"OLLAMA_URL": DEAD_OLLAMA_URL})

    assert "✓ ollama 0.40.14\n" in result.stdout
    assert "instance" not in result.stdout


def test_doctor_warns_when_free_space_is_unknown(tmp_path: Path) -> None:
    """`df` ничего не вернул: предупреждение, а не ✓ о свободном месте."""
    path = _trimmed_path(tmp_path, *DOCTOR_TOOLS)
    _fake_tool(path, "df", "exit 0")

    result = _doctor(path=path, env={"OLLAMA_URL": DEAD_OLLAMA_URL})

    assert "не удалось проверить свободное место" in result.stdout
    assert "достаточно" not in result.stdout


def test_doctor_checks_space_where_ollama_keeps_models(tmp_path: Path) -> None:
    """Каталога моделей ещё нет: место смотрим у ближайшего существующего родителя."""
    models = tmp_path / "models" / "not" / "yet"
    (tmp_path / "models").mkdir()
    path = _trimmed_path(tmp_path, *DOCTOR_TOOLS)
    # df печатает свои аргументы последней строкой - так видно, какой путь проверен.
    _fake_tool(path, "df", 'echo header; echo "dev 1 1 999999999 1% $2"')

    result = _doctor(
        path=path, env={"OLLAMA_URL": DEAD_OLLAMA_URL, "OLLAMA_MODELS": str(models)}
    )

    assert f"✓ свободного места достаточно ({tmp_path / 'models'})" in result.stdout


def test_doctor_outside_repo_root_fails_with_hint(tmp_path: Path) -> None:
    result = _doctor(cwd=tmp_path)

    assert result.returncode == 1, result.stdout
    assert "✗ запуск не из корня репозитория" in result.stdout
    assert "cd в корень dmc-268-api-t1" in result.stdout


# --- incremental-review: вытеснение -----------------------------------------


@dataclass
class _PushingLlmGateway(ScriptedLlmGateway):
    """Модель, пока которая думает над первым запросом, в PR пушат новые коммиты."""

    push: Callable[[], None] | None = None

    def complete[T: BaseModel](self, request: LlmRequest[T]) -> LlmResponse[T]:
        if self.push is not None:
            push, self.push = self.push, None
            push()
        return super().complete(request)


def test_three_pushes_during_analysis_publish_only_the_last_head() -> None:
    """Пока прогон A ждёт модель, в PR пушат B и C: A отменяется перед публикацией, B - при
    взятии задачи без диффа и модели, ревью публикует только C."""
    private_key = app_private_key()
    settings = build_settings(SandboxConfig(llm="script"), private_key, external_llm=True)
    github = FakeGitHub(REPO_FULL_NAME, INSTALLATION_ID, private_key)
    client = github.client()
    vcs = GitHubVcsGateway(GitHubAppAuth(APP_ID, private_key, client), client, sleep=lambda _: None)
    uow = FakeUnitOfWork()
    _seed_repository(uow, datetime.now(UTC))
    pr = from_case(load_case(SQL_CASE))
    job_a = seed_case(pr, 1, github, uow, "rules")
    head_b, head_c = "b" * 40, "c" * 40
    github.commit(job_a.head_sha, parent=job_a.base_sha)
    jobs = [job_a] + [
        replace(job_a, id=UUID(int=0x3100 + i), review_run_id=UUID(int=0x2100 + i), head_sha=head, action="synchronize")
        for i, head in enumerate((head_b, head_c))
    ]

    def push() -> None:
        run_a = uow.review_runs.get(job_a.review_run_id)
        assert run_a is not None
        parent = job_a.head_sha
        for job in jobs[1:]:
            github.commit(job.head_sha, parent=parent)
            github.open_pull(1, base_sha=job_a.base_sha, head_sha=job.head_sha, head_files=dict(pr.head_files))
            uow.review_runs.add(
                replace(run_a, id=job.review_run_id, head_sha=job.head_sha, status=ReviewRunStatus.QUEUED)
            )
            parent = job.head_sha

    finding = finding_json("app/repositories/users.py", 7, "SQL из строки запроса", severity="high")
    answer: list[Scripted | LlmResponse[Any] | Exception] = [
        review_response(finding),
        verification_response(("F1", "keep")),
    ]
    llm = _PushingLlmGateway(answer * 2, push=push)
    channel = FakeChannel(
        [
            (_Delivery(delivery_tag=n), SimpleNamespace(headers={}), json.dumps(to_wire_message(job)).encode())
            for n, job in enumerate(jobs, start=1)
        ]
    )
    handler = build_review_handler(
        _Deps(uow, llm, vcs),
        context_limits(settings),
        llm_limits(settings),
        load_checked_prompt_texts(settings, DEFAULT_PROMPTS_DIR),
        incremental_review_enabled=True,
    )

    Worker(connection=FakeConnection(), channel=channel).run(handler, limit=len(jobs))  # type: ignore[arg-type]

    runs = [uow.review_runs.get(job.review_run_id) for job in jobs]
    assert [run.status for run in runs if run] == [
        ReviewRunStatus.CANCELLED,
        ReviewRunStatus.CANCELLED,
        ReviewRunStatus.COMPLETED,
    ]
    assert (channel.acked, channel.nacked) == ([1, 2, 3], [])
    assert [review.commit_id for review in github.reviews_of(1)] == [head_c]
    # По два вызова модели у A и C; задача B модель не звала и дифф не брала.
    assert len(llm.requests) == 4
    assert uow.review_run_steps.list_for_run(jobs[1].review_run_id) == []
    # На прежних коммитах «Идёт ревью» не осталось: у A и B - итог отмены.
    last = {check.head_sha: check.status for check in github.check_runs}
    assert last == {job_a.head_sha: "completed", head_b: "completed", head_c: "completed"}
    assert github.unexpected == []


def test_a_push_of_a_lock_file_only_completes_without_the_model() -> None:
    """Новый коммит меняет только lock-файл: модель не зовётся, ревью нет, а check run на новом
    head считает открытые треды."""
    private_key = app_private_key()
    settings = build_settings(SandboxConfig(llm="script"), private_key, external_llm=True)
    github = FakeGitHub(REPO_FULL_NAME, INSTALLATION_ID, private_key)
    client = github.client()
    vcs = GitHubVcsGateway(GitHubAppAuth(APP_ID, private_key, client), client, sleep=lambda _: None)
    uow = FakeUnitOfWork()
    _seed_repository(uow, datetime.now(UTC))
    pr = from_case(load_case(SQL_CASE))
    job_a = seed_case(pr, 1, github, uow, "rules")
    heads = (job_a.head_sha, "b" * 40, "c" * 40)
    jobs = [job_a] + [
        replace(job_a, id=UUID(int=0x3100 + i), review_run_id=UUID(int=0x2100 + i), head_sha=head, action="synchronize")
        for i, head in enumerate(heads[1:])
    ]
    finding = finding_json("app/repositories/users.py", 7, "SQL из строки запроса", severity="critical")
    llm = ScriptedLlmGateway([review_response(finding), verification_response(("F1", "keep")), review_response()])
    handler = build_review_handler(
        _Deps(uow, llm, vcs),
        context_limits(settings),
        llm_limits(settings),
        load_checked_prompt_texts(settings, DEFAULT_PROMPTS_DIR),
        incremental_review_enabled=True,
        model_chain=("stub",),
    )

    def work(job: ReviewJob) -> ReviewRun:
        body = json.dumps(to_wire_message(job)).encode()
        channel = FakeChannel([(_Delivery(delivery_tag=1), SimpleNamespace(headers={}), body)])
        Worker(connection=FakeConnection(), channel=channel).run(handler, limit=1)  # type: ignore[arg-type]
        assert (channel.acked, channel.nacked) == ([1], [])
        run = uow.review_runs.get(job.review_run_id)
        assert run is not None
        return run

    def push(job: ReviewJob, parent: str, lock: str) -> None:
        github.commit(job.head_sha, parent=parent)
        github.open_pull(
            1, base_sha=job.base_sha, head_sha=job.head_sha, head_files={**pr.head_files, "uv.lock": lock}
        )
        run_a = uow.review_runs.get(job_a.review_run_id)
        assert run_a is not None
        uow.review_runs.add(
            replace(run_a, id=job.review_run_id, head_sha=job.head_sha, status=ReviewRunStatus.QUEUED)
        )

    github.commit(job_a.head_sha, parent=job_a.base_sha)
    work(job_a)
    # Первый push перепроверяет hunk с находкой; модель её больше не повторяет, признак снят.
    push(jobs[1], heads[0], "version = 1\n")
    work(jobs[1])
    assert len(llm.requests) == 3

    push(jobs[2], heads[1], "version = 2\n")
    run = work(jobs[2])

    assert (run.status, run.tokens_used) == (ReviewRunStatus.COMPLETED, 0)
    assert len(llm.requests) == 3
    assert [review.commit_id for review in github.reviews_of(1)] == list(heads[:2])
    # Тред первого прогона открыт: gate нового head его считает.
    last = github.check_runs[-1]
    assert (last.head_sha, last.conclusion) == (heads[2], "failure")
    assert github.unexpected == []

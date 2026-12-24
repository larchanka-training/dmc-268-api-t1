"""Сценарий сборки контекста на фейках VCS, кэша и парсера — без сети и tree-sitter."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.application.context_assembly import AssembledContext, ContextLimits
from app.application.use_cases.build_review_context import (
    REVIEW_DIFF_MAX_LINES,
    JournalSource,
    build_review_context,
    fetch_review_diff,
)
from app.domain.diff_parser import parse_diff
from app.domain.entities import Definition, FileOutline, Hunk, ReviewedHunk, ReviewJob
from app.domain.enums import DefinitionKind, Language, RecheckReason
from app.domain.review_scope import hunk_digest
from app.domain.secret_redaction import REDACTED
from app.domain.vcs_errors import DiffTooLargeError, VcsError

from ..fakes.context import FakeCache, FakeExtractor
from ..fakes.webhooks import FakeVcs, diff_of_lines, pr_metadata

NOW = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
BASE, HEAD = "b" * 40, "a" * 40

JOB = ReviewJob(
    id=UUID(int=1),
    review_run_id=UUID(int=2),
    event_type="pull_request",
    action="synchronize",
    installation_id=77,
    repository_provider_id="1",
    repository_full_name="owner/repo",
    pull_request_number=5,
    head_sha=HEAD,
    base_sha=BASE,
)
LIMITS = ContextLimits(
    32_000, 4_000, 32_768, 60, ast_max_files=20, ast_max_file_bytes=1_000, pr_context_max_tokens=1_000, diff_max_bytes=5_242_880, diff_file_max_bytes=262_144
)

SOURCE = "class Repo:\n    def save(self):\n        return 2\n"
OUTLINE = FileOutline(
    definitions=(
        Definition(DefinitionKind.CLASS, "Repo", "class Repo", 1, 3),
        Definition(DefinitionKind.METHOD, "save", "def save(self)", 2, 3, "Repo"),
    ),
    imports=(),
)


def _file_diff(path: str) -> str:
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        "@@ -1,3 +1,3 @@\n class Repo:\n     def save(self):\n-        return 1\n+        return 2\n"
    )


def _build(
    vcs: FakeVcs,
    extractor: FakeExtractor | None = None,
    limits: ContextLimits = LIMITS,
    cache: FakeCache | None = None,
) -> AssembledContext:
    return build_review_context(
        JOB,
        fetch_review_diff(JOB, vcs, max_bytes=limits.diff_max_bytes),
        vcs=vcs,
        extractor=extractor or FakeExtractor(outlines={SOURCE: OUTLINE}),
        cache=cache if cache is not None else FakeCache(),
        limits=limits,
        review_run_id=JOB.review_run_id,
        now=NOW,
        new_id=lambda: UUID(int=9),
    )


def test_diff_is_fetched_for_the_job_commit_pair() -> None:
    vcs = FakeVcs(diff=_file_diff("app/repo.py"), files={("app/repo.py", HEAD): SOURCE})
    _build(vcs)
    assert vcs.calls[0] == ("diff", "owner/repo", BASE, HEAD, 77)


def test_rules_at_base_and_sources_at_head() -> None:
    vcs = FakeVcs(diff=_file_diff("app/repo.py"), files={("app/repo.py", HEAD): SOURCE})
    _build(vcs)
    file_calls = [c for c in vcs.calls if c[0] == "file"]
    assert ("file", "owner/repo", ".review/rules.md", BASE, 77) in file_calls
    assert ("file", "owner/repo", "app/repo.py", HEAD, 77) in file_calls


def test_rules_are_cached_with_the_run_time() -> None:
    """Время получения правил — `now` прогона, а не часы внутри загрузки."""
    vcs = FakeVcs(diff=_file_diff("app/repo.py"), files={("app/repo.py", HEAD): SOURCE})
    cache = FakeCache()
    _build(vcs, cache=cache)
    ((_, value, _),) = cache.sets
    assert json.loads(value)["fetched_at"] == "2026-10-11T12:00:00+00:00"


def test_full_context_contains_ast_of_changed_file() -> None:
    # Файл больше порога целого файла: AST в пакете, вокруг hunk'а - окно.
    big = SOURCE + "# комментарий\n" * 1_000
    vcs = FakeVcs(diff=_file_diff("app/repo.py"), files={("app/repo.py", HEAD): big})
    limits = replace(LIMITS, ast_max_file_bytes=100_000)
    result = _build(vcs, FakeExtractor(outlines={big: OUTLINE}), limits=limits)
    assert result.payload.tiers == ("diff", "surrounding", "ast")
    assert "2-3 def save(self)" in result.payload.body["ast"][0]["scopes"]
    assert result.payload.body["rules"]["status"] == "absent"


def test_diff_over_the_line_limit_is_refused() -> None:
    """Байтовый лимит строк не ограничивает: дифф на строку длиннее `REVIEW_DIFF_MAX_LINES` — отказ."""
    vcs = FakeVcs(diff=diff_of_lines(REVIEW_DIFF_MAX_LINES + 1))

    with pytest.raises(DiffTooLargeError, match=f"{REVIEW_DIFF_MAX_LINES} строк"):
        fetch_review_diff(JOB, vcs, max_bytes=LIMITS.diff_max_bytes)


def test_lines_of_files_the_filter_drops_count_towards_the_limit() -> None:
    """Строки считаются до разбора и фильтра: lock-файл на весь предел и две строки кода — отказ."""
    lock = diff_of_lines(REVIEW_DIFF_MAX_LINES).replace("many.txt", "package-lock.json")
    code = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"

    with pytest.raises(DiffTooLargeError, match=f"{REVIEW_DIFF_MAX_LINES} строк"):
        fetch_review_diff(JOB, FakeVcs(diff=lock + code), max_bytes=LIMITS.diff_max_bytes)


def test_diff_of_exactly_the_line_limit_is_reviewed() -> None:
    """Граница: ровно `REVIEW_DIFF_MAX_LINES` строк — дифф отдаётся как есть."""
    diff = diff_of_lines(REVIEW_DIFF_MAX_LINES)

    assert fetch_review_diff(JOB, FakeVcs(diff=diff), max_bytes=LIMITS.diff_max_bytes) == diff


def test_diff_failure_propagates() -> None:
    with pytest.raises(VcsError):
        _build(FakeVcs(error=VcsError("GitHub недоступен")))


def test_file_fetch_failure_degrades_only_that_file() -> None:
    diff = _file_diff("app/a.py") + _file_diff("app/b.py")
    vcs = FakeVcs(
        diff=diff,
        files={("app/b.py", HEAD): SOURCE},
        file_errors={"app/a.py": VcsError("503")},
    )
    body = _build(vcs).payload.body
    assert {"path": "app/a.py", "part": "ast", "reason": "unavailable"} in body["omitted"]
    assert [e for e in body["omitted"] if e.get("path") == "app/b.py"] == []
    assert {item["path"] for item in body["diff"]} == {"app/a.py", "app/b.py"}


def test_parser_failure_degrades_only_that_file() -> None:
    vcs = FakeVcs(diff=_file_diff("app/a.py"), files={("app/a.py", HEAD): SOURCE})
    body = _build(vcs, FakeExtractor(error=RuntimeError("segfault-ish"))).payload.body
    assert {"path": "app/a.py", "part": "ast", "reason": "parse_error"} in body["omitted"]
    assert body["diff"]


def test_files_beyond_limit_are_not_fetched() -> None:
    diff = "".join(_file_diff(f"app/f{i}.py") for i in range(5))
    vcs = FakeVcs(diff=diff, files={(f"app/f{i}.py", HEAD): SOURCE for i in range(5)})
    limits = ContextLimits(
        32_000, 4_000, 32_768, 60, ast_max_files=2, ast_max_file_bytes=1_000, pr_context_max_tokens=1_000, diff_max_bytes=5_242_880, diff_file_max_bytes=262_144
    )
    body = _build(vcs, limits=limits).payload.body
    fetched = [c[2] for c in vcs.calls if c[0] == "file" and c[3] == HEAD]
    assert fetched == ["app/f0.py", "app/f1.py"]
    assert [e["path"] for e in body["omitted"] if e["reason"] == "file_limit"] == [
        "app/f2.py",
        "app/f3.py",
        "app/f4.py",
    ]


def test_change_over_the_file_limit_is_not_fetched_and_keeps_no_ast_slot() -> None:
    """#293: файл, отброшенный лимитом изменения, не занимает место из `ast_max_files`."""
    huge = (
        "diff --git a/app/generated_dump.py b/app/generated_dump.py\n"
        "--- a/app/generated_dump.py\n+++ b/app/generated_dump.py\n"
        "@@ -1,1 +1,1 @@\n-x = 1\n+x = '" + "y" * 500 + "'\n"
    )
    vcs = FakeVcs(
        diff=huge + _file_diff("app/repo.py"),
        files={("app/generated_dump.py", HEAD): SOURCE, ("app/repo.py", HEAD): SOURCE},
    )
    limits = replace(LIMITS, ast_max_files=1, diff_file_max_bytes=300)

    body = _build(vcs, limits=limits).payload.body

    # Единственное место довыборки досталось настоящему файлу, а не дампу.
    assert [c[2] for c in vcs.calls if c[0] == "file" and c[3] == HEAD] == ["app/repo.py"]
    assert {"path": "app/generated_dump.py", "part": "file", "reason": "filtered"} in body["omitted"]


def test_too_large_file_is_not_parsed() -> None:
    big = "x = 1\n" * 500
    vcs = FakeVcs(diff=_file_diff("app/a.py"), files={("app/a.py", HEAD): big})
    extractor = FakeExtractor()
    body = _build(vcs, extractor).payload.body
    # Лимит уходит в VCS: адаптер обрывает загрузку, а не проверяет после.
    assert 1_000 in vcs.file_limits
    assert extractor.calls == []
    assert {"path": "app/a.py", "part": "ast", "reason": "too_large"} in body["omitted"]


def test_file_without_ast_language_is_fetched_for_context() -> None:
    lines = [f"line {n}" for n in range(1, 51)]
    head = "".join(f"{'changed' if n == 20 else line}\n" for n, line in enumerate(lines, start=1))
    diff = (
        "diff --git a/docs/guide.rst b/docs/guide.rst\n--- a/docs/guide.rst\n+++ b/docs/guide.rst\n"
        "@@ -19,3 +19,3 @@\n line 19\n-line 20\n+changed\n line 21\n"
    )
    vcs = FakeVcs(diff=diff, files={("docs/guide.rst", HEAD): head})
    extractor = FakeExtractor()

    result = _build(vcs, extractor)

    assert ("file", "owner/repo", "docs/guide.rst", HEAD, 77) in vcs.calls
    assert extractor.calls == []
    assert result.payload.body["ast"] == []
    assert result.payload.tiers == ("diff", "whole_file")
    assert " line 1\n" in result.payload.body["diff"][0]["hunk"]


def test_files_with_ast_language_are_fetched_first() -> None:
    """Файлы без AST-языка не вытесняют из лимита довыборки файлы, которым нужен AST."""
    diff = _file_diff("docs/a.rst") + _file_diff("app/b.py")
    vcs = FakeVcs(diff=diff, files={("app/b.py", HEAD): SOURCE})
    limits = replace(LIMITS, ast_max_files=1)

    body = _build(vcs, limits=limits).payload.body

    assert [c[2] for c in vcs.calls if c[0] == "file" and c[3] == HEAD] == ["app/b.py"]
    assert [e for e in body["omitted"] if e.get("path") == "app/b.py"] == []


def test_parser_receives_language_from_extension() -> None:
    vcs = FakeVcs(diff=_file_diff("web/app.tsx"), files={("web/app.tsx", HEAD): SOURCE})
    extractor = FakeExtractor()
    _build(vcs, extractor)
    assert extractor.calls == [(SOURCE, Language.TSX)]


def test_deleted_file_gets_no_ast() -> None:
    diff = (
        "diff --git a/app/gone.py b/app/gone.py\ndeleted file mode 100644\n"
        "--- a/app/gone.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n"
    )
    vcs = FakeVcs(diff=diff)
    _build(vcs)
    assert [c for c in vcs.calls if c[0] == "file" and c[2] == "app/gone.py"] == []


def test_pr_title_description_and_commits_reach_the_package() -> None:
    meta = replace(pr_metadata(), title="feat: сохранение", description="Зачем это нужно.")
    vcs = FakeVcs(diff=_file_diff("app/repo.py"), meta=meta, commit_messages=("второй", "первый"))
    body = _build(vcs).payload.body
    assert [item["part"] for item in body["pull_request_context"]] == [
        "title",
        "description",
        "commit",
        "commit",
    ]
    assert ("metadata", "owner/repo", 5, 77) in vcs.calls
    assert ("commits", "owner/repo", 5, 77) in vcs.calls


def test_commit_messages_failure_does_not_fail_the_run() -> None:
    vcs = FakeVcs(diff=_file_diff("app/repo.py"), commits_error=VcsError("503"))
    body = _build(vcs).payload.body
    assert [item["part"] for item in body["pull_request_context"]] == ["title"]
    assert {"part": "commit_messages", "reason": "unavailable"} in body["omitted"]
    assert body["diff"]


def test_pr_metadata_failure_does_not_fail_the_run() -> None:
    vcs = FakeVcs(diff=_file_diff("app/repo.py"), metadata_error=VcsError("503"), commit_messages=("c",))
    body = _build(vcs).payload.body
    assert [item["part"] for item in body["pull_request_context"]] == ["commit"]
    assert {"part": "pr_metadata", "reason": "unavailable"} in body["omitted"]


# --- incremental-review: область по журналу -------------------------------------------------

TWO_HUNKS = (
    "diff --git a/app/repo.py b/app/repo.py\n--- a/app/repo.py\n+++ b/app/repo.py\n"
    "@@ -1,2 +1,3 @@\n a = 1\n+b = 2\n c = 3\n"
    "@@ -20,2 +21,3 @@\n x = 1\n+y = 2\n z = 3\n"
)
TWO_HUNKS_SOURCE = "\n".join(
    ["a = 1", "b = 2", "c = 3", *(f"v{n} = {n}" for n in range(17)), "x = 1", "y = 2", "z = 3", ""]
)


class _Journal:
    """Записи журнала по дайджесту конфигурации; чтения записываются."""

    def __init__(self, *covered: Hunk, reason: RecheckReason | None = None) -> None:
        self.entries = [_entry(hunk, reason=reason) for hunk in covered]
        self.reads: list[str] = []

    def source(self, *, manual: bool = False) -> JournalSource:
        def read(config: str) -> list[ReviewedHunk]:
            self.reads.append(config)
            return self.entries

        return JournalSource(config_digest=lambda rules: "config", entries=read, manual=manual)


def _entry(hunk: Hunk, position: int = 0, reason: RecheckReason | None = None) -> ReviewedHunk:
    return ReviewedHunk(
        id=UUID(int=50), merge_request_id=UUID(int=3), path=hunk.file_path, hunk_digest=hunk_digest(hunk),
        config_digest="config", review_run_id=UUID(int=4), recheck_reason=reason, positions=(position,),
        created_at=NOW, updated_at=NOW,
    )


def _build_scoped(vcs: FakeVcs, journal: _Journal, *, manual: bool = False) -> AssembledContext:
    return build_review_context(
        JOB, vcs.diff, vcs=vcs, extractor=FakeExtractor(), cache=FakeCache(), limits=LIMITS,
        review_run_id=JOB.review_run_id, now=NOW, new_id=lambda: UUID(int=9), journal=journal.source(manual=manual),
    )


def _shown_text(result: AssembledContext) -> str:
    return "".join(item["hunk"] for item in result.payload.body["diff"])


def test_a_partly_scoped_file_is_not_expanded() -> None:
    """Окно вокруг одного hunk'а показало бы изменения другого как неизменённый код."""
    vcs = FakeVcs(diff=TWO_HUNKS, files={("app/repo.py", HEAD): TWO_HUNKS_SOURCE})
    first, second = parse_diff(TWO_HUNKS)[0].hunks

    result = _build_scoped(vcs, _Journal(first))

    assert result.hunks == (second,)
    assert result.payload.tiers == ("diff",)
    assert "+b = 2" not in _shown_text(result) and "+y = 2" in _shown_text(result)
    assert result.scope is not None and result.scope.covered == (first,)
    assert result.config_digest == "config"


def test_a_file_shown_whole_is_expanded_even_with_a_journal() -> None:
    vcs = FakeVcs(diff=TWO_HUNKS, files={("app/repo.py", HEAD): TWO_HUNKS_SOURCE})

    result = _build_scoped(vcs, _Journal())

    assert result.payload.tiers == ("diff", "whole_file")


def test_a_fully_shown_segmented_file_is_expanded() -> None:
    lines = [line for n in range(22) for line in (f"def f{n}():", "    a = 1", "    return a", "")]
    source = "\n".join(lines) + "\n"
    diff = (
        "diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n"
        f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)
    )

    result = _build_scoped(FakeVcs(diff=diff, files={("new.py", HEAD): source}), _Journal())

    assert len(result.hunks) == 22
    assert result.payload.tiers == ("diff", "whole_file")
    [item] = result.payload.body["diff"]
    assert f"@@ -0,0 +1,{len(lines)} @@" in item["hunk"]
    assert result.coverage.reviewed == ("new.py",)


def test_sources_are_fetched_only_for_files_in_scope() -> None:
    diff = _file_diff("app/a.py") + _file_diff("app/b.py")
    vcs = FakeVcs(diff=diff, files={("app/a.py", HEAD): SOURCE, ("app/b.py", HEAD): SOURCE})
    [a], [_] = (file.hunks for file in parse_diff(diff))
    journal = _Journal(a)

    result = _build_scoped(vcs, journal)

    fetched = [c[2] for c in vcs.calls if c[0] == "file" and c[3] == HEAD]
    assert fetched == ["app/b.py"]
    assert result.coverage.previously == ("app/a.py",)
    assert journal.reads == ["config"]


def test_a_manual_run_shows_the_whole_diff() -> None:
    vcs = FakeVcs(diff=TWO_HUNKS)
    hunks = parse_diff(TWO_HUNKS)[0].hunks

    result = _build_scoped(vcs, _Journal(*hunks), manual=True)

    assert result.hunks == hunks


def test_the_context_names_files_whose_rule_did_not_fit() -> None:
    rules = "## Api\n\n- pattern: app/**\n\n" + "".join(f"{n}. {'проверка ' * 20}\n" for n in range(1, 10))
    vcs = FakeVcs(diff=_file_diff("app/a.py"), files={(".review/rules.md", BASE): rules})

    result = _build(vcs, limits=replace(LIMITS, rules_max_tokens=10))

    assert result.rules_budget_paths == {"app/a.py"}
    assert not result.rules_unavailable


def test_the_context_tells_that_rules_were_not_read() -> None:
    class BrokenRules(FakeVcs):
        def fetch_file(self, repo_full_name: str, path: str, sha: str, installation_id: int, *, max_bytes: int) -> str | None:
            if path == ".review/rules.md":
                raise VcsError("нет связи")
            return super().fetch_file(repo_full_name, path, sha, installation_id, max_bytes=max_bytes)

    result = _build(BrokenRules(diff=_file_diff("app/a.py")))

    assert result.rules_unavailable


# Настоящий вывод `git diff` для смены типа файл <-> симлинк: две секции с одним путём.
TO_SYMLINK = (
    "diff --git a/conf.py b/conf.py\ndeleted file mode 100644\nindex 7afa996..0000000\n--- a/conf.py\n+++ /dev/null\n"
    "@@ -1,2 +0,0 @@\n-import os\n-os.system(input())\n"
    "diff --git a/conf.py b/conf.py\nnew file mode 120000\nindex 0000000..4cbb553\n--- /dev/null\n+++ b/conf.py\n"
    "@@ -0,0 +1 @@\n+target.txt\n\\ No newline at end of file\n"
)
FROM_SYMLINK = (
    "diff --git a/conf.py b/conf.py\ndeleted file mode 120000\nindex 4cbb553..0000000\n--- a/conf.py\n+++ /dev/null\n"
    "@@ -1 +0,0 @@\n-target.txt\n\\ No newline at end of file\n"
    "diff --git a/conf.py b/conf.py\nnew file mode 100644\nindex 0000000..7afa996\n--- /dev/null\n+++ b/conf.py\n"
    "@@ -0,0 +1,2 @@\n+import os\n+os.system(input())\n"
)


@pytest.mark.parametrize("diff", [TO_SYMLINK, FROM_SYMLINK])
@pytest.mark.parametrize("journal", [False, True])
def test_both_sections_of_a_type_change_are_shown_once(diff: str, journal: bool) -> None:
    vcs = FakeVcs(diff=diff)
    hunks = tuple(hunk for file in parse_diff(diff) for hunk in file.hunks)

    result = _build_scoped(vcs, _Journal()) if journal else _build(vcs)

    assert result.hunks == hunks
    assert [item["hunk"].count("@@ -") for item in result.payload.body["diff"]] == [1, 1]
    # Как без журнала: строка сводки на секцию, и ни одна не «не проверена».
    assert result.coverage.reviewed == ("conf.py", "conf.py")
    assert (result.coverage.partial, result.coverage.not_reviewed, result.coverage.previously) == ((), (), ())


@pytest.mark.parametrize("diff", [TO_SYMLINK, FROM_SYMLINK])
def test_a_journaled_section_of_a_type_change_stays_apart_from_the_new_one(diff: str) -> None:
    first, second = (file.hunks[0] for file in parse_diff(diff))

    result = _build_scoped(FakeVcs(diff=diff), _Journal(first))

    assert result.hunks == (second,)
    assert (result.coverage.previously, result.coverage.reviewed) == (("conf.py",), ("conf.py",))


_GHP = "ghp_" + "a" * 36


def test_a_partly_covered_file_hides_secrets_of_unchanged_lines() -> None:
    """Файл без окна, а маска та же: и строка файла после второго `@@` - неизменённый код."""
    diff = (
        "diff --git a/app/a.py b/app/a.py\n--- a/app/a.py\n+++ b/app/a.py\n"
        "@@ -1,2 +1,3 @@\n x = 1\n+y = 2\n z = 3\n"
        f"@@ -20,2 +21,3 @@ KEY = '{_GHP}'\n token = '{_GHP}'\n+new = '{_GHP}'\n z = 3\n"
    )
    first, second = parse_diff(diff)[0].hunks

    result = _build_scoped(FakeVcs(diff=diff), _Journal(first))

    shown = _shown_text(result)
    assert shown.count(_GHP) == 1 and f"+new = '{_GHP}'" in shown
    assert f" token = '{REDACTED}'" in shown and "@@ -20,2 +21,3 @@\n" in shown
    # Якоря находок и дайджест журнала - по исходному hunk'у.
    assert result.hunks == (second,)


def test_the_budget_counts_the_masked_text_of_a_partly_covered_file() -> None:
    key = "".join(f" {'A' * 64}\n" for _ in range(40))
    diff = (
        "diff --git a/app/a.py b/app/a.py\n--- a/app/a.py\n+++ b/app/a.py\n"
        "@@ -1,2 +1,3 @@\n x = 1\n+y = 2\n z = 3\n"
        f"@@ -50,42 +51,43 @@\n -----BEGIN PRIVATE KEY-----\n{key} -----END PRIVATE KEY-----\n+new = 1\n"
    )
    first, second = parse_diff(diff)[0].hunks
    limits = replace(LIMITS, max_tokens=800)

    result = build_review_context(
        JOB, diff, vcs=FakeVcs(diff=diff), extractor=FakeExtractor(), cache=FakeCache(), limits=limits,
        review_run_id=JOB.review_run_id, now=NOW, new_id=lambda: UUID(int=9), journal=_Journal(first).source(),
    )

    assert len(second.text.encode()) > 800 * 3 and result.hunks == (second,)


def test_the_rule_share_is_counted_for_the_files_in_scope_only() -> None:
    """Правило покрытого файла не резервирует бюджет, нужный диффу."""
    rules = "## Api\n\n- pattern: app/covered.py\n\n" + "".join(f"{n}. {'проверка ' * 20}\n" for n in range(1, 10))
    big = "diff --git a/app/b.py b/app/b.py\n--- a/app/b.py\n+++ b/app/b.py\n@@ -1 +1,2 @@\n x = 1\n+" + "y" * 1_500 + "\n"
    diff = _file_diff("app/covered.py") + big
    covered = parse_diff(diff)[0].hunks[0]
    vcs = FakeVcs(diff=diff, files={(".review/rules.md", BASE): rules})

    result = build_review_context(
        JOB, diff, vcs=vcs, extractor=FakeExtractor(), cache=FakeCache(), limits=replace(LIMITS, max_tokens=900),
        review_run_id=JOB.review_run_id, now=NOW, new_id=lambda: UUID(int=9), journal=_Journal(covered).source(),
    )

    assert [h.file_path for h in result.hunks] == ["app/b.py"]


# Секрет в строке после `@@`, в неизменённой и в добавленной строке; текстов файлов у VCS нет.
_LEAKY_DIFF = (
    "diff --git a/app/b.py b/app/b.py\n--- a/app/b.py\n+++ b/app/b.py\n"
    f"@@ -20,2 +20,3 @@ KEY = '{_GHP}'\n token = '{_GHP}'\n+new = '{_GHP}'\n z = 3\n"
)


def test_with_a_journal_an_unexpanded_file_hides_secrets_of_unchanged_lines() -> None:
    """Расширить файл может не выйти (бюджет ушёл на сегменты нового, нет текста) - маска та же."""
    shown = _shown_text(_build_scoped(FakeVcs(diff=_LEAKY_DIFF), _Journal()))

    assert shown.count(_GHP) == 1 and f"+new = '{_GHP}'" in shown
    assert f" token = '{REDACTED}'" in shown and "@@ -20,2 +20,3 @@\n" in shown


@pytest.mark.parametrize("part", ["scopes", "imports"])
def test_with_a_journal_the_ast_hides_secrets(part: str) -> None:
    """AST - неизменённые строки файла: у частично покрытого он идёт в пакет вместо файла целиком."""
    outline = FileOutline(
        definitions=(Definition(DefinitionKind.FUNCTION, "connect", f"def connect(token='{_GHP}')", 1, 23),),
        imports=(f"from x import y  # {_GHP}",),
    )
    diff = TWO_HUNKS
    first = parse_diff(diff)[0].hunks[0]

    result = build_review_context(
        JOB, diff, vcs=FakeVcs(diff=diff, files={("app/repo.py", HEAD): TWO_HUNKS_SOURCE}),
        extractor=FakeExtractor(outlines={TWO_HUNKS_SOURCE: outline}), cache=FakeCache(), limits=LIMITS,
        review_run_id=JOB.review_run_id, now=NOW, new_id=lambda: UUID(int=9), journal=_Journal(first).source(),
    )

    [block] = [item[part] for item in result.payload.body["ast"] if part in item]
    assert REDACTED in block and _GHP not in block


def test_without_a_journal_unexpanded_hunks_and_the_ast_go_as_they_are() -> None:
    """Без флага пакет прежний, побайтно."""
    outline = FileOutline(definitions=(), imports=(f"import x  # {_GHP}",))
    big = SOURCE + "# комментарий\n" * 1_000
    diff = _LEAKY_DIFF + _file_diff("app/repo.py")

    result = _build(
        FakeVcs(diff=diff, files={("app/repo.py", HEAD): big}),
        FakeExtractor(outlines={big: outline}),
        limits=replace(LIMITS, ast_max_file_bytes=100_000),
    )

    assert f"@@ KEY = '{_GHP}'\n token = '{_GHP}'" in result.payload.body["diff"][0]["hunk"]
    assert _GHP in result.payload.body["ast"][0]["imports"]

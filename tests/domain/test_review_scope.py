"""Область повторного ревью и журнал проверенных hunk'ов (change `incremental-review`, D2-D7).

Диффы литеральные и разбираются настоящим `parse_diff`; сценарии прогонов идут по
чистым функциям: область → показанные hunk'и → изменения журнала → следующая область.
"""

import random
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from itertools import count
from typing import Any
from uuid import UUID

import pytest

from app.application.context_assembly import PrContext, assemble_context
from app.domain.diff import validate_anchor
from app.domain.diff_parser import parse_diff
from app.domain.entities import (
    DiffAnchor,
    Finding,
    Hunk,
    ParsedFile,
    RepoRules,
    ReviewedHunk,
)
from app.domain.enums import (
    DiffSide,
    FindingCategory,
    FindingSeverity,
    RecheckReason,
    RulesStatus,
)
from app.domain.prompt import PromptTexts
from app.domain.review_scope import (
    SEGMENT_MAX_LINES,
    JournalChanges,
    Scope,
    config_digest,
    findings_by_hunk,
    hunk_digest,
    journal_changes,
    review_scope,
    split_segments,
)

from ..application.test_context_assembly import JOB, LIMITS

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
MR_ID, RUN_ID = UUID(int=1), UUID(int=2)
CONFIG = "config"


def _diff(path: str, *hunks: str, new: bool = False) -> str:
    before = "new file mode 100644\n--- /dev/null" if new else f"--- a/{path}"
    return f"diff --git a/{path} b/{path}\n{before}\n+++ b/{path}\n" + "".join(f"{h}\n" for h in hunks)


def _hunks(*diffs: str) -> list[Hunk]:
    return [h for f in parse_diff("".join(diffs)) for h in f.hunks]


def _new_file(lines: Sequence[str], path: str = "new.py", *, newline_at_end: bool = True) -> ParsedFile:
    body = "\n".join(f"+{line}" for line in lines) + ("" if newline_at_end else "\n\\ No newline at end of file")
    [parsed] = parse_diff(_diff(path, f"@@ -0,0 +1,{len(lines)} @@\n{body}", new=True))
    return parsed


AUTHORIZE = "@@ -1,2 +1,3 @@\n def delete(u):\n+    authorize(u)\n     drop(u)"
ROUTE = "@@ -20,2 +21,3 @@\n app = App()\n+app.route('/x', delete)\n run()"
HELPER = "@@ -40 +42,2 @@\n x = 1\n+y = 2"


def _finding(path="a.py", line=2, *, side=DiffSide.NEW, severity=FindingSeverity.HIGH, number=100) -> Finding:
    anchor = DiffAnchor(
        file_path=path, side=side,
        new_line=line if side is DiffSide.NEW else None, old_line=line if side is DiffSide.OLD else None,
    )
    return Finding(
        id=UUID(int=number), review_run_id=RUN_ID, anchor=anchor, category=FindingCategory.SECURITY,
        severity=severity, message="замечание", created_at=NOW, updated_at=NOW,
    )


class _Journal:
    """Журнал в памяти: прогон `completed` применяет изменения так же, как репозиторий."""

    def __init__(self) -> None:
        self.entries: list[ReviewedHunk] = []
        self._ids = count(1000)

    def scope(self, hunks: Iterable[Hunk], *, config: str = CONFIG, manual: bool = False) -> Scope:
        return review_scope(hunks, self.entries, config, manual=manual)

    def complete(
        self,
        hunks: Iterable[Hunk],
        *,
        shown: Sequence[Hunk] | None = None,
        findings: Sequence[Finding] = (),
        suppressed: Sequence[Finding] = (),
        rejected: Sequence[str] = (),
        rules_unavailable: bool = False,
        rules_budget: Sequence[str] = (),
        config: str = CONFIG,
        manual: bool = False,
    ) -> JournalChanges:
        scope = self.scope(hunks, config=config, manual=manual)
        changes = journal_changes(
            scope,
            shown=scope.hunks if shown is None else shown,
            findings=findings,
            suppressed_finding_ids={f.id for f in suppressed},
            rejected_paths=rejected,
            rules_unavailable=rules_unavailable,
            rules_budget_paths=rules_budget,
            merge_request_id=MR_ID,
            config_digest=config,
            review_run_id=RUN_ID,
            now=NOW,
            new_id=lambda: UUID(int=next(self._ids)),
        )
        entries = {
            (e.path, e.hunk_digest, e.config_digest): e
            for e in self.entries
            if e.path in changes.diff_files and not (e.path in changes.reverted_files and e.config_digest == config)
        }
        entries |= {(e.path, e.hunk_digest, e.config_digest): e for e in changes.upserts}
        self.entries = list(entries.values())
        return changes

    def reasons(self) -> dict[tuple[str, str], RecheckReason | None]:
        return {(e.path, e.hunk_digest): e.recheck_reason for e in self.entries}


# --- дайджесты ---------------------------------------------------------------------------------


def test_shifting_lines_keeps_the_hunk_digest() -> None:
    [before] = _hunks(_diff("a.py", "@@ -1,2 +1,3 @@\n x\n+y\n z"))
    [after] = _hunks(_diff("a.py", "@@ -11,2 +14,3 @@ def f():\n x\n+y\n z"))

    assert hunk_digest(before) == hunk_digest(after)


@pytest.mark.parametrize(
    "changed", ["@@ -1 +1,2 @@\n x\n+run \\ ", "@@ -1 +1,2 @@\n x\n-run \\", "@@ -1 +1,2 @@\n y\n+run \\"]
)
def test_any_byte_of_a_line_or_its_marker_changes_the_digest(changed: str) -> None:
    [before] = _hunks(_diff("a.sh", "@@ -1 +1,2 @@\n x\n+run \\"))
    [after] = _hunks(_diff("a.sh", changed))

    assert hunk_digest(before) != hunk_digest(after)


def test_the_digest_is_taken_from_the_diff_hunk_not_from_the_expanded_window() -> None:
    source = "".join(f"line{n}\n" for n in range(1, 8))
    files = parse_diff(_diff("a.py", "@@ -4 +4 @@\n-old\n+line4"))

    assembled = assemble_context(
        JOB, files, RepoRules(status=RulesStatus.ABSENT), (), (), sources={"a.py": source},
        pr_context=PrContext(title="", description="", commit_messages=()), limits=LIMITS,
        review_run_id=RUN_ID, now=NOW, new_id=lambda: UUID(int=9),
    )

    [item] = assembled.payload.body["diff"]
    assert "line1" in str(item), "окно расширено"
    assert [hunk_digest(h) for h in assembled.hunks] == [hunk_digest(files[0].hunks[0])]


_CONFIG_PARTS: dict[str, Any] = {
    "prompts": PromptTexts(review_system="ревью", verifier_system="проверка"),
    "rules_digest": "rules",
    "schema_version": "v1",
    "models": ("main", "fallback"),
}


@pytest.mark.parametrize(
    "change",
    [
        {"prompts": PromptTexts(review_system="ревью!", verifier_system="проверка")},
        {"prompts": PromptTexts(review_system="ревью", verifier_system="проверка!")},
        # Граница между частями не размывается.
        {"prompts": PromptTexts(review_system="ревьюпроверка", verifier_system="")},
        {"rules_digest": "other"},
        {"schema_version": "v2"},
        {"models": ("main",)},
        {"models": ("fallback", "main")},
        {"models": ("main,fallback",)},
    ],
)
def test_the_config_digest_depends_on_every_part(change: dict[str, Any]) -> None:
    assert config_digest(**_CONFIG_PARTS | change) != config_digest(**_CONFIG_PARTS)
    assert config_digest(**_CONFIG_PARTS) == config_digest(**_CONFIG_PARTS)


# --- сегменты ----------------------------------------------------------------------------------


def _function(name: str, size: int) -> list[str]:
    return [f"def {name}():", *[f"    {name}_{n} = {n}" for n in range(size - 2)], ""]


def _assert_segments(parsed: ParsedFile) -> tuple[Hunk, ...]:
    """Сегменты складываются в исходный hunk, и каждый - настоящий hunk для `parse_diff`."""
    [original] = parsed.hunks
    segments = split_segments(parsed).hunks
    bodies = [line for s in segments for line in s.text.split("\n")[1:]]
    assert bodies == original.text.split("\n")[1:]
    assert [n for s in segments for n in sorted(s.changed_new_lines)] == sorted(original.changed_new_lines)
    for segment in segments:
        [reparsed] = parse_diff(_diff(parsed.file_path, segment.text, new=True))
        assert reparsed.hunks == (segment,)
        assert len(segment.changed_new_lines) <= SEGMENT_MAX_LINES
        for line in (min(segment.changed_new_lines), max(segment.changed_new_lines)):
            anchor = DiffAnchor(file_path=parsed.file_path, side=DiffSide.NEW, new_line=line)
            assert validate_anchor(anchor, segments).ok
    return segments


@pytest.mark.parametrize("seed", range(30))
def test_segments_of_any_new_file_add_up_to_the_original(seed: int) -> None:
    rng = random.Random(seed)
    choices = ["", "   ", "def f():", "    x = 1", "class A:", "\ty", "z = 2"]
    lines = [rng.choice(choices) for _ in range(rng.randint(SEGMENT_MAX_LINES + 1, 500))]
    parsed = _new_file(lines, newline_at_end=bool(seed % 2))

    segments = _assert_segments(parsed)

    assert split_segments(parsed).hunks == segments, "в двух прогонах сегменты одинаковы"


def test_a_segment_starts_at_every_unindented_line_after_a_blank_one() -> None:
    lines = [*_function("a", 40), *_function("b", 50), *_function("c", 3)]

    segments = _assert_segments(_new_file(lines))

    assert [s.new_start for s in segments] == [1, 41, 91]


def test_a_block_longer_than_the_limit_is_cut_exactly_at_the_limit() -> None:
    segments = _assert_segments(_new_file(["class A:", *["    pass"] * 199]))

    assert [(s.new_start, s.new_count) for s in segments] == [(1, 80), (81, 80), (161, 40)]


def test_the_no_newline_marker_stays_with_the_last_line() -> None:
    segments = _assert_segments(_new_file(["x"] * 81, newline_at_end=False))

    assert segments[-1].text == "@@ -0,0 +81,1 @@\n+x\n\\ No newline at end of file"


@pytest.mark.parametrize(
    "parsed",
    [
        _new_file(["x"] * SEGMENT_MAX_LINES),
        parse_diff(_diff("a.py", "@@ -1,0 +2,90 @@\n" + "\n".join(["+x"] * 90)))[0],
        parse_diff(_diff("a.py", "@@ -1,90 +0,0 @@\n" + "\n".join(["-x"] * 90)))[0],
    ],
    ids=["ровно предел", "добавление в существующий файл", "удаление"],
)
def test_only_a_long_hunk_of_a_new_file_is_split(parsed: ParsedFile) -> None:
    assert split_segments(parsed) == parsed


def test_a_function_inserted_between_boundaries_leaves_the_neighbours_alone() -> None:
    a, b, new = _function("a", 40), _function("b", 50), _function("n", 10)
    before = split_segments(_new_file([*a, *b])).hunks
    after = split_segments(_new_file([*a, *new, *b])).hunks
    journal = _Journal()
    journal.complete(before)

    assert [hunk_digest(h) for h in (after[0], after[2])] == [hunk_digest(h) for h in before]
    assert journal.scope(after).hunks == (after[1],)


def test_a_method_inserted_into_a_long_block_shifts_its_next_pieces() -> None:
    methods = [f"    m{n} = {n}" for n in range(200)]
    before = split_segments(_new_file(["class A:", *methods])).hunks
    after = split_segments(_new_file(["class A:", *methods[:100], "    new = 0", *methods[100:]])).hunks

    same = [hunk_digest(a) == hunk_digest(b) for a, b in zip(before, after, strict=True)]
    assert same == [True, False, False]
    journal = _Journal()
    journal.complete(before)
    assert journal.scope(after).hunks == after, "это правка файла: по D3 уходят все сегменты"


def test_a_big_new_file_is_reviewed_in_parts() -> None:
    segments = split_segments(_new_file([line for n in range(10) for line in _function(f"f{n}", 60)])).hunks
    journal = _Journal()
    journal.complete(segments, shown=segments[:4])

    assert journal.scope(segments).hunks == segments[4:]


# --- область -----------------------------------------------------------------------------------


def test_the_first_review_takes_every_hunk_and_the_next_push_nothing() -> None:
    hunks = _hunks(_diff("a.py", AUTHORIZE, ROUTE), _diff("b.py", HELPER))
    journal = _Journal()
    first = journal.scope(hunks)
    assert (first.hunks, first.covered) == (tuple(hunks), ())

    journal.complete(hunks)
    second = journal.scope(hunks)

    assert (second.hunks, second.covered, second.recheck) == ((), tuple(hunks), frozenset())


def test_another_config_digest_covers_nothing() -> None:
    hunks = _hunks(_diff("a.py", AUTHORIZE))
    journal = _Journal()
    journal.complete(hunks)

    scope = journal.scope(hunks, config="other")

    assert (scope.hunks, scope.reverted_files) == (tuple(hunks), frozenset())


def test_editing_one_function_returns_only_its_file() -> None:
    journal = _Journal()
    journal.complete(_hunks(_diff("a.py", AUTHORIZE, ROUTE), _diff("b.py", HELPER)))
    edited = _hunks(_diff("a.py", AUTHORIZE, ROUTE.replace("'/x'", "'/y'")), _diff("b.py", HELPER))

    scope = journal.scope(edited)

    assert scope.hunks == tuple(edited[:2])
    assert scope.covered == (edited[2],)
    assert scope.reverted_files == {"a.py"}


def test_a_push_that_only_removes_code_returns_the_file() -> None:
    journal = _Journal()
    journal.complete(_hunks(_diff("a.py", AUTHORIZE, ROUTE)))
    [route] = after = _hunks(_diff("a.py", ROUTE))

    assert journal.scope(after).hunks == (route,)
    journal.complete(after)
    assert set(journal.reasons()) == {("a.py", hunk_digest(route))}


def test_removed_code_and_an_omitted_hunk_leave_no_entry_of_the_file() -> None:
    journal = _Journal()
    journal.complete(_hunks(_diff("a.py", AUTHORIZE, ROUTE)))
    after = _hunks(_diff("a.py", ROUTE))

    journal.complete(after, shown=())

    assert journal.entries == []
    assert journal.scope(after).hunks == tuple(after)


def test_a_reverted_and_returned_hunk_is_reviewed_again() -> None:
    journal = _Journal()
    both = _hunks(_diff("a.py", AUTHORIZE, ROUTE))
    journal.complete(both)
    journal.complete(_hunks(_diff("a.py", ROUTE)))

    assert journal.scope(both).hunks == (both[0],)


def test_a_file_gone_from_the_diff_loses_entries_of_every_config() -> None:
    """Откат файла и возврат, между которыми область пуста: модель не нужна, записи удаляются."""
    journal = _Journal()
    both = _hunks(_diff("a.py", AUTHORIZE), _diff("b.py", HELPER))
    journal.complete(both, config="old")
    journal.complete(both)
    only_b = _hunks(_diff("b.py", HELPER))

    scope = journal.scope(only_b)
    assert (scope.hunks, scope.gone_files) == ((), frozenset({"a.py"}))
    journal.complete(only_b)

    assert {e.path for e in journal.entries} == {"b.py"}
    assert journal.scope(both).hunks == (both[0],)


def test_an_empty_diff_keeps_no_entry() -> None:
    journal = _Journal()
    journal.complete(_hunks(_diff("a.py", AUTHORIZE)))

    changes = journal.complete([])

    assert (changes.diff_files, changes.upserts, journal.entries) == (frozenset(), (), [])


def test_a_copied_block_is_in_scope_and_is_not_written() -> None:
    journal = _Journal()
    [original] = _hunks(_diff("a.py", HELPER))
    journal.complete([original])
    copies = _hunks(_diff("a.py", HELPER, HELPER.replace("-40 +42,2", "-60 +63,2")), _diff("b.py", HELPER))

    assert journal.scope(copies).hunks == tuple(copies), "в другом файле - другой путь и своя запись"
    changes = journal.complete(copies)

    assert [e.path for e in changes.upserts] == ["b.py"]


def test_a_manual_run_takes_the_whole_diff_and_still_reports_reverted_and_gone_files() -> None:
    journal = _Journal()
    journal.complete(_hunks(_diff("a.py", AUTHORIZE, ROUTE), _diff("b.py", HELPER)))
    after = _hunks(_diff("a.py", ROUTE))

    scope = journal.scope(after, manual=True)

    assert (scope.hunks, scope.covered) == (tuple(after), ())
    assert (scope.reverted_files, scope.gone_files) == (frozenset({"a.py"}), frozenset({"b.py"}))


def test_a_manual_run_keeps_the_entries_of_omitted_hunks() -> None:
    journal = _Journal()
    hunks = _hunks(_diff("a.py", AUTHORIZE, ROUTE), _diff("b.py", HELPER))
    journal.complete(hunks)

    journal.complete(hunks, shown=hunks[:1], manual=True)

    assert journal.scope(hunks).hunks == ()


# --- находки и причины перепроверки -------------------------------------------------------------


def test_a_finding_belongs_to_the_hunk_of_its_side_and_line() -> None:
    first, second, other = _hunks(
        _diff("a.py", "@@ -1,3 +1,2 @@\n a\n-b\n c", "@@ -20,3 +19,2 @@\n d\n-e\n f"), _diff("b.py", HELPER)
    )
    removed = _finding(line=21, side=DiffSide.OLD)
    context = _finding(line=1, number=101)
    elsewhere = _finding(path="c.py", line=1, number=102)

    placed = findings_by_hunk([removed, context, elsewhere], [first, second, other])

    assert placed == {second: (removed,), first: (context,)}


def test_a_finding_on_a_removed_line_marks_only_its_hunk() -> None:
    journal = _Journal()
    first, second = hunks = _hunks(_diff("a.py", "@@ -1,2 +1 @@\n a\n-b", "@@ -20,2 +19 @@\n d\n-e"))

    journal.complete(hunks, findings=[_finding(line=21, side=DiffSide.OLD)])

    assert journal.scope(hunks).hunks == (second,)
    assert journal.scope(hunks).covered == (first,)


def test_a_returned_vulnerability_stays_in_scope() -> None:
    journal = _Journal()
    [hunk] = hunks = _hunks(_diff("a.py", AUTHORIZE))
    journal.complete(hunks, findings=[_finding(severity=FindingSeverity.CRITICAL)])

    scope = journal.scope(hunks)

    assert (scope.hunks, scope.recheck) == ((hunk,), frozenset({hunk}))


def test_a_rechecked_hunk_without_findings_becomes_covered() -> None:
    journal = _Journal()
    hunks = _hunks(_diff("a.py", AUTHORIZE))
    journal.complete(hunks, findings=[_finding()])

    journal.complete(hunks)

    assert journal.scope(hunks).hunks == ()


@pytest.mark.parametrize(
    ("severity", "reason"),
    [
        (FindingSeverity.LOW, None),
        (FindingSeverity.HIGH, None),
        (FindingSeverity.CRITICAL, RecheckReason.FINDING),
    ],
)
def test_only_a_critical_finding_survives_a_thread_closed_by_a_human(severity, reason) -> None:
    journal = _Journal()
    hunks = _hunks(_diff("a.py", AUTHORIZE))
    finding = _finding(severity=severity)

    journal.complete(hunks, findings=[finding], suppressed=[finding])

    assert list(journal.reasons().values()) == [reason]


def test_a_rejected_candidate_marks_only_the_shown_hunks_of_its_file() -> None:
    journal = _Journal()
    hunks = _hunks(_diff("a.py", AUTHORIZE, ROUTE), _diff("b.py", HELPER))

    journal.complete(hunks, shown=[hunks[0], hunks[2]], rejected=["a.py", "not/in/diff.py"])

    assert journal.reasons() == {
        ("a.py", hunk_digest(hunks[0])): RecheckReason.REJECTED,
        ("b.py", hunk_digest(hunks[2])): None,
    }


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"rejected": ["a.py"]}, RecheckReason.REJECTED),
        ({"rejected": ["a.py"], "findings": [_finding()]}, RecheckReason.FINDING),
        ({"rules_budget": ["a.py"], "findings": [_finding()]}, RecheckReason.RULES_BUDGET),
        ({"rules_unavailable": True, "rules_budget": ["a.py"]}, RecheckReason.RULES_UNAVAILABLE),
    ],
)
def test_the_first_reason_by_priority_is_stored(kwargs: dict[str, Any], reason: RecheckReason) -> None:
    journal = _Journal()

    journal.complete(_hunks(_diff("a.py", AUTHORIZE)), **kwargs)

    assert list(journal.reasons().values()) == [reason]


def test_the_written_entry_carries_the_run_and_the_config() -> None:
    [hunk] = hunks = _hunks(_diff("a.py", AUTHORIZE))

    [entry] = _Journal().complete(hunks).upserts

    assert entry == ReviewedHunk(
        id=UUID(int=1000), merge_request_id=MR_ID, path="a.py", hunk_digest=hunk_digest(hunk),
        config_digest=CONFIG, review_run_id=RUN_ID, recheck_reason=None, created_at=NOW, updated_at=NOW,
    )

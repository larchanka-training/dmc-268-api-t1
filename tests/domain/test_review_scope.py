"""Область повторного ревью и журнал проверенных hunk'ов (change `incremental-review`, D2-D7).

Диффы литеральные и разбираются настоящим `parse_diff`; сценарии прогонов идут по
чистым функциям: область → показанные hunk'и → изменения журнала → следующая область.
"""

import difflib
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
    with_fresh_entries,
)

from ..application.test_context_assembly import JOB, LIMITS
from ..fakes.unit_of_work import FakeReviewedHunkRepo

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
    """Прогоны одного запроса на изменение поверх фейка репозитория."""

    def __init__(self) -> None:
        self.repo = FakeReviewedHunkRepo()
        self._ids = count(1000)

    def entries(self, config: str = CONFIG) -> list[ReviewedHunk]:
        return self.repo.list_for_config(MR_ID, config)

    def scope(self, hunks: Iterable[Hunk], *, config: str = CONFIG, manual: bool = False) -> Scope:
        return review_scope(hunks, self.entries(config), config, manual=manual)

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
        run: UUID = RUN_ID,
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
            review_run_id=run,
            now=NOW,
            new_id=lambda: UUID(int=next(self._ids)),
        )
        self.repo.delete_files(MR_ID, config, changes.reverted_files)
        self.repo.delete_other_files(MR_ID, changes.diff_files)
        self.repo.upsert_many(changes.upserts)
        return changes

    def reasons(self) -> dict[tuple[str, str], RecheckReason | None]:
        return {(e.path, e.hunk_digest): e.recheck_reason for e in self.entries()}


# --- дайджесты ---------------------------------------------------------------------------------


def test_shifting_lines_keeps_the_hunk_digest() -> None:
    [before] = _hunks(_diff("a.py", "@@ -1,2 +1,3 @@\n x\n+y\n z"))
    [after] = _hunks(_diff("a.py", "@@ -1,2 +14,3 @@ def f():\n x\n+y\n z"))

    assert hunk_digest(before) == hunk_digest(after)


@pytest.mark.parametrize(
    "changed", ["@@ -1 +1,2 @@\n x\n+run \\ ", "@@ -1 +1,2 @@\n x\n-run \\", "@@ -1 +1,2 @@\n y\n+run \\"]
)
def test_any_byte_of_a_line_or_its_marker_changes_the_digest(changed: str) -> None:
    [before] = _hunks(_diff("a.sh", "@@ -1 +1,2 @@\n x\n+run \\"))
    [after] = _hunks(_diff("a.sh", changed))

    assert hunk_digest(before) != hunk_digest(after)


def _real_diff(path: str, base: Sequence[str], head: Sequence[str]) -> list[Hunk]:
    """PR diff с тремя строками контекста, как у git: hunk'и строит `difflib`, разбирает `parse_diff`."""
    body = list(difflib.unified_diff(base, head, lineterm=""))[2:]
    return _hunks(_diff(path, "\n".join(body)))


def _buckets(*public: str) -> list[str]:
    """Бакеты с одинаковыми телами; `public = true` - посередине названных."""
    lines: list[str] = []
    for name in ("assets", "customer_data"):
        access = ["  public = true"] if name in public else []
        lines += [f'bucket "{name}" {{', "  a = 1", "  b = 2", "  c = 3", *access, "  d = 4", "  e = 5", "  f = 6", "}"]
    return lines


def _body(hunk: Hunk) -> str:
    return hunk.text.partition("\n")[2]


def test_a_block_moved_to_another_place_with_the_same_context_is_reviewed_again() -> None:
    [assets] = _real_diff("main.tf", _buckets(), _buckets("assets"))
    [customers] = moved = _real_diff("main.tf", _buckets(), _buckets("customer_data"))
    assert _body(assets) == _body(customers), "отличается только место"
    journal = _Journal()
    journal.complete([assets])

    scope = journal.scope(moved)

    assert (scope.hunks, scope.covered) == ((customers,), ())


def test_a_moved_away_check_returns_the_file_even_when_the_order_is_unchanged() -> None:
    def source(guarded: str) -> list[str]:
        lines: list[str] = []
        for name in ("delete", "purge"):
            guard = ["    authorize(u)"] if name == guarded else []
            lines += [f"def {name}(u):", "    a = 1", "    b = 2", "    c = 3", *guard, "    d = 4", "    e = 5",
                      "    f = 6", ""]
        # Разделитель не даёт hunk'у с `route()` склеиться с изменением в функции.
        return [*lines, *(f"x{n} = {n}" for n in range(8)), "app = App()", "run()"]

    base = source("")
    before = _real_diff("a.py", base, [*source("delete"), "route()"])
    after = _real_diff("a.py", base, [*source("purge"), "route()"])
    assert [_body(h) for h in before] == [_body(h) for h in after]
    journal = _Journal()
    journal.complete(before)

    assert journal.scope(after).hunks == tuple(after)


def test_lines_added_to_the_base_above_a_hunk_return_it() -> None:
    base = _buckets()
    before = _real_diff("main.tf", base, _buckets("assets"))
    header = ["terraform {", "}", ""]
    after = _real_diff("main.tf", [*header, *base], [*header, *_buckets("assets")])
    assert [_body(h) for h in before] == [_body(h) for h in after]
    journal = _Journal()
    journal.complete(before)

    assert journal.scope(after).hunks == tuple(after)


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


def test_a_file_exactly_at_the_limit_with_a_boundary_stays_whole() -> None:
    parsed = _new_file([*_function("a", 40), *_function("b", 40)])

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

    assert journal.entries() == []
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

    assert journal.scope(only_b).hunks == ()
    journal.complete(only_b)

    assert {e.path for e in (*journal.entries(), *journal.entries("old"))} == {"b.py"}
    assert journal.scope(both).hunks == (both[0],)


def test_an_empty_diff_keeps_no_entry() -> None:
    journal = _Journal()
    journal.complete(_hunks(_diff("a.py", AUTHORIZE)))

    changes = journal.complete([])

    assert (changes.diff_files, changes.upserts, journal.entries()) == (frozenset(), (), [])


def _segments(*functions: list[str]) -> tuple[Hunk, ...]:
    """Сегменты нового файла: у всех нет старой стороны, поэтому одинаковые дают один дайджест."""
    return split_segments(_new_file([line for function in functions for line in function])).hunks


def test_a_copied_segment_is_in_scope_and_has_one_entry_with_both_positions() -> None:
    a, b = _function("a", 40), _function("b", 50)
    journal = _Journal()
    journal.complete(_segments(a, b))
    copies = _segments(a, b, a)

    assert journal.scope(copies).hunks == (copies[0], copies[2])
    journal.complete(copies)

    assert sorted(e.positions for e in journal.entries()) == [(0, 2), (1,)]
    assert journal.scope(copies).hunks == (copies[0], copies[2]), "повторяющийся не покрыт и после записи"


def test_a_copied_block_of_an_existing_file_puts_only_the_copy_in_scope() -> None:
    journal = _Journal()
    journal.complete(_hunks(_diff("a.py", HELPER)))
    both = _hunks(_diff("a.py", HELPER, HELPER.replace("-40 +42,2", "-60 +63,2")))

    assert journal.scope(both).hunks == (both[1],)


@pytest.mark.parametrize("copies_left", [1, 0], ids=["одна копия", "обе убраны"])
def test_removing_copies_of_a_repeated_segment_returns_the_file(copies_left: int) -> None:
    a, b, c = _function("a", 40), _function("b", 50), _function("c", 40)
    journal = _Journal()
    journal.complete(_segments(a, a, b, c))

    after = _segments(*[a] * copies_left, b, c)

    assert journal.scope(after).hunks == after


def test_reordered_segments_return_the_file() -> None:
    routes, auth = _function("routes", 50), _function("require_auth", 40)
    before = split_segments(_new_file([*auth, *routes])).hunks
    journal = _Journal()
    journal.complete(before)
    after = split_segments(_new_file([*routes, *auth])).hunks

    assert sorted(map(hunk_digest, after)) == sorted(map(hunk_digest, before))
    assert journal.scope(after).hunks == after


@pytest.mark.parametrize("copy_shown", [True, False], ids=["копия с находкой", "копия отложена"])
def test_a_copy_left_alone_is_not_covered_by_the_entry_of_the_original(copy_shown: bool) -> None:
    a, b = _function("a", 40), _function("b", 50)
    journal = _Journal()
    journal.complete(_segments(a, b))
    both = _segments(a, b, a)
    finding = _finding(path="new.py", line=both[2].new_start)
    journal.complete(both, shown=both if copy_shown else [], findings=[finding] if copy_shown else [])

    left = _segments(b, a)

    assert journal.scope(left).hunks == left


def test_a_new_hunk_above_reviewed_ones_only_moves_their_positions() -> None:
    journal = _Journal()
    before = _hunks(_diff("a.py", ROUTE, HELPER))
    journal.complete(before)
    stored = journal.entries()
    after = _hunks(_diff("a.py", AUTHORIZE, ROUTE, HELPER))
    assert journal.scope(after).hunks == (after[0],)

    journal.complete(after, shown=())

    moved = {e.hunk_digest: e for e in journal.entries()}
    assert [moved[hunk_digest(h)].positions for h in before] == [(1,), (2,)]
    assert [(e.id, e.review_run_id, e.recheck_reason) for e in journal.entries()] == [
        (e.id, e.review_run_id, e.recheck_reason) for e in stored
    ]
    assert journal.scope(after).hunks == (after[0],)


def test_a_manual_run_takes_the_whole_diff_and_still_reports_reverted_and_diff_files() -> None:
    journal = _Journal()
    journal.complete(_hunks(_diff("a.py", AUTHORIZE, ROUTE), _diff("b.py", HELPER)))
    after = _hunks(_diff("a.py", ROUTE))

    scope = journal.scope(after, manual=True)

    assert (scope.hunks, scope.covered) == (tuple(after), ())
    assert (scope.reverted_files, scope.diff_files) == (frozenset({"a.py"}), frozenset({"a.py"}))


def test_a_manual_run_on_fully_covered_hunks_takes_them_all() -> None:
    journal = _Journal()
    hunks = _hunks(_diff("a.py", AUTHORIZE, ROUTE), _diff("b.py", HELPER))
    journal.complete(hunks)
    assert journal.scope(hunks).hunks == ()

    scope = journal.scope(hunks, manual=True)

    assert (scope.hunks, scope.covered, scope.reverted_files) == (tuple(hunks), (), frozenset())


def test_a_manual_run_keeps_the_entries_of_omitted_hunks() -> None:
    journal = _Journal()
    hunks = _hunks(_diff("a.py", AUTHORIZE, ROUTE), _diff("b.py", HELPER))
    journal.complete(hunks)

    journal.complete(hunks, shown=hunks[:1], manual=True)

    assert journal.scope(hunks).hunks == ()


# --- находки и причины перепроверки -------------------------------------------------------------


def test_a_refresh_of_an_omitted_hunk_keeps_its_recheck_reason() -> None:
    journal = _Journal()
    hunks = _hunks(_diff("a.py", AUTHORIZE))
    journal.complete(hunks, findings=[_finding()])

    journal.complete(hunks, shown=())

    assert list(journal.reasons().values()) == [RecheckReason.FINDING]


def test_a_finding_belongs_to_the_hunk_of_its_side_and_line() -> None:
    first, second, other = _hunks(
        _diff("a.py", "@@ -1,3 +1,2 @@\n a\n-b\n c", "@@ -20,3 +19,2 @@\n d\n-e\n f"), _diff("b.py", HELPER)
    )
    removed = _finding(line=21, side=DiffSide.OLD)
    context = _finding(line=1, number=101)
    elsewhere = _finding(path="c.py", line=1, number=102)

    placed = findings_by_hunk([removed, context, elsewhere], [first, second, other])

    assert placed == {second: (removed,), first: (context,)}


def test_a_finding_on_the_first_line_of_the_next_segment_belongs_to_it() -> None:
    first, second = segments = split_segments(_new_file(["x"] * 100)).hunks
    finding = _finding(path="new.py", line=second.new_start)

    assert findings_by_hunk([finding], segments) == {second: (finding,)}
    assert first.new_start + first.new_count == second.new_start, "сегменты смежные"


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
        config_digest=CONFIG, review_run_id=RUN_ID, recheck_reason=None, positions=(0,), created_at=NOW, updated_at=NOW,
    )


# --- случайные последовательности правок ------------------------------------------------------


def _is_subsequence(old: Sequence[str], new: Sequence[str]) -> bool:
    rest = iter(new)
    return all(item in rest for item in old)


def _edit(rng: random.Random, tokens: list[str], history: list[list[str]]) -> list[str]:
    edited = list(tokens)
    kind = rng.choice(["insert", "delete", "copy", "move", "revert", "none"])
    if kind == "insert" or not edited:
        edited.insert(rng.randint(0, len(edited)), rng.choice("abcdefgh"))
    elif kind == "delete":
        del edited[rng.randrange(len(edited))]
    elif kind == "copy":
        edited.insert(rng.randint(0, len(edited)), rng.choice(edited))
    elif kind == "move":
        token = edited.pop(rng.randrange(len(edited)))
        edited.insert(rng.randint(0, len(edited)), token)
    elif kind == "revert" and history:
        edited = list(rng.choice(history))
    return edited


@pytest.mark.parametrize("seed", range(40))
def test_a_hunk_is_covered_only_while_the_reviewed_hunks_of_its_file_stay_intact(seed: int) -> None:
    """Эталон - проверенные дайджесты файла в порядке PR diff и итог их последнего показа.

    Начало старой стороны у всех hunk'ов нулевое, как у сегментов: копии и перестановки видны
    только по порядку.
    """
    rng = random.Random(seed)
    journal = _Journal()
    files: dict[str, list[str]] = {"a.py": ["a", "b"], "b.py": ["a"]}
    history: list[list[str]] = []
    reviewed: dict[str, list[str]] = {}
    clean: dict[tuple[str, str], bool] = {}
    covered_total = 0
    for _ in range(40):
        path = rng.choice(["a.py", "a.py", "b.py"])
        history.append(files[path])
        files[path] = _edit(rng, files[path], history)
        hunks = _hunks(
            *(
                _diff(name, *(f"@@ -0,0 +{n * 10},1 @@\n+{token}" for n, token in enumerate(tokens, 1)))
                for name, tokens in files.items()
                if tokens
            )
        )
        scope = journal.scope(hunks)
        current = {name: [hunk_digest(h) for h in hunks if h.file_path == name] for name in files}
        for hunk in scope.covered:
            digest = hunk_digest(hunk)
            assert digest in reviewed.get(hunk.file_path, []), "эти байты показаны в completed прогоне"
            assert _is_subsequence(reviewed[hunk.file_path], current[hunk.file_path])
            assert current[hunk.file_path].count(digest) == 1
            assert clean[hunk.file_path, digest], "последний показ - без находок"
        covered_total += len(scope.covered)
        if rng.random() < 0.2:
            continue  # прогон не `completed`: журнал не меняется
        shown = [h for h in scope.hunks if rng.random() < 0.7]
        found = [h for h in shown if rng.random() < 0.2]
        journal.complete(hunks, shown=shown, findings=[_finding(h.file_path, h.new_start) for h in found])
        sent = {(h.file_path, hunk_digest(h)) for h in shown}
        clean.update(dict.fromkeys(sent, True))
        clean.update(dict.fromkeys(((h.file_path, hunk_digest(h)) for h in found), False))
        for name, digests in current.items():
            known = reviewed.get(name, [])
            if not _is_subsequence(known, digests):
                known = []
            reviewed[name] = [d for d in digests if d in known or (name, d) in sent]
    assert covered_total, "последовательность что-то покрывала, иначе свойство проверено впустую"


# --- журнал, изменённый другим прогоном, пока этот работал -----------------------------------


def _finish_on(
    journal: _Journal,
    start: Scope,
    *,
    shown: Sequence[Hunk] = (),
    findings: Sequence[Finding] = (),
    rejected: Sequence[str] = (),
) -> JournalChanges:
    """Прогон с областью `start` дошёл до `completed`: изменения считаются на свежих записях."""
    changes = journal_changes(
        with_fresh_entries(start, journal.entries()),
        shown=shown,
        findings=findings,
        suppressed_finding_ids=(),
        rejected_paths=rejected,
        rules_unavailable=False,
        rules_budget_paths=(),
        merge_request_id=MR_ID,
        config_digest=CONFIG,
        review_run_id=UUID(int=3),
        now=NOW,
        new_id=lambda: UUID(int=next(journal._ids)),
    )
    journal.repo.delete_files(MR_ID, CONFIG, changes.reverted_files)
    journal.repo.delete_other_files(MR_ID, changes.diff_files)
    journal.repo.upsert_many(changes.upserts)
    return changes


def test_a_late_position_refresh_keeps_the_reason_written_by_another_run() -> None:
    hunks = _hunks(_diff("a.py", AUTHORIZE))
    journal = _Journal()
    journal.complete(hunks)
    start = journal.scope(hunks)
    journal.complete(hunks, findings=[_finding()], manual=True, run=UUID(int=4))

    _finish_on(journal, start)

    assert list(journal.reasons().values()) == [RecheckReason.FINDING]


@pytest.mark.parametrize("known_at_start", [True, False])
def test_a_clean_result_does_not_erase_a_finding_of_a_run_that_completed_meanwhile(known_at_start: bool) -> None:
    hunks = _hunks(_diff("a.py", AUTHORIZE))
    journal = _Journal()
    if known_at_start:
        journal.complete(hunks)
    start = journal.scope(hunks, manual=True)
    journal.complete(hunks, findings=[_finding()], manual=True, run=UUID(int=4))

    _finish_on(journal, start, shown=hunks)

    assert list(journal.reasons().values()) == [RecheckReason.FINDING]


def test_a_reason_known_at_start_is_cleared_by_a_clean_recheck() -> None:
    hunks = _hunks(_diff("a.py", AUTHORIZE))
    journal = _Journal()
    journal.complete(hunks, findings=[_finding()])
    start = journal.scope(hunks)

    _finish_on(journal, start, shown=hunks)

    assert list(journal.reasons().values()) == [None]


def test_a_hunk_recorded_by_another_run_and_absent_here_returns_the_file() -> None:
    """Другой прогон успел записать hunk, которого в этом диффе нет: записи файла снимаются целиком."""
    authorize, route = _hunks(_diff("a.py", AUTHORIZE, ROUTE))
    journal = _Journal()
    journal.complete([route])
    start = journal.scope([route])
    journal.complete([authorize, route])

    changes = _finish_on(journal, start)

    assert changes.reverted_files == {"a.py"}
    assert journal.reasons() == {}


def test_an_entry_deleted_by_another_run_is_not_restored() -> None:
    hunks = _hunks(_diff("a.py", AUTHORIZE))
    journal = _Journal()
    journal.complete(hunks)
    start = journal.scope(hunks)
    journal.repo.delete_files(MR_ID, CONFIG, {"a.py"})

    _finish_on(journal, start)

    assert journal.reasons() == {}


@pytest.mark.parametrize("lost", ["deleted", "reverted"])
def test_a_shown_hunk_is_not_recorded_without_the_neighbours_it_relied_on(lost: str) -> None:
    """Пока прогон ждал модель, запись `authorize` сняли или у файла появилась запись о hunk'е,
    которого в его диффе нет: роут, проверенный рядом с ней, не записывается."""
    authorize, route = _hunks(_diff("a.py", AUTHORIZE, ROUTE))
    journal = _Journal()
    journal.complete([authorize])
    start = journal.scope([authorize, route])
    assert start.hunks == (route,)
    if lost == "deleted":
        journal.repo.delete_files(MR_ID, CONFIG, {"a.py"})
    else:
        [other] = _hunks(_diff("a.py", HELPER))
        journal.complete([authorize, other], run=UUID(int=4))

    changes = _finish_on(journal, start, shown=start.hunks)

    assert changes.reverted_files == {"a.py"}
    assert journal.reasons() == {}


def test_a_stronger_reason_of_another_run_outlives_a_weaker_own_one() -> None:
    hunks = _hunks(_diff("a.py", AUTHORIZE))
    journal = _Journal()
    journal.complete(hunks)
    start = journal.scope(hunks, manual=True)
    journal.complete(hunks, findings=[_finding()], manual=True, run=UUID(int=4))

    _finish_on(journal, start, shown=hunks, rejected=["a.py"])

    assert list(journal.reasons().values()) == [RecheckReason.FINDING]


def test_entries_of_another_run_in_another_order_return_the_file_to_a_run_that_started_without_them() -> None:
    """Прогон начинал без записей, а пока работал, другой записал hunk, которого в его диффе нет."""
    authorize, route = _hunks(_diff("a.py", AUTHORIZE, ROUTE))
    journal = _Journal()
    start = journal.scope([route])
    journal.complete([authorize, route], run=UUID(int=4))

    _finish_on(journal, start)

    assert journal.reasons() == {}


def test_a_file_returned_to_scope_at_start_is_recorded_again() -> None:
    """Файл вернулся в область до начала прогона: он показан целиком и пишется заново."""
    authorize, route = _hunks(_diff("a.py", AUTHORIZE, ROUTE))
    journal = _Journal()
    journal.complete([authorize, route])
    start = journal.scope([route])
    assert start.reverted_files == {"a.py"}

    _finish_on(journal, start, shown=start.hunks)

    assert list(journal.reasons().values()) == [None]


def test_a_stronger_own_reason_replaces_a_weaker_one_of_another_run() -> None:
    hunks = _hunks(_diff("a.py", AUTHORIZE))
    journal = _Journal()
    journal.complete(hunks)
    start = journal.scope(hunks, manual=True)
    journal.complete(hunks, manual=True, run=UUID(int=4), rejected=["a.py"])

    _finish_on(journal, start, shown=hunks, findings=[_finding()])

    assert list(journal.reasons().values()) == [RecheckReason.FINDING]

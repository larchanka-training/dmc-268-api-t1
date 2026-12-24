"""Сводка ревью: какие файлы проверены и какие риски нашлись (#279)."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

from app.domain.entities import DiffAnchor, Finding, Hunk, ParsedFile, ReviewedHunk
from app.domain.enums import DiffSide, FindingCategory, FindingSeverity, RecheckReason
from app.domain.review_comment import format_summary_comment
from app.domain.review_coverage import ReviewCoverage, review_coverage
from app.domain.review_scope import Scope, hunk_digest, review_scope

NOW = datetime(2026, 11, 4, tzinfo=UTC)


def hunk(path: str, start: int) -> Hunk:
    return Hunk(file_path=path, new_start=start, new_count=1)


def finding(category: FindingCategory, severity: FindingSeverity) -> Finding:
    return Finding(
        id=uuid4(),
        review_run_id=uuid4(),
        anchor=DiffAnchor(file_path="app/a.py", side=DiffSide.NEW, new_line=1),
        category=category,
        severity=severity,
        message="m",
        created_at=NOW,
        updated_at=NOW,
    )


def test_coverage_splits_files_by_what_the_model_saw() -> None:
    whole, half = (hunk("app/a.py", 1),), (hunk("app/b.py", 1), hunk("app/b.py", 50))
    files = (
        ParsedFile(file_path="app/a.py", hunks=whole),
        ParsedFile(file_path="app/b.py", hunks=half),
        ParsedFile(file_path="app/c.py", hunks=(hunk("app/c.py", 1),)),
        ParsedFile(file_path="uv.lock", hunks=(hunk("uv.lock", 1),)),
        ParsedFile(file_path="logo.png", is_binary=True),
    )

    coverage = review_coverage(files, shown=(*whole, half[0]), max_file_bytes=262_144)

    assert coverage == ReviewCoverage(
        reviewed=("app/a.py",),
        partial=("app/b.py",),
        not_reviewed=("app/c.py",),
        filtered=("uv.lock", "logo.png"),
    )


def test_coverage_counts_bundles_and_oversized_changes_as_filtered() -> None:
    """#293: охват относит к «отброшенным фильтром» те же файлы, что `filter_diff_files`."""
    big = Hunk(file_path="tests/snapshots/page.json", new_start=1, new_count=1, text="+" + "x" * 2_000)
    files = (
        ParsedFile(file_path="app/a.py", hunks=(hunk("app/a.py", 1),)),
        ParsedFile(file_path="dist/app.js", hunks=(hunk("dist/app.js", 1),)),
        ParsedFile(file_path="static/app.js.map", hunks=(hunk("static/app.js.map", 1),)),
        ParsedFile(file_path="tests/snapshots/page.json", hunks=(big,)),
    )

    coverage = review_coverage(files, shown=files[0].hunks, max_file_bytes=1_000)

    assert coverage.reviewed == ("app/a.py",)
    assert coverage.filtered == ("dist/app.js", "static/app.js.map", "tests/snapshots/page.json")
    body = format_summary_comment("Проблема.", (), "час", findings=(), coverage=coverage)
    assert "Отброшены фильтром: lock-файлы, сгенерированные, бандлы, vendor, бинарные и слишком большие изменения" in body


def test_summary_lists_risks_and_files_under_details() -> None:
    coverage = ReviewCoverage(reviewed=("app/a.py",), partial=("app/b.py",), not_reviewed=(), filtered=("uv.lock",))
    findings = (
        finding(FindingCategory.SECURITY, FindingSeverity.CRITICAL),
        finding(FindingCategory.SECURITY, FindingSeverity.HIGH),
        finding(FindingCategory.CORRECTNESS, FindingSeverity.HIGH),
        finding(FindingCategory.READABILITY, FindingSeverity.LOW),
    )

    body = format_summary_comment("Проблема.", (), "час", findings=findings, coverage=coverage)

    assert "**Риски**\n- Безопасность: 🔴 Критично — 1, 🟠 Существенно — 1\n- Корректность: 🟠 Существенно — 1" in body
    assert "Читаемость" not in body
    assert "<details>\n<summary>Файлы: проверено 1, частично 1, отброшено фильтром 1</summary>\n\n" in body
    assert "- `app/b.py`" in body and "- `uv.lock`" in body and body.endswith("</details>")


def test_summary_without_serious_findings_has_no_risks_block() -> None:
    body = format_summary_comment(
        "Проблема.", (), "час", findings=(finding(FindingCategory.READABILITY, FindingSeverity.MEDIUM),),
        coverage=ReviewCoverage(reviewed=("a.py",), partial=(), not_reviewed=(), filtered=()),
    )

    assert "Риски" not in body


def test_hostile_path_cannot_break_out_of_the_list() -> None:
    """Имя файла пишет автор PR: обратные кавычки и управляющие символы не ломают разметку."""
    coverage = ReviewCoverage(reviewed=("a`</details>`b.py", "x\ny.py"), partial=(), not_reviewed=(), filtered=())

    body = format_summary_comment("П.", (), "час", findings=(), coverage=coverage)

    assert "- `a<U+0060></details><U+0060>b.py`" in body
    assert "\ny.py" not in body
    assert body.count("</details>") == 2


def test_long_file_list_is_capped() -> None:
    paths = tuple(f"f{i}.py" for i in range(120))
    coverage = ReviewCoverage(reviewed=paths, partial=(), not_reviewed=(), filtered=())

    body = format_summary_comment("П.", (), "час", findings=(), coverage=coverage)

    assert "- `f49.py`" in body and "f50.py" not in body
    assert "- … и ещё 70" in body


def test_hostile_long_paths_keep_the_comment_under_the_github_limit() -> None:
    """Имена пишет автор PR: 5 групп по 50 путей из управляющих байт или обратных кавычек не превышают 65 536 символов."""
    for char in ("\x01", "`"):
        paths = tuple(char * 4000 + str(i) for i in range(60))
        coverage = ReviewCoverage(reviewed=paths, previously=paths, partial=paths, not_reviewed=paths, filtered=paths)

        body = format_summary_comment(
            "П.", (), "час", findings=(), coverage=coverage, open_threads=(10**6, FindingSeverity.CRITICAL)
        )

        assert len(body) < 65_536, repr(char)


def test_a_long_model_text_is_cut_to_keep_the_comment_under_the_github_limit() -> None:
    """Пять полных групп путей, риски и открытые треды уже занимают ~52 тысячи символов; длину
    ответа модели ограничивают только токены. Режется текст модели, а не то, что строит код."""
    paths = tuple(f"{n:03}/" + "p" * 400 for n in range(60))
    coverage = ReviewCoverage(paths, paths, paths, paths, paths)
    findings = tuple(finding(c, s) for c in FindingCategory for s in FindingSeverity)

    body = format_summary_comment(
        "п" * 40_000, ("х" * 30_000,), "э" * 20_000,
        findings=findings, coverage=coverage, open_threads=(10**6, FindingSeverity.CRITICAL),
    )

    # Запас под маркер прогона, который дописывает адаптер.
    assert len(body) <= 65_536 - 200
    assert body.startswith("п" * 1_000) and "…\n\n**Открытые замечания:**" in body
    assert "**Риски**" in body and body.endswith("</details>")


def test_file_without_hunks_is_not_listed() -> None:
    coverage = review_coverage((ParsedFile(file_path="new_name.py", old_path="old_name.py"),), shown=(), max_file_bytes=262_144)
    assert coverage == ReviewCoverage((), (), (), ())


# --- incremental-review: охват по журналу ---------------------------------------------------


def _block(path: str, start: int) -> Hunk:
    return Hunk(file_path=path, old_start=start, new_start=start, new_count=1, text=f"@@ -{start} +{start} @@\n+{path}{start}")


def _entry(hunk: Hunk, position: int = 0, reason: RecheckReason | None = None) -> ReviewedHunk:
    return ReviewedHunk(
        id=uuid4(), merge_request_id=uuid4(), path=hunk.file_path, hunk_digest=hunk_digest(hunk),
        config_digest="config", review_run_id=uuid4(), recheck_reason=reason, positions=(position,),
        created_at=NOW, updated_at=NOW,
    )


def _coverage(hunks: Sequence[Hunk], scope: Scope, shown: Sequence[Hunk]) -> ReviewCoverage:
    paths = dict.fromkeys(h.file_path for h in hunks)
    files = tuple(ParsedFile(file_path=p, hunks=tuple(h for h in hunks if h.file_path == p)) for p in paths)
    return review_coverage(files, shown, max_file_bytes=262_144, scope=scope)


def test_a_file_checked_by_an_earlier_run_is_listed_as_checked_before() -> None:
    a, b = _block("a.py", 1), _block("b.py", 1)
    scope = review_scope((a, b), [_entry(b)], "config")

    coverage = _coverage((a, b), scope, scope.hunks)

    assert (coverage.reviewed, coverage.previously, coverage.not_reviewed) == (("a.py",), ("b.py",), ())
    body = format_summary_comment("П.", (), "час", findings=(), coverage=coverage)
    assert "проверено 1, проверено раньше 1" in body
    assert "**Проверены раньше: изменения не менялись с прежнего ревью**\n- `b.py`" in body


def test_a_file_checked_partly_now_and_partly_before_is_reviewed() -> None:
    new, old = _block("c.py", 1), _block("c.py", 50)
    scope = review_scope((new, old), [_entry(old)], "config")
    # Записанный hunk стоит вторым - порядок записей не нарушен, файл не возвращён.

    coverage = _coverage((new, old), scope, scope.hunks)

    assert (coverage.reviewed, coverage.partial) == (("c.py",), ())


def test_an_omitted_hunk_whose_record_the_run_deletes_makes_the_file_partial() -> None:
    first, route, gone = _block("d.py", 1), _block("d.py", 50), _block("d.py", 90)
    scope = review_scope((first, route), [_entry(gone, 0), _entry(route, 1)], "config")
    assert scope.reverted_files == {"d.py"}

    coverage = _coverage((first, route), scope, [first])

    assert (coverage.reviewed, coverage.previously, coverage.partial) == ((), (), ("d.py",))


def test_a_manual_run_counts_omitted_hunks_with_clean_records_as_checked_before() -> None:
    a, b = _block("e.py", 1), _block("f.py", 1)
    scope = review_scope((a, b), [_entry(a), _entry(b)], "config", manual=True)

    coverage = _coverage((a, b), scope, [a])

    assert (coverage.reviewed, coverage.previously) == (("e.py",), ("f.py",))


def test_a_hunk_neither_shown_nor_covered_leaves_the_file_unchecked_or_partial() -> None:
    a, stale = _block("g.py", 1), _block("h.py", 1)
    scope = review_scope((a, stale), [_entry(stale, reason=RecheckReason.FINDING)], "config")

    coverage = _coverage((a, stale), scope, ())

    assert coverage.not_reviewed == ("g.py", "h.py")


def test_open_blocking_threads_are_named_under_any_summary() -> None:
    coverage = ReviewCoverage((), (), (), ())

    body = format_summary_comment(
        "Критичных проблем нет.", (), "час", findings=(), coverage=coverage,
        open_threads=(2, FindingSeverity.HIGH),
    )

    assert "**Открытые замечания:** в этом PR остаются незакрытые треды уровня high и выше: 2" in body


def test_a_repeated_hunk_is_not_covered_by_one_entry() -> None:
    """Копия прошла бы по записи оригинала: непоказанная остаётся непроверенной."""
    first = Hunk("a.py", 0, 0, 1, 1, frozenset({1}), text="@@ -0,0 +1 @@\n+x")
    second = replace(first, new_start=9, changed_new_lines=frozenset({9}), text="@@ -0,0 +9 @@\n+x")
    scope = review_scope((first, second), (_entry(first),), "config")
    file = ParsedFile(file_path="a.py", hunks=(first, second))

    coverage = review_coverage((file,), (first,), max_file_bytes=262_144, scope=scope)

    assert (coverage.partial, coverage.reviewed) == (("a.py",), ())

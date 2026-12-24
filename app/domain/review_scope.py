"""Что в PR diff ещё не проверено и что прогон запоминает (change `incremental-review`, D2-D7).

Чистые функции: hunk'и, записи журнала и итоги прогона приходят аргументами. Единица
области и журнала - hunk PR diff или сегмент нового файла, до расширения окнами:
окна зависят от бюджета прогона, а дайджест должен совпадать во всех прогонах.
"""

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from app.domain.entities import Finding, Hunk, ParsedFile, ReviewedHunk
from app.domain.enums import DiffSide, FindingSeverity, RecheckReason
from app.domain.prompt import PromptTexts

# Длиннее - hunk нового файла режется на сегменты: целиком большой файл в пакет не входит.
SEGMENT_MAX_LINES = 80


def hunk_digest(hunk: Hunk) -> str:
    """SHA-256 строк hunk'а как есть, с маркерами и без заголовка `@@`: сдвиг строк его не меняет."""
    return _sha256(hunk.text.partition("\n")[2])


def config_digest(
    *, prompts: PromptTexts, rules_digest: str, schema_version: str, models: Sequence[str]
) -> str:
    """Дайджест того, чем проверяли. `models` - настроенная цепочка, а не ответившая модель."""
    # JSON-список: части и модели не склеиваются друг с другом.
    parts = [prompts.review_system, prompts.verifier_system, rules_digest, schema_version, list(models)]
    return _sha256(json.dumps(parts))


def split_segments(file: ParsedFile) -> ParsedFile:
    """Разрезать длинный hunk нового файла на сегменты - самостоятельные hunk'и.

    Граница - строка без отступа после пустой; блок длиннее предела дробится ровно по нему.
    Сегменты не упаковываются до предела: вставка функции не меняет соседние.
    """
    if not file.is_added:
        return file
    return replace(file, hunks=tuple(s for hunk in file.hunks for s in _segments(hunk)))


def _segments(hunk: Hunk) -> tuple[Hunk, ...]:
    # Добавленная строка вместе с её маркером `\ No newline at end of file`.
    lines: list[list[str]] = []
    for line in hunk.text.split("\n")[1:]:
        if line.startswith("+"):
            lines.append([line])
        elif line.startswith("\\") and lines:
            lines[-1].append(line)
        else:
            return (hunk,)
    if len(lines) <= SEGMENT_MAX_LINES:
        return (hunk,)
    boundaries = [
        i for i in range(1, len(lines)) if not lines[i - 1][0][1:].strip() and lines[i][0][1:2].strip()
    ]
    segments: list[Hunk] = []
    for first, end in zip([0, *boundaries], [*boundaries, len(lines)], strict=True):
        for start in range(first, end, SEGMENT_MAX_LINES):
            chunk = lines[start : min(start + SEGMENT_MAX_LINES, end)]
            new_start = hunk.new_start + start
            header = f"@@ -{hunk.old_start},0 +{new_start},{len(chunk)} @@"
            segments.append(
                Hunk(
                    file_path=hunk.file_path,
                    old_start=hunk.old_start,
                    old_count=0,
                    new_start=new_start,
                    new_count=len(chunk),
                    changed_new_lines=frozenset(range(new_start, new_start + len(chunk))),
                    text="\n".join([header, *(part for line in chunk for part in line)]),
                )
            )
    return tuple(segments)


@dataclass(frozen=True, slots=True)
class Scope:
    """Область ревью прогона и то, что о PR diff нужно записи журнала и сводке."""

    # Что уходит модели, в порядке PR diff.
    hunks: tuple[Hunk, ...]
    # Из них те, чья запись журнала требует перепроверки.
    recheck: frozenset[Hunk]
    # Исключённое журналом: проверено раньше.
    covered: tuple[Hunk, ...]
    # Все файлы с hunk'ами в PR diff.
    diff_files: frozenset[str]
    # Файлы, у которых исчез проверенный hunk: в области целиком, записи пишутся заново.
    reverted_files: frozenset[str]
    # Файлы с записями при этой конфигурации, которых в PR diff больше нет.
    gone_files: frozenset[str]


def review_scope(
    pr_hunks: Iterable[Hunk],
    ledger: Iterable[ReviewedHunk],
    config_digest: str,
    *,
    manual: bool = False,
) -> Scope:
    """Непокрытые hunk'и PR diff. `manual` - прогон, поставленный пользователем: весь дифф."""
    hunks = tuple(pr_hunks)
    keys = [_key(hunk) for hunk in hunks]
    copies = Counter(keys)
    entries = {(e.path, e.hunk_digest): e for e in ledger if e.config_digest == config_digest}
    diff_files = frozenset(hunk.file_path for hunk in hunks)
    reverted = frozenset(path for path, digest in entries if path in diff_files and (path, digest) not in copies)

    in_scope: list[Hunk] = []
    covered: list[Hunk] = []
    recheck: set[Hunk] = set()
    for hunk, key in zip(hunks, keys, strict=True):
        # Повторяющийся в файле дайджест журнал не покрывает: копия прошла бы по записи оригинала.
        entry = None if manual or copies[key] > 1 else entries.get(key)
        if entry is not None and entry.recheck_reason is None and hunk.file_path not in reverted:
            covered.append(hunk)
            continue
        in_scope.append(hunk)
        if entry is not None and entry.recheck_reason is not None:
            recheck.add(hunk)
    return Scope(
        hunks=tuple(in_scope),
        recheck=frozenset(recheck),
        covered=tuple(covered),
        diff_files=diff_files,
        reverted_files=reverted,
        gone_files=frozenset(path for path, _ in entries if path not in diff_files),
    )


def findings_by_hunk(
    findings: Iterable[Finding], hunks: Iterable[Hunk]
) -> dict[Hunk, tuple[Finding, ...]]:
    """Находки по hunk'ам: путь и строка в диапазоне стороны находки; без своего hunk'а - пропущены."""
    by_path: dict[str, list[Hunk]] = {}
    for hunk in hunks:
        by_path.setdefault(hunk.file_path, []).append(hunk)
    placed: dict[Hunk, list[Finding]] = {}
    for finding in findings:
        line = finding.anchor.line
        for hunk in by_path.get(finding.anchor.file_path, ()):
            start, size = (
                (hunk.new_start, hunk.new_count)
                if finding.anchor.side is DiffSide.NEW
                else (hunk.old_start, hunk.old_count)
            )
            if line is not None and start <= line < start + size:
                placed.setdefault(hunk, []).append(finding)
                break
    return {hunk: tuple(found) for hunk, found in placed.items()}


@dataclass(frozen=True, slots=True)
class JournalChanges:
    """Что прогон `completed` делает с журналом: сначала удаления, потом записи."""

    # Удалить записи этих файлов при конфигурации прогона.
    reverted_files: frozenset[str]
    # Записи файлов не из этого набора удалить при любой конфигурации.
    diff_files: frozenset[str]
    upserts: tuple[ReviewedHunk, ...]


def journal_changes(
    scope: Scope,
    *,
    shown: Iterable[Hunk],
    findings: Iterable[Finding],
    suppressed_finding_ids: Collection[UUID],
    rejected_paths: Collection[str],
    rules_unavailable: bool,
    rules_budget_paths: Collection[str],
    merge_request_id: UUID,
    config_digest: str,
    review_run_id: UUID,
    now: datetime,
    new_id: Callable[[], UUID],
) -> JournalChanges:
    """Изменения журнала по итогам прогона.

    `shown` - hunk'и области, вошедшие в запрос к модели; `findings` - принятые находки;
    `suppressed_finding_ids` - те из них, что подавил тред, закрытый человеком и не устаревший;
    `rejected_paths` - пути отсеянных кандидатов (без дублей принятых находок) в виде путей диффа.
    """
    sent = set(shown)
    copies = Counter(_key(hunk) for hunk in (*scope.hunks, *scope.covered))
    # Подавленная находка причиной не считается, кроме critical: такой hunk не «проверен без находок».
    counted = [
        f for f in findings if f.severity is FindingSeverity.CRITICAL or f.id not in suppressed_finding_ids
    ]
    with_finding = findings_by_hunk(counted, scope.hunks)

    upserts: list[ReviewedHunk] = []
    for hunk in scope.hunks:
        key = _key(hunk)
        if hunk not in sent or copies[key] > 1:
            continue
        applies = {
            RecheckReason.RULES_UNAVAILABLE: rules_unavailable,
            RecheckReason.RULES_BUDGET: hunk.file_path in rules_budget_paths,
            RecheckReason.FINDING: hunk in with_finding,
            RecheckReason.REJECTED: hunk.file_path in rejected_paths,
        }
        upserts.append(
            ReviewedHunk(
                id=new_id(),
                merge_request_id=merge_request_id,
                path=key[0],
                hunk_digest=key[1],
                config_digest=config_digest,
                review_run_id=review_run_id,
                recheck_reason=next((reason for reason in RecheckReason if applies[reason]), None),
                created_at=now,
                updated_at=now,
            )
        )
    return JournalChanges(
        reverted_files=scope.reverted_files, diff_files=scope.diff_files, upserts=tuple(upserts)
    )


def _key(hunk: Hunk) -> tuple[str, str]:
    return hunk.file_path, hunk_digest(hunk)


def _sha256(text: str) -> str:
    # surrogatepass: одиночный суррогат в строке диффа не должен ронять прогон.
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()

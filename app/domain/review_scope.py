"""Что в PR diff ещё не проверено и что прогон запоминает (change `incremental-review`, D2-D7).

Чистые функции: hunk'и, записи журнала и итоги прогона приходят аргументами. Единица
области и журнала - hunk PR diff или сегмент нового файла, до расширения окнами:
окна зависят от бюджета прогона, а дайджест должен совпадать во всех прогонах.
"""

import hashlib
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from uuid import UUID

from app.domain.entities import Finding, Hunk, ParsedFile, ReviewedHunk
from app.domain.enums import DiffSide, FindingSeverity, RecheckReason
from app.domain.prompt import PromptTexts

# Длиннее - hunk нового файла режется на сегменты: целиком большой файл в пакет не входит.
SEGMENT_MAX_LINES = 80

# Путь входит в уникальный ключ журнала, а запись btree PostgreSQL не длиннее 2704 байт вместе с
# id запроса и двумя дайджестами. Файл с путём длиннее не записывается и проверяется каждый раз.
JOURNAL_PATH_MAX_BYTES = 2048


def hunk_digest(hunk: Hunk) -> str:
    """SHA-256 начала старой стороны и строк hunk'а как есть, с маркерами.

    Начало старой стороны - место в базе: без него блок, перенесённый туда, где тот же контекст,
    прошёл бы как проверенный. Правки самого PR выше по файлу его не меняют, в отличие от номеров
    новой стороны. У сегментов нового файла оно нулевое у всех.
    """
    return _sha256(f"{hunk.old_start}\n" + hunk.text.partition("\n")[2])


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


# Ключ записи в пределах запроса на изменение и конфигурации: путь и дайджест hunk'а.
_Key = tuple[str, str]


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
    # Файлы, где проверенное исчезло или переставлено: в области целиком, записи пишутся заново.
    reverted_files: frozenset[str]
    # Номера вхождений каждого дайджеста среди hunk'ов своего файла, в порядке PR diff.
    positions: Mapping[_Key, tuple[int, ...]]
    # Записи этой конфигурации о hunk'ах PR diff.
    entries: Mapping[_Key, ReviewedHunk]
    # Причины, записанные другими прогонами, пока этот работал (`with_fresh_entries`).
    foreign_reasons: Mapping[_Key, RecheckReason] = field(default_factory=dict)

    def is_covered(self, hunk: Hunk) -> bool:
        """Покрыт ли hunk записью, которую прогон не удаляет. У ручного прогона запись в область
        не входит, но покрывает так же."""
        key = _key(hunk)
        entry = self.entries.get(key)
        return (
            entry is not None
            and entry.recheck_reason is None
            and hunk.file_path not in self.reverted_files
            and len(self.positions.get(key, ())) == 1
        )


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
    positions: dict[_Key, list[int]] = {}
    digests: dict[str, list[str]] = {}
    for path, digest in keys:
        of_file = digests.setdefault(path, [])
        positions.setdefault((path, digest), []).append(len(of_file))
        of_file.append(digest)
    entries = {(e.path, e.hunk_digest): e for e in ledger if e.config_digest == config_digest}
    reverted = _reverted_files(entries.values(), digests)

    in_scope: list[Hunk] = []
    covered: list[Hunk] = []
    recheck: set[Hunk] = set()
    for hunk, key in zip(hunks, keys, strict=True):
        # Повторяющийся в файле дайджест журнал не покрывает: копия прошла бы по записи оригинала.
        entry = None if manual or len(positions[key]) > 1 else entries.get(key)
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
        diff_files=frozenset(digests),
        reverted_files=reverted,
        positions={key: tuple(found) for key, found in positions.items()},
        entries={key: entry for key, entry in entries.items() if key in positions},
    )


def with_fresh_entries(scope: Scope, ledger: Iterable[ReviewedHunk]) -> Scope:
    """Область прогона на записях, перечитанных перед записью журнала: пока он работал, их мог
    изменить другой прогон того же PR.

    Всё решается в сторону лишней проверки: возвращённые в область файлы только добавляются,
    чужая причина переживает более слабый итог этого прогона, удалённая запись не
    восстанавливается. Если файл лишился записи, на которую прогон опирался, в нём не
    записывается и показанное: модель смотрела его рядом с тем, чего в журнале больше нет.
    `hunks` результата - только то, что ещё можно записать.
    """
    fresh = {(e.path, e.hunk_digest): e for e in ledger}
    occurrences: dict[str, list[tuple[int, str]]] = {}
    for (path, digest), found in scope.positions.items():
        occurrences.setdefault(path, []).extend((n, digest) for n in found)
    digests = {path: [digest for _, digest in sorted(found)] for path, found in occurrences.items()}
    foreign = {
        key: entry.recheck_reason
        for key, entry in fresh.items()
        # Обновление позиций прогон и причину не меняет: чужая причина - та, что от другого прогона.
        if entry.recheck_reason is not None
        and ((start := scope.entries.get(key)) is None or start.review_run_id != entry.review_run_id)
    }
    reverted = _reverted_files(fresh.values(), digests)
    unsupported = {
        path
        for path, digest in scope.entries
        if path not in scope.reverted_files and (path in reverted or (path, digest) not in fresh)
    }
    return replace(
        scope,
        hunks=tuple(hunk for hunk in scope.hunks if hunk.file_path not in unsupported),
        entries={key: entry for key, entry in fresh.items() if key in scope.positions},
        reverted_files=scope.reverted_files | reverted | unsupported,
        foreign_reasons=foreign,
    )


def _reverted_files(
    entries: Iterable[ReviewedHunk], digests: Mapping[str, Sequence[str]]
) -> frozenset[str]:
    """Файлы PR diff, где записанные дайджесты по порядку позиций - не подпоследовательность нынешних.

    Так видны и исчезнувший hunk, и убранная копия, и перестановка; новые hunk'и порядок не меняют.
    """
    recorded: dict[str, list[tuple[int, str]]] = {}
    for entry in entries:
        recorded.setdefault(entry.path, []).extend((n, entry.hunk_digest) for n in entry.positions)
    reverted = set()
    for path, occurrences in recorded.items():
        if path not in digests:
            continue
        rest = iter(digests[path])
        # `in` по итератору расходует его: следующий дайджест ищется только дальше.
        if not all(digest in rest for _, digest in sorted(occurrences)):
            reverted.add(path)
    return frozenset(reverted)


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
    """Изменения журнала по итогам прогона; зовётся и при пустой области - обновить позиции и удалить.

    По записи на путь и дайджест: показана хоть одна копия - новая запись, иначе прежняя.
    `shown` - hunk'и области, вошедшие в запрос к модели; `findings` - принятые находки;
    `suppressed_finding_ids` - те из них, что подавил тред, закрытый человеком и не устаревший;
    `rejected_paths` - пути отсеянных кандидатов (без дублей принятых находок) в виде путей диффа.
    """
    sent = set(shown)
    shown_by_key: dict[_Key, list[Hunk]] = {}
    for hunk in scope.hunks:
        if hunk in sent:
            shown_by_key.setdefault(_key(hunk), []).append(hunk)
    # Подавленная находка причиной не считается, кроме critical: такой hunk не «проверен без находок».
    counted = [
        f for f in findings if f.severity is FindingSeverity.CRITICAL or f.id not in suppressed_finding_ids
    ]
    with_finding = findings_by_hunk(counted, scope.hunks)

    upserts: list[ReviewedHunk] = []
    for key, positions in scope.positions.items():
        path, digest = key
        if len(path.encode("utf-8", "surrogatepass")) > JOURNAL_PATH_MAX_BYTES:
            continue
        copies = shown_by_key.get(key)
        if copies is None:
            # Непоказанное и покрытое: запись прежняя, но позиции должны отвечать нынешнему диффу.
            entry = scope.entries.get(key)
            if entry is not None and path not in scope.reverted_files:
                upserts.append(replace(entry, positions=positions, updated_at=now))
            continue
        applies = {
            RecheckReason.RULES_UNAVAILABLE: rules_unavailable,
            RecheckReason.RULES_BUDGET: path in rules_budget_paths,
            RecheckReason.FINDING: any(hunk in with_finding for hunk in copies),
            RecheckReason.REJECTED: path in rejected_paths,
        }
        upserts.append(
            ReviewedHunk(
                id=new_id(),
                merge_request_id=merge_request_id,
                path=path,
                hunk_digest=digest,
                config_digest=config_digest,
                review_run_id=review_run_id,
                recheck_reason=next(
                    (r for r in RecheckReason if applies[r] or scope.foreign_reasons.get(key) is r), None
                ),
                positions=positions,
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

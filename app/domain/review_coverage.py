"""Охват ревью: какие файлы диффа модель видела целиком, частично или не видела (#279).

Считается кодом по тому, что вошло в пакет контекста, — модель об охвате не спрашивают:
она не знает, что сборка отложила.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from app.domain.diff_parser import is_filtered_out
from app.domain.entities import Hunk, ParsedFile
from app.domain.review_scope import Scope


@dataclass(frozen=True)
class ReviewCoverage:
    reviewed: tuple[str, ...]
    # Часть hunk'ов файла не вошла в лимит контекста.
    partial: tuple[str, ...]
    # Ни один hunk файла не вошёл в лимит контекста.
    not_reviewed: tuple[str, ...]
    # Lock-файлы, сгенерированные, бандлы, vendor, бинарные и изменения больше лимита
    # (`is_filtered_out`) — то же правило, что у `filter_diff_files`.
    filtered: tuple[str, ...]
    # Ни один hunk не показан, и все покрыты журналом (`incremental-review`).
    previously: tuple[str, ...] = ()


def review_coverage(
    files: Sequence[ParsedFile], shown: Iterable[Hunk], *, max_file_bytes: int, scope: Scope | None = None
) -> ReviewCoverage:
    """Файлы диффа по группам охвата; `shown` — hunk'и, вошедшие в пакет.

    С `scope` (инкрементальный прогон) hunk'и файла - из области и из покрытых журналом:
    новый файл там разрезан на сегменты.
    """
    sent = set(shown)
    of_scope: dict[str, list[Hunk]] = {}
    if scope is not None:
        for hunk in (*scope.hunks, *scope.covered):
            of_scope.setdefault(hunk.file_path, []).append(hunk)
    reviewed: list[str] = []
    previously: list[str] = []
    partial: list[str] = []
    not_reviewed: list[str] = []
    filtered: list[str] = []
    for file in files:
        if is_filtered_out(file, max_file_bytes):
            filtered.append(file.file_path)
        elif not file.hunks:
            # Переименование без правок или смена режима: смотреть нечего, в списке его нет.
            continue
        else:
            hunks = of_scope.get(file.file_path, []) if scope is not None else file.hunks
            seen = sum(hunk in sent for hunk in hunks)
            unchecked = sum(hunk not in sent and not (scope and scope.is_covered(hunk)) for hunk in hunks)
            if not unchecked:
                (reviewed if seen else previously).append(file.file_path)
            elif unchecked < len(hunks):
                partial.append(file.file_path)
            else:
                not_reviewed.append(file.file_path)
    return ReviewCoverage(
        tuple(reviewed), tuple(partial), tuple(not_reviewed), tuple(filtered), tuple(previously)
    )

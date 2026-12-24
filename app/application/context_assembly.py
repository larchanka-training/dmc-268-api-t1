"""Сборка пакета контекста прогона — чистая функция над уже полученными данными.

На вход — разобранный дифф, правила владельца и контуры файлов, на выход —
`ContextPayload` с телом `context-payload/v1` и hunk'и, которые модель
увидела (по ним `validate_anchor` сверяет находки). Сеть, кэш и парсер —
забота `use_cases.build_review_context`; здесь только решения: что войдёт,
в каком порядке и как отделено от инструкций.

Жёсткий лимит (design D5). Бюджет — `max_tokens × 4` байт сериализованного
тела; каркас оплачивается заранее, каждый элемент массива — своей длиной.
Порядок: первым - контекст PR (заголовок, описание, сообщения коммитов от
нового к старому) в своей доле, неистраченное возвращается в общий бюджет
(change `add-llm-gateway`, design D6); затем под правила резервируется то,
что им нужно на файлах диффа (не больше их доли), затем hunk'и всех файлов
в порядке диффа, затем правила —
уже по файлам, чей дифф вошёл. Остаток идёт на улучшения по файлам (change
`context-surrounding`, design D2): файлы до `WHOLE_FILE_MAX_BYTES` целиком, затем
AST остальных (сначала охватывающие определения всех файлов, потом импорты),
затем окна ±`SURROUNDING_LINES` строк вокруг hunk'ов остальных файлов. Улучшение
заменяет элементы `diff` файла расширенными видами того же формата и входит,
только если разница стоимостей помещается в остаток целиком. Элемент,
не поместившийся целиком, не обрезается, а перечисляется в `omitted`. Одно
исключение - описание PR: оно входит началом, обрезанным до остатка доли
(change `llm-gateway-review-fixes`, design D6);
под этот перечень заранее отложен резерв, остаток перечня считает
`omitted_count`.

Недоверенные данные (design D6). Каждый текст из репозитория — hunk,
сигнатуры, импорты, проверки правил, текст автора PR — лежит внутри
`fence`; пути и имена — отдельными полями, обезвреженными `sanitize`.
"""

import hashlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from app.domain.code_context import select_scopes, touched_lines
from app.domain.context_budget import (
    BYTES_PER_TOKEN,
    Budget,
    estimate_tokens,
    json_size,
    serialize,
)
from app.domain.diff_parser import filter_diff_files
from app.domain.entities import (
    ContextPayload,
    Definition,
    FileOutline,
    Hunk,
    ParsedFile,
    RepoRules,
    ReviewJob,
    ShownRule,
)
from app.domain.enums import Language, RulesStatus
from app.domain.hunk_context import (
    SURROUNDING_LINES,
    WHOLE_FILE_MAX_BYTES,
    expand_hunks,
    mask_unchanged,
)
from app.domain.repo_rules import RULES_PATH, applicable_rules
from app.domain.review_coverage import ReviewCoverage, review_coverage
from app.domain.review_scope import Scope, split_segments
from app.domain.secret_redaction import may_hold_secrets, redact_secrets
from app.domain.untrusted import fence, sanitize

SCHEMA = "context-payload/v1"

# Под перечень не поместившегося: десятая доля лимита, но не больше 4 КиБ.
_OMITTED_RESERVE_MAX_BYTES = 4096
# Заглушка счётчика в каркасе: не короче любого реального значения.
_COUNT_PLACEHOLDER = 10**12


@dataclass(frozen=True, slots=True)
class ContextLimits:
    """Лимиты сборки из конфигурации; приходят аргументом, а не из окружения."""

    max_tokens: int
    rules_max_tokens: int
    rules_max_bytes: int
    rules_cache_ttl_seconds: int
    ast_max_files: int
    ast_max_file_bytes: int
    pr_context_max_tokens: int
    # Потолок unified diff прогона в байтах: больший не дочитывается, прогон - `failed`.
    diff_max_bytes: int
    # Потолок изменения одного файла: больший отфильтровывается (`filter_diff_files`).
    diff_file_max_bytes: int


@dataclass(frozen=True, slots=True)
class PrContext:
    """Текст автора PR для пакета; `None` - VCS не смогла его вернуть.

    Пустая строка или пустой кортеж - текста нет (PR без описания), это не
    сбой и в `omitted` не попадает. Заголовок и описание приходят одним
    запросом, поэтому недоступны вместе.
    """

    title: str | None
    description: str | None
    # От нового к старому: при нехватке доли теряются старые коммиты. На PR
    # длиннее 250 коммитов новых здесь нет: VCS их не отдаёт (`VcsGateway`).
    commit_messages: tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class FileAst:
    """Контур файла диффа, полученный парсером на `head_sha`."""

    path: str
    language: Language
    outline: FileOutline


@dataclass(frozen=True, slots=True)
class SkippedAst:
    """Файл, для которого AST-окружение не строилось, и почему."""

    path: str
    reason: str


@dataclass(frozen=True, slots=True)
class AssembledContext:
    payload: ContextPayload
    # Hunk'и, вошедшие в пакет: находка вне них указывает на то, чего модель
    # не видела.
    hunks: tuple[Hunk, ...]
    # Какие файлы диффа модель видела: список в сводке ревью (#279).
    coverage: ReviewCoverage
    # Правила, вошедшие в пакет, - по тому же принципу для ссылки на правило.
    rules: tuple[ShownRule, ...] = ()
    # Файлы, чьё применимое правило не вошло в долю правил, и непрочитанные правила -
    # причины перепроверки для журнала (`incremental-review`).
    rules_budget_paths: frozenset[str] = frozenset()
    rules_unavailable: bool = False
    # Область инкрементального прогона и дайджест конфигурации; без флага области нет.
    scope: Scope | None = None
    config_digest: str = ""


def assemble_context(
    job: ReviewJob,
    files: Sequence[ParsedFile],
    rules: RepoRules,
    asts: Iterable[FileAst],
    skipped_asts: Iterable[SkippedAst],
    *,
    sources: Mapping[str, str],
    pr_context: PrContext,
    limits: ContextLimits,
    review_run_id: UUID,
    now: datetime,
    new_id: Callable[[], UUID],
    scope: Scope | None = None,
) -> AssembledContext:
    """`scope` - область инкрементального прогона: модели уходят только её hunk'и (у нового
    файла - сегменты), а окна и файл целиком - только файлам, чьи hunk'и в области все."""
    reviewable = filter_diff_files(files, max_file_bytes=limits.diff_file_max_bytes)
    reviewable_paths = {f.file_path for f in reviewable}
    omitted: list[dict[str, Any]] = [
        _omission(f.file_path, "file", "filtered")
        for f in files
        if f.file_path not in reviewable_paths
    ]
    omitted += [_omission(s.path, "ast", s.reason) for s in skipped_asts]

    body: dict[str, Any] = {
        "schema": SCHEMA,
        "repository": sanitize(job.repository_full_name),
        "pull_request": job.pull_request_number,
        "base_sha": job.base_sha,
        "head_sha": job.head_sha,
        "limits": {"max_tokens": limits.max_tokens},
        "pull_request_context": [],
        "rules": {"status": rules.status.value, "source": RULES_PATH, "items": [], "rejected": []},
        "diff": [],
        "ast": [],
        "omitted": [],
        "omitted_count": _COUNT_PLACEHOLDER,
    }
    limit_bytes = limits.max_tokens * BYTES_PER_TOKEN
    reserve = min(limit_bytes // 10, _OMITTED_RESERVE_MAX_BYTES)
    budget = Budget(limit_bytes - json_size(body) - reserve)

    pr_max_bytes = limits.pr_context_max_tokens * BYTES_PER_TOKEN
    pr_items, unavailable = _pr_context_items(pr_context, pr_max_bytes)
    omitted += unavailable
    pr_share = budget.split(
        min(pr_max_bytes, sum(Budget.cost(i) for i, _ in pr_items if i is not None))
    )
    for item, omission in pr_items:
        if item is None:
            omitted.append(omission)
        elif pr_share.take(item):
            body["pull_request_context"].append(item)
        elif item["part"] == "description" and (
            cut := _cut_description(pr_context.description or "", pr_share)
        ):
            pr_share.take(cut)
            body["pull_request_context"].append(cut)
        else:
            omitted.append(omission)
    budget.merge(pr_share)

    # Правила резервируют не всю свою долю, а сколько им нужно на всех
    # файлах диффа: без правил дифф получает весь бюджет. После диффа правила
    # привязываются к вошедшим файлам — подмножеству, — и в резерв укладываются.
    # Путь обезвреживается раз на файл: записи всех его ханков и списки файлов правил
    # ссылаются на одну строку, а не держат по копии, раздутой `sanitize` в 8 раз (#328).
    safe_paths = {
        path: sanitize(path)
        for f in reviewable
        for path in (f.file_path, f.old_path)
        if path is not None
    }
    # Список, а не словарь по пути: при смене типа файл <-> симлинк git пишет один путь двумя секциями.
    to_show: list[tuple[ParsedFile, Sequence[Hunk]]] = [(f, f.hunks) for f in reviewable]
    # Файлы, часть hunk'ов которых проверена раньше: окно показало бы их изменения как
    # неизменённый код под чужим заголовком.
    partly_covered: set[str] = set()
    if scope is not None:
        in_scope = set(scope.hunks)
        to_show = [
            (f, tuple(hunk for hunk in split_segments(f).hunks if hunk in in_scope)) for f in reviewable
        ]
        partly_covered = {h.file_path for h in scope.covered}
    candidate_paths = tuple(dict.fromkeys(h.file_path for _, hunks in to_show for h in hunks))
    wanted = sum(Budget.cost(item) for item, _ in _rule_items(rules, candidate_paths, safe_paths))
    rules_share = budget.split(min(limits.rules_max_tokens * BYTES_PER_TOKEN, wanted))

    shown: list[Hunk] = []
    # Элементы `diff` по файлам: второй проход заменяет их у файла целиком.
    diff_items: dict[str, list[dict[str, Any]]] = {}
    for parsed, hunks in to_show:
        safe_path = safe_paths[parsed.file_path]
        for hunk in hunks:
            # С областью любой hunk может уйти без вида (покрытый сосед, бюджет), а рядом - AST того же
            # файла: маску вида неизменённые строки получают сразу.
            text = mask_unchanged(hunk.text) if scope is not None else hunk.text
            # Обезвреживание текст не укорачивает, а символ стоит в пакете не меньше байта:
            # ханк длиннее остатка не поместится. Отбрасываем его до `sanitize`, которая
            # раздувает управляющие символы в 8 раз и выводила воркер за память (#328).
            if len(text) > budget.remaining:
                omitted.append(_hunk_omission(safe_path, hunk))
                continue
            item = _diff_item(parsed, text, safe_paths)
            if budget.take(item):
                diff_items.setdefault(parsed.file_path, []).append(item)
                shown.append(hunk)
            else:
                omitted.append(_hunk_omission(safe_path, hunk))
    file_paths = tuple(dict.fromkeys(h.file_path for h in shown))

    shown_rules: list[ShownRule] = []
    rules_budget_paths: set[str] = set()
    for item, rule in _rule_items(rules, file_paths, safe_paths):
        section = "items" if rule is not None else "rejected"
        if rules_share.take(item):
            body["rules"][section].append(item)
            if rule is not None:
                shown_rules.append(rule)
        elif section == "items":
            omitted.append(_omission(RULES_PATH, "rule", "budget", name=item["name"]))
            if rule is not None:
                rules_budget_paths.update(rule.files)
        else:
            omitted.append(_omission(RULES_PATH, "rejected_rule", "budget"))
    budget.merge(rules_share)

    shown_by_file: dict[str, list[Hunk]] = {}
    for hunk in shown:
        shown_by_file.setdefault(hunk.file_path, []).append(hunk)
    # Второй проход - только файлы, у которых вошли все hunk'и: окну без изменения не место.
    # Файлы с секретами по имени не расширяются: `redact_secrets` ловит не всякий секрет.
    complete = [
        (parsed, hunks, source)
        for parsed, hunks in to_show
        if (source := sources.get(parsed.file_path)) is not None
        and hunks
        and parsed.file_path not in partly_covered
        and not may_hold_secrets(parsed.file_path)
        and len(shown_by_file.get(parsed.file_path, ())) == len(hunks)
    ]
    whole: set[str] = set()
    for parsed, hunks, source in complete:
        if len(source.encode("utf-8")) <= WHOLE_FILE_MAX_BYTES:
            views = expand_hunks(hunks, source, source.count("\n") + 1)
            # Виды, равные исходным, - файл уже целиком в hunk'ах (новый файл): тоже `whole_file`.
            if _expand(budget, diff_items, parsed, views, safe_paths):
                whole.add(parsed.file_path)
    # Файл целиком виден модели весь: AST для него не нужен.
    ast_files = [a for a in asts if a.path in shown_by_file and a.path not in whole]
    # AST - тоже неизменённые строки файла.
    mask = redact_secrets if scope is not None else str
    for file_ast in ast_files:
        scopes = select_scopes(file_ast.outline, touched_lines(shown_by_file[file_ast.path]))
        if scopes:
            _take_ast(budget, body, omitted, file_ast, "scopes", mask(_render_scopes(scopes)))
    for file_ast in ast_files:
        if file_ast.outline.imports:
            _take_ast(budget, body, omitted, file_ast, "imports", mask("\n".join(file_ast.outline.imports)))

    surrounding = False
    for parsed, hunks, source in complete:
        if parsed.file_path in whole:
            continue
        views = expand_hunks(hunks, source, SURROUNDING_LINES)
        # Окно, равное исходным hunk'ам, ничего не добавило: уровень `surrounding` не ставится.
        if views != tuple(h.text for h in hunks) and _expand(budget, diff_items, parsed, views, safe_paths):
            surrounding = True
    body["diff"] = [item for items in diff_items.values() for item in items]

    # Перечень не поместившегося — в остаток бюджета плюс отложенный резерв.
    budget.remaining += reserve
    body["omitted"] = [entry for entry in omitted if budget.take(entry)]
    body["omitted_count"] = len(omitted)

    serialized = serialize(body)
    return AssembledContext(
        payload=ContextPayload(
            id=new_id(),
            review_run_id=review_run_id,
            chunk_index=0,
            tiers=(
                "diff",
                *(("surrounding",) if surrounding else ()),
                *(("whole_file",) if whole else ()),
                *(("ast",) if body["ast"] else ()),
            ),
            file_paths=file_paths,
            token_count=estimate_tokens(serialized),
            # Дайджест лежит рядом с телом, где секреты заменены: по исходному слабый
            # пароль подбирался бы офлайн. Токены — по тому, что уходит модели.
            content_sha256=hashlib.sha256(serialize(redact_secrets(body)).encode("utf-8")).hexdigest(),
            body=body,
            created_at=now,
            updated_at=now,
        ),
        hunks=tuple(shown),
        rules=tuple(shown_rules),
        coverage=review_coverage(files, shown, max_file_bytes=limits.diff_file_max_bytes, scope=scope),
        rules_budget_paths=frozenset(rules_budget_paths),
        rules_unavailable=rules.status is RulesStatus.UNAVAILABLE,
        scope=scope,
    )


def _rule_items(
    rules: RepoRules, paths: Sequence[str], safe_paths: Mapping[str, str]
) -> list[tuple[dict[str, Any], ShownRule | None]]:
    """Применимые к `paths` правила, затем отклонённые - элементы раздела `rules`.

    У применимого правила рядом с элементом пакета - `ShownRule` для сверки
    ссылок; у отклонённого - `None`. Пути берутся готовыми из `safe_paths`.
    """
    items: list[tuple[dict[str, Any], ShownRule | None]] = [
        (
            {
                "name": sanitize(rule.name),
                "files": [safe_paths[p] for p in rule_files],
                "checks": [fence("rule_check", check) for check in rule.checks],
            },
            ShownRule(
                name=sanitize(rule.name),
                files=rule_files,
                checks=tuple(sanitize(check) for check in rule.checks),
            ),
        )
        for rule, rule_files in applicable_rules(rules.rules, paths)
    ]
    items += [({"name": sanitize(r.name), "reason": r.reason}, None) for r in rules.rejected]
    return items


def _pr_context_items(
    context: PrContext, max_bytes: int
) -> tuple[list[tuple[dict[str, Any] | None, dict[str, Any]]], list[dict[str, Any]]]:
    """Элементы раздела `pull_request_context` с записью `omitted` на случай
    нехватки доли - и записи о том, что VCS вернуть не смогла.

    У текста автора PR нет пути, поэтому записи `omitted` без поля `path`.
    Сообщение коммита длиннее `max_bytes` - больше всей доли - не войдёт никогда:
    вместо элемента `None`, и `fence` его не обезвреживает. Размер сообщений
    GitHub не ограничивает, а `sanitize` раздувает управляющие символы в 8 раз (#328).
    """
    items: list[tuple[dict[str, Any] | None, dict[str, Any]]] = []
    unavailable: list[dict[str, Any]] = []
    if context.title is None or context.description is None:
        unavailable.append({"part": "pr_metadata", "reason": "unavailable"})
    else:
        for part, kind, text in (
            ("title", "pr_title", context.title),
            ("description", "pr_description", context.description),
        ):
            if text:
                items.append(
                    ({"part": part, "text": fence(kind, text)}, {"part": kind, "reason": "budget"})
                )
    if context.commit_messages is None:
        unavailable.append({"part": "commit_messages", "reason": "unavailable"})
    else:
        for index, message in enumerate(context.commit_messages, start=1):
            # `index` - место коммита в PR, с единицы от нового: по нему
            # подписывается сообщение, даже если новые не вошли.
            omission = {"part": "commit_message", "reason": "budget", "index": index}
            if len(message) > max_bytes:
                items.append((None, omission))
                continue
            items.append(
                (
                    {"part": "commit", "index": index, "text": fence("commit_message", message)},
                    omission,
                )
            )
    return items, unavailable


def _cut_description(text: str, share: Budget) -> dict[str, Any] | None:
    """Блок самого длинного начала описания, который помещается в остаток доли.

    Описание - первый контекст ревью, и выпадать целиком из-за длины ему
    нельзя. Стоимость блока растёт с длиной начала, поэтому длина ищется
    двоичным поиском; `None` - не помещается ни один символ.
    """

    def item(length: int) -> dict[str, Any]:
        return {"part": "description", "text": fence("pr_description", text[:length]), "truncated": True}

    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if Budget.cost(item(middle)) <= share.remaining:
            low = middle
        else:
            high = middle - 1
    return item(low) if low else None


def _diff_item(parsed: ParsedFile, text: str, safe_paths: Mapping[str, str]) -> dict[str, Any]:
    item: dict[str, Any] = {"path": safe_paths[parsed.file_path], "hunk": fence("diff", text)}
    if parsed.old_path is not None:
        item["old_path"] = safe_paths[parsed.old_path]
    return item


def _expand(
    budget: Budget,
    diff_items: dict[str, list[dict[str, Any]]],
    parsed: ParsedFile,
    views: tuple[str, ...] | None,
    safe_paths: Mapping[str, str],
) -> bool:
    """Заменить элементы `diff` файла расширенными видами, если разница помещается в остаток.

    `None` - строки hunk'ов не совпали с файлом, улучшения нет. Длина текста
    отсекается до `fence`: обезвреживание раздувает управляющие символы в 8 раз (#328).
    """
    if views is None:
        return False
    current = sum(Budget.cost(item) for item in diff_items[parsed.file_path])
    if sum(map(len, views)) > budget.remaining + current:
        return False
    items = [_diff_item(parsed, view, safe_paths) for view in views]
    extra = sum(Budget.cost(item) for item in items) - current
    if extra > budget.remaining:
        return False
    budget.remaining -= extra
    diff_items[parsed.file_path] = items
    return True


def _hunk_omission(safe_path: str, hunk: Hunk) -> dict[str, Any]:
    return {"path": safe_path, "part": "hunk", "reason": "budget", "line": hunk.new_start}


def _take_ast(
    budget: Budget,
    body: dict[str, Any],
    omitted: list[dict[str, Any]],
    file_ast: FileAst,
    part: str,
    text: str,
) -> None:
    item = {"path": sanitize(file_ast.path), "language": file_ast.language.value, part: fence(part, text)}
    if budget.take(item):
        body["ast"].append(item)
    else:
        omitted.append(_omission(file_ast.path, part, "budget"))


def _render_scopes(scopes: Sequence[Definition]) -> str:
    """Строки `начало-конец сигнатура`, вложенные определения — с отступом."""
    names = {d.name for d in scopes}
    lines = []
    for definition in scopes:
        indent = "  " if definition.parent in names else ""
        lines.append(f"{indent}{definition.line}-{definition.end_line} {definition.signature}")
    return "\n".join(lines)


def _omission(path: str, part: str, reason: str, **extra: Any) -> dict[str, Any]:
    return {"path": sanitize(path), "part": part, "reason": reason, **extra}

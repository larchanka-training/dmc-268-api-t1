"""Журнал проверенных hunk'ов (change `incremental-review`): адаптер и фейк ведут себя одинаково.

Сценарии идут по порту `ReviewedHunkRepo` дважды — на PostgreSQL и на `FakeUnitOfWork`,
на котором проверяется конвейер.
"""

import datetime as dt

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from alembic import command
from app.application.ports.unit_of_work import UnitOfWork
from app.domain.entities import MergeRequest, Repository, ReviewedHunk, ReviewRun
from app.domain.enums import (
    MergeRequestState,
    Provider,
    RecheckReason,
    ReviewRunStatus,
    TriggerSource,
)
from app.domain.ids import new_id
from app.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork

from ..conftest import TEST_DATABASE_URL, requires_db
from ..fakes.unit_of_work import FakeUnitOfWork

NOW = dt.datetime(2026, 12, 24, 12, 0, tzinfo=dt.UTC)
LATER = NOW + dt.timedelta(hours=1)

_SQL = pytest.param("sql", marks=[pytest.mark.integration, requires_db])


def _seed_merge_request(work, number: int):
    repository = Repository(
        id=new_id(), provider=Provider.GITHUB, provider_id=str(number), full_name=f"acme/api{number}",
        default_branch="main", auto_review_enabled=True, created_at=NOW, updated_at=NOW, connected_at=NOW,
    )
    merge_request = MergeRequest(
        new_id(), repository.id, number, "t", "", "a", "feat", "main", "abc123",
        MergeRequestState.OPEN, NOW, NOW,
    )
    work.repositories.add(repository)
    work.merge_requests.add(merge_request)
    runs = []
    for head in ("abc123", "def456"):
        run = ReviewRun(
            id=new_id(), merge_request_id=merge_request.id, head_sha=head, status=ReviewRunStatus.QUEUED,
            trigger=TriggerSource.WEBHOOK, last_progress_at=NOW, created_at=NOW, updated_at=NOW,
        )
        work.review_runs.add(run)
        runs.append(run.id)
    return merge_request.id, runs


@pytest.fixture(params=["fake", _SQL])
def journal(request):
    """Единица работы внутри `with`, два запроса на изменение и по два прогона у каждого."""
    work: UnitOfWork
    if request.param == "fake":
        work = FakeUnitOfWork()
    else:
        work = SqlAlchemyUnitOfWork(request.getfixturevalue("clean_db"))
    with work:
        first = _seed_merge_request(work, 1)
        second = _seed_merge_request(work, 2)
        work.commit()
        yield work, first, second


def _entry(merge_request_id, run_id, path="a.py", hunk="h1", config="c1", reason=None, at=NOW, positions=(0,)):
    return ReviewedHunk(
        id=new_id(), merge_request_id=merge_request_id, path=path, hunk_digest=hunk, config_digest=config,
        review_run_id=run_id, recheck_reason=reason, positions=positions, created_at=at, updated_at=at,
    )


def _keys(work, merge_request_id, config="c1"):
    return {(e.path, e.hunk_digest) for e in work.reviewed_hunks.list_for_config(merge_request_id, config)}


def test_a_written_entry_is_read_back_after_commit(journal) -> None:
    work, (mr, (run, _)), (other, _) = journal
    entry = _entry(mr, run, reason=RecheckReason.FINDING)
    work.reviewed_hunks.upsert_many([entry])
    work.commit()

    [stored] = work.reviewed_hunks.list_for_config(mr, "c1")
    assert stored == entry
    assert work.reviewed_hunks.list_for_config(other, "c1") == []


def test_a_rechecked_hunk_updates_the_entry_instead_of_adding_one(journal) -> None:
    work, (mr, (first_run, second_run)), _ = journal
    first = _entry(mr, first_run, reason=RecheckReason.REJECTED)
    work.reviewed_hunks.upsert_many([first])
    work.commit()

    work.reviewed_hunks.upsert_many([_entry(mr, second_run, at=LATER, positions=(1, 4))])
    work.commit()

    [stored] = work.reviewed_hunks.list_for_config(mr, "c1")
    assert (stored.id, stored.created_at) == (first.id, NOW)
    assert (stored.review_run_id, stored.recheck_reason, stored.positions) == (second_run, None, (1, 4))
    assert stored.updated_at > NOW


def test_two_config_digests_give_two_entries(journal) -> None:
    work, (mr, (run, _)), _ = journal
    work.reviewed_hunks.upsert_many([_entry(mr, run, config="c1"), _entry(mr, run, config="c2")])
    work.commit()

    assert _keys(work, mr, "c1") == {("a.py", "h1")}
    assert _keys(work, mr, "c2") == {("a.py", "h1")}


def test_deleting_files_is_limited_to_the_config_digest_and_merge_request(journal) -> None:
    work, (mr, (run, _)), (other, (other_run, _)) = journal
    work.reviewed_hunks.upsert_many(
        [
            _entry(mr, run, path="a.py"),
            _entry(mr, run, path="a.py", hunk="h2"),
            _entry(mr, run, path="b.py"),
            _entry(mr, run, path="a.py", config="c2"),
            _entry(other, other_run, path="a.py"),
        ]
    )
    work.reviewed_hunks.delete_files(mr, "c1", ["a.py"])
    work.commit()

    assert _keys(work, mr) == {("b.py", "h1")}
    assert _keys(work, mr, "c2") == {("a.py", "h1")}
    assert _keys(work, other) == {("a.py", "h1")}


@pytest.mark.parametrize("keep", [["a.py"], []])
def test_files_gone_from_the_diff_are_deleted_under_every_config_digest(journal, keep) -> None:
    work, (mr, (run, _)), (other, (other_run, _)) = journal
    work.reviewed_hunks.upsert_many(
        [
            _entry(mr, run, path="a.py"),
            _entry(mr, run, path="b.py"),
            _entry(mr, run, path="b.py", config="c2"),
            _entry(other, other_run, path="b.py"),
        ]
    )
    work.reviewed_hunks.delete_other_files(mr, keep)
    work.commit()

    assert _keys(work, mr) == {(path, "h1") for path in keep}
    assert _keys(work, mr, "c2") == set()
    assert _keys(work, other) == {("b.py", "h1")}


def test_nothing_to_write_or_delete_is_allowed(journal) -> None:
    work, (mr, (run, _)), _ = journal
    work.reviewed_hunks.upsert_many([_entry(mr, run)])
    work.reviewed_hunks.upsert_many([])
    work.reviewed_hunks.delete_files(mr, "c1", [])

    assert _keys(work, mr) == {("a.py", "h1")}


def test_a_key_repeated_in_one_call_is_refused(journal) -> None:
    work, (mr, (run, _)), _ = journal
    with pytest.raises((ValueError, ProgrammingError)):
        work.reviewed_hunks.upsert_many([_entry(mr, run), _entry(mr, run)])


def test_a_write_larger_than_one_statement_allows_is_stored(journal) -> None:
    """У PostgreSQL не больше 65 535 параметров на запрос - около 6,5 тысяч записей."""
    work, (mr, (run, _)), _ = journal
    entries = [_entry(mr, run, hunk=f"h{n}") for n in range(8_000)]

    work.reviewed_hunks.upsert_many(entries)
    work.commit()

    assert len(work.reviewed_hunks.list_for_config(mr, "c1")) == 8_000


def test_an_uncommitted_entry_is_rolled_back(journal) -> None:
    work, (mr, (run, _)), _ = journal
    work.reviewed_hunks.upsert_many([_entry(mr, run)])
    work.rollback()

    assert work.reviewed_hunks.list_for_config(mr, "c1") == []


@pytest.mark.integration
@requires_db
def test_the_revision_downgrades_with_its_enum_and_upgrades_again(clean_db) -> None:
    assert TEST_DATABASE_URL is not None
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", TEST_DATABASE_URL.replace("%", "%%"))
    exists = text("SELECT to_regclass('reviewed_hunks') IS NOT NULL, to_regtype('recheck_reason') IS NOT NULL")
    try:
        command.downgrade(config, "0023")
        with clean_db.connect() as conn:
            assert tuple(conn.execute(exists).one()) == (False, False)
    finally:
        command.upgrade(config, "head")
    with clean_db.connect() as conn:
        assert tuple(conn.execute(exists).one()) == (True, True)

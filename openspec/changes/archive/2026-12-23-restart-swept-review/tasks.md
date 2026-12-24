Каждая задача с кодом: красно-зелёный виток (скилл `backend-tdd`).

## 1. Предел перезапусков

- [x] 1.1 `count_failed(merge_request_id, head_sha) -> int`: порт прогонов (`app/application/ports/repositories.py`), адаптер (`app/infrastructure/db/repositories.py`), фейк (`tests/fakes/unit_of_work.py`). Тест на PostgreSQL: `tests/db/test_adapters.py`

## 2. Перезапуск

- [x] 2.1 `app/application/use_cases/restart_swept_run.py`: проверка условий, `RunLaunch` с прежним `trigger` и `action = restart`, вызов `start_review_run` с `find_duplicate` «последний прогон, если он не выметенный»
- [x] 2.2 `sweep_stale_runs` (`app/application/stale_sweep.py`) с необязательными `queue` и `new_id`: репозиторий и номер установки берутся один раз на gate и перезапуск, сначала gate; без `queue` поведение прежнее. Тесты `tests/application/test_stale_sweep.py`: перезапуск, каждое невыполненное условие, каждый сбой
- [x] 2.3 `build_maintenance` (`app/worker/factory.py`) передаёт очистке `queue` и `new_id`, `run_worker` берёт `container.job_queue()` и закрывает контейнер на остановке. Тест: `tests/worker/test_maintenance.py`
- [x] 2.4 Хаос-тесты `tests/chaos/test_worker_crash_chaos.py`: смерть в вызове модели → ровно одно ревью без нового вебхука; смерть на `publishing` → перезапуск завершён, inline не дублируются; вторая смерть на том же head → третьего прогона нет

## 3. Документация и проверки

- [x] 3.1 Перезапуск: `README.md`, `infra/README.md`, `docs/SYSTEM_DESIGN.md`; закрытый риск: `docs/testing/SECURITY_AND_REGRESSION_REPORT.md`; «в очередь пишет только API»: `.agents/rules/backend.md`, `docs/BACKEND_ARCHITECTURE.md`, docstring `app/infrastructure/queue/rabbitmq.py`
- [x] 3.2 `make check`, `PYTEST_FAIL_ON_SKIP=1 uv run pytest`, `PYTEST_FAIL_ON_SKIP=1 uv run pytest -m chaos tests/chaos`

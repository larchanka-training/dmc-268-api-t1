## 1. Спека

- [x] 1.1 Дельта `job-queue`: требование «Адаптер очереди переживает обрыв соединения» целиком, новые заголовок и условие у сценария об обрыве в простое
- [x] 1.2 Синхронизация дельты в `openspec/specs/job-queue/spec.md`

## 2. Проверка

- [x] 2.1 `npx @fission-ai/openspec@1.15.0 validate --all --strict`
- [x] 2.2 `uv run ruff check .`, `uv run lint-imports`, `uv run pytest`

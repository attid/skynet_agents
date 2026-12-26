# План: эмулятор Skynet + сквозной smoke (2026-12-26)

Утверждён владельцем 2026-12-26 («ок»). Живые пробы против настоящего Skynet — только на проде и только
владельцем; разработка и проверки навеса идут против эмулятора, как `mock_telegram` в тестах Skynet.

## План изменений

| # | Что | Критерий готовности |
| --- | --- | --- |
| 1 | [x] `skynet_agents/testing/mock_skynet.py` — эмулятор API агента по контракту как ASGI-приложение: Bearer (`401`), `GET /agent/v1/chats`, `POST /agent/v1/messages` JSON (валидация до резервирования → `400`, резерв `(agent, message_id)` → `duplicate`, `403` agent/chat_forbidden), multipart с файлом (файл регистрируется, попадает в архив с вложением), `GET /agent/v1/history` с фильтрами и `cursor`, `GET /agent/v1/files/{file_id}` (`403`/`404`/`413`, 10 МиБ); отладочные `/__mock/{health,messages,archive,script}`; внедрение сбоев `fail_first`, `fail_chats`, `reject_html`, `latency` | `tests/test_mock_skynet.py` — 8 тестов на правила контракта (порядок проверок, резервирование, фильтры, страницы без пропусков, файлы, multipart) |
| 2 | [x] `scripts/mock_skynet.py` — эмулятор отдельным процессом (`--agent NAME=CHAT_ID,…`, `--history`, `--files-dir`, `--log` JSONL, `--fail-first`, `--reject-html`, `--latency`); рецепт `just mock` | сквозной тест поднимает его процессом и читает JSONL |
| 3 | [x] `tests/conftest.py` — фикстура `FakeSkynet` переведена на общий код через `httpx.ASGITransport`, без дублирования логики | прежние тесты зелёные без правки ожиданий (правка только seeding чатов в `test_skynet.py`: эмулятор, в отличие от старой заглушки, проверяет доступ агента к чату — как контракт) |
| 4 | [x] `tests/test_e2e.py` + `just smoke` — настоящий процесс `python -m skynet_agents` против процесса эмулятора: задача → `202` → ответ в эмуляторе (HTML, реплай, JSONL-лог); второй агент в том же процессе; повтор задачи без второго ответа; `400` на html → plain; `500` → `duplicate` без дубля; эмулятор выключен → `publish_failed`; `SIGTERM` → чистая остановка, в базе нет `running` | `just smoke` — exit 0 (6 тестов, ~6 с); `just test` запускает только быстрые тесты (`-m 'not e2e'`) |
| 5 | [x] Доки: `architecture.md` §2/§6, `AI_FIRST.md` §6, `AGENTS.md` §4, `README.md`, `spec.md` §5 (проба — прод), `plans/README.md` | ссылки и команды проверены |

## Верификация

```bash
just lint
just test      # 55 тестов без сети
just smoke     # 6 сквозных, реальные процессы на localhost
uv run --group dev ruff format --check skynet_agents tests scripts
```

Все — exit 0 (2026-12-26).

# skynet_agents — архитектура (живая карта)

Что реально построено на 2026-12-26: **M1 — навес без песа** (приём задач, диспетчер, раннер, echo-харнесс,
клиент API Skynet, SQLite). Пес, pi, файлы, история, git-синхронизация и расписание не реализованы —
`spec.md` §5, открытые вопросы — `backlog.md`, решения — `adr/`. Изменение контракта, владения данными
или потока обязано обновлять этот файл в том же изменении (`AGENTS.md` §1).

## 1. Цели и не-цели (M1)

Цель: замкнуть цикл «задача от Skynet → харнесс → публикация текста» с дедупликацией, повторами и гарантией
ответа — на моке Skynet. Не-цели M1: реальный харнесс и пес, LLM-прокси, файлы и история (M2/M3), память и
git (M4), расписание и Docker (M5).

## 2. Компоненты

```
Skynet ──POST /v1/messages──►  app (FastAPI, LISTEN_API)  ──► dispatcher ──► runner ──► harness (echo)
        ◄──POST /agent/v1/messages──                            (очередь на агента)   │
        ◄──GET /agent/v1/chats────── skynet.py (клиент, ChatCache) ◄────────────────────┘
                                        store.py (SQLite: runs, messages_out)
```

| Компонент | Файл | Что делает |
| --- | --- | --- |
| **app** | `skynet_agents/app.py` | `POST /v1/messages`: Bearer (`401`) → тело по контракту (`400`) → известный агент (`403`) → `claim` по `request_id` (повтор — тот же `202` без второго прогона) → `202 {"request_id"}` и прогон в диспетчер. `/health`, `/stats`. Lifespan: http-клиент, клиент Skynet, диспетчер; при остановке — `drain` |
| **dispatcher** | `skynet_agents/dispatcher.py` | очередь на агента + рабочий на агента: не более одного прогона на агента; пул `MAX_CONCURRENT_RUNS` на всех агентов |
| **runner** | `skynet_agents/runner.py` | один прогон: заголовок чата → `task.md` → харнесс (`RUN_TIMEOUT`) → части → публикации последовательно → статус. Гарантия ответа: ошибка/пусто/таймаут харнесса → `error_reply` агента; любой сбой в подготовке — тоже ответ; публикация не удалась — `publish_failed`, прогон всегда закрыт |
| **harness** | `skynet_agents/harness.py` | интерфейс `Harness.run(HarnessInput) -> HarnessOutput`; `EchoHarness` (без LLM); `format_task` (текст задания на русском); `md_to_telegram_html` (Markdown → HTML Telegram, экранирование, blockquote, списки, код), `plainify` (запасной текст), `render_parts` (части ≤ `MAX_TEXT_CHARS`) |
| **agents** | `skynet_agents/agents.py` | реестр из `agents/*/config.json` (`agent_id` = имя папки; `_template` и папки без конфига пропускаются): имя, пояс, `error_reply` |
| **skynet** | `skynet_agents/skynet.py` | клиент API: `chats`, `publish_text` с повторами (транспорт/5xx — тот же `message_id`; `duplicate` — результат, не ошибка; 4xx без повтора; `400` на HTML — plain-повтор в раннере). `ChatCache` — названия чатов для заголовка, отказ не мешает прогону |
| **store** | `skynet_agents/store.py` | SQLite WAL, миграция по `PRAGMA user_version`; `runs(request_id PK, exec_id, agent, chat_id, thread_id, source, status, started, finished, error)`, `messages_out(message_id PK, …, kind, status, telegram_message_id, error)` |
| **config** | `skynet_agents/config.py` | `Settings` из env; без `AGENTS_AUTH_TOKEN` навес не стартует |
| **вход** | `skynet_agents/__main__.py` | `python -m skynet_agents` → uvicorn на `LISTEN_API` |
| **эмулятор** | `skynet_agents/testing/mock_skynet.py`, `scripts/mock_skynet.py` | API агента по контракту (chats, текст, файлы, история, скачивание, отладочные `/__mock/*`, внедрение сбоев) — ASGI-приложение для тестов и отдельный процесс для `just smoke`; навес его не импортирует |
| **проба** | `scripts/probe_skynet.py` | живой `chats` и одна публикация в чат (`--chat-id`) — только на проде, владельцем |

## 3. Поток прогона

1. Skynet шлёт задачу; app проверяет Bearer, тело, агента; `claim_request` (INSERT OR IGNORE) → `202`.
2. Диспетчер ставит задачу в очередь агента; рабочий берёт её, когда агент свободен и есть слот пула.
3. Раннер: названия чатов (`ChatCache`, TTL 5 мин) → `runs/<exec>/task.md` → харнесс с таймаутом.
4. Ответ: `render_parts` — части по абзацам ≤16 000; каждая часть — своя публикация со своим `message_id`,
   первая — с `reply_to_message_id` задачи; `parse_mode: html`; при `400` — та же публикация plain-текстом.
5. Статусы прогона: `posted` (всё доставлено), `duplicate` (Skynet уже принимал эти публикации),
   `error` (харнесс не ответил, опубликован `error_reply`), `publish_failed` (Skynet отказал/недоступен),
   `dropped` (принято, но не запущено до остановки). Всё пишется в `runs`/`messages_out` и видно в `/stats`.

## 4. Хранилище (SQLite, `DATA_DIR/skynet_agents.db`)

`runs` и `messages_out` — схема только в `store.py`; `runs/<exec>/{task.md,work/}` — артефакты прогона
в `DATA_DIR`. Токен, тексты переписки в лог не пишутся.

## 5. Конфигурация (`.env`, не в репо)

`AGENTS_AUTH_TOKEN` (обязателен), `SKYNET_API_URL` (`http://skynet_bot:8082`), `SKYNET_TIMEOUT` (30),
`PUBLISH_RETRIES` (3), `MAX_TEXT_CHARS` (16 000), `AGENTS_DIR` (`agents/`), `DATA_DIR`, `LISTEN_API`
(`127.0.0.1:8090`), `MAX_CONCURRENT_RUNS` (2), `RUN_TIMEOUT` (900), `ERROR_REPLY`, `SKYNET_AGENTS_HARNESS`
(`echo`), `LOG_LEVEL`. Полный список — `.env.example`.

## 6. Проверки

`just lint`, `just test` (55 тестов без сети: эмулятор в процессе через `httpx.ASGITransport`), `ruff format --check`,
`just smoke` (6 сквозных: настоящий процесс навеса против процесса эмулятора на localhost — приём, ответ,
повтор, отказ разметки, сбой доставки, недоступный Skynet, `SIGTERM`). Мок доказывает механику, не
интеграцию: живая проба против настоящего Skynet — только на проде, владельцем (`just probe <agent> --chat-id <id>`).

## 7. Чего нет (следующие этапы — `spec.md` §5)

Пес (bwrap), LLM-прокси и egress-прокси (M2); pi за интерфейсом, инструменты Skynet, сессии, файлы,
история (M3); память и git-синхронизация (M4); расписание, Docker, CI, runbook (M5).

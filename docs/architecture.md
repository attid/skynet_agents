# skynet_agents — архитектура (живая карта)

Что реально построено на 2026-12-26: **M1** (приём задач, диспетчер, раннер, echo-харнесс, клиент API Skynet,
SQLite) и **M2** (пес, LLM-прокси, egress-прокси, щуп). pi, инструменты Skynet, файлы, история,
git-синхронизация и расписание не реализованы — `spec.md` §5, открытые вопросы — `backlog.md`, решения —
`adr/`. Изменение контракта, владения данными или потока обязано обновлять этот файл в том же изменении
(`AGENTS.md` §1).

## 1. Компоненты

```
Skynet ──POST /v1/messages──►  app (FastAPI, LISTEN_API)  ──► dispatcher ──► runner ──► harness
        ◄──POST /agent/v1/messages──                               (очередь на агента)   │ echo | probe | pi (M3)
        ◄──GET /agent/v1/chats────── skynet.py (клиент, ChatCache) ◄──────────────────────────┘
                                        store.py (SQLite: runs, messages_out, usage)
Facing the harness run (probe | pi):
  bwrap ── unshare-net ── forwarder (127.0.0.1:18777 → LLM proxy UDS; :18778 → egress UDS)
                                        proxy.py (ключ LLM, fallback, usage, лимиты) ──► роутер
                                        egress.py (интернет, внутреннее запрещено)   ──► интернет
```

| Компонент | Файл | Что делает |
| --- | --- | --- |
| **app** | `skynet_agents/app.py` | `POST /v1/messages`: Bearer (`401`) → тело по контракту (`400`) → известный агент (`403`) → `claim` по `request_id` (повтор — тот же `202` без второго прогона) → `202` и прогон в диспетчер. `/health`, `/stats` (прогоны, публикации, usage, ошибки, очередь, egress). Lifespan: http-клиент Skynet, LLM-прокси на UDS (при `PROXY_UDS`), egress на UDS (при харнессе в песе), диспетчер; при остановке — `drain` |
| **dispatcher** | `skynet_agents/dispatcher.py` | очередь и рабочий на агента: не более одного прогона на агента; пул `MAX_CONCURRENT_RUNS` |
| **runner** | `skynet_agents/runner.py` | один прогон: заголовок чата → `task.md` → харнесс (`RUN_TIMEOUT`) → части → публикации последовательно → статус. Гарантия ответа: ошибка/пусто/таймаут харнесса и любой сбой в подготовке → `error_reply` агента; публикация не удалась — `publish_failed`; прогон всегда закрыт. Передаёт харнессу `exec_id` и `user` (автор) для учёта |
| **harness** | `skynet_agents/harness.py` | интерфейс `Harness.run(HarnessInput) -> HarnessOutput`; `EchoHarness` (без LLM); `format_task`; `md_to_telegram_html`, `plainify`, `render_parts` (части ≤ `MAX_TEXT_CHARS`) |
| **sandbox** | `skynet_agents/sandbox.py` | ровно два rw-монтирования: `/agent` ← `agents/<agent_id>/`, `/session` ← `runs/<exec>/` (cwd `/session/work`); остальное read-only (`/usr`, часть `/etc`, runtime-пути харнесса); `--unshare-net/pid/ipc/uts`, `--cap-drop ALL`, `--clearenv`; UDS прокси — `ro-bind`; scoped-токен — через memfd `--args`; `ulimit -t/-f/-u/-n`; нет `bwrap` — `SandboxError` (ADR 0005) |
| **forwarder** | `skynet_agents/forwarder.py` | мосты внутри песа (stdlib): `127.0.0.1:18777` → `/session/llm_proxy.sock`, `127.0.0.1:18778` → `/session/egress_net.sock`; квота egress на прогон |
| **proxy** | `skynet_agents/proxy.py` | LLM-прокси на UDS — единственный держатель `LLM_API_KEY` (ADR 0002): scoped-токен `{agent, user, exec, exp}`, fallback по `LLM_MODELS` до первого байта, SSE-транзит, `usage` на вызов, окна USD по автору и бюджет прогона (ADR 0004) |
| **egress** | `skynet_agents/egress.py` | forward-proxy на UDS (ADR 0003): CONNECT и absolute-form, все адреса после DNS `is_global`, подключение к проверенному IP, счётчики в `/stats` |
| **probe** | `skynet_agents/probe.py` + `scripts/sandbox_probe.py` | `ProbeHarness` (M2): щуп в песе — нет секретов в `env`, `/agent` и `/session` rw, `/usr` ro, хостовые пути отсутствуют, localhost навеса недоступен, egress `403` на loopback, нет прямого интернета, LLM-прокси отвечает через мост; `/tmp`, rlimits. Отчёт JSON — как ответ |
| **agents** | `skynet_agents/agents.py` | реестр из `agents/*/config.json` (`agent_id` = имя папки; `_template` и папки без конфига пропускаются): имя, пояс, `error_reply` |
| **skynet** | `skynet_agents/skynet.py` | клиент API: `chats`, `publish_text` с повторами (транспорт/5xx — тот же `message_id`; `duplicate` — результат, не ошибка; 4xx без повтора; `400` на HTML — plain-повтор). `ChatCache` — названия чатов, отказ не мешает прогону |
| **store** | `skynet_agents/store.py` | SQLite WAL, миграции по `PRAGMA user_version`: `runs`, `messages_out`, `usage` |
| **config** | `skynet_agents/config.py` | `Settings` из env; без `AGENTS_AUTH_TOKEN` навес не стартует; `sandbox_runtime_paths` по умолчанию — дерево реального интерпретатора |
| **эмуляторы** | `skynet_agents/testing/`, `scripts/mock_skynet.py`, `scripts/mock_upstream.py` | API агента по контракту и OpenAI-совместимый роутер — в тестах и отдельными процессами; навес их не импортирует |

## 2. Поток прогона

1. Skynet шлёт задачу; app проверяет Bearer, тело, агента; `claim_request` → `202`.
2. Диспетчер ставит задачу в очередь агента; рабочий берёт её, когда агент свободен и есть слот пула.
3. Раннер: названия чатов → `runs/<exec>/task.md` → харнесс с таймаутом. Для харнесса в песе —
   `SandboxSpec` (папка агента, каталог прогона, runtime-пути, UDS прокси, квоты), `bwrap.argv` в артефактах.
4. Ответ: `render_parts` — части по абзацам ≤16 000; каждая часть — своя публикация со своим `message_id`,
   первая — с `reply_to_message_id` задачи; `parse_mode: html`; при `400` — та же публикация plain-текстом.
5. Статусы прогона: `posted`, `duplicate`, `error` (харнесс не ответил, опубликован `error_reply`),
   `publish_failed`, `dropped`. Всё пишется в `runs`/`messages_out` и видно в `/stats`.

## 3. Пес (ADR 0003, 0005)

Внутри: `/agent` (rw, папка агента: `AGENTS.md`, память, `schedule.json`), `/session` (rw, каталог прогона),
`/runner/forwarder.py`, `/runner/<скрипт харнесса>`, `/tmp` (tmpfs `TMPFS_MB`), `/usr` и часть `/etc` ro,
runtime-пути харнесса ro. Env: `HOME=/tmp` (харнесс может задать своё), `HTTP(S)_PROXY=127.0.0.1:18778`,
`NO_PROXY=127.0.0.1,localhost`, `GIT_CONFIG_GLOBAL=/dev/null`; scoped-токен `SKYNET_AGENTS_PROXY_KEY` через
memfd. Нет: токена Skynet, ключа LLM, ключа GitHub, папок других агентов, `$HOME` владельца (`~/.ssh` и т.п.
проверяет щуп). Ресурсы: `ulimit -t` = `RUN_TIMEOUT`, `-f` = `MAX_FILE_MB`, `-u` = `MAX_PROCS`; квота egress
`EGRESS_QUOTA_MB` на прогон.

## 4. LLM-прокси (ADR 0002, 0004)

`POST /v1/chat/completions` (stream и нет), `GET /v1/models` на UDS `PROXY_UDS`. Проверка scoped-токена
(HMAC, секрет в памяти навеса, TTL = `RUN_TIMEOUT` + 120 с). Окна час/день/неделя по `user`, бюджет прогона,
`429 {"error":{"type":"limit_reached"|"execution_budget_exhausted","reset_at":…}}`. Fallback до первого байта:
connect-ошибка, 429, 408, 5xx, нет первого байта за `UPSTREAM_TTFB_TIMEOUT`. `usage` на каждый вызов
(reported/estimated), цена в микродолларах по `PRICE_*_PER_M`.

## 5. Хранилище (SQLite, `DATA_DIR/skynet_agents.db`)

`runs`, `messages_out`, `usage` — схема только в `store.py`; `runs/<exec>/{task.md, work/, bwrap.argv,
stdout.jsonl, stderr.log}` — артефакты прогона. Токен и тексты переписки в лог не пишутся.

## 6. Конфигурация (`.env`, не в репо)

`AGENTS_AUTH_TOKEN` (обязателен), `SKYNET_API_URL`, `PUBLISH_RETRIES`, `MAX_TEXT_CHARS`, `AGENTS_DIR`,
`DATA_DIR`, `LISTEN_API`, `MAX_CONCURRENT_RUNS`, `RUN_TIMEOUT`, `ERROR_REPLY`, `SKYNET_AGENTS_HARNESS`
(`echo|probe|pi`), `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODELS`, `PRICE_*_PER_M`, `MODEL_PRICE_MULTIPLIERS`,
`LIMIT_USD_PER_HOUR/DAY/WEEK`, `EXEC_MAX_CALLS`, `EXEC_MAX_USD`, `UPSTREAM_TTFB_TIMEOUT`, `PROXY_UDS`
(+ `EGRESS_UDS` или `<PROXY_UDS>.net`), `EGRESS_QUOTA_MB`, `TMPFS_MB`, `MAX_FILE_MB`, `MAX_PROCS`,
`SANDBOX_RUNTIME_PATHS`. Полный список — `.env.example`.

## 7. Проверки

`just lint`, `just test` (без сети: эмуляторы через `httpx.ASGITransport`; при наличии `bwrap` — и настоящий
пес), `ruff format --check`, `just smoke` (6 сквозных: процесс навеса против процесса эмулятора),
`just smoke-sandbox` (настоящий bwrap: щуп в песе → форвардеры → прокси → мок-роутер; egress `403` на loopback;
весь навес отвечает отчётом щупа). Мок доказывает механику, не интеграцию: живая проба против настоящего
Skynet — только на проде, владельцем (`just probe <agent> --chat-id <id>`).

## 8. Чего нет (следующие этапы — `spec.md` §5)

pi за интерфейсом, инструменты Skynet, сессии, файлы, история (M3); память и git-синхронизация (M4);
расписание, Docker, CI, runbook (M5).

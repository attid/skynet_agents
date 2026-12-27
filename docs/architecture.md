# skynet_agents — архитектура (живая карта)

Что реально построено на 2026-12-26: **M1** (приём задач, диспетчер, раннер, клиент API Skynet, SQLite),
**M2** (пес, LLM-прокси, egress-прокси, щуп), **M3** (pi в песе за интерфейсом `Harness`, мост
инструментов Skynet, сессии, файлы, история), **M4** (память в каждом прогоне, синхронизация с GitHub
через навес, проверка на секреты) и **M5** (расписание, локальный запуск, Docker-образ и CI, runbook).
Все этапы `spec.md` §5 закрыты; открытые вопросы — `backlog.md`, решения — `adr/`.

Два репозитория (ADR 0009): публичный `attid/skynet_agents` — код (этот файл), образ без агентов; закрытый
`attid/skynet_agents_agents` — папки агентов, на проде примонтированы как `/agents` = `AGENTS_DIR`. Изменение контракта,
владения данными или потока обязано обновлять этот файл в том же изменении (`AGENTS.md` §1).

## 1. Компоненты

```
Skynet ──POST /v1/messages──►  app (FastAPI, LISTEN_API)  ──► dispatcher ──► runner ──► harness
        ◄──POST /agent/v1/messages──                               (очередь на агента)   │ echo | probe | pi
        ◄──GET /agent/v1/chats────── skynet.py (клиент, ChatCache) ◄──────┐──────────────────────┘
        ◄──GET /agent/v1/history────                       publish.py (текст и файлы, повторы)
        ◄──GET /agent/v1/files/{id}──                        │                      ▲
                                        store.py (SQLite: runs, messages_out, usage)   │ bridge.py (мост, UDS)
                                                                          │                      │
  внутри песа (pi):  bwrap ── unshare-net ── forwarder ─┬─ 127.0.0.1:18777 → LLM proxy UDS ─► роутер (ключ только тут)
        /agent (rw)  /session (rw)  /sessions (rw)         ├─ 127.0.0.1:18778 → egress UDS ───► интернет (is_global)
        /runner/skynet_tools.js  (pi + расширение)         └─ 127.0.0.1:18779 → tools bridge UDS ─► Skynet API
```

| Компонент | Файл | Что делает |
| --- | --- | --- |
| **app** | `skynet_agents/app.py` | `POST /v1/messages`: Bearer (`401`) → тело по контракту (`400`) → известный агент (`403`) → `claim` по `request_id` (повтор — тот же `202` без второго прогона) → `202` и прогон в диспетчер. `/health`, `/stats` (прогоны, публикации, usage, ошибки, очередь, egress, счётчики моста). Lifespan: клиент Skynet, LLM-прокси на UDS, egress на UDS (при харнессе в песе), мост на UDS (при `pi`), диспетчер, ретеншн (`RUN_RETENTION_DAYS`, при старте и раз в сутки); при остановке — `drain`. Харнесс `pi` без установленного pi (`PI_PACKAGE_DIR`, node) не стартует |
| **dispatcher** | `skynet_agents/dispatcher.py` | очередь и рабочий на агента: не более одного прогона на агента; пул `MAX_CONCURRENT_RUNS` |
| **runner** | `skynet_agents/runner.py` | один прогон: названия чатов → вложения в `inbox/` → `task.md` → харнесс (`RUN_TIMEOUT`) → правило финального текста → части → `outbox/` → статусы. Гарантия ответа (`spec.md` §4.4): ошибка/пусто (когда ничего не отправлено)/таймаут → `error_reply`; лимит → `error_reply`, статус `limit`; после отправленного через инструмент сообщения короткий финал не шлётся; публикация не удалась — `publish_failed`; прогон всегда закрыт |
| **harness** | `skynet_agents/harness.py` | интерфейс `Harness.run(HarnessInput) -> HarnessOutput` (+ `sent_messages`, `sent_files`, `session_id`); `EchoHarness`; `format_task` (заголовок задачи, каталоги, файлы, правила ответа); `md_to_telegram_html`, `plainify`, `render_parts` (≤ `MAX_TEXT_CHARS`); `HarnessLimit` |
| **pi** | `skynet_agents/pi.py` | `PiHarness` (ADR 0001): pi в песе, cwd `/agent` (папка агента = проект pi: её `AGENTS.md` — контекст), задача на stdin; каталог агента pi (`models.json` → прокси `$SKYNET_AGENTS_PROXY_KEY`, `settings.json` → 1 повтор, встроенное сжатие при ~200К) генерируется в `runs/<exec>/pi-agent/`; сессия `c<chat_id>` (`DATA_DIR/sessions/<agent>/`, сброс по простою `SESSION_IDLE_TTL_H`, ADR 0007); разбор событий `--mode json` → `events.jsonl`; «нет текста и ничего не отправлено» = сбой; 429 от прокси = `HarnessLimit` |
| **bridge** | `skynet_agents/bridge.py` | мост инструментов (ADR 0006) на UDS `<PROXY_UDS>.tools`: `POST /tools/{send_message,send_file,get_history,get_file,list_chats}`; auth — scoped-токен прогона с claims `chat_id`, `thread_id`, `request_id`, `reply_to`; `agent` и чат по умолчанию — из токена; явный чат — по `GET /agent/v1/chats`; файлы только из `/session` и `/agent`; знает каталоги прогона (регистрирует харнесс); считает отправленное для правила финала |
| **skynet_tools.js** | `skynet_agents/skynet_tools.js` | расширение pi (без зависимостей, JSON Schema): пять инструментов → мост по `SKYNET_AGENTS_TOOLS_URL` с `SKYNET_AGENTS_PROXY_KEY`; без токена не регистрирует ничего (локальный запуск без навеса) |
| **publish** | `skynet_agents/publish.py` | единый путь публикации для раннера и моста: части текста (HTML → plain на 400, `message_id` на часть), файлы multipart (подпись ≤1023), записи в `messages_out` |
| **sandbox** | `skynet_agents/sandbox.py` | `bwrap`: rw ровно `/agent` ← `agents/<agent_id>/`, `/session` ← `runs/<exec>/` и (для pi) `/sessions`; остальное read-only (`/usr`, часть `/etc`, runtime-пути: Python, Node, пакет pi); `--unshare-net/pid/ipc/uts`, `--cap-drop ALL`, `--clearenv`; UDS прокси, egress и моста — `ro-bind`; scoped-токен — memfd `--args`; `ulimit -t/-f/-u/-n`; tmpfs; `cwd` задаёт харнесс. Нет `bwrap` — `SandboxError` (ADR 0005) |
| **forwarder** | `skynet_agents/forwarder.py` | мосты внутри песа (stdlib): `:18777` → `/session/llm_proxy.sock`, `:18778` → `/session/egress_net.sock` (квота), `:18779` → `/session/skynet_tools.sock`; ready-файл после bind всех портов |
| **proxy** | `skynet_agents/proxy.py` | LLM-прокси на UDS — единственный держатель `LLM_API_KEY` (ADR 0002): scoped-токен `{agent, user, exec, exp, + claims моста}`, fallback по `LLM_MODELS` до первого байта, SSE-транзит, `usage`, окна USD по автору и бюджет прогона (ADR 0004) |
| **egress** | `skynet_agents/egress.py` | forward-proxy на UDS (ADR 0003): CONNECT и absolute-form, все адреса после DNS `is_global`, подключение к проверенному IP, счётчики в `/stats`. Исключение `EGRESS_INGRESS_HOST`: адреса ingress (VIP Traefik) разрешены, хотя приватные — кэш, обновление раз в 60 с и после сбоя, видно в `/stats.egress.ingress`; loopback/link-local/CGNAT запрещены всегда |
| **probe** | `skynet_agents/probe.py` + `scripts/sandbox_probe.py` | `ProbeHarness`: щуп в песе без LLM — изоляция, монтирования, оба прокси, ресурсы; отчёт JSON как ответ (`just smoke-sandbox`) |
| **agents** | `skynet_agents/agents.py` | реестр из `agents/*/config.json` (`agent_id` = имя папки; `_template` и папки без конфига пропускаются): имя, пояс, `error_reply`, `memory_max_lines`; `refresh()` перед каждым прогоном — правка агентом своего `config.json` действует без перезапуска, сломанный файл держит предыдущий хороший конфиг |
| **scheduler** | `skynet_agents/scheduler.py` | расписание агентов (spec §4.12): `schedule.json` перечитывается на каждом тике (`SCHEDULE_TICK_S`); cron (5 полей, встроенный разбор) и разовые `at`; `chat_id` задания проверяется по чатам агента; после простоя — одно срабатывание в пределах `SCHEDULE_GRACE_S`; прогон — `RunTask(source="schedule")` с ключом `schedule:<agent>:<i>:<время>`, публикуется с `request_id: null`; испорченный файл — алерт в `/stats.schedule` и замечание в следующей задаче; `replace()` — запись через мост после проверки |
| **bridge** (+M5) | `skynet_agents/bridge.py` | + `POST /tools/get_schedule`, `POST /tools/set_schedule` — агент меняет расписание только так: каждое задание проверяется, при ошибке ничего не пишется (400 `invalid_schedule` с пояснением) |
| **git_sync** | `skynet_agents/git_sync.py` | память ↔ GitHub (ADR 0008): выключено, пока `GIT_SYNC_ENABLED=1`; `before_run` — `pull --rebase --autostash -X theirs`; `after_run` — `add` разрешённых путей агента → `secrets_check` → коммит только этих путей (`memory(<agent>): request <id>`) → `push` (включая отложенные коммиты); всё под одним lock; любая ошибка — алерт в `/stats`, не сбой прогона |
| **secrets_check** | `skynet_agents/secrets_check.py` | deny-list перед коммитом: точные значения секретов навеса + формы токенов; бинарные и >1 МиБ файлы не коммитятся; находка — файл, строка, имя паттерна, без значения |
| **skynet** | `skynet_agents/skynet.py` | клиент API: `chats`, `publish_text`, `publish_file` (multipart), `history`, `download_file`; повторы по контракту (транспорт/5xx — тот же `message_id`; `duplicate` — результат; 4xx без повтора). `ChatCache` — названия и состав чатов агента |
| **store** | `skynet_agents/store.py` | SQLite WAL, миграции по `PRAGMA user_version` (3): `runs` (+ `session`), `messages_out`, `usage` |
| **config** | `skynet_agents/config.py` | `Settings` из env; без `AGENTS_AUTH_TOKEN` навес не стартует (`from_env(require_token=False)` — для `bwrap-ok`); `pi_runtime()` (fail-closed), `sandbox_runtime_paths` по умолчанию — Python + Node + `PI_PACKAGE_DIR`; `git_sync_*`, `memory_max_lines`, `schedule_*` |
| **`__main__`** | `skynet_agents/__main__.py` | `python -m skynet_agents` — сервис; `… bwrap-ok` — проверка песа на хосте/в контейнере (тот же `build_argv`, внутри python и `node cli.js --version`); выход 0 = `bwrap-ok` |
| **образ и CI** | `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml` | `python:3.14-slim-bookworm` + bubblewrap + git + Node 24 + pi под `/usr/local` (под `/usr`, который и так в песе); uid 1000; compose с `security_opt: seccomp/apparmor/systempaths unconfined` и `./agents:/agents`; CI: тесты на каждом push, образ `ghcr.io/attid/skynet_agents` — при изменении системных файлов (ADR 0009) |
| **run_local** | `scripts/run_local.py` | pi в `agents/<agent_id>/` без навеса (spec §4.15): тот же `AGENTS.md` и `MEMORY.md`, без инструментов Skynet, модель — из pi участника |
| **эмуляторы** | `skynet_agents/testing/`, `scripts/mock_skynet.py`, `scripts/mock_upstream.py` | API агента по контракту и OpenAI-совместимый роутер (в т.ч. сценарии с вызовами инструментов) — в тестах и отдельными процессами; навес их не импортирует |

## 2. Поток прогона

1. Skynet шлёт задачу; app проверяет Bearer, тело, агента; `claim_request` → `202`.
2. Диспетчер ставит задачу в очередь агента; рабочий берёт её, когда агент свободен и есть слот пула.
3. Раннер: названия чатов → вложения обращения (и альбом) в `runs/<exec>/inbox/` → `task.md` (заголовок,
   каталоги, файлы, правила) → харнесс с таймаутом. Для pi — `SandboxSpec` (папка агента, каталог прогона,
   сессии агента, runtime-пути, три UDS, квоты), `bwrap.argv` и `events.jsonl` в артефактах.
4. До харнесса: `pull` памяти из GitHub (если включено; правка владельца — уже в песе). pi в песе: системный
   промпт pi + `AGENTS.md` агента + `MEMORY.md` (`--append-system-prompt`); задача — единственный prompt;
   модель — только через прокси; действия в чате — только через мост (`agent` и чат подставляет навес);
   память — пишет в `/agent` (rw).
5. Ответ: правило финала (пустой после отправленного — ничего; короткий после отправленного — ничего; иначе
   `render_parts`), затем файлы из `outbox/`. Каждая публикация — свой `message_id`, первая — с
   `reply_to_message_id` задачи (если агент ещё ничего не отправил); `parse_mode: html`; при `400` — plain.
6. Статусы: `posted`, `duplicate`, `error` (`error_reply` опубликован), `limit` (429 от прокси, `error_reply`),
   `publish_failed`, `dropped`. Всё в `runs`/`messages_out` и в `/stats`.
7. После прогона: коммит разрешённых файлов агента (если чисто от секретов) и `push` — в репозиторий, где лежит
   `AGENTS_DIR` (на проде — закрытый клон `attid/skynet_agents_agents` в `/agents`).
8. Расписание: тик планировщика → задание (`cron`/`at`, свой `chat_id` и пояс) → `store.claim_request` по ключу
   → очередь агента → шаги 3–7 (`request_id: null`). Одно срабатывание после простоя в пределах 600 с; разовое
   задание удаляется из файла; задание с чужим чатом или испорченный файл — алерт и замечание агенту.

## 3. Пес (ADR 0003, 0005, 0007)

Внутри: `/agent` (rw: `AGENTS.md`, память, `schedule.json`; cwd pi), `/session` (rw: `work/` черновик,
`inbox/` скачанное, `outbox/` на отправку, `pi-agent/` конфигурация pi, сокеты), `/sessions` (rw, только pi:
сессии своего агента), `/runner/forwarder.py`, `/runner/skynet_tools.js`, `/tmp` (tmpfs `TMPFS_MB`), `/usr` и
часть `/etc` ro, runtime-пути ro. Env: `HOME=/tmp`, `HTTP(S)_PROXY=127.0.0.1:18778`, `NO_PROXY=127.0.0.1,localhost`,
`GIT_CONFIG_GLOBAL=/dev/null`, `PI_OFFLINE=1`, `SKYNET_AGENTS_TOOLS_URL`; scoped-токен `SKYNET_AGENTS_PROXY_KEY`
через memfd. Нет: токена Skynet, ключа LLM, ключа GitHub, папок других агентов, `$HOME` владельца, `.pi/`
папки агента как исполняемой конфигурации (`--no-approve`). Ресурсы: `ulimit -t` = `RUN_TIMEOUT`, `-f` =
`MAX_FILE_MB`, `-u` = `MAX_PROCS`; квота egress `EGRESS_QUOTA_MB` на прогон. Сайты владельца — через адреса ingress (`EGRESS_INGRESS_HOST`, дополнение
к ADR 0003): алиасы Traefik резолвятся в VIP сервиса, и он разрешён; `skynet_bot:8082`, Tailscale и прочие
приватные адреса — по-прежнему запрещены.

## 4. Мост инструментов (ADR 0006) — внутренний контракт

Unix-сокет `<PROXY_UDS>.tools`, в песе `http://127.0.0.1:18779`, `Authorization: Bearer <scoped-токен>`
(claims `exec` должен быть зарегистрирован харнессом). Ответы: `200` с JSON инструмента; ошибка —
`{"error": {"code", "message"}}` с HTTP 401 (`invalid_token`), 403 (`unknown_run`, `chat_forbidden`,
`path_forbidden`), 400 (`text_required`, `caption_required`, `chat_required`), 404 (`file_not_found`),
413 (`file_too_large`), 502 (`skynet_unreachable`); ошибки Skynet пробрасываются их кодом.

| Инструмент | Тело | Результат |
| --- | --- | --- |
| `send_message` | `{text, chat_id?, thread_id?, reply_to?}` | `{ok, status, count}` или `{ok: false, status: "failed", error}` |
| `send_file` | `{path, caption, kind?, chat_id?, reply_to?}` | то же; путь только `/session/…` или `/agent/…` |
| `get_history` | `{chat_id?, date?, from?, to?, user_id?, files_only?, media_group_id?, limit?, cursor?}` | ответ Skynet (`messages`, `next_cursor`), `limit` по умолчанию 50, ≤500 |
| `get_file` | `{file_id, chat_id?, name?}` | `{ok, path: "/session/inbox/<name>", size, mime_type}` |
| `list_chats` | `{}` | `{ok, chats: [...]}` |

## 5. LLM-прокси (ADR 0002, 0004)

`POST /v1/chat/completions` (stream и нет), `GET /v1/models` на UDS `PROXY_UDS`. Проверка scoped-токена
(HMAC, секрет в памяти навеса, TTL = `RUN_TIMEOUT` + 120 с). Окна час/день/неделя по `user`, бюджет прогона,
`429 {"error":{"type":"limit_reached"|"execution_budget_exhausted","reset_at":…}}`. Fallback до первого байта:
connect-ошибка, 429, 408, 5xx, нет первого байта за `UPSTREAM_TTFB_TIMEOUT`. `usage` на каждый вызов
(reported/estimated), цена в микродолларах по `PRICE_*_PER_M`. pi видит одну модель `skynet-agents/<первый из
LLM_MODELS>`; 429 от прокси превращается навесом в статус `limit` и `error_reply`.

## 6. Сессии (ADR 0007)

`DATA_DIR/sessions/<agent_id>/<ts>_c<chat_id>.jsonl` (формат pi); в песе `/sessions`. Перед прогоном файл
старше `SESSION_IDLE_TTL_H` переносится в `archive/`, pi создаёт новый. Контекст: `contextWindow` =
`SESSION_MAX_CONTEXT_TOKENS` + 16384, встроенное сжатие (`keepRecentTokens` 20000). Ретеншн: `runs/` и
`archive/` старше `RUN_RETENTION_DAYS` удаляются при старте и раз в сутки; живые сессии не трогаются.

## 7. Память и GitHub (ADR 0008)

Репозиторий — то дерево, где лежит `AGENTS_DIR` (`git rev-parse --show-toplevel`), remote `GIT_REMOTE`
(`origin`). Разрешённые пути: `AGENTS.md`, `MEMORY.md`, `config.json`, `schedule.json`, `memory/**`,
`skills/**` внутри `agents/<agent_id>/`; остальное (`.secrets/`, `.pi/`, черновики) не коммитится, только
считается (`git.untracked`). Выключено по умолчанию (`GIT_SYNC_ENABLED`), гаснет без репозитория или remote.
`MEMORY.md` длиннее `memory_max_lines` — алерт `memory_oversized` и раздел «Состояние памяти» в следующей
задаче. Токен `GITHUB_TOKEN` — только в env навеса, к git через `GIT_ASKPASS=scripts/git_askpass.py`; git
работает с минимальным env (без токена Skynet и ключа LLM). `/stats.git`: `enabled`, `reason`, `branch`,
`remote`, `last_pull`, `last_commit`, `last_push`, `ahead`, `untracked`, `alerts` (`pull_failed`,
`stash_kept`, `secret_refused`, `binary`, `too_large`, `push_failed`, `memory_oversized`).

## 8. Хранилище (SQLite, `DATA_DIR/skynet_agents.db`)

`runs` (`request_id`, `exec_id`, `agent`, `chat_id`, `thread_id`, `source`, `status`, `started`, `finished`,
`error`, `session`), `messages_out` (`kind` html|plain|file), `usage` — схема только в `store.py`. Артефакты
`runs/<exec>/{task.md, work/, inbox/, outbox/, pi-agent/, events.jsonl, stderr.log, bwrap.argv}`. Токен и
тексты переписки в лог не пишутся.

## 9. Конфигурация (`.env`, не в репо)

`AGENTS_AUTH_TOKEN` (обязателен), `SKYNET_API_URL`, `PUBLISH_RETRIES`, `MAX_TEXT_CHARS`, `AGENTS_DIR`,
`DATA_DIR`, `LISTEN_API`, `MAX_CONCURRENT_RUNS`, `RUN_TIMEOUT`, `ERROR_REPLY`, `SKYNET_AGENTS_HARNESS`
(`echo|probe|pi`), `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODELS`, `PRICE_*_PER_M`, `MODEL_PRICE_MULTIPLIERS`,
`LIMIT_USD_PER_HOUR/DAY/WEEK`, `EXEC_MAX_CALLS`, `EXEC_MAX_USD`, `UPSTREAM_TTFB_TIMEOUT`, `PROXY_UDS`
(мост — `<PROXY_UDS>.tools`; egress — `EGRESS_UDS` или `<PROXY_UDS>.net`), `EGRESS_QUOTA_MB`, `TMPFS_MB`,
`MAX_FILE_MB`, `MAX_PROCS`, `SANDBOX_RUNTIME_PATHS`, `PI_PACKAGE_DIR`, `PI_CLI`, `NODE_BIN`,
`SESSION_IDLE_TTL_H`, `SESSION_MAX_CONTEXT_TOKENS`, `MAX_INBOX_FILES`, `SHORT_FINAL_CHARS`,
`RUN_RETENTION_DAYS`, `GIT_SYNC_ENABLED`, `GIT_REMOTE`, `GITHUB_TOKEN`, `GIT_AUTHOR_NAME/EMAIL`,
`MEMORY_MAX_LINES`. Полный список — `.env.example`.

## 9a. Лог и наблюдаемость

Лог навеса — INFO, `время уровень имя: сообщение`, без секретов и без тел переписки. Каждая строка ошибки прогона
несёт `agent=<id> exec=<8 знаков>`; статус и текст ошибки — в SQLite (`/stats.errors`), артефакты — в `runs/<exec>/`
(`task.md`, `events.jsonl`, `stderr.log` с stderr pi и форвардера, `bwrap.argv`), 14 дней. Что пишется в лог
всегда (проверено тестами `tests/test_observability.py`): отказы LLM-прокси (401/429/400, с агентом и прогоном) и
«ни одна модель не ответила»; ошибки Skynet в инструментах моста (инструмент, агент, прогон, код); упавший или не
поднявшийся сервер прокси/моста (при старте — отказ навеса с причиной, позже — ERROR); ошибка ретеншна (цикл живёт);
неожиданная ошибка в перекачке egress (разрывы соединения — тихо); рабочий диспетчера, умерший сам; неудачное
скачивание вложения; проблемы расписания (по одному разу на каждую); не-события в потоке pi. Тихо и так задумано:
закрытие сокетов, EOF и таймауты egress, отменённые фоновые задачи.

## 10. Проверки

`just lint`, `just test` (без сети: эмуляторы через `httpx.ASGITransport`; при наличии `bwrap` — и настоящий
пес, при наличии pi — и настоящий pi), `ruff format --check`, `just smoke` (6 сквозных: процесс навеса против
процесса эмулятора), `just smoke-sandbox` (настоящий bwrap: щуп → форвардеры → прокси → мок-роутер),
`just smoke-pi` (настоящий pi в настоящем bwrap: ответ через прокси с `AGENTS.md` и `MEMORY.md` агента в
промпте, `send_message` и `get_history` через мост, продолжение сессии, `limit`, память из песа → GitHub,
весь навес). Git в тестах — временные репозитории с bare-«GitHub» (локальный путь). Мок доказывает механику, не
интеграцию: живая проба против настоящего Skynet и GitHub — только на проде, владельцем.

## 11. Чего нет

Все этапы `spec.md` §5 закрыты. Осталось из `backlog.md`: скиллы и расширения агентов, секреты агентов
(`.secrets/`), пред-проверка лимита до запуска песа, дополнительные шаблоны deny-list, `llms.txt`, первые
агенты (данные владельца — в закрытом репозитории). Непроверено: прод (CI на GitHub зелёный с первого push).

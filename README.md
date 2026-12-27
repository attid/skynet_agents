# skynet_agents

Harness («навес») для внешних агентов Skynet: один сервис, в котором живут несколько агентов — у каждого своя папка
с `AGENTS.md`, памятью и настройками, — отвечающих в чатах Telegram через API бота `skynet_bot`. Skynet остаётся
тонким клиентом: принял сообщение → передал агенту → агент ответил через API. Контракт: `docs/contracts/skynet-agent-api.md`.

Два репозитория (ADR 0009): код навеса — публичный `attid/skynet_agents` (из него собирается публичный образ);
агенты — закрытый `attid/skynet_agents_agents` (`AGENTS.md`, память, расписания каждого агента). Участник чата,
получив доступ к закрытому репозиторию, видит, на чём агент основывает решения, и может запустить его локально.

## Status

- [x] каркас репозитория: правила (`AGENTS.md`, `AI_FIRST.md`), `docs/`, шаблон папки агента
- [x] контракт Skynet вычитан; решения о харнессе (pi, ADR 0001) и расписании приняты
- [ ] спецификация (ТЗ) согласована — `docs/spec.md` v0.2 (черновик)
- [x] **M1** навес без песа: приём задач, диспетчер, раннер, echo-харнесс, клиент API Skynet, Markdown → HTML, SQLite — `docs/plans/2026-12-26-m1.md`
- [x] эмулятор Skynet по контракту + сквозной `just smoke` — `docs/plans/2026-12-26-mock-skynet.md`
- [x] **M2** пес: bwrap с двумя rw-монтированиями, LLM-прокси (ключ, fallback, usage, лимиты), egress-прокси, щуп, `just smoke-sandbox`, ADR 0002–0005 — `docs/plans/2026-12-26-m2.md`
- [x] **M3** pi за интерфейсом (в песе), инструменты Skynet через мост навеса, сессии (TTL, сжатие), файлы вход/выход, история, `just smoke-pi`, ADR 0006–0007 — `docs/plans/2026-12-26-m3.md`
- [x] **M4** память: `MEMORY.md` в каждом прогоне, синхронизация с GitHub через навес (выключена по умолчанию, разрешённые пути, deny-list секретов, конфликт — приоритет агента), ADR 0008 — `docs/plans/2026-12-26-m4.md`
- [x] **M5** расписание (cron и разовые задания, агент меняет через `set_schedule`), «запустить локально» (`scripts/run_local.py`), Docker без привилегий + CI + runbook, ADR 0009 — `docs/plans/2026-12-26-m5.md`

## Layout

| Path | Purpose |
| --- | --- |
| `AGENTS.md`, `AI_FIRST.md` | Правила работы агентов и ai-first контракт (запреты, процедура, границы) |
| `docs/spec.md` | Спецификация намерений (ТЗ): требования, принятые решения, этапы, критерии |
| `docs/architecture.md` | Живая карта — только факты о построенном |
| `docs/contracts/` | Контракт Skynet ↔ Harness (копия, только чтение) |
| `docs/backlog.md`, `docs/plans/`, `docs/adr/` | Открытые вопросы, планы с критериями, решения |
| `docs/runbooks/production.md` | Прод |
| `skynet_agents/` | Код навеса: app, dispatcher, runner, harness, sandbox (bwrap), forwarder, proxy (LLM), egress, bridge (инструменты), pi, publish, git_sync, secrets_check, scheduler, probe, agents, skynet, store, config; `skynet_tools.js` — расширение pi |
| `agents/` | Только `README.md` и шаблон `_template/`: реальные агенты — в закрытом репозитории `attid/skynet_agents_agents` |
| `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml` | Публичный образ без агентов, контейнер без привилегий, CI (тесты на каждом push, образ — при изменении системных файлов) |
| `skynet_agents/testing/`, `scripts/mock_skynet.py`, `scripts/mock_upstream.py` | Эмулятор Skynet по контракту и мок-роутер OpenAI: в тестах и отдельными процессами (`just mock`, `just mock-router`) |
| `justfile` | Операционные команды (`just`, `just lint`, `just test`, `just smoke`, `just smoke-sandbox`, `just smoke-pi`, `just bwrap-ok`, `just build`, `just local`) |
| `.env.example` | Env template (имена — черновик до M1) |

## Quick start (dev)

```bash
uv sync --group dev
cp .env.example .env          # минимум: AGENTS_AUTH_TOKEN (общий с Skynet)
mkdir -p agents/vasya && cp agents/_template/config.json agents/vasya/config.json   # и поправьте agent_id
just                             # список рецептов
just check                       # lint + 55 тестов на эмуляторе Skynet, без сети
just smoke                       # сквозной: настоящий процесс навеса против процесса эмулятора
just smoke-sandbox               # настоящий bwrap: щуп в песе -> прокси -> мок-роутер (нужен bwrap)
just smoke-pi                    # настоящий pi в настоящем bwrap (нужны bwrap и pi: PI_PACKAGE_DIR)
just bwrap-ok                    # пес на этой машине: bwrap-ok + версии python и pi
just build                       # образ ghcr.io/attid/skynet_agents:dev (docker)
just mock --agent vasya=-1001800264199 --log data/mock.jsonl   # эмулятор Skynet на :18082 для ручных запусков
just run                         # навес на LISTEN_API; URL указать в записи агента в Skynet
```

Живая проба против настоящего Skynet — только на проде и владельцем: `just probe vasya --chat-id <id>`.

## Как это устроено (коротко)

Skynet присылает задачу на `POST /v1/messages` → навес отвечает `202` за секунды и ставит прогон в очередь
(«один прогон на агента») → харнесс (pi в песе: видит только папку своего агента, каталог прогона и свою
сессию; модель — только через LLM-прокси навеса) → финальный текст прогона уходит в чат всегда
(Markdown → HTML Telegram, части ≤16 000, повторы тем же `message_id`), промежуточные сообщения и файлы —
через инструменты `send_message` / `send_file` (мост навеса), файлы из `outbox/` — после ответа → изменения
памяти агента навес коммитит и отправляет в GitHub (только разрешённые файлы, только после проверки на секреты;
выключено, пока в `.env` не стоит `GIT_SYNC_ENABLED=1`). Факты — `docs/architecture.md`, требования — `docs/spec.md`.

## Запустить агента локально (для участника чата)

Тот же `AGENTS.md` (контекст pi), та же `MEMORY.md` (в системном промпте), инструменты Skynet отсутствуют — ответ в
терминал. Модель и провайдер — из вашей собственной конфигурации pi, поэтому ответ близкий, не идентичный: в навесе
агент работает на pi 1.10.0 и модели из `LLM_MODELS` навеса.

```bash
git clone https://github.com/attid/skynet_agents.git && cd skynet_agents && uv sync --group dev
git clone https://github.com/attid/skynet_agents_agents.git ../agents   # по приглашению владельца
npm install -g @earendil-works/pi-coding-agent@1.10.0                      # или задайте PI_PACKAGE_DIR
uv run python scripts/run_local.py <agent_id> --agents-dir ../agents "вопрос"   # один ответ
uv run python scripts/run_local.py <agent_id> --agents-dir ../agents           # интерактивно
```

`--agents-dir` — каталог, в котором лежат папки агентов; в закрытом репозитории они в корне (на проде он
примонтирован как `/agents` = `AGENTS_DIR`).

## Прод

`docs/runbooks/production.md`: контейнер рядом со Skynet (`docker-compose.yml`, без привилегий, `bwrap-ok`),
`.env`, закрытый клон агентов в `/agents`, живая проба. Образ публикует CI при изменении системных файлов.

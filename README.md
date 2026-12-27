# skynet_agents

Harness («навес») для внешних агентов Skynet: один сервис, в котором живут несколько агентов — у каждого своя папка
с `AGENTS.md`, памятью и настройками, — отвечающих в чатах Telegram через API бота `skynet_bot`. Skynet остаётся
тонким клиентом: принял сообщение → передал агенту → агент ответил через API. Контракт: `docs/contracts/skynet-agent-api.md`.

Всё лежит в одном GitHub-репозитории вместе с кодом навеса и служит backup'ом: участник чата, получив доступ, видит,
на чём агент основывает решения (`AGENTS.md`, файлы памяти), и может запустить его локально.

## Status

- [x] каркас репозитория: правила (`AGENTS.md`, `AI_FIRST.md`), `docs/`, шаблон папки агента
- [x] контракт Skynet вычитан; решения о харнессе (pi, ADR 0001) и расписании приняты
- [ ] спецификация (ТЗ) согласована — `docs/spec.md` v0.2 (черновик)
- [x] **M1** навес без песа: приём задач, диспетчер, раннер, echo-харнесс, клиент API Skynet, Markdown → HTML, SQLite — `docs/plans/2026-12-26-m1.md`
- [x] эмулятор Skynet по контракту + сквозной `just smoke` — `docs/plans/2026-12-26-mock-skynet.md`
- [x] **M2** пес: bwrap с двумя rw-монтированиями, LLM-прокси (ключ, fallback, usage, лимиты), egress-прокси, щуп, `just smoke-sandbox`, ADR 0002–0005 — `docs/plans/2026-12-26-m2.md`
- [x] **M3** pi за интерфейсом (в песе), инструменты Skynet через мост навеса, сессии (TTL, сжатие), файлы вход/выход, история, `just smoke-pi`, ADR 0006–0007 — `docs/plans/2026-12-26-m3.md`
- [x] **M4** память: `MEMORY.md` в каждом прогоне, синхронизация с GitHub через навес (выключена по умолчанию, разрешённые пути, deny-list секретов, конфликт — приоритет агента), ADR 0008 — `docs/plans/2026-12-26-m4.md`
- [ ] **M5** расписание, «запустить локально», Docker, CI, runbook

## Layout

| Path | Purpose |
| --- | --- |
| `AGENTS.md`, `AI_FIRST.md` | Правила работы агентов и ai-first контракт (запреты, процедура, границы) |
| `docs/spec.md` | Спецификация намерений (ТЗ): требования, принятые решения, этапы, критерии |
| `docs/architecture.md` | Живая карта — только факты о построенном |
| `docs/contracts/` | Контракт Skynet ↔ Harness (копия, только чтение) |
| `docs/backlog.md`, `docs/plans/`, `docs/adr/` | Открытые вопросы, планы с критериями, решения |
| `docs/runbooks/production.md` | Прод |
| `skynet_agents/` | Код навеса: app, dispatcher, runner, harness, sandbox (bwrap), forwarder, proxy (LLM), egress, bridge (инструменты), pi, publish, git_sync, secrets_check, probe, agents, skynet, store, config; `skynet_tools.js` — расширение pi |
| `agents/` | Файлы агентов: `agents/<agent_id>/` на каждого и шаблон `_template/` |
| `skynet_agents/testing/`, `scripts/mock_skynet.py`, `scripts/mock_upstream.py` | Эмулятор Skynet по контракту и мок-роутер OpenAI: в тестах и отдельными процессами (`just mock`, `just mock-router`) |
| `justfile` | Операционные команды (`just`, `just lint`, `just test`, `just smoke`, `just smoke-sandbox`, `just smoke-pi`) |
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

Появится с M5: `git clone`, pi в `agents/<agent_id>/` — тот же `AGENTS.md` и та же память; расширение
`skynet_agents/skynet_tools.js` без переменных навеса не регистрирует ни одного инструмента — ответ в терминал.

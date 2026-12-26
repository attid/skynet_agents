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
- [ ] **M3** харнесс за интерфейсом, инструменты Skynet, сессии, файлы
- [ ] **M4** память и git-синхронизация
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
| `skynet_agents/` | Код навеса: app, dispatcher, runner, harness, sandbox (bwrap), forwarder, proxy (LLM), egress, probe, agents, skynet, store, config |
| `agents/` | Файлы агентов: `agents/<agent_id>/` на каждого и шаблон `_template/` |
| `skynet_agents/testing/`, `scripts/mock_skynet.py`, `scripts/mock_upstream.py` | Эмулятор Skynet по контракту и мок-роутер OpenAI: в тестах и отдельными процессами (`just mock`, `just mock-router`) |
| `justfile` | Операционные команды (`just`, `just lint`, `just test`, `just smoke`) |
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
just mock --agent vasya=-1001800264199 --log data/mock.jsonl   # эмулятор Skynet на :18082 для ручных запусков
just run                         # навес на LISTEN_API; URL указать в записи агента в Skynet
```

Живая проба против настоящего Skynet — только на проде и владельцем: `just probe vasya --chat-id <id>`.

## Как это устроено (коротко)

Skynet присылает задачу на `POST /v1/messages` → навес отвечает `202` за секунды и ставит прогон в очередь
(«один прогон на агента») → харнесс (пока echo; в M3 — pi в песе, видит только папку своего агента) → финальный
текст прогона уходит в чат всегда (Markdown → HTML Telegram, части ≤16 000, повторы тем же `message_id`),
дополнительные сообщения и файлы — через инструменты `send_message` / `send_file` (M3) → изменения памяти
агента коммитятся и уходят в GitHub (M4). Факты — `docs/architecture.md`, требования — `docs/spec.md`.

## Запустить агента локально (для участника чата)

Появится с M3/M5: `git clone`, харнесс в `agents/<agent_id>/` — тот же `AGENTS.md` и та же память.

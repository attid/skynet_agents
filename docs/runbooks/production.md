# Прод

Навес работает контейнером рядом со Skynet (ADR 0009): образ публичный (`ghcr.io/attid/skynet_agents`), код
деплоится образом, агенты — своим закрытым репозиторием, примонтированным в контейнер. Один контейнер, один
`.env`, три каталога на хосте: `data/`, `agents/` и каталог с `docker-compose.yml` и `.env`.

## 1. Требования к хосту

- Docker с compose v2; 2 CPU и 4 ГБ под контейнер (контур задан в compose).
- **Unprivileged user namespaces разрешены** (bubblewrap в образе не setuid):
  - Debian: `sysctl kernel.unprivileged_userns_clone` = 1 (по умолчанию);
  - Ubuntu ≥ 23.10: `kernel.apparmor_restrict_unprivileged_userns` = 0, **или** `apparmor=unconfined` из compose
    (проверено на Pop!_OS 24.04 + Docker 29).
- Контейнеру нужны только `security_opt` из compose (`seccomp=unconfined`, `apparmor=unconfined`,
  `systempaths=unconfined`: с маскированным `/proc` bwrap не может его перемонтировать) — без `privileged`
  и без `cap_add`; сервис работает как uid 1000.
- Доступ наружу: GitHub (образ, репозиторий агентов), API роутера LLM, Skynet в своей Docker-сети.

## 2. Развёртывание

```bash
mkdir -p /opt/skynet_agents && cd /opt/skynet_agents
# compose-файл и шаблон env — из публичного репозитория
curl -fsSLO https://raw.githubusercontent.com/attid/skynet_agents/main/docker-compose.yml
curl -fsSLO https://raw.githubusercontent.com/attid/skynet_agents/main/.env.example
# закрытый репозиторий агентов: клон с правами uid 1000 (контейнер будет в нём коммитить и push'ить)
sudo apt-get install -y git
git clone https://github.com/attid/skynet_agents_agents.git agents
sudo chown -R 1000:1000 agents && mkdir -p data && sudo chown 1000:1000 data
```

Если Skynet и навес не в одной compose-стеке — раскомментируйте в `docker-compose.yml` блок `networks` и
укажите имя сети Skynet (`docker network ls`): `SKYNET_API_URL=http://skynet_bot:8082` резолвится только внутри неё.

## 3. `.env`

```bash
cp .env.example .env && chmod 600 .env && nano .env
```

Обязательно:

| Переменная | Что поставить |
| --- | --- |
| `AGENTS_AUTH_TOKEN` | Тот же Bearer, что в Skynet (`AGENTS_AUTH_TOKEN`), — им Skynet зовёт навес и навес зовёт Skynet |
| `SKYNET_API_URL` | Адрес API Skynet из контейнера (по умолчанию `http://skynet_bot:8082`) |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODELS` | Роутер (OpenAI-совместимый), ключ только здесь (в пес не попадает), цепочка fallback через запятую, основной первым |
| `GIT_SYNC_ENABLED=1` | Включить синхронизацию памяти (ADR 0008) — только разрешённые файлы, после проверки на секреты |
| `GITHUB_TOKEN` | Fine-grained PAT на закрытый репозиторий агентов (`contents: read/write`), только в env навеса |
| `EGRESS_INGRESS_HOST` | Имя ingress, за которым стоит навес (в стеке рядом с Traefik — `traefik_traefik`): сайты владельца открываются из песа напрямую; без него — только интернет |

Остальное — по умолчанию образа и `.env.example`: `LISTEN_API`, `PROXY_UDS`, `AGENTS_DIR=/agents`, `PI_PACKAGE_DIR`,
`NODE_BIN` заданы в Dockerfile; лимиты (`LIMIT_USD_*`, `EXEC_MAX_*`), `RUN_TIMEOUT`, `SESSION_*`, `SCHEDULE_*`,
`MEMORY_MAX_LINES` — по вкусу. В compose — только литеральные значения, без `${…}`.

## 4. Skynet

В админке Skynet — запись агента: `agent_id` = имя папки в `agents/`, адрес навеса `http://skynet_agents:8090`
(порт `LISTEN_API`), токен — общий. Один агент = одна запись.

## 5. Запуск и проверки

```bash
docker compose pull && docker compose up -d
docker compose run --rm skynet_agents bwrap-ok    # -> bwrap-ok: python 3.14.x, 1.10.0
curl -fsS 127.0.0.1:8090/health
curl -fsS 127.0.0.1:8090/stats | head -c 2000     # agents, git.enabled, schedule
docker compose exec skynet_agents python scripts/probe_skynet.py <agent> --chat-id <id>   # живая проба в тестовом чате
```

`bwrap-ok` выходит с кодом 0 и печатает версии python и pi, видимые изнутри песа. Любая ошибка `bwrap:`
означает: навес примет задачу, но каждый прогон ответит `error_reply` — чините хост (§1), а не навес.

## 6. Операции

- **Логи**: `docker compose logs -f skynet_agents`. Лог без секретов и без тел переписки.
- **Состояние**: `curl 127.0.0.1:8090/stats` — прогоны по статусам, последние ошибки, очередь, `usage`,
  `egress`, `tools`, `git` (`ahead` > 0 — не ушло в GitHub, `alerts`), `schedule` (ближайшие задания, `problems`).
- **Артефакты прогона**: `data/runs/<exec>/` — `task.md`, `events.jsonl`, `stderr.log`, `bwrap.argv`; 14 дней.
- **Обновление кода**: новый образ в реестре → `docker compose pull && docker compose up -d` (память и сессии
  в `data/` и `agents/`, не теряются). Откат — `image: ghcr.io/attid/skynet_agents:<sha>` в compose и `up -d`.
- **Правка агента**: на GitHub (закрытый репозиторий) — подхватится перед следующим прогоном; `schedule.json`
  можно править и через агента (`set_schedule`).
- **Backup**: остановить, скопировать `data/`, `.env`, `agents/` (SQLite в WAL — копировать каталог целиком).
- **Ротация токенов**: `.env` → `docker compose up -d` (токен общий с Skynet — менять в обоих местах).

## 7. Troubleshooting

| Симптом | Причина | Что делать |
| --- | --- | --- |
| `bwrap: No permissions to create new namespace` | userns запрещены ядром | sysctl из §1; оставить `seccomp=unconfined` |
| `bwrap: Failed to make / slave: Permission denied` | AppArmor | `apparmor=unconfined` (или sysctl из §1) |
| `bwrap: Can't mount proc on /newroot/proc` | маскированный `/proc` | `systempaths=unconfined` |
| `git.alerts: push_failed`, `ahead` растёт | GitHub недоступен или PAT не тот | ничего не потеряно: коммиты уйдут после следующего прогона; проверить `GITHUB_TOKEN` и сеть |
| `git.alerts: secret_refused` | в памяти агента найден секрет | `/stats` называет файл, строку и паттерн (без значения); правка — на GitHub, коммит пройдёт после очистки |
| `schedule.problems` не пуст | сломан `schedule.json` | агенту придёт замечание в следующей задаче; или поправьте на GitHub |
| 202 есть, ответа нет | прогон упал | `data/runs/<exec>/stderr.log`, `/stats.errors` |

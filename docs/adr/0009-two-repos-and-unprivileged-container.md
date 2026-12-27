# 0009. Два репозитория — публичный код, закрытые агенты; контейнер без привилегий

Дата: 2026-12-26. Статус: принято (заменяет решение M0 «код и агенты в одном репозитории»; контейнер —
по образцу pavuuk, ADR 0005 там, проверено на Pop!_OS + Docker 29 и повторно на этой машине).

## Контекст

Навес deploy'ится образом рядом со Skynet: образ должен быть доступен на проде без танцев с авторизацией —
то есть публичным. Содержимое агентов (`AGENTS.md`, память, расписания) — внутреннее: переписка, решения,
люди; оно должно лежать только в закрытом GitHub. В одном репозитории эти два требования не сходятся:
публичный репозиторий означал бы публичную память агентов, а образ из закрытого — закрытый образ.

## Решение

**Два репозитория.** `attid/skynet_agents` — публичный: код навеса, `docs/`, `tests/`, `Dockerfile`, CI; в его
`agents/` — только `README.md` и `_template/`. `attid/skynet_agents_agents` — закрытый: `agents/<agent_id>/`
каждого агента; пишут в него владелец (на GitHub) и сам агент через синхронизацию M4 (ADR 0008), которая
работает в любом дереве, где лежит `AGENTS_DIR`. Реальных агентов в публичный репозиторий не коммитить.

**Контейнер без привилегий.** Образ `python:3.14-slim-bookworm` + bubblewrap + git + Node 24 + pi — всё под
`/usr/local`, то есть под `/usr`, который и так монтируется в пес read-only (никаких дополнительных bind'ов
для runtime). Сервис работает как uid 1000, без `privileged` и без `cap_add`; только
`security_opt: seccomp=unconfined, apparmor=unconfined, systempaths=unconfined` — минимальный набор, при
котором bubblewrap создаёт user/mount/pid/net-неймспейсы в контейнере (default seccomp → «No permissions
to create new namespace»; `+seccomp=unconfined` → «Failed to make / slave» (AppArmor); `+apparmor=unconfined`
→ «Can't mount proc» (маскированный `/proc`)). Контур `cpus: 2`, `mem_limit: 4g`. Условие хоста: unprivileged
user namespaces разрешены (Debian — по умолчанию; Ubuntu ≥ 23.10 — `kernel.apparmor_restrict_unprivileged_userns=0`
либо unconfined-профиль). Проверка при развёртывании — `docker compose run --rm skynet_agents bwrap-ok`
(`python -m skynet_agents bwrap-ok`: пес с теми же монтированиями, что у прогона, внутри — python, node, pi).

**Развёртывание.** На хосте — закрытый клон `agents/` (примонтирован как `/agents`), `data/`, `.env`. Код
деплоится образом (`ghcr.io/attid/skynet_agents`, собирается и публикуется CI при изменении системных файлов),
агенты — git'ом (`pull` до прогона, `commit + push` после, ADR 0008). CI: тесты на каждом push, образ —
когда изменились `skynet_agents/`, `scripts/`, `pyproject.toml`, `uv.lock`, `Dockerfile`, `.dockerignore`,
`docker-compose.yml`, `.github/workflows/`.

## Последствия

- Участник чата запускает агента локально (`scripts/run_local.py`) по приглашению в закрытый репозиторий;
  публичный репозиторий даёт ему код и инструкции.
- Смена харнесса (ADR 0001) или версии pi — новый образ; правка памяти или расписания — без пересборки.
- Хост без userns не запустит пес: тогда навес стартует, но каждый прогон отвечает `error_reply`
  (fail-closed, ADR 0005) — `bwrap-ok` показывает это до первого сообщения.
- Видимость пакета `ghcr.io/attid/skynet_agents` выставляется публичной один раз в настройках пакета.

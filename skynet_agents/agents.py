"""Agent registry: one directory per agent under agents/, with a config.json (see agents/README.md).
Directories starting with "_" and ones without config.json are ignored."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import DEFAULT_ERROR_REPLY

log = logging.getLogger("skynet_agents.agents")


class AgentConfigError(Exception):
    pass


@dataclass(frozen=True)
class AgentConfig:
    agent_id: str  # = directory name = `agent` in the Skynet API = `owner` in Skynet's agent record
    display_name: str  # how people call the agent in the chat
    timezone: str  # IANA zone: default for schedule.json and for time in the agent's AGENTS.md
    error_reply: str  # published by the навес when the run fails
    directory: Path
    raw: dict[str, Any]
    memory_max_lines: int = 150  # MEMORY.md longer than this is flagged (spec §4.10)

    @classmethod
    def load(
        cls, directory: Path, *, default_error_reply: str, default_memory_max_lines: int = 150
    ) -> AgentConfig:
        path = directory / "config.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise AgentConfigError(f"{path}: {e}") from e
        if not isinstance(data, dict):
            raise AgentConfigError(f"{path}: not a JSON object")
        agent_id = str(data.get("agent_id") or directory.name)
        if agent_id != directory.name:
            raise AgentConfigError(f"{path}: agent_id {agent_id!r} differs from directory name")
        lines = data.get("memory_max_lines")
        return cls(
            agent_id=agent_id,
            display_name=str(data.get("display_name") or agent_id),
            timezone=str(data.get("timezone") or "UTC"),
            error_reply=str(data.get("error_reply") or default_error_reply),
            directory=directory,
            raw=data,
            memory_max_lines=(
                int(lines) if isinstance(lines, int) and not isinstance(lines, bool) else None
            )
            or default_memory_max_lines,
        )


class AgentRegistry:
    def __init__(
        self,
        agents_dir: Path,
        *,
        default_error_reply: str = DEFAULT_ERROR_REPLY,
        default_memory_max_lines: int = 150,
    ) -> None:
        self.agents_dir = agents_dir
        self._default_error_reply = default_error_reply
        self._default_memory_max_lines = default_memory_max_lines
        self._agents: dict[str, AgentConfig] = {}

    def _load(self) -> tuple[dict[str, AgentConfig], dict[str, str]]:
        agents: dict[str, AgentConfig] = {}
        errors: dict[str, str] = {}
        if self.agents_dir.is_dir():
            for d in sorted(self.agents_dir.iterdir()):
                if not d.is_dir() or d.name.startswith("_"):
                    continue
                if not (d / "config.json").is_file():
                    continue
                try:
                    cfg = AgentConfig.load(
                        d,
                        default_error_reply=self._default_error_reply,
                        default_memory_max_lines=self._default_memory_max_lines,
                    )
                except AgentConfigError as e:
                    errors[d.name] = str(e)[:200]
                    continue
                agents[cfg.agent_id] = cfg
        return agents, errors

    def load(self) -> dict[str, AgentConfig]:
        """Startup: a broken config.json is fatal."""
        agents, errors = self._load()
        if errors:
            raise AgentConfigError("; ".join(errors.values()))
        self._agents = agents
        return agents

    def refresh(self) -> dict[str, AgentConfig]:
        """Before each run: the agent may have edited its config.json in the sandbox (and that
        edit goes to GitHub). A broken file keeps the previous good config and is reported."""
        agents, errors = self._load()
        for agent_id, err in errors.items():
            log.warning("agents/%s/config.json: %s (keeping the previous config)", agent_id, err)
            if agent_id in self._agents:
                agents[agent_id] = self._agents[agent_id]
        self._agents = agents
        return agents

    def get(self, agent_id: str) -> AgentConfig | None:
        return self._agents.get(agent_id)

    def all(self) -> list[AgentConfig]:
        return list(self._agents.values())

    def __len__(self) -> int:
        return len(self._agents)

"""Agent registry: one directory per agent under agents/, with a config.json (see agents/README.md).
Directories starting with "_" and ones without config.json are ignored."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import DEFAULT_ERROR_REPLY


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

    @classmethod
    def load(cls, directory: Path, *, default_error_reply: str) -> AgentConfig:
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
        return cls(
            agent_id=agent_id,
            display_name=str(data.get("display_name") or agent_id),
            timezone=str(data.get("timezone") or "UTC"),
            error_reply=str(data.get("error_reply") or default_error_reply),
            directory=directory,
            raw=data,
        )


class AgentRegistry:
    def __init__(self, agents_dir: Path, *, default_error_reply: str = DEFAULT_ERROR_REPLY) -> None:
        self.agents_dir = agents_dir
        self._default_error_reply = default_error_reply
        self._agents: dict[str, AgentConfig] = {}

    def load(self) -> dict[str, AgentConfig]:
        agents: dict[str, AgentConfig] = {}
        if self.agents_dir.is_dir():
            for d in sorted(self.agents_dir.iterdir()):
                if not d.is_dir() or d.name.startswith("_"):
                    continue
                if not (d / "config.json").is_file():
                    continue
                cfg = AgentConfig.load(d, default_error_reply=self._default_error_reply)
                agents[cfg.agent_id] = cfg
        self._agents = agents
        return agents

    def get(self, agent_id: str) -> AgentConfig | None:
        return self._agents.get(agent_id)

    def all(self) -> list[AgentConfig]:
        return list(self._agents.values())

    def __len__(self) -> int:
        return len(self._agents)

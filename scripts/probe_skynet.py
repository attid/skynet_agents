"""Live probe of the Skynet agents API (the owner's test chat only): GET /agent/v1/chats for
an agent and, with --chat-id, one plain publication. Reads .env; never prints the token.
Owner's command only."""

from __future__ import annotations

import argparse
import asyncio
import uuid

import httpx

from skynet_agents.config import Settings
from skynet_agents.skynet import SkynetClient, SkynetError


async def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("agent", help="agent_id as Skynet knows it")
    p.add_argument(
        "--chat-id", type=int, help="publish one test message here (nothing is sent without it)"
    )
    p.add_argument("--text", default="Проба skynet_agents: API доступен.")
    a = p.parse_args(argv)
    settings = Settings.from_env()
    async with httpx.AsyncClient(timeout=settings.skynet_timeout) as http:
        client = SkynetClient(settings.skynet_api_url, settings.agents_auth_token, http, retries=0)
        try:
            print("chats:", await client.chats(a.agent))
        except SkynetError as e:
            print("chats failed:", e)
            return 2
        if a.chat_id is None:
            return 0
        try:
            res = await client.publish_text(
                agent=a.agent, message_id=str(uuid.uuid4()), chat_id=a.chat_id, text=a.text
            )
        except SkynetError as e:
            print("publish failed:", e)
            return 3
        print("publish:", res.status, "telegram message_id", res.telegram_message_id)
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

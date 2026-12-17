import asyncio
import json
from pathlib import Path

from redbot.core.errors import CogLoadError

from .mentionprefix import MentionPrefix

with open(Path(__file__).parent / "info.json") as fp:
    data = json.load(fp)
    __red_end_user_data_statement__ = data["end_user_data_statement"]
    required_intents = data["required_privileged_intents"]


async def setup(bot):
    for intent, reason in required_intents.items():
        if not getattr(bot.intents, intent):
            raise CogLoadError(reason)
    cog = MentionPrefix(bot)
    await bot.add_cog(cog)
    asyncio.create_task(cog.initialize())

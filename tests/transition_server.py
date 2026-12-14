"""Isolated HTTP + real Telegram dispatcher process. Private stdin controls, no test routes."""

import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.types import Update
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from support import TEST_TOKEN  # noqa: E402
from test_web import NOW  # noqa: E402

from scentory.__main__ import create_dispatcher  # noqa: E402
from scentory.config import Settings  # noqa: E402
from scentory.database.repository import Repository  # noqa: E402
from scentory.web import create_web_app  # noqa: E402


async def main():
    path = Path(sys.argv[1])
    settings = Settings(TEST_TOKEN, frozenset({202}), path)
    repository = Repository(path, settings.admin_ids)
    current = datetime.now(UTC)
    with (patch("scentory.web.utc_now", return_value=NOW),
          patch("scentory.database.payments.utc_now", side_effect=lambda: current),
          patch("scentory.database.cancellations.utc_now", side_effect=lambda: current)):
        runner = web.AppRunner(create_web_app(settings, repository), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        bot = Bot(TEST_TOKEN, session=AsyncMock())
        dispatcher = create_dispatcher(settings, repository)
        print(json.dumps({"url": f"http://127.0.0.1:{runner.addresses[0][1]}",
                          "pid": os.getpid()}), flush=True)
        try:
            while line := await asyncio.to_thread(sys.stdin.readline):
                command = json.loads(line)
                if "clock" in command:
                    current = datetime.fromisoformat(command["clock"])
                else:
                    await dispatcher.feed_update(bot, Update.model_validate(command["update"]))
                print(json.dumps({"ok": True}), flush=True)
        finally:
            await runner.cleanup()
            await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

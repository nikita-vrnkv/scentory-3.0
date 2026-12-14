"""Child HTTP server for isolated checkout races; no bot, .env or test routes."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from support import TEST_TOKEN  # noqa: E402
from test_web import NOW  # noqa: E402

from scentory.config import Settings  # noqa: E402
from scentory.database.repository import Repository  # noqa: E402
from scentory.web import create_web_app  # noqa: E402


async def main():
    path = Path(sys.argv[1])
    settings = Settings(TEST_TOKEN, frozenset({202}), path)
    with patch("scentory.web.utc_now", return_value=NOW):
        runner = web.AppRunner(create_web_app(settings, Repository(path, settings.admin_ids)),
                               access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        print(f"http://127.0.0.1:{runner.addresses[0][1]}", flush=True)
        try:
            await asyncio.to_thread(sys.stdin.readline)
        finally:
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())

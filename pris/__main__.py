import asyncio
import logging
import signal

import uvicorn

from pris.app import voice_app, web_app
from pris.config import load_config
from pris.scheduler import scheduler_loop
from pris.telegram_bot import build_telegram_bot, setup_bot_commands

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("pris")


async def main() -> None:
    cfg = load_config()
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    web_server = uvicorn.Server(
        uvicorn.Config(web_app, host=cfg.dashboard_host, port=cfg.dashboard_port, log_level="info")
    )
    voice_server = uvicorn.Server(
        uvicorn.Config(voice_app, host=cfg.nabu_host, port=cfg.nabu_port, log_level="info")
    )
    # Disable uvicorn's own signal handlers so our single stop_event coordinates shutdown cleanly
    web_server.install_signal_handlers = lambda: None
    voice_server.install_signal_handlers = lambda: None

    bot, dp = build_telegram_bot(cfg)
    await setup_bot_commands(bot)

    async def _watch_stop() -> None:
        await stop_event.wait()
        log.info("Shutting down pris...")
        web_server.should_exit = True
        voice_server.should_exit = True
        await dp.stop_polling()

    tasks = [
        asyncio.create_task(web_server.serve(), name="web"),
        asyncio.create_task(voice_server.serve(), name="voice"),
        asyncio.create_task(dp.start_polling(bot, handle_signals=False), name="telegram"),
        asyncio.create_task(scheduler_loop(bot, stop_event), name="scheduler"),
        asyncio.create_task(_watch_stop(), name="shutdown"),
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

import asyncio
import logging
import signal

import uvicorn

from pris.app import _late_answers, voice_app, web_app
from pris.config import load_config
from pris.runtime import RUNS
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
        # Running turns are interrupted so each ends with a result, which the Telegram handlers, voice
        # requests and cron jobs waiting on it deliver while polling and the servers drain.
        stops = [run.turn.stop() for run in RUNS.values()]
        # stop_polling raises once polling has ended, which is the case when the Telegram component is
        # the one that died.
        if not telegram_task.done():
            stops.append(dp.stop_polling())
        await asyncio.gather(*stops)
        # Nothing else waits for a web turn without a tab or for a late voice answer. Their exceptions
        # are already logged by their own done callbacks. Handlers and requests that were already
        # accepted can still start a turn, hence the loop over the live registry.
        while RUNS:
            runs = list(RUNS.values())
            await asyncio.gather(*(run.turn.stop() for run in runs))
            await asyncio.gather(*(run.task for run in runs), return_exceptions=True)
        await asyncio.gather(*_late_answers, return_exceptions=True)

    # Handlers get 25 s to send their reply, under the unit's TimeoutStopSec=30. The session stays open
    # for cron deliveries and is closed below.
    telegram_task = asyncio.create_task(
        dp.start_polling(bot, handle_signals=False, close_bot_session=False, tasks_shutdown_timeout=25),
        name="telegram",
    )
    tasks = [
        asyncio.create_task(web_server.serve(), name="web"),
        asyncio.create_task(voice_server.serve(), name="voice"),
        telegram_task,
        asyncio.create_task(scheduler_loop(bot, stop_event), name="scheduler"),
        asyncio.create_task(_watch_stop(), name="shutdown"),
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        # A component that died shuts the others down in order instead of having their turns cancelled.
        stop_event.set()
        await asyncio.wait(tasks)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

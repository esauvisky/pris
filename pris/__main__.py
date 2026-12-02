import asyncio
import contextlib
import logging
import signal

import uvicorn
from aiogram.exceptions import TelegramNetworkError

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

    # After 5 s uvicorn cancels the requests still open (a tab following a turn, a waiting voice request)
    # instead of holding the exit until systemd kills the process.
    web_server = uvicorn.Server(
        uvicorn.Config(
            web_app, host=cfg.dashboard_host, port=cfg.dashboard_port, log_level="info", timeout_graceful_shutdown=5
        )
    )
    voice_server = uvicorn.Server(
        uvicorn.Config(voice_app, host=cfg.nabu_host, port=cfg.nabu_port, log_level="info", timeout_graceful_shutdown=5)
    )
    # serve() installs uvicorn's own SIGINT/SIGTERM handlers through capture_signals(). They are switched
    # off so the single stop_event coordinates shutdown.
    web_server.capture_signals = contextlib.nullcontext
    voice_server.capture_signals = contextlib.nullcontext

    bot, dp = build_telegram_bot(cfg)

    # Telegram being unreachable when the process starts must not keep the web chat and the voice endpoint
    # down, so its first calls are retried in a task of their own instead of being awaited here.
    async def _setup_telegram() -> None:
        while True:
            try:
                await setup_bot_commands(bot)
                # start_polling asks for this once, outside its own retry loop. The bot caches the answer.
                await bot.me()
                return
            except TelegramNetworkError as e:
                log.error("Telegram unreachable, trying again in 5 s: %s", e)
                await asyncio.sleep(5)

    polling = False

    @dp.startup()
    async def _on_polling_startup() -> None:
        nonlocal polling
        polling = True

    @dp.shutdown()
    async def _on_polling_shutdown() -> None:
        nonlocal polling
        polling = False

    async def _telegram() -> None:
        try:
            await asyncio.wait({telegram_setup})
            # Cancelled by _watch_stop: the process is stopping and Telegram never answered.
            if telegram_setup.cancelled():
                return
            telegram_setup.result()
            if stop_event.is_set():
                return
            # Handlers get 25 s to send their reply, under the unit's TimeoutStopSec=30. The session stays open
            # for cron deliveries and is closed below.
            await dp.start_polling(bot, handle_signals=False, close_bot_session=False, tasks_shutdown_timeout=25)
        except asyncio.CancelledError:
            # _watch_stop cancels this task only when shutdown arrives before dp.startup runs.
            if not stop_event.is_set():
                raise

    async def _watch_stop() -> None:
        await stop_event.wait()
        log.info("Shutting down pris...")
        web_server.should_exit = True
        voice_server.should_exit = True
        # stop_polling raises unless polling is running. Before dp.startup runs, cancelling telegram_setup and
        # telegram_task prevents polling from starting; once polling is running, stop_polling is started
        # concurrently with the RUNS drain loop so a handler that was mid-download/transcription when stop_event
        # fired and spawns a turn afterwards is still interrupted instead of stalling until tasks_shutdown_timeout.
        stop_polling_task: asyncio.Task | None = None
        if not polling:
            telegram_setup.cancel()
            telegram_task.cancel()
        elif not telegram_task.done():
            stop_polling_task = asyncio.create_task(dp.stop_polling(), name="stop-polling")
        # Interrupt running turns and keep interrupting any new turn started by an in-flight handler or request
        # until polling has drained and no turns remain.
        while True:
            if RUNS:
                runs = list(RUNS.values())
                await asyncio.gather(*(run.turn.stop() for run in runs))
                wait_tasks = [run.task for run in runs]
                if stop_polling_task is not None and not stop_polling_task.done():
                    wait_tasks.append(stop_polling_task)
                await asyncio.wait(wait_tasks, return_when=asyncio.FIRST_COMPLETED)
            elif stop_polling_task is not None and not stop_polling_task.done():
                # No turns right now, but an in-flight handler may still be downloading media before starting one.
                await asyncio.wait({stop_polling_task}, timeout=0.1)
            else:
                break
        if stop_polling_task is not None:
            await stop_polling_task
        await asyncio.gather(*_late_answers, return_exceptions=True)

    telegram_setup = asyncio.create_task(_setup_telegram(), name="telegram-setup")
    telegram_task = asyncio.create_task(_telegram(), name="telegram")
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

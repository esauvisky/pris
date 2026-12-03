import asyncio
import contextlib
import logging
import os
import signal
import sys
from pathlib import Path

log = logging.getLogger("pris")


async def main() -> None:
    import uvicorn

    from pris.core import status
    from pris.core.config import load_config
    from pris.core.runtime import RUNS

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    status.install_log_buffer()
    cfg = load_config()
    if cfg.cron_enabled and cfg.telegram is None:
        raise RuntimeError("cron is enabled but telegram is not configured")
    if cfg.web is None and cfg.voice is None and cfg.telegram is None:
        raise RuntimeError("no channels configured: enable at least one of web, voice, or telegram")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    servers: list[uvicorn.Server] = []
    tasks: list[asyncio.Task] = []

    # Optional channels: each server/bot is imported and started only when its section is present in config.json.
    if cfg.web is not None:
        from pris.channels.web.app import web_app

        # After 5 s uvicorn cancels the requests still open (a tab following a turn) instead of holding
        # the exit until systemd kills the process.
        web_server = uvicorn.Server(
            uvicorn.Config(
                web_app, host=cfg.web.host, port=cfg.web.port, log_level="info", timeout_graceful_shutdown=5
            )
        )
        # serve() installs uvicorn's own SIGINT/SIGTERM handlers through capture_signals(). They are switched
        # off so the single stop_event coordinates shutdown.
        web_server.capture_signals = contextlib.nullcontext
        servers.append(web_server)
        status.set_channel_state("web", "starting")
        tasks.append(asyncio.create_task(web_server.serve(), name="web"))

    bot = None
    dp = None
    polling = False
    telegram_setup: asyncio.Task | None = None
    telegram_task: asyncio.Task | None = None

    if cfg.telegram is not None:
        from aiogram.exceptions import TelegramNetworkError

        from pris.channels.telegram.bot import build_telegram_bot, setup_bot_commands

        bot, dp = build_telegram_bot(cfg)
        status.set_channel_state("telegram", "starting")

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
                    status.set_channel_state("telegram", "degraded", str(e))
                    log.error("Telegram unreachable, trying again in 5 s: %s", e)
                    await asyncio.sleep(5)

        @dp.startup()
        async def _on_polling_startup() -> None:
            nonlocal polling
            polling = True
            status.set_channel_state("telegram", "up")

        @dp.shutdown()
        async def _on_polling_shutdown() -> None:
            nonlocal polling
            polling = False
            status.set_channel_state("telegram", "down")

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
            finally:
                status.set_channel_state("telegram", "down")

        telegram_setup = asyncio.create_task(_setup_telegram(), name="telegram-setup")
        telegram_task = asyncio.create_task(_telegram(), name="telegram")
        tasks.append(telegram_task)

        if cfg.cron_enabled:
            from pris.channels.cron import scheduler_loop

            status.set_channel_state("cron", "starting")
            tasks.append(asyncio.create_task(scheduler_loop(bot, stop_event), name="scheduler"))

    late_answers: set[asyncio.Task] | None = None
    if cfg.voice is not None:
        from pris.channels import voice

        # Voice turns send brain diff notices to the admin's Telegram DM when Telegram is enabled.
        if bot is not None:
            voice.set_bot(bot)
        late_answers = voice._late_answers
        voice_server = uvicorn.Server(
            uvicorn.Config(
                voice.voice_app, host=cfg.voice.host, port=cfg.voice.port, log_level="info", timeout_graceful_shutdown=5
            )
        )
        voice_server.capture_signals = contextlib.nullcontext
        servers.append(voice_server)
        status.set_channel_state("voice", "starting")
        tasks.append(asyncio.create_task(voice_server.serve(), name="voice"))

    async def _watch_stop() -> None:
        await stop_event.wait()
        log.info("Shutting down pris...")
        for server in servers:
            server.should_exit = True

        # stop_polling raises unless polling is running. Before dp.startup runs, cancelling telegram_setup and
        # telegram_task prevents polling from starting; once polling is running, stop_polling is started
        # concurrently with the RUNS drain loop so a handler that was mid-download/transcription when stop_event
        # fired and spawns a turn afterwards is still interrupted instead of stalling until tasks_shutdown_timeout.
        stop_polling_task: asyncio.Task | None = None
        if telegram_task is not None:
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
        if late_answers is not None:
            await asyncio.gather(*late_answers, return_exceptions=True)

    tasks.append(asyncio.create_task(_watch_stop(), name="shutdown"))
    try:
        await asyncio.gather(*tasks)
    finally:
        # A component that died shuts the others down in order instead of having their turns cancelled.
        stop_event.set()
        await asyncio.wait(tasks)
        if bot is not None:
            await bot.session.close()


if __name__ == "__main__":
    argv = sys.argv[1:]
    if not argv:
        asyncio.run(main())
    elif len(argv) == 2 and argv[0] == "init":
        from pris.init import init_root

        try:
            init_root(Path(argv[1]))
        except FileExistsError as e:
            print(f"error: {e}", file=sys.stderr)
            sys.exit(1)
    elif len(argv) == 2 and argv[0] == "passwd":
        if "PRIS_ROOT" not in os.environ:
            print("error: PRIS_ROOT is not set", file=sys.stderr)
            sys.exit(1)
        from pris.passwd import set_password

        try:
            set_password(argv[1])
        except (KeyError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        print("usage: python -m pris [init <root> | passwd <user>]", file=sys.stderr)
        sys.exit(2)

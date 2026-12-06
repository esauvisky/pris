import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from pathlib import Path

log = logging.getLogger("pris")


async def main() -> None:
    import uvicorn

    from pris.channels.cron import reflection_loop
    from pris.core import brain, db, restart, status
    from pris.core.config import CHANNEL_AGENT, load_config
    from pris.core.runtime import RUNS, STOP_SOFT_TIMEOUT, Run, close_warm_clients, collect_turn_output, start_or_steer

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    status.install_log_buffer()
    cfg = load_config()
    if cfg.cron_enabled and cfg.telegram is None:
        raise RuntimeError("cron is enabled but telegram is not configured")
    if cfg.web is None and cfg.voice is None and cfg.telegram is None:
        raise RuntimeError("no channels configured: enable at least one of web, voice, or telegram")

    db.clear_active_turns()
    restart.record_running_commit()
    brain.sync_shipped_skills()
    pending_continuation = restart.consume_request()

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

    webhook_tasks: set[asyncio.Task] | None = None
    if cfg.webhook is not None:
        from pris.channels import webhook

        # Webhook turns send brain diff notices and optional replies to the admin's Telegram DM.
        if bot is not None:
            webhook.set_bot(bot)
        webhook_tasks = webhook._tasks
        webhook_server = uvicorn.Server(
            uvicorn.Config(
                webhook.webhook_app, host=cfg.webhook.host, port=cfg.webhook.port, log_level="info", timeout_graceful_shutdown=5
            )
        )
        webhook_server.capture_signals = contextlib.nullcontext
        servers.append(webhook_server)
        status.set_channel_state("webhook", "starting")
        tasks.append(asyncio.create_task(webhook_server.serve(), name="webhook"))

    if cfg.reflection is not None and cfg.reflection.enabled:
        status.set_channel_state("reflect", "starting")
    tasks.append(asyncio.create_task(reflection_loop(bot, stop_event), name="reflection"))

    async def _watch_restart() -> None:
        while not stop_event.is_set():
            req = restart.load_request()
            if req is not None and req.status == "pending" and not RUNS:
                # Pause briefly so channel deliveries for the just-finished turn flush before stop.
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=1.0)
                    return
                except TimeoutError:
                    pass
                if stop_event.is_set() or RUNS:
                    continue
                req = restart.load_request()
                if req is None or req.status != "pending":
                    continue
                prev_commit = restart.running_commit()
                try:
                    restart.mark_restarting(previous_commit=prev_commit)
                    unit_name = restart.launch_helper(previous_commit=prev_commit)
                except Exception:
                    log.exception("Failed to launch restart helper")
                    restart.consume_request()
                    continue
                log.info("Restart helper launched (%s); waiting for service stop", unit_name)
                await stop_event.wait()
                return
            stop_wait = asyncio.create_task(stop_event.wait())
            change_wait = asyncio.create_task(restart.wait_changed(timeout=1.0))
            try:
                _, pending = await asyncio.wait(
                    {stop_wait, change_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            except BaseException:
                stop_wait.cancel()
                change_wait.cancel()
                raise

    tasks.append(asyncio.create_task(_watch_restart(), name="restart"))

    async def _run_continuation(req: restart.RestartRequest) -> None:
        try:
            if stop_event.is_set():
                return
            conv = db.get_conversation(req.conversation_id)
            if conv is None:
                log.error("Post-restart continuation skipped: conversation %s not found", req.conversation_id)
                return
            source = req.source
            if source == "web":
                cur_cfg = load_config()
                if cur_cfg.web is None:
                    log.error("Post-restart continuation skipped: web channel is disabled")
                    return
                while not stop_event.is_set():
                    if status.get_channel_states(load_config())["web"]["state"] == "up":
                        break
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=0.1)
                        return
                    except TimeoutError:
                        pass
                if stop_event.is_set():
                    return
                cur_cfg = load_config()
                if cur_cfg.web is None:
                    log.error("Post-restart continuation skipped: web channel is disabled")
                    return
                user = cur_cfg.user_by_name(conv["user_id"])
                if user is None:
                    log.error("Post-restart continuation skipped: user %r not found", conv["user_id"])
                    return
                st = db.get_chat_state("web")
                started = await start_or_steer(
                    cur_cfg,
                    req.conversation_id,
                    source="web",
                    user_name=user.name,
                    full_access=user.full_access,
                    prompt=req.continue_prompt,
                    images=[],
                    user_event={
                        "type": "user",
                        "text": req.continue_prompt,
                        "images": [],
                        "files": [],
                        "at": time.time(),
                    },
                    model=None if st is None else st["model"],
                    effort=None if st is None else st["effort"],
                )
                out = await collect_turn_output(started)
                if out.error is not None:
                    log.error("Post-restart web continuation failed in %s: %s", req.conversation_id, out.error)
                return
            if source == "telegram":
                if bot is None or telegram_setup is None:
                    log.error("Post-restart continuation skipped: telegram channel is disabled")
                    return
                await asyncio.wait({telegram_setup})
                if telegram_setup.cancelled() or stop_event.is_set():
                    return
                exc = telegram_setup.exception()
                if exc is not None:
                    log.error("Post-restart telegram continuation skipped: setup failed", exc_info=exc)
                    return
                cur_cfg = load_config()
                if cur_cfg.telegram is None:
                    log.error("Post-restart continuation skipped: telegram channel is disabled")
                    return
                if req.telegram_chat_key is None:
                    log.error("Post-restart continuation skipped: missing telegram_chat_key for %s", req.conversation_id)
                    return
                user = cur_cfg.user_by_name(conv["user_id"])
                if user is None:
                    log.error("Post-restart continuation skipped: user %r not found", conv["user_id"])
                    return
                from pris.channels.telegram.bot import run_continuation

                await run_continuation(
                    bot,
                    cur_cfg,
                    req.telegram_chat_key,
                    req.conversation_id,
                    user,
                    req.continue_prompt,
                )
                return
            cur_cfg = load_config()
            if source not in CHANNEL_AGENT:
                log.error("Post-restart continuation skipped: unknown source %r", source)
                return
            started = await start_or_steer(
                cur_cfg,
                req.conversation_id,
                source=source,
                user_name=conv["user_id"],
                full_access=True,
                prompt=req.continue_prompt,
                images=[],
                user_event={
                    "type": "user",
                    "text": req.continue_prompt,
                    "images": [],
                    "files": [],
                    "at": time.time(),
                },
                model=None,
                effort=None,
            )
            out = await collect_turn_output(started)
            if out.error is not None:
                log.error("Post-restart %s continuation failed in %s: %s", source, req.conversation_id, out.error)
            if bot is not None and cur_cfg.telegram is not None and (out.error is not None or out.text.strip() or out.brain):
                from pris.channels.telegram.format import send_answer, send_brain_notice

                admin_id = cur_cfg.admin_telegram_id()
                if out.error is not None:
                    await bot.send_message(
                        chat_id=admin_id,
                        text=f"continuation ({source}) failed: {out.error}"[:4000],
                    )
                elif out.text.strip():
                    await send_answer(bot, admin_id, None, out.text)
                for ev in out.brain:
                    await send_brain_notice(bot, admin_id, None, ev)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Post-restart continuation failed for %s", req.conversation_id)

    if (
        pending_continuation is not None
        and pending_continuation.continue_prompt is not None
        and pending_continuation.conversation_id is not None
    ):
        tasks.append(asyncio.create_task(_run_continuation(pending_continuation), name="continuation"))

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
        stop_deadlines: dict[Run, float] = {}
        while True:
            if RUNS:
                now = time.monotonic()
                runs_items = list(RUNS.items())
                to_soft_stop: list[tuple[str, Run]] = []
                for conv_id, run in runs_items:
                    if db.cancel_pending_questions_for_conversation(conv_id):
                        run.notify()
                    if run not in stop_deadlines:
                        stop_deadlines[run] = now + STOP_SOFT_TIMEOUT
                        to_soft_stop.append((conv_id, run))
                    elif now >= stop_deadlines[run] and not run.cancel_sent:
                        log.warning(
                            "Turn %s did not finish within %.1fs during shutdown; cancelling task",
                            conv_id,
                            STOP_SOFT_TIMEOUT,
                        )
                        run.cancel()
                if to_soft_stop:
                    results = await asyncio.gather(
                        *(asyncio.wait_for(run.turn.stop(), timeout=1.0) for _, run in to_soft_stop),
                        return_exceptions=True,
                    )
                    for (conv_id, run), res in zip(to_soft_stop, results):
                        if isinstance(res, Exception):
                            log.warning(
                                "Turn %s soft stop failed during shutdown (%s: %s); cancelling task",
                                conv_id,
                                type(res).__name__,
                                res,
                            )
                            run.cancel()
                        elif isinstance(res, BaseException):
                            raise res
                wait_tasks = [run.task for _, run in runs_items]
                if stop_polling_task is not None and not stop_polling_task.done():
                    wait_tasks.append(stop_polling_task)
                remaining = [
                    max(0.0, stop_deadlines[run] - time.monotonic())
                    for _, run in runs_items
                    if not run.cancel_sent
                ]
                wait_timeout = min(remaining) if remaining else 2.0
                await asyncio.wait(wait_tasks, timeout=wait_timeout, return_when=asyncio.FIRST_COMPLETED)
            elif stop_polling_task is not None and not stop_polling_task.done():
                # No turns right now, but an in-flight handler may still be downloading media before starting one.
                await asyncio.wait({stop_polling_task}, timeout=0.1)
            else:
                break
        if stop_polling_task is not None:
            await stop_polling_task
        if late_answers is not None:
            await asyncio.gather(*late_answers, return_exceptions=True)
        if webhook_tasks is not None:
            # Failures of these tasks are already logged by webhook._log_failure; this only waits for them to end.
            await asyncio.gather(*webhook_tasks, return_exceptions=True)

    tasks.append(asyncio.create_task(_watch_stop(), name="shutdown"))
    try:
        await asyncio.gather(*tasks)
    finally:
        # A component that died shuts the others down in order instead of having their turns cancelled.
        stop_event.set()
        await asyncio.wait(tasks)
        await close_warm_clients()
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
    elif len(argv) in (3, 4) and argv[0] == "useradd":
        if "PRIS_ROOT" not in os.environ:
            print("error: PRIS_ROOT is not set", file=sys.stderr)
            sys.exit(1)
        from pris.passwd import add_user

        try:
            # The Telegram id is an optional fourth argument.
            add_user(argv[1], argv[2], argv[3] if len(argv) == 4 else None)
        except (ValueError, FileExistsError) as e:
            print(f"error: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        print(
            "usage: python -m pris [init <root> | useradd <name> <admin|trusted|guest> [telegram_id] | passwd <user>]",
            file=sys.stderr,
        )
        sys.exit(2)

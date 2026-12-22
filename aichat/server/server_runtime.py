"""Wire the web application to its MCP listener and server lifecycle."""

import asyncio
from contextlib import suppress
import logging
import threading
import time

from aichat.common.config_loader import configured_port
from aichat.server.readiness import McpReadiness

MAINTENANCE_RETRY_INTERVAL = 60.0


def start_background_runners(*, check_room, dispatch_schedules, maintain_data, maintenance_interval,
                             maintenance_failed, logger):
    """Run room checks and schedule dispatch on separate daemon threads.

    The room thread stops when check_room returns False. Schedule dispatch
    remains active until process exit.
    """

    def run_room_checks():
        retry_interval = min(maintenance_interval, MAINTENANCE_RETRY_INTERVAL)
        initial_delay = retry_interval if maintenance_failed.is_set() else maintenance_interval
        next_maintenance = time.monotonic() + initial_delay
        while True:
            time.sleep(3)
            if time.monotonic() >= next_maintenance:
                delay = maintenance_interval
                try:
                    maintain_data()
                except Exception as error:  # noqa: BLE001 - maintenance must not stop room checks
                    maintenance_failed.set()
                    delay = retry_interval
                    logger.error("Background data maintenance failed (%s); retry in %g s",
                                 type(error).__name__, delay)
                else:
                    maintenance_failed.clear()
                next_maintenance = time.monotonic() + delay
            if not check_room():
                return

    def run_schedules():
        while True:
            time.sleep(30)
            try:
                dispatch_schedules()
            except Exception:
                logger.exception("schedule runner error")

    threading.Thread(target=run_room_checks, daemon=True).start()
    threading.Thread(target=run_schedules, daemon=True).start()


def start_mcp_listener(app, config, plugins, *, admission=None, listener=None):
    """Start Streamable HTTP with an instance-specific readiness proof."""
    from aichat.server import mcp_bridge

    http_port = configured_port(config, "mcp", "http_port")
    mcp_bridge.mcp_http.settings.port = http_port

    readiness = McpReadiness(http_port)
    app.state.mcp_readiness = readiness
    plugin_tools = plugins.tools if plugins is not None else ()
    options = {"admission": admission} if admission is not None else {}
    if listener is not None:
        options["listener"] = listener
    threading.Thread(
        target=mcp_bridge.run_http_server, args=(plugin_tools, readiness), kwargs=options, daemon=True,
    ).start()
    # Preserve the startup delay before serving web requests. Readiness still
    # verifies that the MCP listener belongs to this instance.
    time.sleep(0.5)
    return http_port


def install_web_startup(app, set_event_loop, session_engine, *, web_started, resolve_restart_waits,
                        on_ready=lambda: None, on_stopped=lambda: None):
    """Give the store its WebSocket loop before resuming active sessions."""
    ready = threading.Event()
    app.state.job_waits_ready = ready
    task = None

    async def finish_ready_startup():
        readiness = app.state.mcp_readiness
        while True:
            if web_started() and await readiness.pending_component() is None:
                await asyncio.to_thread(on_ready)
                try:
                    await asyncio.to_thread(resolve_restart_waits)
                except OSError:
                    logging.getLogger(__name__).exception("Could not resolve Job restart waits at startup")
                else:
                    ready.set()
                    return
            await asyncio.sleep(0.25)

    @app.on_event("startup")
    async def on_startup():
        nonlocal task
        set_event_loop(asyncio.get_running_loop())
        if session_engine:
            session_engine.resume_active_sessions()
        task = asyncio.create_task(finish_ready_startup())

    @app.on_event("shutdown")
    async def stop_startup_check():
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await asyncio.to_thread(on_stopped)


def run_web_server(server, set_shutdown_hook, plugins, *, sockets=None):
    """Route shutdown through the web server and close plugins when it exits."""

    def request_shutdown():
        server.should_exit = True

    set_shutdown_hook(request_shutdown)
    try:
        if sockets is not None:
            server.run(sockets=sockets)
        else:
            server.run()
    finally:
        if plugins is not None:
            plugins.close()

"""Wire the web application to its MCP listeners and server lifecycle."""

import asyncio
import threading
import time

from dchatroom.common.config_loader import configured_port
from dchatroom.server.readiness import McpReadiness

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


def start_mcp_listeners(app, config, plugins):
    """Start both MCP transports with the same instance readiness proof."""
    from dchatroom.server import mcp_bridge

    http_port = configured_port(config, "mcp", "http_port")
    sse_port = configured_port(config, "mcp", "sse_port")
    mcp_bridge.mcp_http.settings.port = http_port
    mcp_bridge.mcp_sse.settings.port = sse_port

    readiness = McpReadiness(http_port, sse_port)
    app.state.mcp_readiness = readiness
    plugin_tools = plugins.tools if plugins is not None else ()
    threading.Thread(
        target=mcp_bridge.run_http_server, args=(plugin_tools, readiness), daemon=True,
    ).start()
    threading.Thread(
        target=mcp_bridge.run_sse_server, args=(plugin_tools, readiness), daemon=True,
    ).start()
    # Preserve the startup delay before serving web requests. Readiness still
    # verifies that each MCP listener belongs to this instance.
    time.sleep(0.5)
    return http_port, sse_port


def install_web_startup(app, set_event_loop, session_engine):
    """Give the store its WebSocket loop before resuming active sessions."""

    @app.on_event("startup")
    async def on_startup():
        set_event_loop(asyncio.get_running_loop())
        if session_engine:
            session_engine.resume_active_sessions()


def run_web_server(server, set_shutdown_hook, plugins):
    """Route shutdown through the web server and close plugins when it exits."""

    def request_shutdown():
        server.should_exit = True

    set_shutdown_hook(request_shutdown)
    try:
        server.run()
    finally:
        if plugins is not None:
            plugins.close()

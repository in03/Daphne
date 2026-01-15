"""
Main entry point for Daphne.

This module ties together:
- The FastMCP server (for AI agent tool access)
- The reminder scheduler (for dispatching due reminders)
- The webhook server (for ElevenLabs conversation callbacks)
"""

import asyncio
import logging
import signal
import sys
from contextlib import asynccontextmanager

from .database import init_db
from .scheduler import start_scheduler, get_scheduler
from .elevenlabs_client import create_elevenlabs_client
from .config import settings

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


async def run_mcp_server(reload: bool = True):
    """
    Run the FastMCP server in HTTP mode for remote access.

    Args:
        reload: Enable auto-reload on file changes (uses uvicorn directly)
    """
    from .server import mcp

    if reload:
        # Use uvicorn directly with reload for development
        import uvicorn
        from uvicorn import Config, Server

        # FastMCP exposes http_app() which returns a FastAPI/Starlette app
        config = Config(
            mcp.http_app(),
            host=settings.mcp_server_host,
            port=settings.mcp_server_port,
            reload=reload,
            log_level="info",
        )
        server = Server(config)
        await server.serve()
    else:
        # Run in streamable-http mode for ElevenLabs to connect remotely
        # ElevenLabs supports: "sse" and "streamable-http"
        await mcp.run_http_async(
            host=settings.mcp_server_host,
            port=settings.mcp_server_port,
            transport="streamable-http",  # ElevenLabs compatible
        )


async def run_scheduler():
    """Run the reminder scheduler."""
    elevenlabs_client = None

    if settings.elevenlabs_api_key:
        try:
            elevenlabs_client = create_elevenlabs_client()
            logger.info("ElevenLabs client initialized for reminder dispatch")
        except Exception as e:
            logger.warning(f"Could not initialize ElevenLabs client: {e}")

    scheduler = await start_scheduler(elevenlabs_client=elevenlabs_client)
    logger.info("Reminder scheduler started")

    # Keep running until shutdown
    try:
        while True:
            await asyncio.sleep(1)
    except asyncio.CancelledError:
        scheduler.stop()
        if elevenlabs_client:
            await elevenlabs_client.close()


async def main(reload: bool = True):
    """
    Main entry point - initializes and runs all components.

    Args:
        reload: Enable auto-reload on file changes (for development, default: True)
    """
    logger.info("Starting Daphne...")

    # Initialize database
    await init_db()
    logger.info("Database initialized")

    # Set up graceful shutdown
    shutdown_event = asyncio.Event()

    def handle_shutdown(sig):
        logger.info(f"Received {sig.name}, shutting down...")
        shutdown_event.set()

    # Register signal handlers (Unix-style, may need adjustment for Windows)
    if sys.platform != "win32":
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda s=sig: handle_shutdown(s))

    # Start scheduler in background
    scheduler_task = asyncio.create_task(run_scheduler())

    # Run MCP server (this blocks)
    try:
        await run_mcp_server()
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received")
    finally:
        # Clean up
        scheduler_task.cancel()
        try:
            await scheduler_task
        except asyncio.CancelledError:
            pass

        logger.info("Daphne shutdown complete")


def cli():
    """CLI entry point."""
    import os
    # Reload enabled by default for development (disable with DAPHNE_NO_RELOAD=1)
    reload = os.getenv("DAPHNE_NO_RELOAD", "").lower() not in ("1", "true", "yes")
    asyncio.run(main(reload=reload))


if __name__ == "__main__":
    cli()


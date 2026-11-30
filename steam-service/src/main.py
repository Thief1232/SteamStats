"""steam-service: the only way the project reaches the Steam Web API and store API.

backend and games-service call it over plain HTTP inside the compose network; it paces
every call to Steam in one shared queue (see limiter.py), holds the Steam key, and runs
the scheduled collection (collector.py), delivering the results to games-service
(outbox.py). Steam OpenID sign-in stays in backend.

Run as exactly one process (no --workers): the queue and the limits live in memory.
"""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from math import ceil

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from src.api import CALLER_GONE, CallerGone, router
from src.config import Settings
from src.limiter import RateLimited, SteamError
from src.logging_setup import hide_secret, redact, setup_logging
from src.services import Services, build_services

setup_logging()
log = logging.getLogger(__name__)

STEAM_ERROR_RETRY_SECONDS = 60


async def start(services: Services, collect: bool) -> list[asyncio.Task]:
    """The background jobs: delivering snapshots always (leftovers of an earlier run
    too), collecting only if enabled."""
    tasks = [asyncio.create_task(services.outbox.run_forever(), name="outbox")]
    if collect:
        tasks.append(asyncio.create_task(services.collector.run_forever(), name="collector"))
    return tasks


async def stop(tasks: list[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    for task in tasks:
        with suppress(asyncio.CancelledError):
            await task


def create_app(services: Services | None = None) -> FastAPI:
    """The app. Given `services` (tests), it uses them and starts no background job;
    otherwise it builds everything from the environment on startup."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if app.state.services is not None:
            yield
            return
        settings = Settings.from_env()
        hide_secret(settings.steam_api_key)
        app.state.services = build_services(settings)
        log.info(
            "steam-service started: data in %s, games-service at %s, collector %s",
            settings.db_path, settings.games_service_url, "on" if settings.collector_enabled else "off",
        )
        tasks = await start(app.state.services, settings.collector_enabled)
        try:
            yield
        finally:
            await stop(tasks)
            await app.state.services.aclose()

    app = FastAPI(
        title="steam-service",
        description=(
            "The project's only client of Steam: one shared queue for the server's IP and "
            "the Steam key, and the scheduled collection. Internal, not routed by Caddy."
        ),
        lifespan=lifespan,
    )
    app.state.services = services

    @app.exception_handler(RateLimited)
    async def rate_limited(request: Request, exc: RateLimited):
        retry = max(1, ceil(exc.retry_after))
        log.info("429 for %s %s: %s", request.method, request.url.path, redact(str(exc)))
        return JSONResponse(
            status_code=429,
            content={"detail": redact(str(exc)), "reason": exc.reason, "retry_after": retry},
            headers={"Retry-After": str(retry)},
        )

    @app.exception_handler(SteamError)
    async def steam_error(request: Request, exc: SteamError):
        log.warning("503 for %s %s: %s", request.method, request.url.path, redact(str(exc)))
        return JSONResponse(
            status_code=503,
            content={"detail": redact(str(exc)), "reason": "steam_error", "retry_after": STEAM_ERROR_RETRY_SECONDS},
            headers={"Retry-After": str(STEAM_ERROR_RETRY_SECONDS)},
        )

    @app.exception_handler(CallerGone)
    async def caller_gone(request: Request, exc: CallerGone):
        log.info("%s %s: the caller hung up, its Steam calls were dropped", request.method, request.url.path)
        return Response(status_code=CALLER_GONE)

    app.include_router(router)
    return app


app = create_app()

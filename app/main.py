import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.security.http import HTTPBase
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.health import router as health_router
from app.api.router import api_router
from app.core.auth.clerk import ClerkVerifier
from app.core.config import Settings
from app.core.logging import configure_logging
from app.core.storage.azure import BlobStorage
from app.core.upload_limit import UploadLimit
from app.db.session import create_database_engine
from app.features.accounts.upload_limit import ProfileUploadLimit
from app.features.jams.live import JamHub
from app.features.jams.router import live_router as jam_live_router
from app.features.leagues.results import close_due_rounds_once
from app.features.notifications.sender import CompositePushSender
from app.features.posts.media import (
    POSTS_PATH,
    max_post_request_bytes,
    post_request_limit_detail,
)

logger = logging.getLogger("kinetix.requests")


async def _close_rounds_loop(application: FastAPI) -> None:
    while True:
        try:
            await close_due_rounds_once(
                application.state.session_factory,
                application.state.push_sender,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Background league round closure failed")
        await asyncio.sleep(60)


async def _shutdown_application(
    application: FastAPI, round_closer_task: asyncio.Task[None] | None
) -> None:
    if round_closer_task is not None:
        round_closer_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await round_closer_task
    try:
        await application.state.push_sender.close()
    finally:
        try:
            if application.state.blob_storage is not None:
                await application.state.blob_storage.close()
        finally:
            await application.state.engine.dispose()


def _create_lifespan(configuration: Settings):
    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        configure_logging(configuration.log_level)
        engine = create_database_engine(configuration)
        application.state.settings = configuration
        application.state.engine = engine
        application.state.session_factory = async_sessionmaker(engine, expire_on_commit=False)
        application.state.clerk_verifier = ClerkVerifier(configuration)
        application.state.push_sender = CompositePushSender.from_settings(configuration)
        application.state.blob_storage = (
            BlobStorage(configuration) if configuration.azure_storage_connection_string else None
        )
        application.state.jam_hub = JamHub()
        round_closer_task = (
            asyncio.create_task(_close_rounds_loop(application))
            if configuration.app_env != "test"
            else None
        )
        try:
            yield
        finally:
            await _shutdown_application(application, round_closer_task)

    return lifespan


def create_app(settings: Settings | None = None) -> FastAPI:
    configuration = settings if settings is not None else Settings()
    application = FastAPI(
        title="Kinetix API", version="0.1.0", lifespan=_create_lifespan(configuration)
    )
    # Picture and routine uploads keep their own limiter; posts use the generic one.
    application.add_middleware(
        ProfileUploadLimit, max_picture_bytes=configuration.max_image_upload_bytes
    )
    application.add_middleware(
        UploadLimit,
        path=POSTS_PATH,
        max_bytes=max_post_request_bytes(configuration.max_image_upload_bytes),
        detail=post_request_limit_detail(configuration.max_image_upload_mb),
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=configuration.cors_allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["Authorization", "Content-Type", "Accept"],
        expose_headers=["WWW-Authenticate"],
    )
    application.include_router(health_router)
    # Declare the selected HTTP scheme for business routes. CurrentUser validates
    # the raw credentials, including UTF-8 Basic passwords and Clerk session claims.
    authentication = HTTPBase(
        scheme="basic" if configuration.auth_mode == "basic" else "bearer",
        scheme_name="Authentication",
        description=(
            "Local account configured in BASIC_AUTH_USERS"
            if configuration.auth_mode == "basic"
            else "Clerk session token"
        ),
        auto_error=False,
    )
    application.include_router(api_router, dependencies=[Depends(authentication)])
    application.include_router(jam_live_router, prefix=api_router.prefix)

    @application.middleware("http")
    async def log_request(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = uuid4().hex
        started = perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        route = getattr(request.scope.get("route"), "path", "unmatched")
        logger.info(
            "method=%s route=%s status=%d duration_ms=%.2f request_id=%s",
            request.method,
            route,
            response.status_code,
            (perf_counter() - started) * 1000,
            request_id,
        )
        return response

    return application

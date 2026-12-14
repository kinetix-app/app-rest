"""Bound multipart body bytes, including chunked requests, before form parsing/spooling."""

import re

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.features.accounts.pictures import MAX_PICTURE_BYTES
from app.features.training.creation import MAX_ROUTINE_CONTENT_BYTES, MAX_ROUTINE_REQUEST_BYTES

_MULTIPART_OVERHEAD_BYTES = 64 * 1024
# Default 5MiB file plus bounded multipart headers/fields.
MAX_PICTURE_REQUEST_BYTES = MAX_PICTURE_BYTES + _MULTIPART_OVERHEAD_BYTES


def _request_limit(
    scope: Scope, picture_request_bytes: int, routine_request_bytes: int
) -> int | None:
    if scope["type"] != "http":
        return None
    method = scope["method"]
    path = scope["path"].rstrip("/")
    if method == "PATCH":
        if re.fullmatch(r"/api/v1/exercises/\d+", path, flags=re.ASCII):
            return picture_request_bytes
        return None
    if method != "POST":
        return None
    if path == "/api/v1/routines":
        return routine_request_bytes
    if path == "/api/v1/exercises":
        return picture_request_bytes
    if path == "/api/v1/leagues/configuration" or re.fullmatch(
        r"/api/v1/leagues/\d+/configuration", path, flags=re.ASCII
    ):
        return picture_request_bytes
    if path == "/api/v1/me/profile/picture" or re.fullmatch(
        r"/api/v1/(?:routines|leagues)/\d+/picture/?", scope["path"], flags=re.ASCII
    ):
        return picture_request_bytes
    return None


class ProfileUploadLimit:
    def __init__(self, app: ASGIApp, *, max_picture_bytes: int = MAX_PICTURE_BYTES):
        self.app = app
        self.max_picture_bytes = max_picture_bytes
        self.max_picture_request_bytes = max_picture_bytes + _MULTIPART_OVERHEAD_BYTES
        self.max_routine_request_bytes = (
            MAX_ROUTINE_CONTENT_BYTES + max_picture_bytes + _MULTIPART_OVERHEAD_BYTES
            if max_picture_bytes != MAX_PICTURE_BYTES
            else MAX_ROUTINE_REQUEST_BYTES
        )
        self.max_picture_mb = max(1, (max_picture_bytes + 1024 * 1024 - 1) // (1024 * 1024))
        self.max_routine_mb = (MAX_ROUTINE_CONTENT_BYTES // (1024 * 1024)) + self.max_picture_mb

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = _request_limit(
            scope, self.max_picture_request_bytes, self.max_routine_request_bytes
        )
        if limit is None:
            await self.app(scope, receive, send)
            return
        is_create = scope["path"].rstrip("/") == "/api/v1/routines"
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > limit:
                detail = (
                    f"Routine request exceeds {self.max_routine_mb} MiB limit"
                    if is_create
                    else f"Picture exceeds {self.max_picture_mb} MiB limit"
                )
                await JSONResponse({"detail": detail}, 413)(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        sent = False

        async def bounded_receive() -> Message:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, bounded_receive, send)

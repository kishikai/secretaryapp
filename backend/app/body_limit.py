"""Request body size limits, enforced before routing.

FastAPI reads a route's whole body before it runs the route's dependencies, so without this
an anonymous client could make the single worker buffer any amount of data before the auth
check answered 401. A pure ASGI middleware: it refuses an oversized Content-Length with 413
before reading anything, counts bytes as they stream for chunked bodies, and keeps bodies
from signed-out callers (and the public /auth/ routes) small.
"""
from typing import Optional

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import auth
from app.db import connect

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
TOO_LARGE = "Request body too large"


class BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(413, TOO_LARGE)


def caller_scope_of(db_path: str, scope: Scope) -> Optional[str]:
    with connect(db_path) as conn:
        return auth.caller_scope(conn, Request(scope))


class BodyLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        default_limit: int = 1024 * 1024,
        anon_limit: int = 64 * 1024,
        path_limits: Optional[dict[str, int]] = None,
        public_prefix: str = "/auth/",
    ):
        self.app = app
        self.default_limit = default_limit
        self.anon_limit = anon_limit
        self.path_limits = path_limits or {}
        self.public_prefix = public_prefix

    async def limit_for(self, scope: Scope) -> int:
        path = scope["path"]
        limit = self.path_limits.get(path, self.default_limit)
        if path.startswith(self.public_prefix):
            return min(limit, self.anon_limit)
        if limit > self.anon_limit:
            caller = await run_in_threadpool(caller_scope_of, scope["app"].state.db_path, scope)
            if caller is None:  # signed out: read only a little before the route answers 401
                return self.anon_limit
        return limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        limit = await self.limit_for(scope)

        async def too_large() -> None:
            await JSONResponse({"detail": TOO_LARGE}, status_code=413)(scope, receive, send)

        for name, value in scope["headers"]:
            if name == b"content-length" and (not value.isdigit() or int(value) > limit):
                await too_large()
                return

        seen = 0
        started = tripped = False

        async def limited_receive() -> Message:
            nonlocal seen, tripped
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    tripped = True
                    raise BodyTooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if tripped:
                # FastAPI turns an aborted body read into a 400; answer 413 instead.
                if message["type"] == "http.response.start" and not started:
                    started = True
                    await too_large()
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except Exception:  # may arrive wrapped in an ExceptionGroup from an inner middleware
            if not tripped:
                raise
            if not started:
                await too_large()

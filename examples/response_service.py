"""Demo response policy, kept outside the reusable request gateway."""

import logging
import time
import traceback
import uuid
from typing import Any

from fastapi import Request
from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api_gateway import APIError, RequestContext


logger = logging.getLogger(__name__)


async def handle_response(data: dict[str, Any], context: RequestContext) -> Response:
    """Replace this demo echo with your business logic and chosen response type."""
    return JSONResponse(content=data)


async def handle_api_error(request: Request, error: APIError) -> Response:
    """The demo chooses JSON for errors raised before a response starts."""
    context = getattr(request.state, "gateway_context", None)
    request_id = context.request_id if context is not None else str(uuid.uuid4())
    return JSONResponse(
        status_code=error.status_code,
        content={
            "request_id": request_id,
            "error": {"code": error.code, "message": error.message},
        },
        headers=error.headers,
    )


async def handle_unexpected_error(request: Request, error: Exception) -> Response:
    return await handle_api_error(
        request, APIError(500, "INTERNAL_ERROR", "An internal server error occurred.")
    )


class ResponseMiddleware:
    """Add request IDs and log the full response lifetime without buffering.

    Wrap the FastAPI application, including its exception handlers, so generated
    error responses also receive these headers and completion logs. Only routes
    with a gateway context are affected.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.monotonic()
        status: int | None = None
        response_complete = False

        async def send_response(message: Message) -> None:
            nonlocal status, response_complete
            if message["type"] == "http.response.start":
                status = message["status"]
                context = scope.get("state", {}).get("gateway_context")
                if context is not None:
                    MutableHeaders(scope=message)["X-Request-ID"] = context.request_id
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_complete = True

        try:
            await self.app(scope, receive, send_response)
        except Exception as error:
            context = scope.get("state", {}).get("gateway_context")
            if context is not None:
                # Avoid logging exception messages or locals containing caller data.
                logger.error(
                    "request_failed request_id=%s exception_type=%s\n"
                    "Traceback (most recent call last):\n%s",
                    context.request_id,
                    type(error).__name__,
                    "".join(traceback.format_tb(error.__traceback__)),
                )
            # Once streaming starts, errors must not become a second response.
            raise
        finally:
            context = scope.get("state", {}).get("gateway_context")
            if context is not None:
                duration_ms = (time.monotonic() - started) * 1000
                logger.info(
                    "request_complete request_id=%s method=%s path=%r client_ip=%r "
                    "client_id=%r status=%s duration_ms=%.3f response_complete=%s",
                    context.request_id,
                    context.method,
                    context.path,
                    context.client_ip,
                    context.client_id,
                    status,
                    duration_ms,
                    response_complete,
                    extra={
                        "request_id": context.request_id,
                        "method": context.method,
                        "path": context.path,
                        "client_ip": context.client_ip,
                        "client_id": context.client_id,
                        "status": status,
                        "duration_ms": duration_ms,
                        "response_complete": response_complete,
                    },
                )

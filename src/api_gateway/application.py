"""Opt-in application error responses and streaming-safe response headers."""

import uuid

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .exceptions import APIError, _RESERVED_HEADERS


_CACHE_CONTROL_STATE = "_gateway_response_cache_control"


def _request_id(scope: Scope) -> str:
    """Reuse only internal state; client-supplied request headers are untrusted."""
    state = scope.setdefault("state", {})
    request_id = state.get("gateway_request_id")
    if isinstance(request_id, str):
        try:
            if str(uuid.UUID(request_id)) == request_id:
                return request_id
        except ValueError:
            pass
    request_id = str(uuid.uuid4())
    state["gateway_request_id"] = request_id
    return request_id


def _error_response(request: Request, error: APIError) -> JSONResponse:
    context = getattr(request.state, "gateway_context", None)
    headers = dict(error.headers)
    headers["x-request-id"] = _request_id(request.scope)
    cache_control = request.scope.get("state", {}).get(_CACHE_CONTROL_STATE, "no-store")
    if cache_control is not None:
        headers["cache-control"] = cache_control
    return JSONResponse(
        status_code=error.status_code,
        content={
            "request_id": getattr(context, "operation_id", None) or None,
            "error": error.to_dict(),
        },
        headers=headers,
    )


def _validation_details(error: RequestValidationError) -> list[dict[str, str]]:
    details = []
    for item in error.errors():
        location = tuple(item.get("loc", ()))
        source = location[0] if location else "body"
        if source in {"body", "path", "header", "query"}:
            location = location[1:]
        else:
            source = "body"
        if source == "body":
            field = "".join(
                "/" + str(part).replace("~", "~0").replace("/", "~1")
                for part in location
            )
        else:
            field = ".".join(str(part) for part in location)
        code = item.get("type")
        message = item.get("msg")
        details.append(
            {
                "location": source,
                "field": field,
                "code": (
                    code.upper().replace(".", "_")
                    if isinstance(code, str) and code.strip()
                    else "VALIDATION_ERROR"
                ),
                "message": (
                    message
                    if isinstance(message, str) and message.strip()
                    else "Invalid request value."
                ),
            }
        )
    return details


def install_error_handlers(
    app: FastAPI,
    *,
    include_http_errors: bool = True,
    include_unexpected_errors: bool = True,
) -> None:
    """Explicitly install the gateway JSON envelope for application errors.

    This replaces handlers for APIError and RequestValidationError, and optionally
    HTTPException and Exception. Install before the application's first request.
    Response bodies already started by a stream cannot be replaced with JSON;
    streaming handlers must manage their own in-band errors. Starlette propagates
    unexpected exceptions after producing its 500 response, preserving logging
    and test-client error behavior.
    """

    async def api_error(request: Request, exc: APIError) -> JSONResponse:
        return _error_response(request, exc)

    async def validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _error_response(
            request,
            APIError(
                400,
                "VALIDATION_ERROR",
                "Request validation failed.",
                details=_validation_details(exc),
            ),
        )

    async def http_error(request: Request, exc: HTTPException) -> Response:
        if not 400 <= exc.status_code <= 599:
            # Preserve native handling of redirects and bodyless statuses.
            return await http_exception_handler(request, exc)
        code = {
            404: "NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
        }.get(exc.status_code, "HTTP_ERROR")
        message = (
            exc.detail
            if isinstance(exc.detail, str) and exc.detail.strip()
            else "HTTP request failed."
        )
        # The body has changed; native framing headers no longer describe it.
        headers = {
            name: value
            for name, value in (exc.headers or {}).items()
            if name.lower() not in _RESERVED_HEADERS
        }
        return _error_response(
            request, APIError(exc.status_code, code, message, headers=headers)
        )

    async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        return _error_response(
            request, APIError(500, "INTERNAL_ERROR", "An internal server error occurred.")
        )

    app.exception_handler(APIError)(api_error)
    app.exception_handler(RequestValidationError)(validation_error)
    if include_http_errors:
        app.exception_handler(HTTPException)(http_error)
    if include_unexpected_errors:
        app.exception_handler(Exception)(unexpected_error)


class GatewayResponseMiddleware:
    """Add server-owned tracing and cache headers without buffering responses.

    Use ``app.add_middleware(GatewayResponseMiddleware)`` for application routes,
    or wrap the completed ASGI application to also cover responses generated by
    outer middleware. With ``install_error_handlers``, unexpected-error responses
    also retain the configured tracing and cache headers in either arrangement.
    Set ``cache_control=None`` to preserve application-provided cache policy.
    Non-HTTP ASGI scopes pass through unchanged.
    """

    def __init__(
        self, app: ASGIApp, *, cache_control: str | None = "no-store"
    ) -> None:
        if cache_control is not None and (
            not isinstance(cache_control, str)
            or not cache_control.strip()
            or any(
                ord(char) < 32 or ord(char) == 127 or ord(char) > 255
                for char in cache_control
            )
        ):
            raise ValueError("cache_control must be a valid header value or None.")
        self.app = app
        self.cache_control = cache_control

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        request_id = _request_id(scope)
        state[_CACHE_CONTROL_STATE] = self.cache_control

        async def send_response(message: Message) -> None:
            if message["type"] == "http.response.start":
                original_headers = message.get("headers", [])
                is_sse = any(
                    name.lower() == b"content-type"
                    and value.split(b";", 1)[0].strip().lower() == b"text/event-stream"
                    for name, value in original_headers
                )
                replaced = {b"x-request-id"}
                if self.cache_control is not None:
                    replaced.add(b"cache-control")
                if is_sse:
                    replaced.add(b"x-accel-buffering")
                headers = [
                    (name, value)
                    for name, value in original_headers
                    if name.lower() not in replaced
                ]
                headers.append((b"x-request-id", request_id.encode("ascii")))
                if self.cache_control is not None:
                    headers.append(
                        (b"cache-control", self.cache_control.encode("latin-1"))
                    )
                if is_sse:
                    headers.append((b"x-accel-buffering", b"no"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_response)

"""Public request context and asynchronous integration hooks."""

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from fastapi import Request
from starlette.responses import Response


@dataclass
class RequestContext:
    """Server trace ID, optional validated operation ID, and request metadata.

    ``request_id`` always identifies this HTTP request. ``operation_id``
    identifies host-owned work; neither field establishes ownership of it.
    """

    request_id: str
    client_ip: str | None
    headers: dict[str, str]
    method: str
    path: str
    client_id: str | None = None
    operation_id: str | None = None
    path_params: dict[str, Any] = field(default_factory=dict)
    query_params: tuple[tuple[str, str], ...] = ()
    route: str | None = None


Handler = Callable[[dict[str, Any], RequestContext], Awaitable[Response]]
AuthHook = Callable[[Request], Awaitable[str]]
RateLimitHook = Callable[[RequestContext], Awaitable[None]]

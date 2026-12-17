"""Configurable HTTP registration, strict JSON validation, and dispatch."""

import json
import math
import re
from collections.abc import Iterable
from typing import Any, Literal

from fastapi import FastAPI, Request, Security
from starlette.responses import Response

from ._openapi import request_metadata, security_scheme
from .application import _CACHE_CONTROL_STATE, _request_id
from .auth import APIKeyAuth
from .context import AuthHook, Handler, RateLimitHook, RequestContext
from .exceptions import APIError


_OPERATION_ID = r"[A-Za-z0-9._:-]{1,128}"
_JSON_MEDIA_TYPE = re.compile(
    r'application/json(?:[ \t]*;[ \t]*charset[ \t]*=[ \t]*(?:"utf-8"|utf-8))?',
    re.IGNORECASE,
)
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_CREDENTIAL_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "x-api-key", "cookie"}
)
_INHERIT = object()


def _reject_constant(value: str) -> Any:
    raise ValueError("Nonstandard JSON constant.")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON number is outside the finite float range.")
    return number


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key.")
        result[key] = value
    return result


def _check_unicode(value: Any) -> None:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            # Reject unpaired surrogates in both object keys and values.
            item.encode("utf-8", errors="strict")
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def _error(
    status: int, code: str, message: str, *, location: str = "body",
    field: str = "", detail_code: str | None = None,
) -> APIError:
    return APIError(status, code, message, details=[{
        "location": location, "field": field,
        "code": detail_code or code, "message": message,
    }])


def _header_names(values: Iterable[str], label: str) -> frozenset[str]:
    if isinstance(values, str):
        raise TypeError(f"{label} must be a collection of header names.")
    result = set()
    for name in values:
        if not isinstance(name, str) or not _TOKEN.fullmatch(name):
            raise ValueError(f"Invalid header name in {label}.")
        result.add(name.lower())
    return frozenset(result)


class APIGateway:
    def __init__(
        self,
        *,
        auth: AuthHook | None,
        rate_limiter: RateLimitHook | None,
        max_body_bytes: int = 1_048_576,
        sensitive_headers: Iterable[str] = (),
        allow_query_params: bool = True,
        forbidden_headers: Iterable[str] = (),
        operation_id_field: str | None = "request_id",
        operation_id_pattern: str = _OPERATION_ID,
        operation_id_required: bool = False,
        cache_control: str | None = "no-store",
    ) -> None:
        """Configure transport policy without embedding a business schema.

        Hooks must be async. Authentication must not consume the body. Strict
        UTF-8 JSON parsing is always enabled; schema, task ownership, concurrency,
        and streaming lifecycle remain the host application's responsibility.
        """
        if auth is not None and not callable(auth):
            raise TypeError("auth must be an async callable or None.")
        if rate_limiter is not None and not callable(rate_limiter):
            raise TypeError("rate_limiter must be an async callable or None.")
        if type(max_body_bytes) is not int or max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be a positive integer.")
        if type(allow_query_params) is not bool or type(operation_id_required) is not bool:
            raise TypeError("Query and operation ID flags must be booleans.")
        if operation_id_field is not None and (
            not isinstance(operation_id_field, str) or not operation_id_field.strip()
        ):
            raise ValueError("operation_id_field must be a nonblank string or None.")
        if operation_id_required and operation_id_field is None:
            raise ValueError("A required operation ID needs a field name.")
        if not isinstance(operation_id_pattern, str):
            raise TypeError("operation_id_pattern must be a regular expression string.")
        if cache_control is not None and (
            not isinstance(cache_control, str) or not cache_control.strip()
            or any(ord(char) < 32 or ord(char) > 126 for char in cache_control)
        ):
            raise ValueError("cache_control must be a printable nonblank string or None.")
        self.auth = auth
        self.rate_limiter = rate_limiter
        self.max_body_bytes = max_body_bytes
        self.allow_query_params = allow_query_params
        self.forbidden_headers = _header_names(forbidden_headers, "forbidden_headers")
        self.operation_id_field = operation_id_field
        self.operation_id_pattern = re.compile(operation_id_pattern)
        self.operation_id_required = operation_id_required
        self.cache_control = cache_control
        self._sensitive_headers = _CREDENTIAL_HEADERS.union(
            _header_names(sensitive_headers, "sensitive_headers")
        )
        if isinstance(auth, APIKeyAuth):
            self._sensitive_headers = self._sensitive_headers.union({auth.header_name})

    def register(
        self, app: FastAPI, *, path: str, handler: Handler,
        body_mode: Literal["json", "none"] = "json",
        methods: Iterable[str] = ("POST",),
        rate_limiter: RateLimitHook | None | object = _INHERIT,
        operation_id_location: Literal["body", "path"] = "body",
    ) -> None:
        """Register a route with optional empty-body and separate quota policies.

        A ``none`` route passes an empty dictionary to the handler and exposes
        path parameters in the context. An omitted limiter inherits the gateway
        limiter; explicit ``None`` disables it for this route.
        """
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError("Endpoint paths must start with '/'.")
        if not callable(handler):
            raise TypeError("handler must be an async callable.")
        if body_mode not in ("json", "none"):
            raise ValueError("body_mode must be 'json' or 'none'.")
        if operation_id_location not in ("body", "path"):
            raise ValueError("operation_id_location must be 'body' or 'path'.")
        if isinstance(methods, str):
            raise TypeError("methods must be a collection of HTTP methods.")
        normalized = []
        for method in methods:
            if not isinstance(method, str) or not _TOKEN.fullmatch(method):
                raise ValueError("Invalid HTTP method.")
            if method.upper() not in normalized:
                normalized.append(method.upper())
        if not normalized:
            raise ValueError("At least one HTTP method is required.")
        limiter = self.rate_limiter if rate_limiter is _INHERIT else rate_limiter
        if limiter is not None and not callable(limiter):
            raise TypeError("rate_limiter must be an async callable or None.")
        full_path = app.router.prefix + path
        for route in app.routes:
            if getattr(route, "path", None) == full_path and set(normalized).intersection(
                getattr(route, "methods", None) or ()
            ):
                raise ValueError(f"A method for {full_path} is already registered.")

        async def endpoint(request: Request) -> Response:
            return await self._process(
                request, handler, body_mode=body_mode, rate_limiter=limiter,
                operation_id_location=operation_id_location, route=full_path,
            )

        metadata = request_metadata(
            full_path, json_body=body_mode == "json",
            operation_field=self.operation_id_field if operation_id_location == "body" else None,
            required=self.operation_id_required,
        )
        dependencies = []
        if isinstance(self.auth, APIKeyAuth):
            dependencies.append(Security(security_scheme(self.auth)))
        # Separate routes give each HTTP method its own OpenAPI operation ID.
        for method in normalized:
            app.add_api_route(
                path, endpoint, methods=[method], response_model=None, response_class=Response,
                openapi_extra=metadata, dependencies=dependencies,
            )

    async def _process(
        self, request: Request, handler: Handler, *, body_mode: str,
        rate_limiter: RateLimitHook | None, operation_id_location: str, route: str,
    ) -> Response:
        state = request.scope.setdefault("state", {})
        trace_id = _request_id(request.scope)
        # Global middleware policy takes precedence, including explicit None.
        state.setdefault(_CACHE_CONTROL_STATE, self.cache_control)
        context = RequestContext(
            request_id=trace_id,
            client_ip=request.client.host if request.client else None,
            headers={
                name.lower(): value for name, value in request.headers.items()
                if name.lower() not in self._sensitive_headers
            },
            method=request.method, path=request.scope["path"],
            path_params=dict(request.path_params),
            query_params=tuple(request.query_params.multi_items()), route=route,
        )
        request.state.gateway_context = context
        if self.auth is not None:
            client_id = await self.auth(request)
            if not isinstance(client_id, str) or not client_id.strip():
                raise RuntimeError("Authentication hook returned an invalid client ID.")
            context.client_id = client_id
        if rate_limiter is not None:
            await rate_limiter(context)

        if not self.allow_query_params and request.scope.get("query_string", b""):
            field = next(iter(request.query_params), "")
            raise _error(400, "UNKNOWN_QUERY_PARAMETER", "Query parameters are not allowed.",
                         location="query", field=field)
        for name in self.forbidden_headers:
            if name in request.headers:
                raise _error(422, "VALIDATION_ERROR", "This request header is not supported.",
                             location="header", field=name, detail_code="UNSUPPORTED_HEADER")

        if body_mode == "json":
            self._check_media_type(request)
        body = await self._read_body(request, body_mode=body_mode)
        data = self._parse_json(body) if body_mode == "json" else {}
        self._set_operation_id(context, data, operation_id_location)
        response = await handler(data, context)
        if not isinstance(response, Response):
            raise TypeError("The gateway handler must return a Response instance.")
        response.headers["X-Request-ID"] = trace_id
        if self.cache_control is not None:
            response.headers["Cache-Control"] = self.cache_control
        if response.headers.get("content-type", "").split(";", 1)[0].lower() == "text/event-stream":
            response.headers["X-Accel-Buffering"] = "no"
        return response

    @staticmethod
    def _check_media_type(request: Request) -> None:
        types = request.headers.getlist("content-type")
        if len(types) != 1 or not _JSON_MEDIA_TYPE.fullmatch(types[0].strip(" \t")):
            raise _error(415, "UNSUPPORTED_MEDIA_TYPE", "Expected application/json with UTF-8 charset.",
                         location="header", field="Content-Type")
        encodings = request.headers.getlist("content-encoding")
        if encodings and (len(encodings) != 1 or encodings[0].strip().lower() != "identity"):
            raise _error(415, "UNSUPPORTED_MEDIA_TYPE", "Content-Encoding must be identity or absent.",
                         location="header", field="Content-Encoding")

    @staticmethod
    def _parse_json(body: bytearray) -> dict[str, Any]:
        if not body:
            raise _error(400, "EMPTY_BODY", "A JSON request body is required.")
        try:
            data = json.loads(
                body.decode("utf-8", errors="strict"), object_pairs_hook=_unique_object,
                parse_constant=_reject_constant, parse_float=_finite_float,
            )
            _check_unicode(data)
        except (ValueError, RecursionError):
            raise _error(400, "INVALID_JSON", "Body must contain valid UTF-8 JSON without duplicate keys or invalid Unicode.") from None
        if not isinstance(data, dict):
            raise _error(400, "INVALID_BODY", "The JSON body must be an object.")
        return data

    def _set_operation_id(self, context: RequestContext, data: dict[str, Any], location: str) -> None:
        field = self.operation_id_field
        if field is None:
            return
        source = context.path_params if location == "path" else data
        pointer = field if location == "path" else "/" + field.replace("~", "~0").replace("/", "~1")
        if field not in source:
            if self.operation_id_required:
                raise _error(400, "MISSING_REQUIRED_FIELD", "An operation ID is required.", location=location, field=pointer)
            return
        value = source[field]
        if value is None:
            raise _error(400, "NULL_NOT_ALLOWED", "The operation ID cannot be null.", location=location, field=pointer)
        if not isinstance(value, str):
            raise _error(400, "INVALID_FIELD_TYPE", "The operation ID must be a string.", location=location, field=pointer)
        if not self.operation_id_pattern.fullmatch(value):
            raise _error(400, "INVALID_REQUEST_ID", "The operation ID has an invalid format.", location=location, field=pointer)
        context.operation_id = value

    async def _read_body(self, request: Request, *, body_mode: str) -> bytearray:
        lengths = request.headers.getlist("content-length")
        expected = None
        if lengths:
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0].strip(" \t")):
                raise _error(400, "INVALID_HEADER", "Invalid Content-Length header.",
                             location="header", field="Content-Length")
            length = lengths[0].strip(" \t").lstrip("0") or "0"
            if body_mode == "none" and length != "0":
                raise _error(400, "UNEXPECTED_BODY", "This endpoint does not accept a request body.")
            maximum = str(self.max_body_bytes)
            # Compare decimal strings without constructing an unbounded integer.
            if len(length) > len(maximum) or (len(length) == len(maximum) and length > maximum):
                raise _error(413, "PAYLOAD_TOO_LARGE", "Request body is too large.")
            expected = int(length)

        body = bytearray()
        async for chunk in request.stream():
            if chunk and body_mode == "none":
                raise _error(400, "UNEXPECTED_BODY", "This endpoint does not accept a request body.")
            if len(body) + len(chunk) > self.max_body_bytes:
                raise _error(413, "PAYLOAD_TOO_LARGE", "Request body is too large.")
            body.extend(chunk)
        if expected is not None and len(body) != expected:
            raise _error(400, "INVALID_HEADER", "Content-Length does not match the request body.",
                         location="header", field="Content-Length")
        return body

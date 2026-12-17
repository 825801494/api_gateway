import asyncio
import importlib
import json
import logging
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from api_gateway import (
    APIError,
    APIGateway,
    APIKeyAuth,
    AuthHook,
    Handler,
    InMemoryRateLimiter,
    RateLimitHook,
    RequestContext,
    install_error_handlers,
)
from response_service import ResponseMiddleware


gateway_module = importlib.import_module("api_gateway.api_gateway")
limiter_module = importlib.import_module("api_gateway.rate_limit")
auth_module = importlib.import_module("api_gateway.auth")
KEY_A = "test-secret-a"
KEY_A_ROTATED = "test-secret-a-rotated"
KEY_B = "test-secret-b"
JSON_HEADERS = [(b"content-type", b"application/json")]
Recorded = list[tuple[dict[str, Any], RequestContext]]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def auth() -> APIKeyAuth:
    return APIKeyAuth(keys={KEY_A: "client-a", KEY_A_ROTATED: "client-a", KEY_B: "client-b"})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [100.0]
    # Replace only the limiter's clock, leaving the event loop's clock untouched.
    monkeypatch.setattr(limiter_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


def make_app(
    *,
    auth: AuthHook | None = None,
    rate_limiter: RateLimitHook | None = None,
    max_body_bytes: int = 1_048_576,
    handler: Handler | None = None,
    sensitive_headers: tuple[str, ...] = (),
) -> tuple[ASGIApp, Recorded]:
    app = FastAPI()
    install_error_handlers(app)
    calls: Recorded = []

    async def record(data: dict[str, Any], context: RequestContext) -> Response:
        calls.append((data, context))
        if handler is not None:
            return await handler(data, context)
        return JSONResponse(data)

    gateway = APIGateway(
        auth=auth,
        rate_limiter=rate_limiter,
        max_body_bytes=max_body_bytes,
        sensitive_headers=sensitive_headers,
    )
    gateway.register(app, path="/process", handler=record)
    gateway.register(app, path="/another-process", handler=record)
    return app, calls


def client_for(app: ASGIApp, ip: str = "203.0.113.10") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(ip, 1234), raise_app_exceptions=False),
        base_url="http://test",
    )


async def raw_post(
    app: ASGIApp,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    chunks: tuple[bytes, ...] = (b"{}",),
    client: tuple[str, int] | None = ("203.0.113.10", 1234),
) -> tuple[httpx.Response, int]:
    """Use ASGI directly to observe reads and preserve malformed/duplicate headers."""
    sent: list[dict[str, Any]] = []
    reads = 0

    async def receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        assert reads <= len(chunks), "The application read past the supplied body."
        return {
            "type": "http.request",
            "body": chunks[reads - 1],
            "more_body": reads < len(chunks),
        }

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/process",
        "raw_path": b"/process",
        "root_path": "",
        "query_string": b"",
        "headers": JSON_HEADERS if headers is None else headers,
        "client": client,
        "server": ("test", 80),
    }
    try:
        await app(scope, receive, send)
    except Exception:
        # Starlette re-raises unexpected errors after sending the host's 500.
        # Preserve failures that did not produce a complete error response.
        if not (
            any(m["type"] == "http.response.start" and m["status"] == 500 for m in sent)
            and any(m["type"] == "http.response.body" and not m.get("more_body", False) for m in sent)
        ):
            raise
    start = next(message for message in sent if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return httpx.Response(start["status"], headers=start["headers"], content=body), reads


def assert_error(
    response: httpx.Response, status: int, code: str, *, operation_id: str | None = None,
) -> None:
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"request_id", "error"}
    assert body["request_id"] == operation_id
    assert body["error"]["code"] == code
    assert isinstance(body["error"]["message"], str)
    assert isinstance(body["error"]["details"], list)
    assert_uuid(response.headers["x-request-id"])
    assert response.headers["cache-control"] == "no-store"


def assert_uuid(value: str) -> None:
    assert str(UUID(value)) == value
    assert UUID(value).version == 4


@pytest.mark.anyio
async def test_forwarding_uses_decoded_object_once_without_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "request_id": "forwarded:1",
        "unknown": {"list": [None, False, 0, 1.25, "中文", {"untouched": []}]},
        "empty": {},
    }
    decoded: list[Any] = []
    loads = json.loads

    def track_decode(*args: Any, **kwargs: Any) -> Any:
        value = loads(*args, **kwargs)
        decoded.append(value)
        return value

    app, calls = make_app()
    async with client_for(app) as client:
        with monkeypatch.context() as patch:
            patch.setattr(gateway_module.json, "loads", track_decode)
            response = await client.post("/process", json=payload)
            assert len(decoded) == 1
            assert calls[0][0] is decoded[0]
    assert calls[0][0] == payload
    assert response.status_code == 200
    assert response.json() == payload


@pytest.mark.anyio
async def test_endpoints_share_processing_and_return_unwrapped_results() -> None:
    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        return JSONResponse([data, "result", None])

    app, calls = make_app(handler=handler)
    async with client_for(app) as client:
        for path in ("/process", "/another-process"):
            response = await client.post(path, json={})
            assert response.status_code == 200
            assert response.json() == [{}, "result", None]
            assert_uuid(response.headers["x-request-id"])
    assert [context.route for _, context in calls] == ["/process", "/another-process"]
    assert all(context.path == context.route for _, context in calls)


@pytest.mark.anyio
@pytest.mark.parametrize("result", [None, True, 42, 1.5, "text", [], {}])
async def test_host_json_response_supports_serializable_success_roots(result: Any) -> None:
    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        return JSONResponse(result)

    app, _ = make_app(handler=handler)
    response, _ = await raw_post(app)
    assert response.status_code == 200
    assert response.json() == result


@pytest.mark.anyio
@pytest.mark.parametrize("operation_id", ["a", "Abc_09.:-", "x" * 128])
async def test_operation_id_is_independent_of_server_request_id(operation_id: str) -> None:
    app, calls = make_app()
    payload = {"request_id": operation_id}
    async with client_for(app) as client:
        for _ in range(2):
            response = await client.post("/process", json=payload, headers={"X-Request-ID": "untrusted"})
            assert response.status_code == 200
            assert response.json() == payload
            context = calls[-1][1]
            assert context.operation_id == operation_id
            assert_uuid(context.request_id)
            assert response.headers["x-request-id"] == context.request_id
    assert calls[0][1].request_id != calls[1][1].request_id


@pytest.mark.anyio
@pytest.mark.parametrize(
    "value,code",
    [
        (None, "NULL_NOT_ALLOWED"),
        (123, "INVALID_FIELD_TYPE"), (True, "INVALID_FIELD_TYPE"),
        ([], "INVALID_FIELD_TYPE"), ({}, "INVALID_FIELD_TYPE"),
        ("", "INVALID_REQUEST_ID"), ("a b", "INVALID_REQUEST_ID"),
        ("a/b", "INVALID_REQUEST_ID"), ("é", "INVALID_REQUEST_ID"),
        ("x\r\nInjected: yes", "INVALID_REQUEST_ID"), ("x\n", "INVALID_REQUEST_ID"),
        ("x" * 129, "INVALID_REQUEST_ID"),
    ],
)
async def test_invalid_operation_ids_are_rejected_before_dispatch(value: Any, code: str) -> None:
    app, calls = make_app()
    async with client_for(app) as client:
        response = await client.post("/process", json={"request_id": value})
    assert_error(response, 400, code)
    error = response.json()["error"]
    assert error["details"] == [{
        "location": "body", "field": "/request_id", "code": code, "message": error["message"],
    }]
    assert not calls


@pytest.mark.anyio
async def test_missing_request_ids_are_generated_and_not_added_to_payload() -> None:
    app, calls = make_app()
    first, _ = await raw_post(app)
    second, _ = await raw_post(app)
    for response in (first, second):
        assert_uuid(response.headers["x-request-id"])
        assert response.json() == {}
    assert first.headers["x-request-id"] != second.headers["x-request-id"]
    assert all(data == {} and context.operation_id is None for data, context in calls)


@pytest.mark.anyio
async def test_authentication_success_and_explicit_disable(auth: APIKeyAuth) -> None:
    protected, protected_calls = make_app(auth=auth)
    async with client_for(protected) as client:
        response = await client.post("/process", json={}, headers={"X-API-Key": KEY_A})
    assert response.status_code == 200
    assert protected_calls[0][1].client_id == "client-a"
    public, public_calls = make_app(auth=None, rate_limiter=None)
    response, _ = await raw_post(public, headers=JSON_HEADERS + [(b"x-api-key", b"invalid")])
    assert response.status_code == 200
    assert public_calls[0][1].client_id is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "key_headers",
    [
        [],
        [(b"x-api-key", b"")],
        [(b"x-api-key", b"  \t")],
        [(b"x-api-key", b"incorrect")],
        [(b"x-api-key", b"\xff")],
        [(b"x-api-key", b"\x00")],
        [(b"x-api-key", KEY_A.encode()), (b"x-api-key", KEY_A.encode())],
        [(b"x-api-key", KEY_A.encode()), (b"x-api-key", KEY_B.encode())],
        [(b"x-api-key", f"{KEY_A}, {KEY_A}".encode())],
    ],
)
async def test_auth_failures_are_identical_and_precede_body_and_limiter(
    auth: APIKeyAuth, key_headers: list[tuple[bytes, bytes]],
) -> None:
    limiter_calls: list[RequestContext] = []

    async def limiter(context: RequestContext) -> None:
        limiter_calls.append(context)

    app, calls = make_app(auth=auth, rate_limiter=limiter, max_body_bytes=2)
    response, reads = await raw_post(
        app,
        headers=key_headers + [(b"content-type", b"text/plain"), (b"content-length", b"1000")],
        chunks=(b'{"request_id":"must-not-be-read"}',),
    )
    assert_error(response, 401, "UNAUTHORIZED")
    assert response.json()["error"]["message"] == "Authentication failed."
    assert response.headers["www-authenticate"] == "APIKey"
    assert reads == 0
    assert calls == []
    assert limiter_calls == []


@pytest.mark.anyio
async def test_all_configured_keys_use_compare_digest(
    auth: APIKeyAuth, monkeypatch: pytest.MonkeyPatch,
) -> None:
    comparisons: list[tuple[bytes, bytes]] = []
    compare_digest = auth_module.secrets.compare_digest

    def compare(left: bytes, right: bytes) -> bool:
        comparisons.append((left, right))
        return compare_digest(left, right)

    monkeypatch.setattr(auth_module.secrets, "compare_digest", compare)
    app, _ = make_app(auth=auth)
    response, _ = await raw_post(app, headers=JSON_HEADERS + [(b"x-api-key", KEY_A.encode())])
    assert response.status_code == 200
    assert len(comparisons) == 3
    assert all(left == KEY_A.encode() for left, _ in comparisons)


@pytest.mark.anyio
async def test_processing_order_and_custom_auth_context_headers() -> None:
    events: list[str] = []
    original: list[Request] = []
    limiter_ids: list[str] = []

    async def auth(request: Request) -> str:
        events.append("auth")
        original.append(request)
        assert request.headers["x-custom-token"] == "custom-secret"
        return "custom-client"

    async def limiter(context: RequestContext) -> None:
        events.append("limit")
        assert context.client_id == "custom-client"
        assert context.operation_id is None
        limiter_ids.append(context.request_id)
        assert "x-custom-token" not in context.headers

    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        events.append("handler")
        assert context.request_id == limiter_ids[0]
        assert context.operation_id == "body-id"
        context.headers["x-visible"] = "changed-copy"
        assert original[0].headers["x-visible"] == "original"
        return JSONResponse(data)

    async def body() -> Any:
        events.append("body")
        yield b'{"request_id":"body-id"}'

    app, calls = make_app(
        auth=auth, rate_limiter=limiter, handler=handler,
        sensitive_headers=("X-Custom-Token",),
    )
    async with client_for(app) as client:
        response = await client.post(
            "/process", content=body(),
            headers={"content-type": "application/json", "X-Custom-Token": "custom-secret", "X-Visible": "original"},
        )
    assert response.status_code == 200
    assert events == ["auth", "limit", "body", "handler"]
    assert_uuid(limiter_ids[0])
    assert response.headers["x-request-id"] == limiter_ids[0]
    assert calls[0][1].client_id == "custom-client"


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["auth", "limiter"])
@pytest.mark.parametrize("intentional", [False, True])
async def test_failed_hooks_never_bypass_protection(stage: str, intentional: bool) -> None:
    async def broken(argument: Any) -> Any:
        if intentional:
            raise APIError(403, "HOOK_REJECTION", "Access rejected.", {"X-Reason": "policy"})
        raise ValueError("Private hook implementation detail.")

    app, calls = make_app(
        auth=broken if stage == "auth" else None,
        rate_limiter=broken if stage == "limiter" else None,
    )
    response, reads = await raw_post(app, chunks=(b'{"request_id":"unread"}',))
    if intentional:
        assert_error(response, 403, "HOOK_REJECTION")
        assert response.headers["x-reason"] == "policy"
    else:
        assert_error(response, 500, "INTERNAL_ERROR")
        assert "Private" not in response.text
    assert reads == 0
    assert calls == []


@pytest.mark.anyio
@pytest.mark.parametrize("identity", [None, "", " \t", 0, True, {}])
async def test_invalid_auth_hook_return_is_internal_failure(identity: Any) -> None:
    async def auth(request: Request) -> Any:
        return identity

    app, calls = make_app(auth=auth)
    response, reads = await raw_post(app)
    assert_error(response, 500, "INTERNAL_ERROR")
    assert reads == 0
    assert not calls


@pytest.mark.anyio
@pytest.mark.parametrize("content_type", ["application/json", "APPLICATION/JSON", "Application/Json; Charset=UTF-8", "application/json ; charset=utf-8"])
async def test_supported_content_types(content_type: str) -> None:
    app, calls = make_app()
    response, _ = await raw_post(app, headers=[(b"content-type", content_type.encode())])
    assert response.status_code == 200
    assert len(calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("headers", [[], [(b"content-type", b"")], [(b"content-type", b"text/json")], [(b"content-type", b"text/plain")], [(b"content-type", b"application/problem+json")], JSON_HEADERS * 2])
async def test_unsupported_content_type_stops_before_reading(headers: list[tuple[bytes, bytes]]) -> None:
    app, calls = make_app()
    response, reads = await raw_post(app, headers=headers)
    assert_error(response, 415, "UNSUPPORTED_MEDIA_TYPE")
    assert reads == 0
    assert calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body,code",
    [
        (b"", "EMPTY_BODY"), (b" ", "INVALID_JSON"), (b"{", "INVALID_JSON"),
        (b"[]", "INVALID_BODY"), (b"null", "INVALID_BODY"), (b"true", "INVALID_BODY"),
        (b"0", "INVALID_BODY"), (b'"text"', "INVALID_BODY"),
        (b"{} {}", "INVALID_JSON"), (b'{"x":}', "INVALID_JSON"),
        (b'{"x":NaN}', "INVALID_JSON"), (b'{"x":Infinity}', "INVALID_JSON"),
        (b'{"x":-Infinity}', "INVALID_JSON"), (b'{"nested":[NaN]}', "INVALID_JSON"),
        (b'{"x":1e999}', "INVALID_JSON"), (b'{"x":"\xff"}', "INVALID_JSON"),
        (b'{"nested":{"x":1,"x":2}}', "INVALID_JSON"),
        (b'{"x":"\\ud800"}', "INVALID_JSON"), (b'{"\\ud800":1}', "INVALID_JSON"),
        pytest.param(b'{"n":' + b"1" * 5000 + b"}", "INVALID_JSON", id="integer-over-decoder-limit"),
    ],
)
async def test_invalid_json_and_non_object_roots_never_reach_handler(body: bytes, code: str) -> None:
    app, calls = make_app()
    response, _ = await raw_post(app, chunks=(body,))
    assert_error(response, 400, code)
    assert calls == []


@pytest.mark.anyio
async def test_invalid_json_cannot_supply_request_id() -> None:
    app, calls = make_app()
    response, _ = await raw_post(app, chunks=(b'{"request_id":"not-used",',))
    assert_error(response, 400, "INVALID_JSON")
    assert not calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "declared_length",
    [b"11", b"00011", pytest.param(b"9" * 5000, id="huge-declared-length")],
)
async def test_content_length_rejects_before_reading(declared_length: bytes) -> None:
    app, calls = make_app(max_body_bytes=10)
    response, reads = await raw_post(app, headers=JSON_HEADERS + [(b"content-length", declared_length)])
    assert_error(response, 413, "PAYLOAD_TOO_LARGE")
    assert reads == 0
    assert not calls


@pytest.mark.anyio
@pytest.mark.parametrize("length_headers", [[], [(b"content-length", b"1")], [(b"content-length", b"0")]])
async def test_stream_limit_without_or_with_understated_content_length(length_headers: list[tuple[bytes, bytes]]) -> None:
    app, calls = make_app(max_body_bytes=8)
    response, reads = await raw_post(
        app,
        headers=JSON_HEADERS + length_headers,
        chunks=(b'{"x":"', b"oversized", b'"}', b"never-read"),
    )
    assert_error(response, 413, "PAYLOAD_TOO_LARGE")
    assert reads == 2
    assert not calls


@pytest.mark.anyio
async def test_size_counts_bytes_and_accepts_exact_boundary() -> None:
    body = '{"x":"é"}'.encode()
    app, calls = make_app(max_body_bytes=len(body))
    response, reads = await raw_post(app, chunks=tuple(bytes([byte]) for byte in body))
    assert response.status_code == 200
    assert response.json() == {"x": "é"}
    assert reads == len(body)
    assert len(calls) == 1
    smaller, calls = make_app(max_body_bytes=len(body) - 1)
    response, _ = await raw_post(smaller, chunks=(body,))
    assert_error(response, 413, "PAYLOAD_TOO_LARGE")
    assert not calls


@pytest.mark.anyio
@pytest.mark.parametrize("length", [b"-1", b"+2", b"abc", b"", b"1.5"])
async def test_malformed_content_length_is_controlled(length: bytes) -> None:
    app, calls = make_app()
    response, reads = await raw_post(app, headers=JSON_HEADERS + [(b"content-length", length)])
    assert_error(response, 400, "INVALID_HEADER")
    assert reads == 0
    assert not calls


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["value_error", "runtime_error", "object", "nan", "infinity", "circular", "surrogate"])
async def test_handler_and_serialization_failures_are_generic_500(failure: str) -> None:
    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        if failure == "value_error":
            raise ValueError("Private handler detail.")
        if failure == "runtime_error":
            raise RuntimeError("Private handler detail.")
        if failure == "object":
            return JSONResponse(object())
        if failure == "nan":
            return JSONResponse({"value": float("nan")})
        if failure == "infinity":
            return JSONResponse(float("inf"))
        if failure == "surrogate":
            return JSONResponse("\ud800")
        circular: list[Any] = []
        circular.append(circular)
        return JSONResponse(circular)

    app, calls = make_app(handler=handler)
    response, _ = await raw_post(app, chunks=(b'{"request_id":"handler-error"}',))
    assert_error(response, 500, "INTERNAL_ERROR", operation_id="handler-error")
    assert response.headers["x-request-id"] == calls[0][1].request_id
    assert response.json()["error"]["message"] == "An internal server error occurred."
    assert "Private" not in response.text
    assert len(calls) == 1


@pytest.mark.anyio
async def test_intentional_handler_error_preserves_status_message_and_headers() -> None:
    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        raise APIError(
            409, "HOST_CONFLICT", "Host-defined conflict.",
            {"X-Policy": "example", "Retry-After": "2", "x-request-id": "cannot-override"},
        )

    app, calls = make_app(handler=handler)
    response, _ = await raw_post(app, chunks=(b'{"request_id":"host-error"}',))
    assert_error(response, 409, "HOST_CONFLICT", operation_id="host-error")
    assert response.json()["error"]["message"] == "Host-defined conflict."
    assert response.headers["x-policy"] == "example"
    assert response.headers["retry-after"] == "2"
    assert response.headers.get_list("x-request-id") == [calls[0][1].request_id]


@pytest.mark.anyio
async def test_application_handles_error_response_serialization_failure() -> None:
    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        raise APIError(409, "HOST_ERROR", "\ud800")

    app, _ = make_app(handler=handler)
    response, _ = await raw_post(app)
    assert_error(response, 500, "INTERNAL_ERROR")


@pytest.mark.anyio
async def test_shared_quotas_key_rotation_and_client_isolation(auth: APIKeyAuth, clock: list[float]) -> None:
    limiter = InMemoryRateLimiter(max_requests=1, window_seconds=10)
    app, calls = make_app(auth=auth, rate_limiter=limiter)
    async with client_for(app) as client:
        first = await client.post("/process", json={}, headers={"x-api-key": KEY_A})
        rotated = await client.post("/another-process", json={"request_id": "unread"}, headers={"x-api-key": KEY_A_ROTATED})
        isolated = await client.post("/another-process", json={}, headers={"x-api-key": KEY_B})
    assert first.status_code == isolated.status_code == 200
    assert_error(rotated, 429, "RATE_LIMIT_EXCEEDED")
    assert rotated.headers["retry-after"] == "10"
    assert rotated.headers["cache-control"] == "no-store"
    assert [context.client_id for _, context in calls] == ["client-a", "client-b"]


@pytest.mark.anyio
async def test_same_limiter_instance_is_shared_between_gateways(clock: list[float]) -> None:
    limiter = InMemoryRateLimiter(max_requests=1)
    first, _ = make_app(rate_limiter=limiter)
    second, calls = make_app(rate_limiter=limiter)
    response, _ = await raw_post(first)
    assert response.status_code == 200
    response, reads = await raw_post(second)
    assert_error(response, 429, "RATE_LIMIT_EXCEEDED")
    assert reads == 0
    assert not calls


@pytest.mark.anyio
async def test_anonymous_identity_uses_resolved_ip_not_forwarded_header(clock: list[float]) -> None:
    app, calls = make_app(rate_limiter=InMemoryRateLimiter(max_requests=1))
    async with client_for(app, "203.0.113.1") as first, client_for(app, "203.0.113.2") as second:
        admitted = await first.post("/process", json={}, headers={"X-Forwarded-For": "198.51.100.1"})
        blocked = await first.post("/process", json={}, headers={"X-Forwarded-For": "198.51.100.2"})
        isolated = await second.post("/process", json={})
    assert admitted.status_code == isolated.status_code == 200
    assert_error(blocked, 429, "RATE_LIMIT_EXCEEDED")
    assert [context.client_ip for _, context in calls] == ["203.0.113.1", "203.0.113.2"]


@pytest.mark.anyio
async def test_missing_ip_uses_shared_anonymous_bucket(clock: list[float]) -> None:
    app, calls = make_app(rate_limiter=InMemoryRateLimiter(max_requests=1))
    first, _ = await raw_post(app, client=None)
    second, reads = await raw_post(app, client=None)
    assert first.status_code == 200
    assert_error(second, 429, "RATE_LIMIT_EXCEEDED")
    assert reads == 0
    assert calls[0][1].client_ip is None


@pytest.mark.anyio
async def test_authenticated_and_ip_identity_namespaces_do_not_collide(clock: list[float]) -> None:
    limiter = InMemoryRateLimiter(max_requests=1)
    protected, _ = make_app(auth=APIKeyAuth(keys={KEY_A: "203.0.113.10"}), rate_limiter=limiter)
    public, _ = make_app(rate_limiter=limiter)
    response, _ = await raw_post(protected, headers=JSON_HEADERS + [(b"x-api-key", KEY_A.encode())])
    assert response.status_code == 200
    response, _ = await raw_post(public)
    assert response.status_code == 200


@pytest.mark.anyio
async def test_sliding_window_expiry_rounding_and_rejections_do_not_extend_block(clock: list[float]) -> None:
    app, _ = make_app(rate_limiter=InMemoryRateLimiter(max_requests=2, window_seconds=10))
    first, _ = await raw_post(app)
    clock[0] = 102
    second, _ = await raw_post(app)
    assert first.status_code == second.status_code == 200
    clock[0] = 108.1
    blocked, reads = await raw_post(app, headers=[(b"content-type", b"text/plain")])
    assert_error(blocked, 429, "RATE_LIMIT_EXCEEDED")
    assert blocked.headers["retry-after"] == "2"
    assert reads == 0
    clock[0] = 109.9
    blocked, _ = await raw_post(app)
    assert blocked.headers["retry-after"] == "1"
    clock[0] = 110
    next_admission, _ = await raw_post(app)
    assert next_admission.status_code == 200
    clock[0] = 110.1
    blocked, _ = await raw_post(app)
    assert_error(blocked, 429, "RATE_LIMIT_EXCEEDED")
    assert blocked.headers["retry-after"] == "2"
    clock[0] = 112
    next_admission, _ = await raw_post(app)
    assert next_admission.status_code == 200


@pytest.mark.anyio
async def test_limiter_cleans_up_idle_entries_without_disturbing_active_clients(clock: list[float]) -> None:
    limiter = InMemoryRateLimiter(max_requests=3, window_seconds=10)

    def context(identity: str) -> RequestContext:
        return RequestContext("id", None, {}, "POST", "/", identity)

    await limiter(context("active"))
    clock[0] = 101
    await limiter(context("idle"))
    clock[0] = 102
    await limiter(context("active"))
    clock[0] = 111
    await limiter(context("new"))
    assert set(limiter._buckets) == {("client", "active"), ("client", "new")}
    clock[0] = 122
    await limiter(context("last"))
    assert set(limiter._buckets) == {("client", "last")}


@pytest.mark.anyio
async def test_admitted_failures_consume_quota_and_invalid_keys_do_not(auth: APIKeyAuth, clock: list[float]) -> None:
    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        raise RuntimeError("Handler failed.")

    app, calls = make_app(auth=auth, rate_limiter=InMemoryRateLimiter(max_requests=2), handler=handler)
    headers = JSON_HEADERS + [(b"x-api-key", KEY_A.encode())]
    unauthorized, reads = await raw_post(app)
    assert_error(unauthorized, 401, "UNAUTHORIZED")
    assert reads == 0
    invalid, _ = await raw_post(app, headers=headers, chunks=(b"not-json",))
    failed, _ = await raw_post(app, headers=headers)
    blocked, reads = await raw_post(app, headers=headers)
    assert_error(invalid, 400, "INVALID_JSON")
    assert_error(failed, 500, "INTERNAL_ERROR")
    assert_error(blocked, 429, "RATE_LIMIT_EXCEEDED")
    assert reads == 0
    assert len(calls) == 1


@pytest.mark.anyio
async def test_concurrent_requests_admit_exactly_the_client_budget(auth: APIKeyAuth, clock: list[float]) -> None:
    app, calls = make_app(auth=auth, rate_limiter=InMemoryRateLimiter(max_requests=7))
    async with client_for(app) as client:
        responses = await asyncio.gather(*(
            client.post("/process" if i % 2 else "/another-process", json={}, headers={"x-api-key": KEY_A})
            for i in range(40)
        ))
    assert sum(response.status_code == 200 for response in responses) == 7
    assert sum(response.status_code == 429 for response in responses) == 33
    assert len(calls) == 7
    assert all("x-request-id" in response.headers for response in responses)


@pytest.mark.anyio
@pytest.mark.parametrize("blocked_stage", ["body", "handler"])
async def test_limiter_lock_is_released_before_body_and_handler(blocked_stage: str) -> None:
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        if blocked_stage == "handler" and data.get("first"):
            waiting.set()
            await release.wait()
        return JSONResponse(data)

    async def body() -> Any:
        if blocked_stage == "body":
            waiting.set()
            await release.wait()
        yield b'{"first":true}'

    app, _ = make_app(rate_limiter=InMemoryRateLimiter(max_requests=2), handler=handler)
    async with client_for(app) as client:
        first = asyncio.create_task(client.post("/process", content=body(), headers={"content-type": "application/json"}))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=3)
            second = await asyncio.wait_for(client.post("/another-process", json={}), timeout=3)
            assert second.status_code == 200
        finally:
            release.set()
            first_response = await asyncio.wait_for(first, timeout=3)
        assert first_response.status_code == 200


@pytest.mark.anyio
async def test_context_and_completion_logs_exclude_credentials_bodies_and_query(
    auth: APIKeyAuth, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="response_service")
    app, calls = make_app(auth=auth, sensitive_headers=("X-Extra-Credential",))
    secrets = [KEY_A, "bearer-secret", "proxy-secret", "cookie-secret", "extra-secret", "body-secret", "query-secret"]
    async with client_for(ResponseMiddleware(app)) as client:
        response = await client.post(
            "/process?token=query-secret", json={"private": "body-secret"},
            headers={
                "X-API-Key": KEY_A, "Authorization": "Bearer bearer-secret",
                "Proxy-Authorization": "proxy-secret", "Cookie": "session=cookie-secret",
                "X-Extra-Credential": "extra-secret", "X-Visible": "public-value",
                "X-Forwarded-For": "198.51.100.5",
            },
        )
    assert response.status_code == 200
    context = calls[0][1]
    assert all(name == name.lower() for name in context.headers)
    assert not {"authorization", "proxy-authorization", "x-api-key", "cookie", "x-extra-credential"} & context.headers.keys()
    assert context.headers["x-visible"] == "public-value"
    assert context.path == "/process"
    records = [record for record in caplog.records if record.name == "response_service"]
    assert len(records) == 1
    record = records[0]
    assert record.request_id == context.request_id
    assert record.method == "POST"
    assert record.path == "/process"
    assert record.client_ip == "203.0.113.10"
    assert record.client_id == "client-a"
    assert record.status == 200
    assert record.duration_ms >= 0
    for secret in secrets:
        assert secret not in record.getMessage()
        assert secret not in repr(context.headers)


@pytest.mark.anyio
async def test_failures_log_completion_and_safe_traceback(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="response_service")

    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        raise ValueError(data["private"])

    app, _ = make_app(handler=handler)
    response, _ = await raw_post(ResponseMiddleware(app), chunks=(b'{"private":"never-log-this-sensitive-value"}',))
    assert_error(response, 500, "INTERNAL_ERROR")
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    completions = [record for record in caplog.records if record.getMessage().startswith("request_complete")]
    assert len(errors) == len(completions) == 1
    assert "Traceback" in errors[0].getMessage()
    assert "ValueError" in errors[0].getMessage()
    assert "handler" in errors[0].getMessage()
    assert "never-log-this-sensitive-value" not in caplog.text
    assert completions[0].status == 500
    assert completions[0].request_id == response.headers["x-request-id"]


@pytest.mark.anyio
async def test_early_failure_logs_have_generated_id_and_no_authenticated_client(
    auth: APIKeyAuth, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="response_service")
    app, _ = make_app(auth=auth)
    response, _ = await raw_post(ResponseMiddleware(app))
    record = next(record for record in caplog.records if record.getMessage().startswith("request_complete"))
    assert record.status == 401
    assert record.client_id is None
    assert record.request_id == response.headers["x-request-id"]
    assert_uuid(record.request_id)


def test_configuration_requires_explicit_protection_choices() -> None:
    with pytest.raises(TypeError):
        APIGateway()
    with pytest.raises(TypeError):
        APIGateway(auth=None)
    with pytest.raises(TypeError):
        APIGateway(rate_limiter=None)
    assert APIGateway(auth=None, rate_limiter=None).max_body_bytes == 1_048_576


@pytest.mark.parametrize("keys", [{}, {"": "client"}, {" ": "client"}, {"é": "client"}, {"a\nb": "client"}, {"secret": ""}, {"secret": "  "}, {"secret": None}, {1: "client"}])
def test_auth_rejects_invalid_configuration(keys: Any) -> None:
    with pytest.raises(ValueError):
        APIKeyAuth(keys=keys)


@pytest.mark.parametrize("maximum", [0, -1, 1.5, True, "5"])
def test_limiter_rejects_invalid_request_limits(maximum: Any) -> None:
    with pytest.raises(ValueError):
        InMemoryRateLimiter(max_requests=maximum)


@pytest.mark.parametrize("window", [0, -1, float("nan"), float("inf"), True, "5"])
def test_limiter_rejects_invalid_windows(window: Any) -> None:
    with pytest.raises(ValueError):
        InMemoryRateLimiter(window_seconds=window)


@pytest.mark.parametrize("maximum", [0, -1, True, 2.5])
def test_gateway_rejects_invalid_body_limits(maximum: Any) -> None:
    with pytest.raises(ValueError):
        APIGateway(auth=None, rate_limiter=None, max_body_bytes=maximum)


@pytest.mark.parametrize("headers", [{"X-Test": "value\r\nInjected: yes"}, {"Bad Header": "x"}, {"X-Test": "\ud800"}, {"Content-Length": "0"}, {"Transfer-Encoding": "chunked"}])
def test_apierror_rejects_unsafe_response_headers(headers: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        APIError(400, "BAD", "Invalid request.", headers)


@pytest.mark.anyio
async def test_duplicate_post_registration_is_rejected_and_other_routes_are_unchanged() -> None:
    app = FastAPI()

    @app.get("/process")
    async def existing_get() -> dict[str, bool]:
        return {"existing": True}

    @app.post("/existing")
    async def existing_post() -> Any:
        raise HTTPException(418, "Original error.")

    @app.get("/validation/{number}")
    async def existing_validation(number: int) -> int:
        return number

    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        return JSONResponse(data)

    exception_handlers = dict(app.exception_handlers)
    gateway = APIGateway(auth=None, rate_limiter=None)
    gateway.register(app, path="/process", handler=handler)
    with pytest.raises(ValueError, match="already registered"):
        gateway.register(app, path="/process", handler=handler)
    with pytest.raises(ValueError, match="already registered"):
        APIGateway(auth=None, rate_limiter=None).register(app, path="/process", handler=handler)
    with pytest.raises(ValueError, match="already registered"):
        gateway.register(app, path="/existing", handler=handler)
    assert app.exception_handlers == exception_handlers
    async with client_for(app) as client:
        get = await client.get("/process")
        post = await client.post("/process", json={})
        existing = await client.post("/existing")
        validation = await client.get("/validation/not-an-int")
    assert get.json() == {"existing": True}
    assert "x-request-id" not in get.headers
    assert post.status_code == 200
    assert existing.status_code == 418
    assert existing.json() == {"detail": "Original error."}
    assert "x-request-id" not in existing.headers
    assert validation.status_code == 422
    assert "x-request-id" not in validation.headers

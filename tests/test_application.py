"""Integration tests for the public FastAPI helpers, without the demo app."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse

from api_gateway import (
    APIError,
    APIGateway,
    GatewayResponseMiddleware,
    InMemoryRateLimiter,
    RequestContext,
    install_error_handlers,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def client_for(app: FastAPI, *, raise_errors: bool = True) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=raise_errors)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_gateway_errors_separate_server_trace_and_validated_operation() -> None:
    app = FastAPI()
    app.add_middleware(GatewayResponseMiddleware)
    install_error_handlers(app)
    traces: list[str] = []

    async def conflict(data: dict[str, Any], context: RequestContext) -> Response:
        traces.append(context.request_id)
        raise APIError(409, "CONFLICT", "Already running.", {"X-Request-ID": "override"})

    gateway = APIGateway(auth=None, rate_limiter=None)
    gateway.register(app, path="/jobs", handler=conflict)
    async with client_for(app) as client:
        failed = await client.post(
            "/jobs", json={"request_id": "job-1"}, headers={"X-Request-ID": "untrusted"}
        )
        invalid = await client.post("/jobs", json={"request_id": "bad id"})

    assert failed.status_code == 409
    assert failed.json() == {
        "request_id": "job-1",
        "error": {"code": "CONFLICT", "message": "Already running.", "details": []},
    }
    assert traces == [failed.headers["x-request-id"]]
    assert UUID(traces[0]).version == 4
    assert invalid.status_code == 400
    assert invalid.json()["request_id"] is None
    assert invalid.json()["error"]["details"][0]["field"] == "/request_id"
    assert invalid.headers["x-request-id"] != traces[0]


async def test_ordinary_routes_receive_validation_details_and_http_errors() -> None:
    app = FastAPI()
    install_error_handlers(app)

    @app.post("/counts")
    async def counts(values: dict[str, int]) -> dict[str, int]:
        return values

    async with client_for(app) as client:
        invalid = await client.post("/counts", json={"a/b~c": "invalid"})
        wrong_method = await client.get("/counts")

    assert invalid.status_code == 400
    assert invalid.json()["request_id"] is None
    error = invalid.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["details"][0]["location"] == "body"
    assert error["details"][0]["field"] == "/a~1b~0c"
    assert wrong_method.status_code == 405
    assert wrong_method.json()["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert wrong_method.headers["allow"] == "POST"
    assert UUID(wrong_method.headers["x-request-id"]).version == 4


@pytest.mark.parametrize("http_errors", [True, False])
@pytest.mark.parametrize("unexpected_errors", [True, False])
async def test_independent_error_handler_opt_out(http_errors: bool, unexpected_errors: bool) -> None:
    app = FastAPI()
    app.add_middleware(GatewayResponseMiddleware, cache_control="private")

    @app.exception_handler(Exception)
    async def host_error(request: Request, exc: Exception) -> Response:
        return PlainTextResponse("Host error", status_code=503)

    @app.get("/fail")
    async def fail() -> None:
        raise RuntimeError("Private detail")

    install_error_handlers(
        app, include_http_errors=http_errors, include_unexpected_errors=unexpected_errors
    )
    async with client_for(app, raise_errors=False) as client:
        missing = await client.get("/missing")
        failed = await client.get("/fail")

    assert missing.status_code == 404
    if http_errors:
        assert missing.json()["error"]["code"] == "NOT_FOUND"
    else:
        assert missing.json() == {"detail": "Not Found"}
    if unexpected_errors:
        assert failed.status_code == 500
        assert failed.json()["error"]["code"] == "INTERNAL_ERROR"
        assert "Private detail" not in failed.text
        assert failed.headers["cache-control"] == "private"
        assert UUID(failed.headers["x-request-id"]).version == 4
    else:
        assert failed.status_code == 503
        assert failed.text == "Host error"


@pytest.mark.parametrize("policy", ["no-store", None])
async def test_middleware_applies_sse_headers_to_ordinary_routes(policy: str | None) -> None:
    app = FastAPI()
    app.add_middleware(GatewayResponseMiddleware, cache_control=policy)

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        return StreamingResponse(
            iter([b"data: hello\n\n"]), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "yes"},
        )

    async with client_for(app) as client:
        response = await client.get("/stream")
    assert response.content == b"data: hello\n\n"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["cache-control"] == (policy or "no-cache")
    assert UUID(response.headers["x-request-id"]).version == 4


async def test_empty_body_path_route_can_bypass_exhausted_gateway_quota() -> None:
    app = FastAPI()
    install_error_handlers(app)
    gateway = APIGateway(
        auth=None, rate_limiter=InMemoryRateLimiter(max_requests=1),
        operation_id_field="job_id", operation_id_required=True,
    )

    async def echo(data: dict[str, Any], context: RequestContext) -> Response:
        return JSONResponse({"data": data, "operation": context.operation_id})

    gateway.register(app, path="/jobs", handler=echo)
    gateway.register(
        app, path="/jobs/{job_id}", methods=["GET"], handler=echo,
        body_mode="none", operation_id_location="path", rate_limiter=None,
    )
    async with client_for(app) as client:
        created = await client.post("/jobs", json={"job_id": "one"})
        limited = await client.post("/jobs", json={"job_id": "two"})
        status = await client.get("/jobs/one")
        invalid = await client.request("GET", "/jobs/one", json={})

    assert created.status_code == 200
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) > 0
    assert status.status_code == 200
    assert status.json() == {"data": {}, "operation": "one"}
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "UNEXPECTED_BODY"

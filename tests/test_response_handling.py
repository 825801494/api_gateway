import asyncio
import importlib
import logging
import sys
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.background import BackgroundTask
from starlette.responses import (
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

from api_gateway import APIError, APIGateway, APIKeyAuth, RequestContext
from response_service import ResponseMiddleware, handle_api_error, handle_unexpected_error

if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["text", "binary", "empty", "redirect", "json"])
async def test_gateway_preserves_host_response_status_headers_cookies_and_background(kind: str) -> None:
    completed: list[str] = []
    responses = {
        "text": PlainTextResponse("Created!", status_code=201),
        "binary": Response(b"\x00\xff", media_type="application/octet-stream", status_code=202),
        "empty": Response(status_code=204),
        "redirect": RedirectResponse("/next", status_code=303),
        "json": JSONResponse({"accepted": True}, status_code=202),
    }
    downstream = responses[kind]
    downstream.headers["X-Request-ID"] = "host-selected"
    downstream.headers["X-Custom"] = "untouched"
    downstream.set_cookie("first", "one")
    downstream.set_cookie("second", "two")
    downstream.background = BackgroundTask(completed.append, "done")

    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        assert data == {"request_id": "incoming"}
        assert context.operation_id == "incoming"
        assert UUID(context.request_id).version == 4
        return downstream

    app = FastAPI()
    original_handlers = dict(app.exception_handlers)
    APIGateway(auth=None, rate_limiter=None).register(app, path="/process", handler=handler)
    assert app.exception_handlers == original_handlers
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/process", json={"request_id": "incoming"})
    assert response.status_code == downstream.status_code
    assert response.content == downstream.body
    assert response.headers.raw == downstream.raw_headers
    assert response.headers["x-custom"] == "untouched"
    assert UUID(response.headers["x-request-id"]).version == 4
    assert response.headers["cache-control"] == "no-store"
    assert len(response.headers.get_list("set-cookie")) == 2
    assert completed == ["done"]
    # The gateway cannot know the downstream media type in advance.
    assert "content" not in app.openapi()["paths"]["/process"]["post"]["responses"]["200"]


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["auth", "limiter", "validation", "handler"])
async def test_application_selects_error_format_and_receives_gateway_context(stage: str) -> None:
    contexts: list[RequestContext] = []

    async def error_handler(request: Request, error: APIError) -> Response:
        contexts.append(request.state.gateway_context)
        return PlainTextResponse(error.code, status_code=error.status_code, headers=error.headers)

    async def limiter(context: RequestContext) -> None:
        if stage == "limiter":
            raise APIError(429, "CUSTOM_LIMIT", "Wait.", {"Retry-After": "3"})

    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        assert stage == "handler", "Rejected input reached the downstream handler."
        raise APIError(409, "CONFLICT", "Conflict.")

    app = FastAPI(exception_handlers={APIError: error_handler})
    APIGateway(
        auth=APIKeyAuth(keys={"test-key": "client"}) if stage == "auth" else None,
        rate_limiter=limiter,
    ).register(app, path="/process", handler=handler)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/process", content=b"[1]" if stage == "validation" else b'{"request_id":"handler-id"}',
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == {"auth": 401, "limiter": 429, "validation": 400, "handler": 409}[stage]
    assert response.text == {
        "auth": "UNAUTHORIZED", "limiter": "CUSTOM_LIMIT", "validation": "INVALID_BODY", "handler": "CONFLICT",
    }[stage]
    assert response.headers["content-type"].startswith("text/plain")
    assert "x-request-id" not in response.headers
    assert len(contexts) == 1
    assert contexts[0].path == "/process"
    assert UUID(contexts[0].request_id).version == 4
    assert contexts[0].operation_id == ("handler-id" if stage == "handler" else None)
    if stage == "limiter":
        assert response.headers["retry-after"] == "3"


@pytest.mark.anyio
async def test_gateway_propagates_unexpected_handler_errors() -> None:
    failure = ValueError("Host failure")

    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        raise failure

    app = FastAPI()
    APIGateway(auth=None, rate_limiter=None).register(app, path="/process", handler=handler)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        with pytest.raises(ValueError) as caught:
            await client.post("/process", json={})
    assert caught.value is failure


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["complete", "error", "cancel"])
async def test_sse_is_not_buffered_and_lifetime_is_logged(
    outcome: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.INFO, logger="response_service")
    service = importlib.import_module("response_service")
    now = [100.0]
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: now[0]))
    first_event = asyncio.Event()
    release = asyncio.Event()
    stream_closed = asyncio.Event()
    messages: list[dict[str, Any]] = []
    # Older Starlette versions keep a receive pending to listen for disconnects.
    incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    incoming.put_nowait({"type": "http.request", "body": b'{"request_id":"stream-id"}', "more_body": False})
    failure = ValueError("Private stream failure")

    async def events() -> AsyncIterator[bytes]:
        try:
            yield b"event: update\ndata: first\n\n"
            await release.wait()
            if outcome == "error":
                raise failure
            yield b"event: update\ndata: second\n\n"
        finally:
            stream_closed.set()

    async def handler(data: dict[str, Any], context: RequestContext) -> Response:
        assert context.operation_id == "stream-id"
        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)
        if message.get("body") == b"event: update\ndata: first\n\n":
            first_event.set()

    api = FastAPI(exception_handlers={APIError: handle_api_error, Exception: handle_unexpected_error})
    APIGateway(auth=None, rate_limiter=None).register(api, path="/process", handler=handler)
    app = ResponseMiddleware(api)
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/process",
        "raw_path": b"/process", "root_path": "", "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("203.0.113.10", 1234), "server": ("test", 80),
    }
    task = asyncio.create_task(app(scope, incoming.get, send))
    try:
        await asyncio.wait_for(first_event.wait(), timeout=3)
        assert not task.done()
        assert not [record for record in caplog.records if record.getMessage().startswith("request_complete")]
        assert len(messages) == 2
        assert messages[0]["status"] == 200
        headers = dict(messages[0]["headers"])
        assert headers[b"content-type"].startswith(b"text/event-stream")
        trace_id = headers[b"x-request-id"].decode("ascii")
        assert UUID(trace_id).version == 4
        assert headers[b"cache-control"] == b"no-store"
        assert headers[b"x-accel-buffering"] == b"no"
        now[0] = 102.5
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release.set()
            if outcome == "error":
                with pytest.raises((ValueError, ExceptionGroup)) as caught:
                    await asyncio.wait_for(task, timeout=3)
                # A task group may wrap the single exception from the generator.
                if isinstance(caught.value, ExceptionGroup):
                    assert caught.value.exceptions == (failure,)
                else:
                    assert caught.value is failure
            else:
                await asyncio.wait_for(task, timeout=3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert stream_closed.is_set()
    assert len([message for message in messages if message["type"] == "http.response.start"]) == 1
    if outcome == "complete":
        assert messages[2]["body"] == b"event: update\ndata: second\n\n"
        assert messages[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    else:
        assert len(messages) == 2  # No replacement JSON error or second response.
    record = next(record for record in caplog.records if record.getMessage().startswith("request_complete"))
    assert record.request_id == trace_id
    assert record.duration_ms == 2500
    assert record.status == 200
    assert record.response_complete is (outcome == "complete")
    assert "Private stream failure" not in caplog.text


@pytest.mark.anyio
async def test_main_keeps_json_demo_and_delegates_response_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_KEY", "demo-test-key")
    demo = importlib.import_module("main")
    payload = {"request_id": "main-test", "message": "hello"}
    transport = httpx.ASGITransport(app=demo.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        rejected = await client.post("/process", json=payload)
        assert rejected.status_code == 401
        assert rejected.json()["error"]["code"] == "UNAUTHORIZED"
        assert rejected.json()["request_id"] == rejected.headers["x-request-id"]
        assert UUID(rejected.headers["x-request-id"]).version == 4

        echoed = await client.post("/process", json=payload, headers={"X-API-Key": "demo-test-key"})
        assert echoed.status_code == 200
        assert echoed.json() == payload
        assert UUID(echoed.headers["x-request-id"]).version == 4

        async def downstream(data: dict[str, Any], context: RequestContext) -> Response:
            assert data == payload
            assert context.client_id == "demo-client"
            assert context.operation_id == "main-test"
            return PlainTextResponse("Accepted", status_code=202)

        monkeypatch.setattr(demo, "handle_response", downstream)
        changed = await client.post("/process", json=payload, headers={"X-API-Key": "demo-test-key"})
    assert changed.status_code == 202
    assert changed.text == "Accepted"
    assert changed.headers["content-type"].startswith("text/plain")
    assert UUID(changed.headers["x-request-id"]).version == 4
    assert changed.headers["x-request-id"] != echoed.headers["x-request-id"]

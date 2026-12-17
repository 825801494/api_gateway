"""Public route descriptions and credentials passed to the gateway."""

from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.responses import JSONResponse

from api_gateway import APIGateway, APIKeyAuth, RequestContext, install_error_handlers


async def echo(data: dict[str, Any], context: RequestContext) -> JSONResponse:
    return JSONResponse({"client": context.client_id, "params": context.path_params})


def test_openapi_describes_methods_and_inputs_without_assuming_a_response_model() -> None:
    app = FastAPI()
    gateway = APIGateway(
        auth=None, rate_limiter=None, operation_id_required=True, operation_id_field="job_id"
    )
    gateway.register(app, path="/clients/{client:int}", handler=echo, methods=["POST", "PUT"])
    gateway.register(
        app, path="/jobs/{job_id}", handler=echo, methods=["GET"],
        body_mode="none", operation_id_location="path",
    )
    paths = app.openapi()["paths"]
    methods = paths["/clients/{client}"]
    assert methods["post"]["operationId"] != methods["put"]["operationId"]
    for operation in methods.values():
        assert operation["parameters"] == [{
            "name": "client", "in": "path", "required": True, "schema": {"type": "integer"}
        }]
        body = operation["requestBody"]
        assert body["required"] is True
        schema = body["content"]["application/json"]["schema"]
        assert schema["type"] == "object"
        assert schema["required"] == ["job_id"]
        assert schema["properties"]["job_id"]["type"] == "string"
        assert "content" not in operation["responses"]["200"]
        assert "security" not in operation
    status = paths["/jobs/{job_id}"]["get"]
    assert "requestBody" not in status
    assert status["parameters"][0]["name"] == "job_id"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("bearer", [False, True])
async def test_builtin_credentials_are_documented_and_excluded_from_context(bearer: bool) -> None:
    app = FastAPI()
    install_error_handlers(app)
    header = "Authorization" if bearer else "X-Client-Secret"
    secret = "demo-test-token"
    auth = APIKeyAuth(
        keys={secret: "client"}, header_name=header, scheme="bearer" if bearer else "header"
    )
    seen = []

    async def limiter(context: RequestContext) -> None:
        seen.append(context.headers)

    gateway = APIGateway(auth=auth, rate_limiter=limiter, sensitive_headers=["X-Other"])
    gateway.register(app, path="/clients/{client:int}", handler=echo)
    spec = app.openapi()
    operation = spec["paths"]["/clients/{client}"]["post"]
    name, = operation["security"][0]
    scheme = spec["components"]["securitySchemes"][name]
    assert secret not in str(spec)
    if bearer:
        assert scheme == {"type": "http", "scheme": "bearer"}
    else:
        assert scheme == {"type": "apiKey", "in": "header", "name": header.lower()}

    value = f"Bearer {secret}" if bearer else secret
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        missing = await client.post("/clients/1", content=b"invalid")
        duplicate = await client.post("/clients/1", headers=[(header, value)] * 2, json={})
        ok = await client.post(
            "/clients/1", headers={header: value, "X-Other": "redact", "X-Public": "ok"}, json={}
        )
    for response in (missing, duplicate):
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "UNAUTHORIZED"
        assert response.headers["www-authenticate"] == ("Bearer" if bearer else "APIKey")
    assert ok.json() == {"client": "client", "params": {"client": 1}}
    assert len(seen) == 1
    assert header.lower() not in seen[0] and "x-other" not in seen[0]
    assert seen[0]["x-public"] == "ok"

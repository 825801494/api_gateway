# api_gateway

`api_gateway` adds authentication, rate limiting and strict request validation to
FastAPI routes. Your application chooses the routes, validates business fields
and returns a Starlette response, including streaming responses.

## Installation

Use Python 3.10 or later. Install from a checkout or from a built wheel.

```bash
python -m pip install .
# Alternatively, install the wheel in a consuming project
python -m pip install /path/to/api_gateway-0.1.0-py3-none-any.whl
```

## Quick start

Save this as `app.py` in your application.

```python
import os

from fastapi import FastAPI
from starlette.responses import JSONResponse

from api_gateway import (
    APIGateway, APIKeyAuth, GatewayResponseMiddleware,
    InMemoryRateLimiter, RequestContext, install_error_handlers,
)

app = FastAPI()
app.add_middleware(GatewayResponseMiddleware)
install_error_handlers(app)


async def process(data: dict, context: RequestContext) -> JSONResponse:
    return JSONResponse({"data": data})


gateway = APIGateway(
    auth=APIKeyAuth(keys={os.environ["API_KEY"]: "my-client"}),
    rate_limiter=InMemoryRateLimiter(max_requests=60, window_seconds=60),
)
gateway.register(app, path="/v1/process", handler=process)
```

Set `API_KEY` in both terminals. To run locally with Uvicorn, install it in
your application environment and start the server.

```bash
python -m pip install uvicorn
python -m uvicorn app:app
```

In the second terminal, send a request.

```bash
curl http://127.0.0.1:8000/v1/process \
  -H "X-API-Key: ${API_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"message":"hello"}'
```

The example returns `200 OK` with `{"data":{"message":"hello"}}`.

## Route registration

Call `gateway.register(app, path=..., handler=...)` before serving requests.

| Argument | Default | Meaning |
|---|---|---|
| `path` | Required | Path starting with `/`, optionally with FastAPI path parameters |
| `handler` | Required | Async `(data: dict, context: RequestContext) -> Response` |
| `methods` | `("POST",)` | HTTP methods |
| `body_mode` | `"json"` | `"json"` requires an object. `"none"` requires an empty body and passes `{}` |
| `operation_id_location` | `"body"` | Read the operation ID from `"body"` or `"path"` |
| `rate_limiter` | Gateway limiter | Override the limiter for this route or pass `None` to disable it |

JSON routes accept UTF-8 `application/json` with optional `charset=utf-8` and
absent or `identity` content encoding. Duplicate keys, nonfinite numbers, invalid
Unicode and non-object bodies are rejected. Empty-body routes need no content type.

OpenAPI describes path parameters, JSON object bodies and built-in authentication.
The handler owns the business schema and response format.

## Gateway configuration

Pass these keyword arguments to `APIGateway`.

| Argument | Default | Meaning |
|---|---|---|
| `auth` | Required | Async `(request: Request) -> str` returning a client ID, or `None` to disable |
| `rate_limiter` | Required | Async `(context: RequestContext) -> None`, or `None` to disable |
| `max_body_bytes` | `1_048_576` | Maximum request body size in bytes |
| `allow_query_params` | `True` | Accept query strings |
| `forbidden_headers` | `()` | Header names to reject |
| `sensitive_headers` | `()` | Additional header names to exclude from the context |
| `operation_id_field` | `"request_id"` | Body field or path parameter. `None` disables extraction |
| `operation_id_pattern` | `[A-Za-z0-9._:-]{1,128}` | Full-match regular expression for operation IDs |
| `operation_id_required` | `False` | Require a valid operation ID |
| `cache_control` | `"no-store"` | Cache policy. `None` preserves the handler's policy |

`APIKeyAuth(keys={key: client_id})` reads `X-API-Key`. Use `scheme="bearer"` for
`Authorization: Bearer <key>` or `header_name="X-Custom-Key"` for a custom key header.
The gateway excludes that header from `context.headers` automatically. Custom
authentication hooks must leave the body unread. List any extra credentials
they use in `sensitive_headers`.

`InMemoryRateLimiter` counts admissions by client ID or connection IP, including
requests that fail later validation. Sharing an instance shares quotas across
routes within one process. For multiple workers or replicas, supply a limiter
that uses shared storage.

## Request context and responses

- `context.request_id` is a server-generated UUID returned in `X-Request-ID`.
- `context.operation_id` is the client-supplied operation ID or `None`. When
  supplied, it must be a non-null string matching the pattern, even if optional.
  The gateway passes the original JSON fields to the handler unchanged.
- `client_id`, `client_ip`, `method`, `path`, `route`, `path_params`, `query_params`
  and `headers` provide request metadata. Query pairs preserve repeated keys.
  Header names are lowercase and credential headers are filtered.

Handlers can return `JSONResponse`, `StreamingResponse` or any Starlette `Response`.
Gateway responses default to `Cache-Control: no-store`. SSE responses receive
`X-Accel-Buffering: no`. The optional `GatewayResponseMiddleware` applies these
headers to other routes too. Set `cache_control=None` on both the middleware
and the gateway to preserve the application's cache policy.

## Errors

Hooks and handlers can raise `APIError(status_code, code, message, headers=None, *, details=None)`.
Install `install_error_handlers(app)` or register your own `APIError` handler.
The built-in handlers return errors like this one for a missing API key.

```json
{
  "request_id": null,
  "error": {"code": "UNAUTHORIZED", "message": "Authentication failed.", "details": []}
}
```

The error body's `request_id` is the validated **operation ID** or `null`.
The server UUID stays in `X-Request-ID`. Details contain `location`, `field`,
`code` and `message`. Body fields use JSON Pointers.

Common errors include `400` invalid input, `401` authentication failure,
`413` oversized body, `415` unsupported media type or encoding, `422` forbidden
header and `429` rate limit with `Retry-After` in seconds.

The installer replaces application-wide error handlers for `APIError`, request
validation, HTTP errors and unexpected exceptions. Pass `include_http_errors=False`
or `include_unexpected_errors=False` to preserve those handlers. Use `debug=False`
for generic JSON 500 responses. A stream that has already started must report
its own errors.

## Development

From the checkout, install the editable library, demo and test tools, then
run the tests and build a wheel and source archive in `dist/`.

```bash
python -m pip install -r requirements.txt
python -m pytest
python -m build
```

The bundled demo uses `POST /process` and echoes the input directly. Set
`API_KEY` in the environment or a local `.env` at the repository root.
Run `python -m uvicorn --app-dir examples main:app` and, in a second terminal,
`python tests/test_simple.py` to check the local server.

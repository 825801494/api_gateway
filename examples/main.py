"""Run from the project root with: uvicorn --app-dir examples main:app."""

import logging
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from dotenv import load_dotenv
from starlette.responses import Response

from api_gateway import APIError, APIGateway, APIKeyAuth, InMemoryRateLimiter, RequestContext
from response_service import (
    ResponseMiddleware,
    handle_api_error,
    handle_response,
    handle_unexpected_error,
)


load_dotenv(Path(__file__).resolve().parents[1] / ".env")
logging.basicConfig(level=logging.INFO)

api = FastAPI(exception_handlers={
    APIError: handle_api_error,
    Exception: handle_unexpected_error,
})

gateway = APIGateway(
    auth=APIKeyAuth(keys={os.environ["API_KEY"]: "demo-client"}),
    rate_limiter=InMemoryRateLimiter(max_requests=60, window_seconds=60),
    max_body_bytes=1_048_576,
)


async def handler(data: dict[str, Any], context: RequestContext) -> Response:
    """Pass validated input to the module that owns the response."""
    return await handle_response(data, context)


gateway.register(api, path="/process", handler=handler)
# Wrap outside FastAPI so application-generated errors are logged as well.
app = ResponseMiddleware(api)

"""Describe gateway inputs without asking FastAPI to parse the body."""

import re
from typing import Any

from fastapi.security import APIKeyHeader, HTTPBearer
from starlette.convertors import FloatConvertor, IntegerConvertor, UUIDConvertor
from starlette.routing import compile_path

from .auth import APIKeyAuth


def security_scheme(auth: APIKeyAuth) -> APIKeyHeader | HTTPBearer:
    # The gateway authenticates the original headers and owns all error responses.
    if auth.scheme == "bearer":
        return HTTPBearer(scheme_name="GatewayBearer", auto_error=False)
    # Escape punctuation outside OpenAPI component names without merging two headers.
    suffix = re.sub(r"[^a-z0-9.-]", lambda m: f"_{ord(m[0]):02x}", auth.header_name)
    return APIKeyHeader(
        name=auth.header_name, scheme_name=f"GatewayKey.{suffix}", auto_error=False
    )


def request_metadata(
    path: str, *, json_body: bool, operation_field: str | None, required: bool
) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    _, _, converters = compile_path(path)
    if converters:
        types = {
            IntegerConvertor: {"type": "integer"},
            FloatConvertor: {"type": "number"},
            UUIDConvertor: {"type": "string", "format": "uuid"},
        }
        metadata["parameters"] = [
            {
                "in": "path", "name": name, "required": True,
                "schema": types.get(type(converter), {"type": "string"}),
            }
            for name, converter in converters.items()
        ]
    if json_body:
        schema: dict[str, Any] = {"type": "object", "additionalProperties": True}
        if operation_field is not None:
            schema["properties"] = {operation_field: {"type": "string"}}
            if required:
                schema["required"] = [operation_field]
        metadata["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": schema}},
        }
    return metadata

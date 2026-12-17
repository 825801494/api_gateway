"""API-key authentication with host-supplied credentials."""

import re
import secrets
from collections.abc import Mapping

from fastapi import Request

from .exceptions import APIError


class APIKeyAuth:
    """Map a configured API key to its client identity.

    ``scheme="header"`` preserves the default ``X-API-Key`` protocol; use
    ``header_name`` to choose a different field. ``scheme="bearer"`` reads one
    ``Authorization: Bearer <key>`` field and returns a ``Bearer`` challenge on
    failure. The Bearer scheme name is case-insensitive, while keys are always
    case-sensitive. Multiple fields, combined credentials and malformed Bearer
    tokens are rejected.

    Header-mode secrets are printable ASCII without spaces. Bearer secrets must
    additionally follow the token syntax from RFC 6750. Several secrets can map
    to the same client ID, for example during key rotation. Every configured key
    is compared even after a match; credentials are never included in errors.
    """

    _HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
    _BEARER_TOKEN = re.compile(r"[A-Za-z0-9\-._~+/]+=*")
    _BEARER_CREDENTIAL = re.compile(r"(?i:Bearer) +([A-Za-z0-9\-._~+/]+=*)")

    def __init__(
        self,
        *,
        keys: Mapping[str, str],
        scheme: str = "header",
        header_name: str | None = None,
    ) -> None:
        if not isinstance(scheme, str) or scheme.lower() not in {"header", "bearer"}:
            raise ValueError("scheme must be 'header' or 'bearer'.")
        self.scheme = scheme.lower()
        if header_name is None:
            header_name = "Authorization" if self.scheme == "bearer" else "X-API-Key"
        if not isinstance(header_name, str) or not self._HEADER_NAME.fullmatch(header_name):
            raise ValueError("header_name must be a valid HTTP header name.")
        if self.scheme == "bearer" and header_name.lower() != "authorization":
            raise ValueError("Bearer authentication must use the Authorization header.")
        self.header_name = header_name.lower()

        if not isinstance(keys, Mapping) or not keys:
            raise ValueError("At least one API key must be configured.")

        configured: list[tuple[bytes, str]] = []
        for secret, client_id in keys.items():
            if not isinstance(secret, str) or not secret or any(
                not 33 <= ord(char) <= 126 for char in secret
            ):
                raise ValueError("API keys must be non-empty printable ASCII without spaces.")
            if self.scheme == "bearer" and not self._BEARER_TOKEN.fullmatch(secret):
                raise ValueError("Bearer API keys must follow the RFC 6750 token syntax.")
            if not isinstance(client_id, str) or not client_id.strip():
                raise ValueError("Each API key must map to a non-empty client ID.")
            configured.append((secret.encode("ascii"), client_id))
        self._keys = tuple(configured)

    async def __call__(self, request: Request) -> str:
        values = request.headers.getlist(self.header_name)
        if len(values) != 1 or not values[0].strip():
            raise self._unauthorized()
        credential = values[0]
        if self.scheme == "bearer":
            matched = self._BEARER_CREDENTIAL.fullmatch(credential)
            if matched is None:
                raise self._unauthorized()
            credential = matched.group(1)
        try:
            supplied = credential.encode("ascii")
        except UnicodeEncodeError:
            raise self._unauthorized() from None

        client_id: str | None = None
        # Compare every configured key, including after a match.
        for expected, identity in self._keys:
            if secrets.compare_digest(supplied, expected):
                client_id = identity
        if client_id is None:
            raise self._unauthorized()
        return client_id

    def _unauthorized(self) -> APIError:
        return APIError(
            401,
            "UNAUTHORIZED",
            "Authentication failed.",
            headers={"WWW-Authenticate": "Bearer" if self.scheme == "bearer" else "APIKey"},
        )

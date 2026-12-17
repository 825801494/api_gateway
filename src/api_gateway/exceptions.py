"""Intentional, public errors raised by gateway components or host handlers."""

import re


_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_RESERVED_HEADERS = {
    "connection",
    "content-encoding",
    "content-length",
    "content-type",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_DETAIL_FIELDS = frozenset({"location", "field", "code", "message"})
_DETAIL_LOCATIONS = frozenset({"body", "path", "header", "query"})


class APIError(Exception):
    """An intentional HTTP error whose message is safe to show to callers.

    The host application's exception handler chooses the response format.
    Headers must be valid HTTP fields and cannot control response framing.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
        *,
        details: list[dict[str, str]] | None = None,
    ) -> None:
        if type(status_code) is not int or not 400 <= status_code <= 599:
            raise ValueError("APIError status_code must be an integer from 400 to 599.")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("APIError code must be a non-empty string.")
        if not isinstance(message, str) or not message.strip():
            raise ValueError("APIError message must be a non-empty string.")

        safe_details: list[dict[str, str]] = []
        if details is not None:
            if not isinstance(details, list):
                raise ValueError("APIError details must be a list of field errors.")
            for detail in details:
                if not isinstance(detail, dict) or set(detail) != _DETAIL_FIELDS:
                    raise ValueError(
                        "Each APIError detail must contain location, field, code and message."
                    )
                if not all(isinstance(value, str) for value in detail.values()):
                    raise ValueError("APIError detail values must be strings.")
                if detail["location"] not in _DETAIL_LOCATIONS:
                    raise ValueError("Invalid APIError detail location.")
                if not detail["code"].strip() or not detail["message"].strip():
                    raise ValueError("APIError detail code and message must not be empty.")
                safe_details.append(dict(detail))

        safe_headers: dict[str, str] = {}
        for name, value in (headers or {}).items():
            if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name):
                raise ValueError("Invalid APIError header name.")
            if name.lower() in _RESERVED_HEADERS:
                raise ValueError("APIError headers cannot control response framing.")
            if not isinstance(value, str) or any(
                ord(char) < 32 or ord(char) == 127 or ord(char) > 255
                for char in value
            ):
                raise ValueError("Invalid APIError header value.")
            safe_headers[name.lower()] = value

        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = safe_headers
        self.details = safe_details

    def to_dict(self) -> dict[str, str | list[dict[str, str]]]:
        """Return the public error object without HTTP or request metadata."""
        return {
            "code": self.code,
            "message": self.message,
            "details": [dict(detail) for detail in self.details],
        }

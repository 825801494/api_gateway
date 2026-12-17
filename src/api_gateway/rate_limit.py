"""A process-local sliding-window quota, shared by all users of one instance."""

import asyncio
import math
import time
from collections import OrderedDict, deque

from .context import RequestContext
from .exceptions import APIError


class InMemoryRateLimiter:
    """Count admissions using monotonic time; reclaim idle buckets on each call.

    Each instance owns one quota for every client ID (or client IP when no ID is
    available). Sharing an instance across routes shares their quota; use separate
    instances for independent route quotas. Failed admissions do not consume a
    slot. A rejection raises ``APIError(429, error_code, ...)`` and includes a
    positive integer ``Retry-After`` value. ``error_code`` defaults to the original
    ``RATE_LIMIT_EXCEEDED`` and can be changed to match a host API's error protocol.

    Share an instance within one application/event loop. State is neither durable
    nor shared between worker processes; inject a shared-state hook if needed.
    """

    def __init__(
        self,
        max_requests: int = 60,
        window_seconds: float = 60,
        *,
        error_code: str = "RATE_LIMIT_EXCEEDED",
    ) -> None:
        if type(max_requests) is not int or max_requests <= 0:
            raise ValueError("max_requests must be a positive integer.")
        if (
            isinstance(window_seconds, bool)
            or not isinstance(window_seconds, (int, float))
            or not math.isfinite(window_seconds)
            or window_seconds <= 0
        ):
            raise ValueError("window_seconds must be positive and finite.")
        if not isinstance(error_code, str) or not error_code.strip():
            raise ValueError("error_code must be a non-empty string.")
        self.max_requests = max_requests
        self.window_seconds = float(window_seconds)
        self.error_code = error_code
        self._lock = asyncio.Lock()
        self._buckets: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()

    async def __call__(self, context: RequestContext) -> None:
        if context.client_id is not None:
            identity = ("client", context.client_id)
        elif context.client_ip:
            identity = ("ip", context.client_ip)
        else:
            identity = ("anonymous", "")

        async with self._lock:
            now = time.monotonic()
            cutoff = now - self.window_seconds

            # Buckets are ordered by last admission, so cleanup needs no full scan.
            while self._buckets:
                oldest = next(iter(self._buckets))
                if self._buckets[oldest][-1] > cutoff:
                    break
                self._buckets.popitem(last=False)

            timestamps = self._buckets.get(identity)
            if timestamps is None:
                timestamps = deque()
            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()

            if len(timestamps) >= self.max_requests:
                retry_after = max(1, math.ceil(timestamps[0] + self.window_seconds - now))
                raise APIError(
                    429,
                    self.error_code,
                    "Too many requests.",
                    headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
                )

            timestamps.append(now)
            self._buckets[identity] = timestamps
            self._buckets.move_to_end(identity)

"""Retry transient failures during exchange GET requests."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import httpx


T = TypeVar("T")
READ_RETRY_DELAYS = (0.25, 0.5)
TRANSIENT_READ_ERRORS = (
    httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError,
)


async def retry_read_get(send: Callable[[], Awaitable[T]]) -> T:
    for delay in READ_RETRY_DELAYS:
        try:
            return await send()
        except TRANSIENT_READ_ERRORS:
            await asyncio.sleep(delay)
    return await send()


def optional_reader(
    is_fatal: Callable[[Exception], bool], warnings: list[str], failed_fields: list[str],
) -> Callable[[str, Awaitable[Any], Any], Awaitable[Any]]:
    """Keep the adapter's fatal-error policy and flag unavailable optional fields."""
    async def read(name: str, request: Awaitable[Any], default: Any) -> Any:
        try:
            return await request
        except Exception as exc:
            if is_fatal(exc):
                raise
            warnings.append(f"{name}: {exc}")
            failed_fields.append(name)
            return default

    return read

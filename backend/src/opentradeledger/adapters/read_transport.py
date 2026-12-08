"""Retry transient failures during exchange GET requests."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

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

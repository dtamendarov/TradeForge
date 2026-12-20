"""Preserve the final transport outcome across the shared client's retries."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import httpx


@dataclass
class Attempt:
    timed_out: bool = False


last_attempt = ContextVar("intake_attempt", default=None)


@contextmanager
def observe():
    state = last_attempt.get()
    try:
        yield
    except (httpx.TimeoutException, TimeoutError, asyncio.CancelledError):
        # The client's asyncio.timeout cancels the in-flight transport.
        # Always propagate; only a terminal provider failure is mapped to HTTP 504.
        if state is not None:
            state.timed_out = True
        raise


class ObservedStream(httpx.AsyncByteStream):
    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        with observe():
            async for chunk in self.stream:
                yield chunk

    async def aclose(self):
        await self.stream.aclose()


class IntakeTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner):
        self.inner = inner if inner is not None else httpx.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request):
        state = last_attempt.get()
        if state is not None:
            state.timed_out = False
        with observe():
            response = await self.inner.handle_async_request(request)
            response.stream = ObservedStream(response.stream)
            return response

    async def aclose(self):
        await self.inner.aclose()

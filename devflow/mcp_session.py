"""Persistent StellarCode MCP session for bursts of calls (orchestrator runs, bulk backlog).

`call_tool` in devflow.stellar opens a new streamable-HTTP session per call (initialize + call +
close = several HTTP requests). Production StellarCode rate-limits /mcp per IP, so bursts hit 429.
McpSession keeps one session open on a background event loop, exposes a sync `call()`, and on a
429 or a dropped session waits with backoff and reconnects once per attempt.
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any, Callable

from .stellar import RATE_LIMIT_HINT, StellarError, is_rate_limited, parse_tool_result

SleepFn = Callable[[float], None]


class McpSession:
    def __init__(self, url: str, token: str, client_name: str = "devflow-cli", *, retries: int = 3, backoff_s: float = 5.0,
                 min_interval_s: float = 0.0, sleep: SleepFn = time.sleep):
        self.url, self.token, self.client_name = url, token, client_name
        self.retries, self.backoff_s, self.min_interval_s = retries, backoff_s, min_interval_s
        self._sleep = sleep
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._session = None
        self._stack = None
        self._lock = threading.Lock()
        self._last_call = 0.0
        self.requests = 0

    # ── lifecycle ──
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._loop.run_forever, name="devflow-mcp", daemon=True)
            self._thread.start()
        return self._loop

    def _run(self, coro, timeout: float = 120.0):
        return asyncio.run_coroutine_threadsafe(coro, self._ensure_loop()).result(timeout)

    async def _open(self) -> None:
        from contextlib import AsyncExitStack

        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        headers = {"Authorization": f"Bearer {self.token}", "X-MCP-Client": self.client_name, "X-Request-Id": f"devflow-{os.getpid()}-session"}
        stack = AsyncExitStack()
        streams = await stack.enter_async_context(streamablehttp_client(self.url, headers=headers))
        session = await stack.enter_async_context(ClientSession(streams[0], streams[1]))
        await session.initialize()
        self._stack, self._session = stack, session

    async def _close(self) -> None:
        stack, self._stack, self._session = self._stack, None, None
        if stack is not None:
            try:
                await stack.aclose()
            except Exception:  # noqa: BLE001 - closing a broken session must not mask the real error
                pass

    def close(self) -> None:
        if self._loop is None:
            return
        try:
            self._run(self._close(), timeout=15)
        except Exception:  # noqa: BLE001
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(timeout=5)
        self._loop = None

    def __enter__(self) -> "McpSession":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ── calls ──
    async def _call(self, tool: str, arguments: dict[str, Any]):
        if self._session is None:
            await self._open()
        return await self._session.call_tool(tool, arguments=arguments)

    async def _list(self):
        if self._session is None:
            await self._open()
        return await self._session.list_tools()

    def _with_retry(self, label: str, make):
        with self._lock:
            last: BaseException | None = None
            for attempt in range(self.retries + 1):
                wait = self.min_interval_s - (time.monotonic() - self._last_call)
                if wait > 0:
                    self._sleep(wait)
                try:
                    self.requests += 1
                    result = self._run(make())
                    self._last_call = time.monotonic()
                    return result
                except StellarError:
                    raise
                except Exception as exc:  # noqa: BLE001 - transport errors are normalized below
                    last = exc
                    self._run(self._close(), timeout=15)
                    if attempt < self.retries:
                        self._sleep(self.backoff_s * (2 ** attempt))
            if last is not None and is_rate_limited(last):
                raise StellarError(f"{RATE_LIMIT_HINT} ({label})") from last
            raise StellarError(f"StellarCode MCP call failed for {label}: {last}") from last

    def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        result = self._with_retry(tool, lambda: self._call(tool, arguments or {}))
        return parse_tool_result(result)

    def list_tools(self) -> list[str]:
        result = self._with_retry("list_tools", self._list)
        return sorted(t.name for t in getattr(result, "tools", []) or [])

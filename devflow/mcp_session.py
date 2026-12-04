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

from .domains import modern_url
from .stellar import RATE_LIMIT_HINT, StellarError, is_rate_limited, parse_tool_result

SleepFn = Callable[[float], None]


def _is_protocol_error(exc: BaseException) -> bool:
    return type(exc).__name__ == "McpError"


class McpSession:
    """One long-lived worker task owns the MCP session (anyio requires entering and exiting the
    transport contexts in the same task); sync callers submit requests through a queue."""

    def __init__(self, url: str, token: str, client_name: str = "devflow-cli", *, retries: int = 3, backoff_s: float = 5.0,
                 min_interval_s: float = 0.0, call_timeout_s: float = 120.0, sleep: SleepFn = time.sleep):
        self.url, self.token, self.client_name = modern_url(url), token, client_name
        self.retries, self.backoff_s, self.min_interval_s, self.call_timeout_s = retries, backoff_s, min_interval_s, call_timeout_s
        self._sleep = sleep
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._queue: asyncio.Queue | None = None
        self._worker: asyncio.Future | None = None
        self._lock = threading.Lock()
        self._last_call = 0.0
        self.requests = 0
        self.opened = 0

    # ── event loop thread ──
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._loop.run_forever, name="devflow-mcp", daemon=True)
            self._thread.start()
        return self._loop

    # ── session worker (overridable in tests) ──
    async def _serve(self, queue: asyncio.Queue) -> None:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        headers = {"Authorization": f"Bearer {self.token}", "X-MCP-Client": self.client_name, "X-Request-Id": f"devflow-{os.getpid()}-session"}
        async with streamablehttp_client(self.url, headers=headers) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                await self._loop_requests(queue, session)

    async def _loop_requests(self, queue: asyncio.Queue, session: Any) -> None:
        self.opened += 1
        while True:
            item = await queue.get()
            if item is None:
                return
            kind, tool, arguments, fut = item
            try:
                if kind == "list":
                    res = await session.list_tools()
                else:
                    res = await session.call_tool(tool, arguments=arguments)
                if not fut.done():
                    fut.set_result(res)
            except Exception as exc:  # noqa: BLE001 - surfaced to the caller
                if not fut.done():
                    fut.set_exception(exc)
                if _is_protocol_error(exc):
                    continue  # the session is still healthy
                raise  # transport failure: the session is rebuilt on the next attempt

    async def _submit(self, kind: str, tool: str, arguments: dict[str, Any]):
        if self._worker is None or self._worker.done():
            self._queue = asyncio.Queue()
            queue = self._queue
            self._worker = asyncio.ensure_future(self._serve(queue))
        fut = asyncio.get_running_loop().create_future()
        await self._queue.put((kind, tool, arguments, fut))
        worker = self._worker
        done, _ = await asyncio.wait({fut, worker}, return_when=asyncio.FIRST_COMPLETED)
        if fut in done:
            return fut.result()
        # Worker died before answering (connection/initialize error): propagate its exception.
        exc = worker.exception() if not worker.cancelled() else RuntimeError("MCP session cancelled")
        raise exc or RuntimeError("MCP session closed")

    async def _shutdown(self) -> None:
        if self._worker is not None and not self._worker.done() and self._queue is not None:
            await self._queue.put(None)
            try:
                await asyncio.wait_for(asyncio.shield(self._worker), 10)
            except Exception:  # noqa: BLE001
                self._worker.cancel()
        self._worker = None

    def _run(self, coro, timeout: float | None = None):
        return asyncio.run_coroutine_threadsafe(coro, self._ensure_loop()).result(timeout or self.call_timeout_s)

    async def _finalize(self) -> None:
        """Stop the worker, then cancel leftovers (httpx streams) and close async generators so the
        loop shuts down without 'Task was destroyed but it is pending' warnings."""
        await self._shutdown()
        current = asyncio.current_task()
        pending = [t for t in asyncio.all_tasks() if t is not current]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.get_running_loop().shutdown_asyncgens()

    def close(self) -> None:
        if self._loop is None:
            return
        loop = self._loop
        try:
            self._run(self._finalize(), timeout=15)
        except Exception:  # noqa: BLE001
            pass
        loop.call_soon_threadsafe(loop.stop)
        if self._thread:
            self._thread.join(timeout=5)
        if not loop.is_running():
            loop.close()
        self._loop = None
        self._thread = None

    def __enter__(self) -> "McpSession":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ── calls ──
    def _with_retry(self, label: str, kind: str, tool: str, arguments: dict[str, Any]):
        with self._lock:
            last: BaseException | None = None
            for attempt in range(self.retries + 1):
                wait = self.min_interval_s - (time.monotonic() - self._last_call)
                if wait > 0:
                    self._sleep(wait)
                try:
                    self.requests += 1
                    result = self._run(self._submit(kind, tool, arguments))
                    self._last_call = time.monotonic()
                    return result
                except Exception as exc:  # noqa: BLE001 - transport errors are normalized below
                    if _is_protocol_error(exc):
                        # JSON-RPC error from the server (unknown tool, bad params): deterministic, no retry.
                        self._last_call = time.monotonic()
                        raise StellarError(f"StellarCode MCP error for {label}: {exc}") from exc
                    last = exc
                    try:
                        self._run(self._shutdown(), timeout=15)
                    except Exception:  # noqa: BLE001
                        self._worker = None
                    if attempt < self.retries:
                        self._sleep(self.backoff_s * (2 ** attempt))
            if last is not None and is_rate_limited(last):
                raise StellarError(f"{RATE_LIMIT_HINT} ({label})") from last
            raise StellarError(f"StellarCode MCP call failed for {label}: {last}") from last

    def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return parse_tool_result(self._with_retry(tool, "call", tool, arguments or {}))

    def list_tools(self) -> list[str]:
        result = self._with_retry("list_tools", "list", "", {})
        return sorted(t.name for t in getattr(result, "tools", []) or [])

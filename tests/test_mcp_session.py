from __future__ import annotations

import asyncio
import types

import pytest

from devflow.mcp_session import McpSession
from devflow.stellar import StellarError, is_rate_limited


class Http429(Exception):
    def __init__(self):
        super().__init__("Client error '429 Too Many Requests'")
        self.response = types.SimpleNamespace(status_code=429)


class FakeMcp:
    """Fake ClientSession; raises queued failures on call_tool."""

    def __init__(self, owner):
        self.owner = owner

    async def call_tool(self, tool, arguments):
        if self.owner.failures:
            raise self.owner.failures.pop(0)
        if self.owner.tool_error:
            return types.SimpleNamespace(isError=True, content=[types.SimpleNamespace(text="Forbidden")])
        return types.SimpleNamespace(isError=False, structuredContent={"tool": tool, **arguments}, content=[])

    async def list_tools(self):
        return types.SimpleNamespace(tools=[types.SimpleNamespace(name="b"), types.SimpleNamespace(name="a")])


class FakeSession(McpSession):
    def __init__(self, failures=(), tool_error=False, open_failures=(), **kw):
        super().__init__("https://x/mcp", "t", sleep=self._record, **kw)
        self.failures, self.tool_error, self.open_failures = list(failures), tool_error, list(open_failures)
        self.slept, self.tasks = [], set()

    def _record(self, s):
        self.slept.append(s)

    async def _serve(self, queue):
        self.tasks.add(id(asyncio.current_task()))
        if self.open_failures:
            raise self.open_failures.pop(0)
        await self._loop_requests(queue, FakeMcp(self))


def test_reuses_one_session_owned_by_one_task():
    with FakeSession() as s:
        for i in range(5):
            assert s.call("t", {"i": i}) == {"tool": "t", "i": i}
        assert s.list_tools() == ["a", "b"]
        assert s.opened == 1 and len(s.tasks) == 1 and s.slept == []


def test_retries_429_with_backoff_and_reconnects():
    with FakeSession([Http429(), Http429()], backoff_s=1) as s:
        assert s.call("t")["tool"] == "t"
        assert s.slept == [1, 2] and s.opened == 3


def test_connection_failure_on_open_is_retried():
    with FakeSession(open_failures=[Http429()], backoff_s=0) as s:
        assert s.call("t")["tool"] == "t"


def test_gives_up_with_rate_limit_message():
    with FakeSession([Http429()] * 5, retries=2, backoff_s=0) as s:
        with pytest.raises(StellarError, match="RATE_LIMITED"):
            s.call("t")


def test_tool_errors_are_not_retried():
    with FakeSession(tool_error=True) as s:
        with pytest.raises(StellarError, match="Forbidden"):
            s.call("t")
        assert s.slept == []


def test_is_rate_limited_walks_exception_groups():
    grouped = BaseExceptionGroup("tg", [ExceptionGroup("inner", [Http429()])])
    assert is_rate_limited(grouped)
    assert not is_rate_limited(ValueError("task 429 not found"))


class McpError(Exception):
    """Same class name as mcp.shared.exceptions.McpError (JSON-RPC error from the server)."""


def test_protocol_errors_fail_fast_and_keep_the_session():
    with FakeSession([McpError("Tool nope not found")]) as s:
        with pytest.raises(StellarError, match="not found"):
            s.call("nope", {})
        assert s.slept == [] and s.requests == 1
        assert s.call("t", {}) == {"tool": "t"}
        assert s.opened == 1


def test_close_leaves_no_pending_tasks():
    s = FakeSession()
    s.call("t", {})
    loop = s._loop
    s.close()
    assert loop.is_closed() and s._loop is None
    s.close()  # idempotent

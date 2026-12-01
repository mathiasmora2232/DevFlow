from __future__ import annotations

import types

import pytest

from devflow.mcp_session import McpSession
from devflow.stellar import StellarError, is_rate_limited


class Http429(Exception):
    def __init__(self):
        super().__init__("Client error '429 Too Many Requests'")
        self.response = types.SimpleNamespace(status_code=429)


class FakeSession(McpSession):
    def __init__(self, failures, **kw):
        super().__init__("https://x/mcp", "t", sleep=self._record, **kw)
        self.failures = list(failures)
        self.opened = 0
        self.slept = []

    def _record(self, s):
        self.slept.append(s)

    async def _open(self):
        self.opened += 1
        self._session = object()

    async def _call(self, tool, arguments):
        if self._session is None:
            await self._open()
        if self.failures:
            raise self.failures.pop(0)
        return types.SimpleNamespace(isError=False, structuredContent={"tool": tool, **arguments}, content=[])


def test_reuses_one_session_for_many_calls():
    with FakeSession([]) as s:
        for i in range(5):
            assert s.call("t", {"i": i}) == {"tool": "t", "i": i}
        assert s.opened == 1 and s.slept == []


def test_retries_429_with_backoff_and_reconnects():
    with FakeSession([Http429(), Http429()], backoff_s=1) as s:
        assert s.call("t")["tool"] == "t"
        assert s.slept == [1, 2] and s.opened == 3


def test_gives_up_with_rate_limit_message():
    with FakeSession([Http429()] * 5, retries=2, backoff_s=0) as s:
        with pytest.raises(StellarError, match="RATE_LIMITED"):
            s.call("t")


def test_tool_errors_are_not_retried():
    class ToolErr(FakeSession):
        async def _call(self, tool, arguments):
            return types.SimpleNamespace(isError=True, content=[types.SimpleNamespace(text="Forbidden")])
    with ToolErr([]) as s:
        with pytest.raises(StellarError, match="Forbidden"):
            s.call("t")
        assert s.slept == []


def test_is_rate_limited_walks_exception_groups():
    grouped = BaseExceptionGroup("tg", [ExceptionGroup("inner", [Http429()])])
    assert is_rate_limited(grouped)
    assert not is_rate_limited(ValueError("task 429 not found"))

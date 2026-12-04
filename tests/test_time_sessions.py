"""`devflow time` against a fake StellarCode MCP over real HTTP, with the server's one-timer-per-session rules."""
import socket
import threading
import time

import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP

from devflow import cli

PROJECT = 6


class FakeStellar:
    def __init__(self, with_key):
        self.timers, self.calls = {}, []
        mcp = FastMCP("fake", stateless_http=True, json_response=True)

        def start(key, task):
            key = f"agente:{key}" if key else "mcp:shared-token"
            self.calls.append(("start", key))
            if key in self.timers:
                raise ValueError("timer_already_running")
            self.timers[key] = task
            return {"ok": True, "session_key": key}

        def stop(key):
            full = f"agente:{key}" if key else "mcp:shared-token"
            self.calls.append(("stop", full))
            if full not in self.timers and not key and len(self.timers) == 1:
                full = next(iter(self.timers))
            if full not in self.timers:
                raise ValueError("ambiguous_timer" if self.timers else "no_active_timer")
            return {"ok": True, "task": self.timers.pop(full)}

        if with_key:
            @mcp.tool()
            def start_time(project_id: int, work_item_id: int | None = None, session_key: str | None = None) -> dict:
                return start(session_key, work_item_id)

            @mcp.tool()
            def stop_time(project_id: int, session_key: str | None = None) -> dict:
                return stop(session_key)
        else:
            @mcp.tool()
            def start_time(project_id: int, work_item_id: int | None = None) -> dict:
                return start(None, work_item_id)

            @mcp.tool()
            def stop_time(project_id: int) -> dict:
                return stop(None)

        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}/mcp"
        self.server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), log_level="error"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.sock]}, daemon=True)
        self.thread.start()
        limit = time.monotonic() + 10
        while not self.server.started:
            assert self.thread.is_alive() and time.monotonic() < limit, "fake MCP did not start"
            time.sleep(0.02)

    def close(self):
        self.server.should_exit = True
        self.thread.join(5)
        self.sock.close()


@pytest.fixture
def make(tmp_path, monkeypatch):
    servers = []
    monkeypatch.setenv("STELLARCODE_TOKEN", "same-token-for-everyone")
    monkeypatch.setenv("DEVFLOW_HOME", str(tmp_path / "home"))

    def build(with_key=True):
        fake = FakeStellar(with_key)
        servers.append(fake)
        (tmp_path / ".devflow.yml").write_text(f"stellarcode: {{enabled: true, project_id: {PROJECT}, mcp_url: '{fake.url}'}}\n")
        return fake

    yield build
    for s in servers:
        s.close()


@pytest.fixture
def run(tmp_path, monkeypatch):
    def go(*args, session=None):
        if session:
            monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
        else:
            monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        return cli.main(["time", args[0], "--target", str(tmp_path), *args[1:]])
    return go


@pytest.mark.parametrize("task_b", ["10", "9"], ids=["same-project", "same-task"])
def test_two_sessions_run_at_once_and_stop_alone(make, run, task_b):
    fake = make()
    assert run("start", "--task-id", "9", session="A") == 0
    assert run("start", "--task-id", task_b, session="B") == 0
    assert fake.timers == {"agente:A": 9, "agente:B": int(task_b)}
    assert run("stop", session="A") == 0
    assert fake.timers == {"agente:B": int(task_b)}
    assert run("stop", session="A") == 5  # nothing of A is left: B must survive
    assert fake.timers == {"agente:B": int(task_b)}
    assert run("stop", session="B") == 0 and fake.timers == {}


def test_same_session_cannot_start_twice(make, run, capsys):
    make()
    assert run("start", "--task-id", "9", session="A") == 0
    assert run("start", "--task-id", "10", session="A") == 5
    assert "timer_already_running" in capsys.readouterr().out


def test_explicit_key_wins_and_is_validated(make, run):
    fake = make()
    assert run("start", "--task-id", "9", "--session-key", "mia", session="A") == 0
    assert fake.timers == {"agente:mia": 9}
    assert run("stop", "--session-key", "mia", session="A") == 0 and fake.timers == {}
    assert run("start", "--session-key", "con espacio") == 2
    assert run("start", "--session-key", "x" * 101) == 2


def test_generated_key_is_stable_per_folder_and_task(make, run, capsys):
    fake = make()
    assert run("start", "--task-id", "9") == 0 and run("start", "--task-id", "10") == 0
    captured = capsys.readouterr()
    assert captured.err.count("AVISO") == 2 and len(fake.timers) == 2
    assert run("stop", "--task-id", "10") == 0 and list(fake.timers.values()) == [9]
    assert run("stop") == 0 and fake.timers == {}  # the only open task here comes from the local log


def test_empty_key_sends_none(make, run):
    fake = make()
    fake.timers["mcp:shared-token"] = 9  # started by an older version
    assert run("stop", "--session-key", "", session="A") == 0 and fake.timers == {}


def test_key_not_sent_when_schema_rejects_it(make, run, capsys):
    fake = make(with_key=False)
    assert run("start", "--task-id", "9", "--session-key", "k", session="A") == 0
    assert "no acepta session_key" in capsys.readouterr().err
    assert run("stop", session="A") == 0
    assert fake.calls == [("start", "mcp:shared-token"), ("stop", "mcp:shared-token")]

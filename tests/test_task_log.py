import json
import stat
import sys

from devflow import cli, task_log
from devflow.agents.base import AgentResult, AgentTask
from devflow.agents.orchestrator import Orchestrator, SilentUI
from devflow.stellar import StellarError
from tests.test_agents import repo  # noqa: F401 - fixture

KEYS = {"v", "ts", "evento", "session_id", "cwd", "project_id", "task_id", "titulo"}


def _lines(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def test_format_permissions_and_redaction(task_log_file, tmp_path):
    assert task_log.record("inicio", cwd=tmp_path, project_id=6, task_id=9, titulo="usa\nghp_" + "a" * 36)
    task_log_file.chmod(0o644)  # a loose file is tightened on the next write
    assert task_log.record("fin", cwd=tmp_path)
    first, last = _lines(task_log_file)
    assert set(first) == KEYS and first["v"] == 1 and first["ts"][-6] in "+-" and first["cwd"] == str(tmp_path)
    assert "a" * 36 not in first["titulo"] and "\n" not in first["titulo"]
    assert last["session_id"] is None and last["task_id"] is None and last["titulo"] is None
    assert stat.S_IMODE(task_log_file.stat().st_mode) == 0o600


def test_write_failure_is_silent(monkeypatch, tmp_path):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("DEVFLOW_TASK_LOG", str(tmp_path / "file" / "x.jsonl"))
    assert task_log.record("inicio", cwd=tmp_path) is False


def test_default_path(monkeypatch, tmp_path):
    monkeypatch.delenv("DEVFLOW_TASK_LOG")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert task_log.log_path() == tmp_path / ".local/state/devflow/tareas.jsonl"


def test_time_logs_even_if_stellarcode_fails(monkeypatch, tmp_path, task_log_file):
    def down(*a, **k):
        raise StellarError("token vencido")
    monkeypatch.setattr(cli, "stellar_tool_schemas", down)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-env")
    (tmp_path / ".devflow.yml").write_text("stellarcode: {project_id: 6}\n")
    for action in ("start", "stop", "list"):
        assert cli.main(["time", action, "--target", str(tmp_path), "--task-id", "9"]) == 5
    assert [(e["evento"], e["session_id"], e["project_id"], e["task_id"]) for e in _lines(task_log_file)] == [
        ("inicio", "s-env", 6, 9), ("fin", "s-env", 6, 9)]


class Agent:
    id, type, model = "fake", "fake", None

    def __init__(self, session=None, exc=None):
        self.session, self.exc = session, exc

    def capabilities(self):
        return {"code.edit", "chat"}

    def run(self, prompt, workdir, **kw):
        self.kw = kw
        if self.exc:
            raise self.exc
        return AgentResult(ok=True, provider="fake", output="ok", session_id=self.session)


def _execute(repo, agent, title="Título", instructions="PROMPT"):  # noqa: F811
    orch = Orchestrator(repo, {"base": "fake", "providers": {}}, ui=SilentUI(), providers={"fake": agent})
    t = AgentTask(id="t1", title=title, instructions=instructions, provider="fake")
    return orch.execute(orch.new_run("g", mode="delegate"), [t], stellar_task_ids={"t1": 9})


def test_orchestrator_pairs_start_and_end(repo, task_log_file, monkeypatch):  # noqa: F811
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-parent")
    run = _execute(repo, Agent())
    start, end = _lines(task_log_file)
    assert (start["evento"], start["session_id"], end["evento"], end["session_id"]) == ("inicio", "s-parent", "fin", "s-parent")
    assert start["cwd"] == end["cwd"] == run["tasks"][0]["worktree"] and end["task_id"] == 9 and end["titulo"] == "Título"
    assert "PROMPT" not in task_log_file.read_text()


def test_orchestrator_logs_end_on_error_and_hides_prompt_titles(repo, task_log_file):  # noqa: F811
    _execute(repo, Agent(exc=OSError("x")), title="haz X", instructions="haz X")
    start, end = _lines(task_log_file)
    assert end["evento"] == "fin" and end["session_id"] is None and start["titulo"] is None


def test_unwritable_log_does_not_break_run(repo, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("DEVFLOW_TASK_LOG", str(tmp_path))  # a directory
    assert _execute(repo, Agent("s"))["tasks"][0]["status"] == "succeeded"


def test_claude_failure_keeps_session(tmp_path):
    from devflow.agents.adapters import ClaudeCodeAdapter
    script = tmp_path / "claude"
    script.write_text(f"#!{sys.executable}\nprint('{{\"is_error\": true, \"result\": \"x\", \"session_id\": \"s-f\"}}')\n")
    script.chmod(0o755)
    res = ClaudeCodeAdapter("claude", {"type": "claude_code", "command": str(script)}).run("p", tmp_path)
    assert not res.ok and res.session_id == "s-f"


def test_claude_task_uses_its_own_session(repo, task_log_file, monkeypatch):  # noqa: F811
    from devflow.agents.adapters import ClaudeCodeAdapter
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-parent")
    agent = Agent()
    agent.accepts_new_session = True
    _execute(repo, agent)
    start, end = _lines(task_log_file)
    assert start["session_id"] == end["session_id"] == agent.kw["new_session_id"] != "s-parent"
    cmd = ClaudeCodeAdapter("c", {}).build_command(new_session_id="u-1")
    assert cmd[cmd.index("--session-id") + 1] == "u-1"
    assert "--session-id" not in ClaudeCodeAdapter("c", {}).build_command(session_id="r", new_session_id="u-1")


def test_stop_without_task_closes_the_only_open_task(tmp_path, task_log_file):
    where = {"cwd": tmp_path, "project_id": 6, "session_id": None}
    assert task_log.open_task(**where) is None
    task_log.record("inicio", task_id=9, **where)
    assert task_log.open_task(**where) == 9
    assert task_log.open_task(**{**where, "session_id": "other"}) is None
    task_log.record("inicio", task_id=10, **where)
    assert task_log.open_task(**where) is None  # ambiguous: not guessed
    task_log.record("fin", task_id=10, **where)
    assert task_log.open_task(**where) == 9

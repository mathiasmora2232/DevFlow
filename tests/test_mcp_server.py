from __future__ import annotations

import asyncio
import json

import pytest

from devflow.agents import config as acfg
from devflow.agents import mcp_server as ms
from tests.test_agents import fake_cfg, repo  # noqa: F401 - fixtures


@pytest.fixture
def configured(repo, fake_cfg):  # noqa: F811
    acfg.save_agents_config(fake_cfg)
    return repo


def test_agents_lists_base_and_capabilities(configured):
    out = ms.agents(str(configured))
    assert out["base"] == "fake" and out["agents"][0]["id"] == "fake" and out["agents"][0]["base"] is True


def test_plan_does_not_execute(configured):
    out = ms.plan("crear hola", str(configured))
    assert [t["id"] for t in out["tasks"]] == ["t1", "t2"]
    assert not (configured / "hola.txt").exists()
    assert ms.runs(str(configured))["runs"] == []


def test_delegate_runs_in_worktree_and_returns_evidence(configured):
    out = ms.delegate("Crear hola", "crea hola.txt", target=str(configured), verify="test -f hola.txt")
    task = out["tasks"][0]
    assert out["status"] == "completed" and task["branch"].startswith("devflow/") and task["commit"]
    assert task["verification"]["exit_code"] == 0 and task["report"]["summary"] == "hecho"
    assert not (configured / "hola.txt").exists()  # user checkout untouched
    assert ms.run_detail(out["run_id"], str(configured))["run_id"] == out["run_id"]
    assert ms.runs(str(configured))["runs"][0]["run_id"] == out["run_id"]


def test_orchestrate_with_reviewed_tasks(configured):
    tasks = [{"id": "a", "title": "Crear hola", "kind": "code", "instructions": "crea hola.txt"}]
    out = ms.orchestrate("hola", str(configured), tasks=tasks, parallel=99)
    assert out["status"] == "completed" and [t["id"] for t in out["tasks"]] == ["a"]


def test_integrate_tool(configured):
    out = ms.delegate("Crear hola", "crea hola.txt", target=str(configured))
    integ = ms.integrate(out["run_id"], str(configured), verify="test -f hola.txt")
    assert integ["status"] == "integrated" and integ["branch"] == f"devflow/{out['run_id']}/integracion"
    assert not (configured / "hola.txt").exists()
    with pytest.raises(ms.ToolError, match="run_id inválido"):
        ms.integrate("../x", str(configured))


def test_dangerous_agents_are_refused(configured, fake_cfg):  # noqa: F811
    fake_cfg["providers"]["fake"] = {"type": "claude_code", "permission_mode": "bypassPermissions"}
    acfg.save_agents_config(fake_cfg)
    with pytest.raises(ms.ToolError, match="sin sandbox"):
        ms.delegate("x", target=str(configured))


def test_errors_and_validation(configured, tmp_path, monkeypatch):
    with pytest.raises(ms.ToolError, match="run_id inválido"):
        ms.run_detail("../../etc", str(configured))
    with pytest.raises(ms.ToolError, match="kind inválido"):
        ms.delegate("x", kind="nope", target=str(configured))
    with pytest.raises(ms.ToolError):
        ms._guard(ms.run_detail, "nope", str(configured))
    monkeypatch.setenv("DEVFLOW_HOME", str(tmp_path / "empty"))
    with pytest.raises(ms.ToolError, match="devflow agentes add"):
        ms.agents(str(configured))


def test_guard_keeps_stdout_clean(capsys):
    def noisy():
        print("ruido")
        return {"ok": True}
    assert json.loads(ms._guard(noisy)) == {"ok": True}
    assert capsys.readouterr().out == ""


def test_server_exposes_tools():
    tools = {t.name for t in asyncio.run(ms.build_server().list_tools())}
    assert tools == {"devflow_agents", "devflow_plan", "devflow_delegate", "devflow_orchestrate", "devflow_runs", "devflow_run", "devflow_integrate"}

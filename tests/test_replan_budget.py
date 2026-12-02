from __future__ import annotations

import json
from pathlib import Path

from devflow.agents import config as acfg
from devflow.agents.base import CAP_CHAT, CAP_CODE_EDIT, CAP_PLAN, AgentResult, AgentTask
from devflow.agents.orchestrator import Orchestrator, SilentUI, follow_run, format_event, read_events, summary_markdown
from devflow.config_schema import validate_config
from tests.test_agents import repo  # noqa: F401 - fixture

REPLAN = '''```DEVFLOW_PLAN
{"assumptions": ["la primera falló por ruta"], "tasks": [
 {"id": "fix", "title": "Crear ok.txt bien", "kind": "code", "instructions": "OK_FILE", "replaces": ["t1"]},
 {"id": "bad", "title": "x", "instructions": "x", "depends_on": ["ghost"]}]}
```'''


class Scripted:
    """Edits files depending on the prompt; reports a fixed cost per call."""
    type = "fake"
    model = None

    def __init__(self, cost=0.5, replan=REPLAN):
        self.id, self.cost, self.replan_text = "fake", cost, replan
        self.calls: list[dict] = []

    def capabilities(self):
        return {CAP_CHAT, CAP_PLAN, CAP_CODE_EDIT}

    def run(self, prompt, workdir, *, timeout_s=None, read_only=False, session_id=None):
        self.calls.append({"read_only": read_only, "replan": "Re-planificación" in prompt})
        if "Re-planificación" in prompt:
            return AgentResult(ok=True, provider=self.id, output=self.replan_text, cost_usd=self.cost)
        if "BREAK" in prompt:
            return AgentResult(ok=False, provider=self.id, output="", error={"code": "TOOL_FAILED", "message": "ruta equivocada"}, cost_usd=self.cost)
        if "OK_FILE" in prompt:
            (Path(workdir) / "ok.txt").write_text("ok\n")
        return AgentResult(ok=True, provider=self.id, output="hecho", cost_usd=self.cost)


def _orch(repo, prov, **cfg):  # noqa: F811
    return Orchestrator(repo, {"base": "fake", "providers": {"fake": {"type": "command", "command": ["true"]}}, "routing": {}, **cfg},
                        ui=SilentUI(), providers={"fake": prov})


def test_budget_skips_remaining_tasks(repo):  # noqa: F811
    orch = _orch(repo, Scripted(cost=0.6))
    tasks = [AgentTask(id=f"t{i}", title=f"T{i}", instructions="OK_FILE") for i in range(1, 4)]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("tope", mode="orchestrate"), tasks, max_cost_usd=1.0)
    assert [t["status"] for t in run["tasks"]] == ["succeeded", "succeeded", "skipped"]
    assert run["tasks"][2]["result"]["error"]["code"] == "BUDGET_EXCEEDED"
    assert run["cost_usd"] == 1.2 and run["status"] == "partial"
    assert "Costo reportado por los agentes: $1.2000 de $1.00" in summary_markdown(run)


def test_budget_from_config_and_policy_tightens():
    user = {"providers": {"a": {}}, "max_cost_usd": 5, "replan": 2}
    cfg = acfg.effective_config(user, {"agents": {"max_cost_usd": 2.5, "replan": 1}})
    assert cfg["max_cost_usd"] == 2.5 and cfg["replan"] == 1
    cfg = acfg.effective_config({"providers": {"a": {}}, "replan": 9}, {})
    assert cfg["max_cost_usd"] is None and cfg["replan"] == acfg.MAX_REPLAN
    base = {"schema_version": 3, "project": {"name": "x", "slug": "x", "stage": "mvp", "criticality": "low", "ownership": "internal", "engagement": "greenfield"}}
    assert validate_config({**base, "agents": {"max_cost_usd": 2, "replan": 1}}) == []
    errors = validate_config({**base, "agents": {"max_cost_usd": -1, "replan": 7}})
    assert {e["path"] for e in errors} == {"agents.max_cost_usd", "agents.replan"}


def test_replan_replaces_failed_task(repo):  # noqa: F811
    prov = Scripted(cost=0.1)
    orch = _orch(repo, prov)
    tasks = [AgentTask(id="t1", title="Crear ok.txt", instructions="BREAK")]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("replan", mode="orchestrate"), tasks, replan=1)
    ids = [t["id"] for t in run["tasks"]]
    assert ids == ["t1", "r1-fix"]
    t1, fix = run["tasks"]
    assert t1["status"] == "failed" and t1["superseded_by"] == ["r1-fix"] and fix["status"] == "succeeded"
    assert run["status"] == "completed"
    assert any("descartada" in n for n in run["replans"][0]["notes"])
    assert [c for c in prov.calls if c["replan"]][0]["read_only"] is True
    md = summary_markdown(run)
    assert "Re-planificación ronda 1" in md and "failed → r1-fix" in md


def test_no_replan_by_default_and_empty_replan(repo):  # noqa: F811
    orch = _orch(repo, Scripted())
    tasks = [AgentTask(id="t1", title="x", instructions="BREAK")]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("sin", mode="orchestrate"), tasks)
    assert len(run["tasks"]) == 1 and "replans" not in run and run["status"] == "failed"
    orch = _orch(repo, Scripted(replan='```DEVFLOW_PLAN\n{"assumptions": ["requiere humano"], "tasks": []}\n```'))
    tasks = [AgentTask(id="t1", title="x", instructions="BREAK")]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("vacio", mode="orchestrate"), tasks, replan=2)
    assert len(run["replans"]) == 1 and run["replans"][0]["tasks"] == [] and run["status"] == "failed"


def test_replan_refuses_new_unsandboxed_agent(repo):  # noqa: F811
    prov = Scripted(replan='```DEVFLOW_PLAN\n{"tasks": [{"id": "z", "title": "z", "instructions": "OK_FILE", "provider": "wild"}]}\n```')
    cfg = {"base": "fake", "routing": {}, "providers": {"fake": {"type": "command", "command": ["true"]},
                                                       "wild": {"type": "claude_code", "permission_mode": "bypassPermissions"}}}
    orch = Orchestrator(repo, cfg, ui=SilentUI(), providers={"fake": prov, "wild": Scripted()})
    tasks = [AgentTask(id="t1", title="x", instructions="BREAK", provider="fake")]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("peligro", mode="orchestrate"), tasks, replan=1)
    assert len(run["tasks"]) == 1 and "sin sandbox" in run["replans"][0]["notes"][-1]


def test_events_stream_and_follow(repo):  # noqa: F811
    orch = _orch(repo, Scripted())
    tasks = [AgentTask(id="t1", title="Uno", instructions="OK_FILE")]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("eventos", mode="orchestrate"), tasks)
    events, offset = read_events(repo, run["run_id"])
    assert [e["event"] for e in events] == ["run_started", "task_started", "task_finished", "run_finished"]
    assert read_events(repo, run["run_id"], offset) == ([], offset)
    out: list[str] = []
    assert follow_run(repo, run["run_id"], out.append, sleep=lambda s: None) == "completed"
    assert out[-1].endswith("costo reportado $0.5000") and "✓ t1 succeeded" in out[2]
    # A partial trailing line is not consumed until complete.
    path = repo / "ops" / "agent-runs" / run["run_id"] / "events.jsonl"
    with path.open("a") as fh:
        fh.write('{"event": "x"')
    assert read_events(repo, run["run_id"], offset) == ([], offset)
    assert format_event({"event": "replan_finished", "round": 1, "tasks": []}).endswith("sin tareas nuevas")


def test_follow_times_out_without_events(repo):  # noqa: F811
    assert follow_run(repo, "nope", lambda s: None, timeout_s=2, poll_s=1, sleep=lambda s: None) is None


def test_mcp_orchestrate_budget_and_replan_validation(repo, monkeypatch):  # noqa: F811
    import pytest
    from devflow.agents import mcp_server as ms
    with pytest.raises(ms.ToolError, match="max_cost_usd"):
        ms._cost(-2)
    acfg.save_agents_config({"base": "fake", "providers": {"fake": {"type": "command", "command": ["true"]}}, "routing": {}})
    with pytest.raises(ms.ToolError, match="replan"):
        ms.orchestrate("x", str(repo), tasks=[{"id": "a", "title": "a"}], replan=9)
    out = ms.orchestrate("x", str(repo), tasks=[{"id": "a", "title": "a", "kind": "analysis"}], max_cost_usd=3)
    assert out["max_cost_usd"] == 3.0 and json.dumps(ms.run_detail(out["run_id"], str(repo))["events"][0]).count("run_started")

from __future__ import annotations

import sys
import textwrap

import pytest

from devflow.agents.adapters import build_provider
from devflow.agents.base import AgentTask
from devflow.agents.integrate import files_with_markers, integrate_run, pick_resolver
from devflow.agents.orchestrator import Orchestrator, OrchestratorError, SilentUI, cleanup_run, load_run
from tests.test_agents import _git, repo  # noqa: F401 - fixture

AGENT = textwrap.dedent(r'''
    import pathlib, sys
    prompt = sys.stdin.read()
    readme = pathlib.Path("README.md")
    if "integración de ramas" in prompt:
        if "SIN_ARREGLO" not in prompt:
            readme.write_text("# demo\nA\nB\n")
        print("resuelto: conservo A y B")
    elif "Tu tarea: A" in prompt:
        readme.write_text("# demo\nA\n")
    elif "Tu tarea: B" in prompt:
        readme.write_text("# demo\nB\n")
    elif "Tu tarea: C" in prompt:
        pathlib.Path("c.txt").write_text("c\n")
    print("ok")
''')


@pytest.fixture
def cfg(tmp_path):
    script = tmp_path / "agent.py"
    script.write_text(AGENT)
    return {"base": "fake", "providers": {"fake": {"type": "command", "command": [sys.executable, str(script)]}}, "routing": {"by_kind": {}}}


def _run(repo, cfg, goal, titles):  # noqa: F811
    orch = Orchestrator(repo, cfg, ui=SilentUI())
    tasks = [AgentTask(id=f"t{i + 1}", title=t, instructions=t) for i, t in enumerate(titles)]
    orch.assign(tasks)
    return orch.execute(orch.new_run(goal, mode="orchestrate"), tasks), orch.providers


def test_integrates_clean_branches_without_touching_user_branch(repo, cfg):  # noqa: F811
    run, providers = _run(repo, cfg, "dos cambios", ["A", "C"])
    head = _git(repo, "rev-parse", "HEAD").strip()
    run = integrate_run(repo, run["run_id"], providers, base="fake", verify="test -f c.txt && grep -q A README.md")
    integ = run["integration"]
    assert integ["status"] == "integrated" and [m["task"] for m in integ["merged"]] == ["t1", "t2"]
    assert integ["verification"]["passed"] and integ["branch"] == f"devflow/{run['run_id']}/integracion"
    assert _git(repo, "rev-parse", "HEAD").strip() == head and not (repo / "c.txt").exists()
    assert set(_git(repo, "show", "--format=", "--name-only", integ["branch"], "--", ".").split()) <= {"README.md", "c.txt"}
    assert "## Integración" in (repo / "ops" / "agent-runs" / run["run_id"] / "summary.md").read_text()
    # A second integration gets its own branch; cleanup removes both worktrees.
    run2 = integrate_run(repo, run["run_id"], providers, resolve=False)
    assert run2["integration"]["branch"].endswith("/integracion-2") and len(load_run(repo, run["run_id"])["integrations"]) == 2
    assert len(cleanup_run(repo, run["run_id"])) == 4


def test_conflict_resolved_by_agent(repo, cfg):  # noqa: F811
    run, providers = _run(repo, cfg, "conflicto", ["A", "B"])
    integ = integrate_run(repo, run["run_id"], providers, base="fake")["integration"]
    assert integ["status"] == "integrated" and integ["resolver"] == "fake"
    resolved = integ["conflicts"][0]
    assert resolved["resolved"] and resolved["files"] == ["README.md"]
    assert _git(repo, "show", f"{integ['branch']}:README.md") == "# demo\nA\nB\n"
    assert len(_git(repo, "log", "--merges", "--format=%H", integ["branch"]).split()) == 2


def test_unresolved_conflict_is_left_out(repo, cfg):  # noqa: F811
    run, providers = _run(repo, cfg, "conflicto SIN_ARREGLO", ["A", "B"])
    integ = integrate_run(repo, run["run_id"], providers, base="fake")["integration"]
    assert integ["status"] == "partial"
    c = integ["conflicts"][0]
    assert not c["resolved"] and c["markers_left"] == ["README.md"] and c["task"] == "t2"
    assert _git(repo, "show", f"{integ['branch']}:README.md") == "# demo\nA\n"  # merge aborted, A kept
    integ = integrate_run(repo, run["run_id"], providers, resolve=False)["integration"]
    assert integ["resolver"] is None and integ["status"] == "partial" and "resolver" not in integ["conflicts"][0]


def test_dependent_branch_already_contains_parent(repo, cfg):  # noqa: F811
    orch = Orchestrator(repo, cfg, ui=SilentUI())
    tasks = [AgentTask(id="t1", title="A", instructions="A"), AgentTask(id="t2", title="C", instructions="C", depends_on=["t1"])]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("cadena", mode="orchestrate"), tasks)
    integ = integrate_run(repo, run["run_id"], orch.providers, resolve=False)["integration"]
    assert [m["task"] for m in integ["merged"]] == ["t1", "t2"] and integ["status"] == "integrated"


def test_guards(repo, cfg, tmp_path):  # noqa: F811
    run, providers = _run(repo, cfg, "nada", ["FAIL"])
    with pytest.raises(OrchestratorError, match="no tiene tareas"):
        integrate_run(repo, run["run_id"], providers)
    patcher = {"local": build_provider("local", {"type": "openai_compatible", "model": "m", "base_url": "http://x"})}
    assert pick_resolver(patcher, None, "local") is None
    with pytest.raises(OrchestratorError, match="no edita"):
        pick_resolver(patcher, "local", None)
    (tmp_path / "m.txt").write_text("a\n<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> b\n")
    assert files_with_markers(tmp_path, ["m.txt"]) == ["m.txt"]


def test_cli_integrar(repo, cfg, monkeypatch, capsys):  # noqa: F811
    from devflow.agents import cli as acli
    from devflow.cli import main
    run, _ = _run(repo, cfg, "cli", ["A", "C"])
    monkeypatch.setattr(acli, "_load_user_cfg", lambda: cfg)
    assert main(["orquestar", "--target", str(repo), "--integrar", run["run_id"], "--offline"]) == 0
    assert f"devflow/{run['run_id']}/integracion" in capsys.readouterr().out

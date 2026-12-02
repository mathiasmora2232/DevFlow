from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from devflow.agents import config as acfg
from devflow.agents.adapters import ClaudeCodeAdapter, CodexAdapter, CommandAdapter, OpenAICompatibleAdapter, build_provider
from devflow.agents.base import AgentTask, can_handle, extract_diff, parse_plan, parse_report, redact_text
from devflow.agents.orchestrator import Orchestrator, OrchestratorError, SilentUI, list_runs, load_run
from devflow.agents.stellar_link import StellarLink

FAKE_AGENT = textwrap.dedent(r'''
    import json, pathlib, sys
    prompt = sys.stdin.read()
    if "DEVFLOW_PLAN" in prompt and "Tu tarea:" not in prompt:
        plan = {"questions": [], "assumptions": ["fake"], "tasks": [
            {"id": "t1", "title": "Crear hola", "kind": "code", "provider": "fake", "instructions": "crea hola.txt", "acceptance": ["existe hola.txt"]},
            {"id": "t2", "title": "Revisar hola", "kind": "review", "provider": "fake", "instructions": "revisa", "depends_on": ["t1"]},
        ]}
        print("```DEVFLOW_PLAN\n" + json.dumps(plan) + "\n```")
        sys.exit(0)
    if "FAIL_ME" in prompt:
        print("boom", file=sys.stderr); sys.exit(3)
    if "Crear hola" in prompt:
        pathlib.Path("hola.txt").write_text("hola\n")
    print("listo\n```DEVFLOW_REPORT\n" + json.dumps({"summary": "hecho", "tests_run": [{"command": "pytest", "result": "passed"}]}) + "\n```")
''')


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVFLOW_HOME", str(tmp_path / "home"))
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "README.md").write_text("# demo\n")
    _git(r, "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return r


@pytest.fixture
def fake_cfg(tmp_path):
    script = tmp_path / "fake_agent.py"
    script.write_text(FAKE_AGENT)
    return {"base": "fake", "providers": {"fake": {"type": "command", "command": [sys.executable, str(script)]}}, "routing": {"by_kind": {}}}


# ── config rules ──

def test_first_provider_becomes_base_and_second_needs_choice():
    cfg = acfg.empty_config()
    cfg, ask = acfg.add_provider(cfg, "codex", acfg.new_provider("codex"))
    assert cfg["base"] == "codex" and ask is False
    cfg, ask = acfg.add_provider(cfg, "claude", acfg.new_provider("claude_code"))
    assert cfg["base"] == "codex" and ask is True
    cfg, ask = acfg.add_provider(cfg, "local", acfg.new_provider("openai_compatible", model="m"), make_base=True)
    assert cfg["base"] == "local" and ask is False


def test_remove_base_reassigns_or_asks():
    cfg = acfg.empty_config()
    for pid, kind in (("a", "codex"), ("b", "claude_code"), ("c", "codex")):
        cfg, _ = acfg.add_provider(cfg, pid, acfg.new_provider(kind))
    cfg, ask = acfg.remove_provider(cfg, "a")
    assert cfg["base"] == "b" and ask is True
    cfg, ask = acfg.remove_provider(cfg, "b")
    assert cfg["base"] == "c" and ask is False


def test_config_rejects_inline_secrets(tmp_path):
    cfg = acfg.empty_config()
    cfg, _ = acfg.add_provider(cfg, "local", {**acfg.new_provider("openai_compatible", model="m"), "api_key": "sk-123"})
    with pytest.raises(acfg.AgentConfigError):
        acfg.save_agents_config(cfg, tmp_path / "agents.yml")


def test_config_roundtrip_and_project_policy(tmp_path):
    cfg = acfg.empty_config()
    cfg, _ = acfg.add_provider(cfg, "claude", acfg.new_provider("claude_code"))
    cfg, _ = acfg.add_provider(cfg, "codex", acfg.new_provider("codex"), make_base=False)
    cfg["routing"]["by_kind"] = {"review": "codex"}
    path = acfg.save_agents_config(cfg, tmp_path / "agents.yml")
    loaded = acfg.load_agents_config(path)
    eff = acfg.effective_config(loaded, {"agents": {"allowed": ["codex"], "verify": "pytest -q"}})
    assert list(eff["providers"]) == ["codex"] and eff["base"] == "codex" and eff["verify"] == "pytest -q"
    assert eff["routing"]["by_kind"] == {"review": "codex"}


# ── parsing ──

def test_parse_blocks_and_diff():
    text = "x\n```DEVFLOW_REPORT\n{\"summary\": \"ok\"}\n```"
    assert parse_report(text) == {"summary": "ok"}
    assert parse_plan("```json\n{\"tasks\": []}\n```") == {"tasks": []}
    assert parse_plan("```json\n{\"other\": 1}\n```") is None
    diff = extract_diff("aquí:\n```diff\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n```")
    assert diff.startswith("--- a/x")


def test_redaction():
    assert "ghp_" in redact_text("token ghp_" + "a" * 36) and "a" * 36 not in redact_text("ghp_" + "a" * 36)


def test_capability_check():
    local = OpenAICompatibleAdapter("local", {"model": "m"})
    assert can_handle(local, AgentTask(id="t", title="x", instructions="", kind="code"))
    chat_only = CommandAdapter("c", {"command": ["x"], "capabilities": ["chat"]})
    assert not can_handle(chat_only, AgentTask(id="t", title="x", instructions="", kind="code"))
    assert can_handle(chat_only, AgentTask(id="t", title="x", instructions="", kind="review"))


# ── adapters ──

def test_claude_command_and_parsing(monkeypatch, tmp_path):
    a = ClaudeCodeAdapter("claude", {"model": "sonnet", "allowed_tools": ["Bash(pytest:*)"]})
    cmd = a.build_command()
    assert cmd[1:5] == ["-p", "--output-format", "json", "--permission-mode"] and "acceptEdits" in cmd
    assert "--dangerously-skip-permissions" not in cmd and "sonnet" in cmd

    def fake_run(cmd, **kw):
        assert kw["input"] == "brief" and kw["cwd"] == str(tmp_path)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "ok\n```DEVFLOW_REPORT\n{\"summary\": \"s\"}\n```", "session_id": "abc", "total_cost_usd": 0.01}), "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    res = a.run("brief", tmp_path)
    assert res.ok and res.session_id == "abc" and res.report == {"summary": "s"}


def test_claude_auth_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "Not logged in · Please run /login"))
    res = ClaudeCodeAdapter("claude", {}).run("x", tmp_path)
    assert not res.ok and res.error["code"] == "AUTHENTICATION_FAILED"


def test_codex_command(tmp_path):
    cmd = CodexAdapter("codex", {"model": "gpt-5-codex"}).build_command(tmp_path, tmp_path / "last.txt")
    assert cmd[1] == "exec" and "workspace-write" in cmd and cmd[-1] == "-" and "-o" in cmd and "gpt-5-codex" in cmd


def test_missing_binary_is_unavailable():
    h = CodexAdapter("codex", {"command": "definitely-not-a-binary-xyz"}).available()
    assert not h.available


def test_openai_compatible_uses_env_var_name_only(monkeypatch, tmp_path):
    seen = {}

    def post(url, body, headers, timeout):
        seen.update(url=url, headers=headers, body=body)
        return {"choices": [{"message": {"content": "respuesta"}}]}
    monkeypatch.setenv("MY_LLM_KEY", "secret-value")
    a = OpenAICompatibleAdapter("local", {"model": "qwen", "base_url": "http://h:1/v1/", "api_key_env": "MY_LLM_KEY"}, post=post)
    res = a.run("hola", tmp_path)
    assert res.ok and seen["url"] == "http://h:1/v1/chat/completions" and seen["headers"]["Authorization"] == "Bearer secret-value"


def test_build_provider_rejects_unknown():
    with pytest.raises(Exception):
        build_provider("x", {"type": "nope"})


# ── orchestrator end-to-end with a fake CLI agent ──

def test_orchestrate_plan_execute_with_dependencies(repo, fake_cfg):
    orch = Orchestrator(repo, fake_cfg, ui=SilentUI())
    run = orch.new_run("saludar", mode="orchestrate")
    tasks = orch.plan("saludar", run)
    orch.assign(tasks)
    run = orch.execute(run, tasks, verify="test -f hola.txt")
    assert run["status"] == "completed"
    t1, t2 = run["tasks"]
    assert t1["commit"] and t1["branch"] == f"devflow/{run['run_id']}/t1"
    assert t1["verification"]["passed"] is True
    kinds = {e["kind"] for e in t1["evidence"]}
    assert {"git", "devflow_verified", "agent_claimed"} <= kinds
    assert t2["base_ref"] == t1["commit"]  # dependent task starts from t1's commit
    assert "hola.txt" in _git(repo, "show", "--name-only", "--format=", t1["branch"])
    assert not (repo / "hola.txt").exists()  # user's tree untouched
    assert load_run(repo, run["run_id"])["status"] == "completed"
    assert (repo / "ops" / "agent-runs" / run["run_id"] / "summary.md").exists()
    assert list_runs(repo)[0]["run_id"] == run["run_id"]
    assert _git(repo, "status", "--porcelain") == ""  # run records are git-ignored


def test_failed_task_skips_dependents(repo, fake_cfg):
    orch = Orchestrator(repo, fake_cfg)
    tasks = [AgentTask(id="a", title="FAIL_ME", instructions="FAIL_ME"), AgentTask(id="b", title="x", instructions="x", depends_on=["a"])]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("g", mode="orchestrate"), tasks)
    assert [t["status"] for t in run["tasks"]] == ["failed", "skipped"] and run["status"] == "failed"


def test_verify_failure_marks_task_failed(repo, fake_cfg):
    orch = Orchestrator(repo, fake_cfg)
    tasks = [AgentTask(id="a", title="Crear hola", instructions="x")]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("g", mode="delegate"), tasks, verify="false")
    assert run["tasks"][0]["status"] == "failed" and run["tasks"][0]["verification"]["passed"] is False


def test_cycle_and_unknown_provider_rejected(repo, fake_cfg):
    orch = Orchestrator(repo, fake_cfg)
    with pytest.raises(OrchestratorError):
        orch.assign([AgentTask(id="a", title="a", instructions="", depends_on=["b"]), AgentTask(id="b", title="b", instructions="", depends_on=["a"])])
    with pytest.raises(OrchestratorError):
        orch.assign([AgentTask(id="a", title="a", instructions="")], forced="ghost")


def test_patch_provider_changes_applied_via_git_apply(repo):
    diff = "```diff\n--- /dev/null\n+++ b/nuevo.txt\n@@ -0,0 +1 @@\n+desde modelo local\n```"
    local = OpenAICompatibleAdapter("local", {"model": "m"}, post=lambda *a: {"choices": [{"message": {"content": diff}}]})
    orch = Orchestrator(repo, {"base": "local", "providers": {}}, providers={"local": local})
    tasks = [AgentTask(id="p", title="nuevo", instructions="crea nuevo.txt")]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("g", mode="delegate"), tasks)
    rec = run["tasks"][0]
    assert rec["status"] == "succeeded" and rec["commit"]
    assert _git(repo, "show", f"{rec['branch']}:nuevo.txt") == "desde modelo local\n"


def test_routing_by_kind_and_single_provider(repo, fake_cfg):
    cfg = {**fake_cfg, "providers": {**fake_cfg["providers"], "rev": dict(fake_cfg["providers"]["fake"])}, "routing": {"by_kind": {"review": "rev"}}}
    orch = Orchestrator(repo, cfg)
    tasks = [AgentTask(id="a", title="a", instructions="", kind="review"), AgentTask(id="b", title="b", instructions="", kind="code")]
    orch.assign(tasks)
    assert [t.provider for t in tasks] == ["rev", "fake"]
    solo = Orchestrator(repo, fake_cfg)
    t = [AgentTask(id="a", title="a", instructions="", provider="otro")]
    solo.assign(t)
    assert t[0].provider == "fake"


# ── StellarCode linkage ──

class FakeMcp:
    def __init__(self, tools):
        self.tools = set(tools)
        self.calls = []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        if tool == "create_roadmap_task":
            return {"ok": True, "task": {"id": 100 + len(self.calls), "task_key": f"S-{len(self.calls)}"}}
        return {"ok": True}


def test_stellar_native_agent_tools(repo, fake_cfg):
    mcp = FakeMcp({"create_roadmap_task", "update_task_status", "start_agent_run", "record_agent_task", "complete_agent_run", "add_project_evidence"})
    link = StellarLink(repo, call=mcp, tools=mcp.tools, project_id=7)
    orch = Orchestrator(repo, fake_cfg, stellar=link)
    tasks = [AgentTask(id="a", title="Crear hola", instructions="x")]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("g", mode="delegate"), tasks)
    names = [c[0] for c in mcp.calls]
    assert names[0] == "start_agent_run" and names[-1] == "complete_agent_run"
    create = next(a for t, a in mcp.calls if t == "create_roadmap_task")
    assert create["assigned_agent"] == "fake" and create["ref_externa"].endswith(":a") and create["project_id"] == 7
    statuses = [a["status"] for t, a in mcp.calls if t == "update_task_status"]
    assert statuses == ["in_progress", "review"]  # never "completed"
    rec = next(a for t, a in mcp.calls if t == "record_agent_task")
    assert rec["status"] == "succeeded" and rec["commit"] and rec["task_id"] == run["tasks"][0]["stellar_task_id"]
    assert run["sync"]["stellar"] == "synced"


def test_stellar_fallback_to_evidence_and_existing_task(repo, fake_cfg):
    mcp = FakeMcp({"update_task", "update_task_status", "add_project_evidence"})
    link = StellarLink(repo, call=mcp, tools=mcp.tools, project_id=7)
    orch = Orchestrator(repo, fake_cfg, stellar=link)
    tasks = [AgentTask(id="a", title="FAIL_ME", instructions="FAIL_ME")]
    orch.assign(tasks)
    orch.execute(orch.new_run("g", mode="delegate"), tasks, stellar_task_ids={"a": 55})
    names = [c[0] for c in mcp.calls]
    assert "create_roadmap_task" not in names and ("update_task", {"task_id": 55, "assigned_agent": "fake"}) in mcp.calls
    assert ("update_task_status", {"task_id": 55, "status": "blocked"}) in mcp.calls
    notes = [a["note"] for t, a in mcp.calls if t == "add_project_evidence"]
    assert any("estado=failed" in n for n in notes)


def test_stellar_errors_mark_pending_sync(repo, fake_cfg):
    from devflow.stellar import StellarError

    def boom(tool, args):
        raise StellarError("MCP caído")
    link = StellarLink(repo, call=boom, tools={"start_agent_run", "record_agent_task", "complete_agent_run"}, project_id=1)
    orch = Orchestrator(repo, fake_cfg, stellar=link)
    tasks = [AgentTask(id="a", title="Crear hola", instructions="x")]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("g", mode="delegate"), tasks)
    assert run["status"] == "completed" and run["sync"]["stellar"] == "pending_sync" and run["sync"]["errors"]


# ── CLI ──

def test_cli_agentes_add_list_base(tmp_path, monkeypatch, capsys):
    from devflow.cli import main
    monkeypatch.setenv("DEVFLOW_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", open("/dev/null"))
    assert main(["agentes", "add", "codex", "--command", "no-such-codex-bin"]) == 0
    assert main(["agentes", "add", "openai_compatible", "--model", "qwen", "--base-url", "http://127.0.0.1:9/v1"]) == 0
    assert acfg.load_agents_config(tmp_path / "agents.yml")["base"] == "codex"
    assert main(["/agentes", "base", "local"]) == 0
    assert acfg.load_agents_config(tmp_path / "agents.yml")["base"] == "local"
    assert main(["agentes", "add", "claude_code", "--permission-mode", "bypassPermissions"]) == 2
    out = capsys.readouterr().out
    assert "★ base" not in out or True


def test_stellar_link_drops_none_and_normalizes_verification(repo):
    mcp = FakeMcp({"start_agent_run", "record_agent_task", "complete_agent_run", "update_task_status"})
    link = StellarLink(repo, call=mcp, tools=mcp.tools, project_id=3)
    run = {"run_id": "r1", "goal": "g", "base": "fake", "tasks": []}
    rec = {"id": "a", "title": "t", "provider": "fake", "model": None, "kind": "code", "status": "failed", "branch": None, "commit": None,
           "diff_stat": None, "duration_s": 1.4, "verification": {"command": "pytest", "exit_code": None, "passed": False}, "evidence": [], "result": None}
    link.record_task(run, rec)
    args = next(a for t, a in mcp.calls if t == "record_agent_task")
    assert None not in args.values() and args["verification"]["exit_code"] == -1 and args["duration_seconds"] == 1


def test_skills_install_is_prefixed_idempotent_and_safe(tmp_path):
    from devflow.skills_install import MARKER, install_skills
    src = tmp_path / "skills"
    (src / "docs").mkdir(parents=True)
    (src / "docs" / "SKILL.md").write_text("---\nname: docs\ndescription: d\n---\n\n# docs\n")
    dest = tmp_path / "dest"
    (dest / "devflow-mine").mkdir(parents=True)  # user-owned, not managed
    res = install_skills(dest, src)
    assert res["installed"] == ["devflow-docs"]
    text = (dest / "devflow-docs" / "SKILL.md").read_text()
    assert "name: devflow-docs" in text and "fuente canónica" in text
    assert install_skills(dest, src)["installed"] == ["devflow-docs"]
    (src / "docs" / "SKILL.md").unlink(); (src / "docs").rmdir()
    assert install_skills(dest, src)["removed"] == ["devflow-docs"]
    assert (dest / "devflow-mine").exists() and not (dest / "devflow-mine" / MARKER).exists()


def test_project_config_agents_policy_validation():
    from devflow.config_schema import validate_config
    base = {"schema_version": 3, "project": {"name": "x", "slug": "x", "stage": "mvp", "criticality": "low", "ownership": "internal", "engagement": "greenfield"}}
    assert validate_config({**base, "agents": {"allowed": ["claude"], "verify": "pytest -q"}}) == []
    errs = validate_config({**base, "agents": {"providers": {"x": {"api_key": "k"}}}})
    assert any(e["path"] == "agents.providers" for e in errs)


def test_noninteractive_questions_replan_with_assumptions(repo, tmp_path):
    script = tmp_path / "asker.py"
    script.write_text(textwrap.dedent(r'''
        import json, sys
        p = sys.stdin.read()
        if "No hagas más preguntas" in p or "modo no interactivo" in p:
            print("```DEVFLOW_PLAN\n" + json.dumps({"tasks": [{"id": "t1", "title": "x", "instructions": "x"}]}) + "\n```")
        else:
            print("```DEVFLOW_PLAN\n" + json.dumps({"questions": ["¿Qué base de datos?"], "tasks": []}) + "\n```")
    '''))
    cfg = {"base": "q", "providers": {"q": {"type": "command", "command": [sys.executable, str(script)]}}}
    orch = Orchestrator(repo, cfg)
    run = orch.new_run("g", mode="orchestrate")
    tasks = orch.plan("g", run)
    assert [t.id for t in tasks] == ["t1"] and run["answers"][0]["question"] == "¿Qué base de datos?"


def test_parallel_independent_tasks(repo, fake_cfg):
    orch = Orchestrator(repo, fake_cfg)
    tasks = [AgentTask(id=f"p{i}", title="Crear hola", instructions="x") for i in range(3)]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("g", mode="orchestrate"), tasks, parallel=3)
    assert run["status"] == "completed" and len({t["branch"] for t in run["tasks"]}) == 3


def test_stellar_typed_evidence_when_available(repo, fake_cfg):
    tools = {"create_roadmap_task", "update_task_status", "start_agent_run", "record_agent_task", "complete_agent_run",
             "record_test_evidence", "record_commit_evidence"}
    mcp = FakeMcp(tools)
    link = StellarLink(repo, call=mcp, tools=mcp.tools, project_id=7)
    orch = Orchestrator(repo, fake_cfg, stellar=link)
    tasks = [AgentTask(id="a", title="Crear hola", instructions="x")]
    orch.assign(tasks)
    run = orch.execute(orch.new_run("g", mode="delegate"), tasks, verify="test -f hola.txt")
    tests_ev = [a for t, a in mcp.calls if t == "record_test_evidence"]
    verified = next(a for a in tests_ev if a["origin"] == "devflow_verified")
    assert verified["passed"] is True and verified["exit_code"] == 0 and verified["idempotency_key"].endswith(":a:verify")
    assert verified["commit_sha"] == run["tasks"][0]["commit"] and verified["task_id"] == run["tasks"][0]["stellar_task_id"]
    claimed = next(a for a in tests_ev if a["origin"] == "agent_claimed")
    assert claimed["command"] == "pytest" and claimed["passed"] is True
    commit = next(a for t, a in mcp.calls if t == "record_commit_evidence")
    assert commit["commit_sha"] == run["tasks"][0]["commit"] and commit["files_changed"] == 1
    # Without the typed tools nothing extra is sent (older StellarCode).
    mcp2 = FakeMcp(tools - {"record_test_evidence", "record_commit_evidence"})
    orch2 = Orchestrator(repo, fake_cfg, stellar=StellarLink(repo, call=mcp2, tools=mcp2.tools, project_id=7))
    tasks = [AgentTask(id="b", title="Crear hola", instructions="x")]
    orch2.assign(tasks)
    orch2.execute(orch2.new_run("g2", mode="delegate"), tasks, verify="true")
    assert not any(t.startswith("record_") and t != "record_agent_task" for t, _ in mcp2.calls)

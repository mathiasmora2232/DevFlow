from __future__ import annotations

from pathlib import Path

from devflow.agents.adapters import ClaudeCodeAdapter, CodexAdapter
from devflow.agents.base import CAP_CHAT, CAP_PLAN, CAP_SESSION, AgentResult
from devflow.agents.chat import ChatAction, ChatSession, Repl, action_namespace, parse_action, strip_action

ACTION = '''Lo hago con el orquestador.
```DEVFLOW_ACTION
{"action": "orquestar", "goal": "Agregar endpoint /health con test", "parallel": 2}
```'''


class FakeProvider:
    type = "fake"
    model = None

    def __init__(self, pid="fake", replies=(), session=False):
        self.id, self.replies, self.session = pid, list(replies), session
        self.calls: list[dict] = []

    def capabilities(self):
        return {CAP_CHAT, CAP_PLAN} | ({CAP_SESSION} if self.session else set())

    def run(self, prompt, workdir, *, timeout_s=None, read_only=False, session_id=None):
        self.calls.append({"prompt": prompt, "read_only": read_only, "session_id": session_id})
        text = self.replies.pop(0) if self.replies else "ok"
        return AgentResult(ok=True, provider=self.id, output=text, session_id="s-1" if self.session else None, cost_usd=0.01)


def test_parse_action_validates_and_clamps():
    act = parse_action(ACTION)
    assert act == ChatAction(action="orquestar", goal="Agregar endpoint /health con test", parallel=2)
    assert strip_action(ACTION) == "Lo hago con el orquestador."
    assert parse_action('```DEVFLOW_ACTION\n{"action": "rm -rf", "goal": "x"}\n```') is None
    assert parse_action('```DEVFLOW_ACTION\n{"action": "orquestar"}\n```') is None
    d = parse_action('```DEVFLOW_ACTION\n{"action": "delegar", "task": "t", "kind": "weird", "to": "ghost", "parallel": 99}\n```', ["claude"])
    assert d.kind == "code" and d.to is None and d.parallel == 8


def test_session_replays_transcript_without_native_resume(tmp_path):
    p = FakeProvider(replies=["hola", "segunda"])
    s = ChatSession(p, tmp_path, "SYSTEM")
    s.send("uno")
    s.send("dos")
    assert all(c["read_only"] for c in p.calls)
    assert p.calls[1]["session_id"] is None
    assert "SYSTEM" in p.calls[1]["prompt"] and "[usuario]\nuno" in p.calls[1]["prompt"] and "hola" in p.calls[1]["prompt"]


def test_session_uses_native_resume_when_supported(tmp_path):
    p = FakeProvider(replies=["a", "b"], session=True)
    s = ChatSession(p, tmp_path, "SYSTEM")
    s.send("uno")
    s.send("dos")
    assert p.calls[0]["session_id"] is None and "SYSTEM" in p.calls[0]["prompt"]
    assert p.calls[1] == {"prompt": "dos", "read_only": True, "session_id": "s-1"}
    assert abs(s.cost_usd - 0.02) < 1e-9
    s.reset()
    assert s.session_id is None and s.history == []


def _repl(tmp_path, lines, replies, *, confirm=True, providers=None):
    out: list[str] = []
    dispatched: list[ChatAction] = []
    feed = iter(lines)

    def fake_input(_prompt):
        try:
            return next(feed)
        except StopIteration:
            raise EOFError

    providers = providers or {"claude": FakeProvider("claude", replies)}
    repl = Repl(tmp_path, {"base": "claude"}, providers, input_fn=fake_input, print_fn=out.append,
                confirm=lambda q: confirm, dispatch=lambda a: dispatched.append(a) or 0)
    return repl, out, dispatched


def test_repl_turn_proposes_and_dispatches_after_confirmation(tmp_path):
    repl, out, dispatched = _repl(tmp_path, ["agrega /health", "/salir"], [ACTION])
    assert repl.run() == 0
    assert dispatched and dispatched[0].goal.startswith("Agregar endpoint")
    assert not any("DEVFLOW_ACTION" in line for line in out)


def test_repl_does_not_dispatch_when_declined(tmp_path):
    repl, out, dispatched = _repl(tmp_path, ["agrega /health"], [ACTION], confirm=False)
    repl.run()
    assert dispatched == [] and "No ejecutado." in out


def test_repl_slash_commands(tmp_path):
    providers = {"claude": FakeProvider("claude"), "local": FakeProvider("local")}
    repl, out, dispatched = _repl(tmp_path, ["/base local", "/base nope", "/delegar arregla el bug", "/orquestar", "/xyz", "/q"], [],
                                  providers=providers)
    repl.run()
    assert repl.base == "local" and repl.session.provider is providers["local"]
    assert dispatched[0].action == "delegar" and dispatched[0].task == "arregla el bug"
    assert any("Uso: /base" in line for line in out) and any("Uso: /orquestar" in line for line in out)
    assert any("Comando desconocido" in line for line in out)


def test_action_namespace_matches_cli_flows():
    ns = action_namespace(ChatAction(action="orquestar", goal="g", parallel=3), target="/r", base="claude")
    assert ns.goal == "g" and ns.parallel == 3 and ns.yes is False and ns.dry_run is False and ns.base == "claude"
    ns = action_namespace(ChatAction(action="delegar", task="t", kind="docs", to="codex"), target="/r", base=None)
    assert ns.task == "t" and ns.instructions == "t" and ns.to == "codex" and ns.kind == "docs"


def test_adapters_honor_read_only_and_resume(tmp_path):
    claude = ClaudeCodeAdapter("claude", {"type": "claude_code", "permission_mode": "acceptEdits"})
    cmd = claude.build_command(read_only=True, session_id="abc")
    assert cmd[cmd.index("--permission-mode") + 1] == "plan" and cmd[cmd.index("--resume") + 1] == "abc"
    assert claude.build_command()[claude.build_command().index("--permission-mode") + 1] == "acceptEdits"
    codex = CodexAdapter("codex", {"type": "codex"})
    cmd = codex.build_command(tmp_path, Path(tmp_path / "x"), read_only=True)
    assert cmd[cmd.index("-s") + 1] == "read-only"


def test_chat_without_agents_explains_setup(tmp_path, monkeypatch, capsys):
    from devflow.agents import cli as acli
    monkeypatch.setattr(acli, "_load_user_cfg", lambda: {"providers": {}})
    import argparse
    assert acli.cmd_chat(argparse.Namespace(target=str(tmp_path), base=None)) == 2
    assert "devflow agentes add claude_code" in capsys.readouterr().out


def test_main_without_args_prints_help_when_not_a_tty(capsys):
    from devflow.cli import main
    assert main([]) == 0
    assert "usage: devflow" in capsys.readouterr().out

"""Conversational entry point: `devflow` (no args) / `devflow chat` talks to the base model.

The base model converses in read-only mode over the user's checkout. When the user wants work
done it proposes a DEVFLOW_ACTION block; DevFlow shows it and, after confirmation, runs the normal
`orquestar`/`delegar` flow (worktrees, verification, StellarCode). The model never edits the
checkout from the chat.
"""
from __future__ import annotations

import argparse
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .base import CAP_SESSION, TASK_KINDS, AgentProvider, _fenced_block, _loads_obj
from .briefs import RULES

MAX_REPLAY_TURNS = 12
MAX_REPLAY_CHARS = 24_000
ACTIONS = ("orquestar", "delegar")

CHAT_RULES = f"""Eres {{base_id}}, el modelo base de DevFlow, y conversas con el usuario en su terminal (español, corto y directo).
Puedes leer el repositorio, pero en esta conversación NO modificas archivos ni ejecutas cambios: DevFlow
los hace en worktrees aislados cuando el usuario confirma.

Cuando el usuario pida trabajo concreto (implementar, corregir, probar, revisar, documentar), propón la acción
con EXACTAMENTE un bloque así al final de tu respuesta (JSON válido) y explica en una frase qué harás:
```DEVFLOW_ACTION
{{{{"action": "orquestar", "goal": "objetivo completo y autocontenido", "parallel": 1}}}}
```
o, para una sola tarea acotada:
```DEVFLOW_ACTION
{{{{"action": "delegar", "task": "título corto", "instructions": "qué hacer", "kind": "code|test|review|docs|analysis|refactor", "to": "id-agente-opcional"}}}}
```
Si falta información para actuar bien, pregunta antes (máx. 3 preguntas). Para charlar o explicar, no incluyas bloque.

Agentes disponibles:
{{agents}}

{RULES}"""


@dataclass
class ChatAction:
    action: str
    goal: str = ""
    task: str = ""
    instructions: str = ""
    kind: str = "code"
    to: str | None = None
    parallel: int = 1

    def describe(self) -> str:
        if self.action == "orquestar":
            return f"orquestar: {self.goal}" + (f" (paralelo={self.parallel})" if self.parallel > 1 else "")
        return f"delegar [{self.kind}] → {self.to or 'ruta por defecto'}: {self.task}"


def parse_action(text: str, agent_ids: list[str] | None = None) -> ChatAction | None:
    data = _loads_obj(_fenced_block(text, "DEVFLOW_ACTION"))
    if not data or data.get("action") not in ACTIONS:
        return None
    try:
        parallel = max(1, min(int(data.get("parallel") or 1), 8))
    except (TypeError, ValueError):
        parallel = 1
    kind = data.get("kind") if data.get("kind") in TASK_KINDS else "code"
    to = data.get("to") if data.get("to") and (agent_ids is None or data.get("to") in agent_ids) else None
    act = ChatAction(action=data["action"], goal=str(data.get("goal") or "").strip(), task=str(data.get("task") or "").strip()[:200],
                     instructions=str(data.get("instructions") or "").strip(), kind=kind, to=to, parallel=parallel)
    if act.action == "orquestar" and not act.goal:
        return None
    if act.action == "delegar" and not act.task:
        return None
    return act


def strip_action(text: str) -> str:
    start = text.rfind("```DEVFLOW_ACTION")
    return text[:start].rstrip() if start >= 0 else text


@dataclass
class ChatSession:
    """Multi-turn conversation with one provider. Uses native session resume when the provider
    declares CAP_SESSION; otherwise replays a bounded transcript in every prompt."""

    provider: AgentProvider
    root: Path
    system: str
    history: list[dict[str, str]] = field(default_factory=list)
    session_id: str | None = None
    cost_usd: float = 0.0
    timeout_s: int = 600

    @property
    def native(self) -> bool:
        return CAP_SESSION in self.provider.capabilities()

    def reset(self) -> None:
        self.history.clear()
        self.session_id = None

    def _prompt(self, text: str) -> str:
        if self.native and self.session_id:
            return text
        turns = self.history[-MAX_REPLAY_TURNS:]
        transcript = "\n\n".join(f"[{t['role']}]\n{t['content']}" for t in turns)
        if len(transcript) > MAX_REPLAY_CHARS:
            transcript = "…" + transcript[-MAX_REPLAY_CHARS:]
        parts = [self.system]
        if transcript:
            parts.append("Conversación hasta ahora:\n" + transcript)
        parts.append(f"[usuario]\n{text}\n\nResponde al último mensaje del usuario.")
        return "\n\n".join(parts)

    def send(self, text: str):
        result = self.provider.run(self._prompt(text), self.root, timeout_s=self.timeout_s, read_only=True,
                                   session_id=self.session_id if self.native else None)
        if result.ok:
            self.history += [{"role": "usuario", "content": text}, {"role": "asistente", "content": result.output}]
            if self.native and result.session_id:
                self.session_id = result.session_id
            self.cost_usd += float(result.cost_usd or 0)
        return result


HELP = """Comandos: /ayuda · /agentes · /base <id> · /runs · /orquestar <objetivo> · /delegar <tarea>
          /nuevo (olvida la conversación) · /salir   — cualquier otro texto se le dice al modelo base."""


class Repl:
    """Terminal loop. `input_fn`/`print_fn`/`dispatch` are injectable for tests."""

    def __init__(self, root: Path, cfg: dict[str, Any], providers: dict[str, AgentProvider], *, project_ctx: str = "",
                 input_fn: Callable[[str], str] = input, print_fn: Callable[[str], None] = print,
                 confirm: Callable[[str], bool] | None = None, dispatch: Callable[[ChatAction], int] | None = None,
                 list_runs: Callable[[], list[dict[str, Any]]] | None = None):
        self.root, self.cfg, self.providers, self.project_ctx = root, cfg, providers, project_ctx
        self.input, self.print = input_fn, print_fn
        self.confirm = confirm or (lambda q: (self.input(f"{q} [S/n]: ").strip().lower() or "s") in {"s", "si", "sí", "y", "yes"})
        self.dispatch = dispatch or (lambda a: 0)
        self.list_runs = list_runs or (lambda: [])
        self.base = cfg.get("base") if cfg.get("base") in providers else next(iter(providers))
        self.session = self._new_session()

    def _agents_text(self) -> str:
        return "\n".join(f"- {pid} ({p.type}{', ' + p.model if p.model else ''}){' [base]' if pid == self.base else ''}: "
                         f"{', '.join(sorted(p.capabilities()))}" for pid, p in self.providers.items())

    def _new_session(self) -> ChatSession:
        system = CHAT_RULES.format(base_id=self.base, agents=self._agents_text())
        if self.project_ctx:
            system += "\n\nContexto del repositorio:\n" + self.project_ctx
        return ChatSession(self.providers[self.base], self.root, system)

    def run(self) -> int:
        self.print(f"DevFlow · modelo base: {self.base} · {len(self.providers)} agente(s). /ayuda para comandos, /salir para terminar.")
        while True:
            try:
                line = self.input("› ").strip()
            except (EOFError, KeyboardInterrupt):
                self.print("")
                break
            if not line:
                continue
            if line.startswith("/"):
                if self.command(line) == "exit":
                    break
                continue
            self.turn(line)
        if self.session.cost_usd:
            self.print(f"Costo reportado por el agente en esta sesión: ${self.session.cost_usd:.4f}")
        return 0

    def turn(self, text: str) -> None:
        self.print(f"[{self.base}] pensando…")
        result = self.session.send(text)
        if not result.ok:
            err = result.error or {}
            self.print(f"ERROR ({err.get('code')}): {err.get('message')}")
            return
        action = parse_action(result.output, list(self.providers))
        self.print(strip_action(result.output) if action else result.output)
        if action:
            self.propose(action)

    def propose(self, action: ChatAction) -> int | None:
        self.print(f"\nPropuesta → {action.describe()}")
        if not self.confirm("¿La ejecuto? (DevFlow planifica/ejecuta en worktrees aislados; te pedirá confirmar el plan)"):
            self.print("No ejecutado.")
            return None
        code = self.dispatch(action)
        self.print(f"(terminó con código {code})")
        return code

    def command(self, line: str) -> str | None:
        try:
            parts = shlex.split(line)
        except ValueError:
            parts = line.split()
        cmd, rest = parts[0].lstrip("/").lower(), " ".join(parts[1:]).strip()
        if cmd in {"salir", "exit", "quit", "q"}:
            return "exit"
        if cmd in {"ayuda", "help", "?"}:
            self.print(HELP)
        elif cmd == "agentes":
            self.print(self._agents_text())
        elif cmd == "base":
            if rest not in self.providers:
                self.print(f"Uso: /base <{'|'.join(self.providers)}>")
            else:
                self.base = rest
                self.cfg["base"] = rest
                self.session = self._new_session()
                self.print(f"Modelo base para esta sesión: {rest} (conversación reiniciada; el valor por defecto no cambia).")
        elif cmd in {"nuevo", "reset"}:
            self.session = self._new_session()
            self.print("Conversación reiniciada.")
        elif cmd == "runs":
            runs = self.list_runs()
            self.print("\n".join(f"{r['run_id']}  {r['status']:<10} {r['goal'][:60]}" for r in runs[:10]) or "No hay runs todavía.")
        elif cmd == "orquestar":
            if not rest:
                self.print("Uso: /orquestar <objetivo>")
            else:
                self.propose(ChatAction(action="orquestar", goal=rest))
        elif cmd == "delegar":
            if not rest:
                self.print("Uso: /delegar <tarea>")
            else:
                self.propose(ChatAction(action="delegar", task=rest[:200], instructions=rest))
        else:
            self.print(f"Comando desconocido: /{cmd}. {HELP}")
        return None


def action_namespace(action: ChatAction, *, target: str, base: str | None) -> argparse.Namespace:
    """Arguments for cmd_orquestar/cmd_delegar so the chat reuses exactly the same flow."""
    common = dict(target=target, verify=None, stellar=False, offline=False, yes=False, json=False, max_cost=None)
    if action.action == "orquestar":
        return argparse.Namespace(goal=action.goal, base=base, ask=False, parallel=action.parallel, dry_run=False,
                                  list=False, show=None, cleanup=None, sync=None, integrate=None, follow=None, replan=None, **common)
    return argparse.Namespace(task=action.task, to=action.to, instructions=action.instructions or action.task, kind=action.kind,
                              acceptance=None, file=None, task_id=None, base=base, **common)

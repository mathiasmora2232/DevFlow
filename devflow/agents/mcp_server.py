"""DevFlow's own MCP server (stdio): lets a base agent (Claude Code, Codex…) delegate by tool call.

    claude mcp add devflow -- devflow mcp-server

Tools mirror the CLI flows non-interactively (same worktrees, verification, run records and
StellarCode linkage). Agents that run without sandbox are refused here: they need a human
confirmation that a tool call cannot give.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
from pathlib import Path
from typing import Any

from ..config import load_config
from ..detector import detect_stack
from . import config as acfg
from .adapters import build_provider
from .base import TASK_KINDS, AgentTask
from .orchestrator import Orchestrator, OrchestratorError, SilentUI, list_runs, load_run, read_events, summary_markdown
from .workspace import WorkspaceError

MAX_PARALLEL = 4


class ToolError(RuntimeError):
    pass


def _root(target: str | None) -> Path:
    root = Path(target or ".").expanduser().resolve()
    if not root.is_dir():
        raise ToolError(f"target no existe: {root}")
    return root


def _effective(root: Path, base: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    project_cfg = load_config(root) or {}
    try:
        cfg = acfg.effective_config(acfg.load_agents_config(), project_cfg)
    except acfg.AgentConfigError as exc:
        raise ToolError(f"agents.yml inválido: {exc}") from exc
    if not cfg["providers"]:
        raise ToolError("no hay agentes configurados: el usuario debe ejecutar `devflow agentes add claude_code` (o codex / openai_compatible)")
    if base:
        if base not in cfg["providers"]:
            raise ToolError(f"agente base desconocido: {base}")
        cfg["base"] = base
    return cfg, project_cfg


def _orchestrator(root: Path, cfg: dict[str, Any], project_cfg: dict[str, Any], stellar: bool) -> Orchestrator:
    link = None
    if stellar or (project_cfg.get("stellarcode") or {}).get("enabled"):
        from ..stellar import StellarError
        from .stellar_link import StellarLink
        link = StellarLink(root)
        try:
            link.check()
        except StellarError:
            link = None  # run stays pending_sync; `devflow orquestar --sync <run>` later
    return Orchestrator(root, cfg, ui=SilentUI(), stellar=link, project_cfg=project_cfg, detected=detect_stack(root))


def _refuse_dangerous(cfg: dict[str, Any], tasks: list[AgentTask]) -> None:
    risky = sorted({t.provider for t in tasks if acfg.is_dangerous(cfg["providers"][t.provider])})
    if risky:
        raise ToolError(f"{', '.join(risky)} corre sin sandbox; por MCP no se permite (requiere confirmación humana en `devflow orquestar`)")


def _cost(value: float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ToolError("max_cost_usd debe ser un número positivo (USD)")
    return float(value)


def _run_view(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": run["run_id"], "status": run["status"], "base": run.get("base"), "goal": run.get("goal"),
        "assumptions": run.get("assumptions", []), "counts": run.get("counts"), "sync": run.get("sync"),
        "cost_usd": run.get("cost_usd"), "max_cost_usd": run.get("max_cost_usd"), "replans": run.get("replans", []),
        "integration": run.get("integration"),
        "tasks": [{k: t.get(k) for k in ("id", "title", "kind", "provider", "status", "branch", "worktree", "commit", "diff_stat",
                                         "verification", "evidence", "superseded_by")} | {"report": (t.get("result") or {}).get("report"),
                                                                         "error": (t.get("result") or {}).get("error")}
                  for t in run.get("tasks", [])],
        "summary_markdown": summary_markdown(run),
        "record": f"ops/agent-runs/{run['run_id']}/run.json",
    }


# ── tool implementations (plain functions: testable without an MCP client) ──

def agents(target: str = ".", check: bool = False) -> dict[str, Any]:
    root = _root(target)
    cfg, _ = _effective(root)
    out = []
    for pid, pcfg in cfg["providers"].items():
        prov = build_provider(pid, pcfg)
        item: dict[str, Any] = {"id": pid, "type": prov.type, "model": prov.model, "capabilities": sorted(prov.capabilities()),
                                "base": pid == cfg.get("base"), "dangerous": acfg.is_dangerous(pcfg)}
        if check:
            item["health"] = prov.available().to_dict()
        out.append(item)
    return {"base": cfg.get("base"), "agents": out, "routing": cfg.get("routing") or {}}


def plan(goal: str, target: str = ".", base: str | None = None) -> dict[str, Any]:
    root = _root(target)
    cfg, project_cfg = _effective(root, base)
    orch = Orchestrator(root, cfg, ui=SilentUI(), project_cfg=project_cfg, detected=detect_stack(root))
    run = orch.new_run(goal, mode="orchestrate")
    tasks = orch.plan(goal, run)
    orch.assign(tasks)
    return {"base": orch.base, "assumptions": run["assumptions"], "answers": run["answers"], "tasks": [t.to_dict() for t in tasks]}


def delegate(task: str, instructions: str = "", kind: str = "code", to: str | None = None, acceptance: list[str] | None = None,
             files: list[str] | None = None, verify: str | None = None, target: str = ".", stellar: bool = False,
             stellar_task_id: int | None = None, max_cost_usd: float | None = None) -> dict[str, Any]:
    if kind not in TASK_KINDS:
        raise ToolError(f"kind inválido: {kind} (usa {', '.join(TASK_KINDS)})")
    root = _root(target)
    cfg, project_cfg = _effective(root)
    orch = _orchestrator(root, cfg, project_cfg, stellar)
    t = AgentTask(id="t1", title=task[:200], instructions=instructions or task, kind=kind, acceptance=acceptance or [], context_files=files or [])
    orch.assign([t], forced=to)
    _refuse_dangerous(cfg, [t])
    run = orch.new_run(task, mode="delegate")
    run = orch.execute(run, [t], verify=verify, stellar_task_ids={"t1": stellar_task_id} if stellar_task_id else None,
                       max_cost_usd=_cost(max_cost_usd), replan=0)
    return _run_view(run)


def orchestrate(goal: str, target: str = ".", base: str | None = None, parallel: int = 1, verify: str | None = None,
                tasks: list[dict[str, Any]] | None = None, stellar: bool = False, max_cost_usd: float | None = None,
                replan: int | None = None) -> dict[str, Any]:
    root = _root(target)
    cfg, project_cfg = _effective(root, base)
    orch = _orchestrator(root, cfg, project_cfg, stellar)
    run = orch.new_run(goal, mode="orchestrate")
    if tasks:
        # The calling agent already planned (e.g. after reviewing `devflow_plan`): use its tasks as-is.
        planned = [AgentTask.from_dict(x, i) for i, x in enumerate(tasks) if isinstance(x, dict)]
        if not planned:
            raise ToolError("tasks vacío o inválido")
    else:
        planned = orch.plan(goal, run)
    orch.assign(planned)
    _refuse_dangerous(cfg, planned)
    if replan is not None and not 0 <= int(replan) <= acfg.MAX_REPLAN:
        raise ToolError(f"replan debe estar entre 0 y {acfg.MAX_REPLAN}")
    run = orch.execute(run, planned, parallel=max(1, min(int(parallel or 1), MAX_PARALLEL)), verify=verify,
                       max_cost_usd=_cost(max_cost_usd), replan=replan)
    return _run_view(run)


def integrate(run_id: str, target: str = ".", resolve: bool = True, resolver: str | None = None, onto: str | None = None,
              verify: str | None = None, stellar: bool = False) -> dict[str, Any]:
    from .integrate import integrate_run, pick_resolver
    _check_run_id(run_id)
    root = _root(target)
    cfg, project_cfg = _effective(root)
    providers = {pid: build_provider(pid, p) for pid, p in cfg["providers"].items()}
    chosen = pick_resolver(providers, resolver, cfg.get("base")) if resolve else None
    if chosen and acfg.is_dangerous(cfg["providers"][chosen]):
        raise ToolError(f"{chosen} corre sin sandbox; por MCP no puede resolver conflictos (usa resolver=<otro> o resolve=false)")
    link = _orchestrator(root, cfg, project_cfg, stellar).stellar
    run = integrate_run(root, run_id, providers, base=cfg.get("base"), resolver=chosen, resolve=resolve, onto=onto, verify=verify,
                        ui=SilentUI(), stellar=link)
    return {"run_id": run_id, **run["integration"]}


def runs(target: str = ".", limit: int = 20) -> dict[str, Any]:
    root = _root(target)
    return {"runs": [{"run_id": r["run_id"], "status": r["status"], "mode": r.get("mode"), "goal": r.get("goal"), "tasks": len(r.get("tasks", []))}
                     for r in list_runs(root)[: max(1, min(limit, 100))]]}


def _check_run_id(run_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}", run_id or "") or ".." in run_id:
        raise ToolError(f"run_id inválido: {run_id!r}")


def run_detail(run_id: str, target: str = ".", events_limit: int = 50) -> dict[str, Any]:
    _check_run_id(run_id)
    root = _root(target)
    events, _ = read_events(root, run_id)
    try:
        view = _run_view(load_run(root, run_id))
    except (OSError, ValueError, KeyError, OrchestratorError) as exc:
        if events:  # still planning: no run.json yet, but progress exists
            return {"run_id": run_id, "status": "planning", "events": events[-events_limit:]}
        raise ToolError(f"run no encontrado: {run_id}") from exc
    return view | {"events": events[-max(0, min(events_limit, 500)):]}


def _guard(fn, *args, **kwargs) -> str:
    """Run a tool keeping stdout clean (stdio transport) and returning JSON text."""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            result = fn(*args, **kwargs)
    except (ToolError, OrchestratorError, WorkspaceError) as exc:
        raise ToolError(str(exc)) from exc
    return json.dumps(result, ensure_ascii=False, default=str)


def build_server():
    import anyio
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("devflow", log_level="WARNING", instructions=(
        "DevFlow delega trabajo de código a agentes (Claude Code, Codex, modelos locales) en worktrees git aislados, "
        "verifica con el comando dado y registra evidencia y estado (StellarCode si el proyecto está enlazado). "
        "Flujo típico: devflow_agents → devflow_plan (revisa) → devflow_orchestrate(tasks=…) o devflow_delegate por tarea → devflow_integrate(run_id). "
        "Nada se fusiona ni despliega: el resultado son ramas devflow/<run>/<tarea> para revisar."))

    async def call(fn, *args, **kwargs) -> str:
        return await anyio.to_thread.run_sync(lambda: _guard(fn, *args, **kwargs))

    @server.tool()
    async def devflow_agents(target: str = ".", check: bool = False) -> str:
        """Agentes configurados, modelo base, capacidades y (check=true) disponibilidad."""
        return await call(agents, target, check)

    @server.tool()
    async def devflow_plan(goal: str, target: str = ".", base: str | None = None) -> str:
        """El modelo base de DevFlow propone tareas (no ejecuta nada). Útil para revisar antes de orquestar."""
        return await call(plan, goal, target, base)

    @server.tool()
    async def devflow_delegate(task: str, instructions: str = "", kind: str = "code", to: str | None = None,
                               acceptance: list[str] | None = None, files: list[str] | None = None, verify: str | None = None,
                               target: str = ".", stellar: bool = False, stellar_task_id: int | None = None,
                               max_cost_usd: float | None = None) -> str:
        """Delega UNA tarea a un agente en su propio worktree/rama. kind: code|test|review|docs|analysis|refactor.
        verify: comando que DevFlow ejecuta después (evidencia verificada). Devuelve rama, commit, verificación y reporte."""
        return await call(delegate, task, instructions, kind, to, acceptance, files, verify, target, stellar, stellar_task_id, max_cost_usd)

    @server.tool()
    async def devflow_orchestrate(goal: str, target: str = ".", base: str | None = None, parallel: int = 1, verify: str | None = None,
                                  tasks: list[dict[str, Any]] | None = None, stellar: bool = False,
                                  max_cost_usd: float | None = None, replan: int | None = None) -> str:
        """Planifica (o usa `tasks` ya revisadas: id,title,instructions,kind,acceptance,provider,depends_on) y ejecuta
        las tareas en worktrees aislados, en paralelo hasta `parallel` (máx. 4). Sin preguntas: supuestos explícitos.
        max_cost_usd: tope de costo reportado (las tareas restantes se omiten). replan: rondas (0-3) en que el base
        propone tareas de reemplazo para las fallidas."""
        return await call(orchestrate, goal, target, base, parallel, verify, tasks, stellar, max_cost_usd, replan)

    @server.tool()
    async def devflow_integrate(run_id: str, target: str = ".", resolve: bool = True, resolver: str | None = None,
                                onto: str | None = None, verify: str | None = None, stellar: bool = False) -> str:
        """Integra las ramas con éxito de un run en una rama nueva devflow/<run>/integracion (worktree propio, orden de
        dependencias). Los conflictos los resuelve un agente que edita archivos (resolve=false para no hacerlo); solo se
        acepta si no quedan marcadores. Luego corre `verify`. No toca la rama del usuario ni hace push."""
        return await call(integrate, run_id, target, resolve, resolver, onto, verify, stellar)

    @server.tool()
    async def devflow_runs(target: str = ".", limit: int = 20) -> str:
        """Historial de runs de agentes del repositorio."""
        return await call(runs, target, limit)

    @server.tool()
    async def devflow_run(run_id: str, target: str = ".", events_limit: int = 50) -> str:
        """Detalle de un run: tareas, ramas, commits, verificación, evidencia, costo, re-planificaciones, resumen y los
        últimos eventos de progreso (sirve para seguir un run en curso)."""
        return await call(run_detail, run_id, target, events_limit)

    return server


def cmd_mcp_server(args: argparse.Namespace) -> int:
    build_server().run("stdio")
    return 0


def register_mcp_server(sub) -> None:
    ms = sub.add_parser("mcp-server", help="Servidor MCP (stdio) para que Claude Code/Codex deleguen vía tool-call: `claude mcp add devflow -- devflow mcp-server`")
    ms.set_defaults(func=cmd_mcp_server)

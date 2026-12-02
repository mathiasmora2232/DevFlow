"""CLI for agent providers and orchestration: `devflow agentes`, `devflow delegar`, `devflow orquestar`."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ..config import load_config
from ..detector import detect_stack
from ..stellar import StellarError
from . import config as acfg
from .adapters import build_provider
from .base import TASK_KINDS, AgentTask
from .orchestrator import Orchestrator, OrchestratorError, cleanup_run, list_runs, load_run, summary_markdown
from .stellar_link import StellarLink
from .workspace import WorkspaceError

INSTALL_HINTS = {
    "claude_code": "Instala Claude Code y abre `claude` una vez para iniciar sesión con tu suscripción.",
    "codex": "Instala Codex (`npm i -g @openai/codex`) y ejecuta `codex login` con tu cuenta.",
    "openai_compatible": "Levanta el servidor (p. ej. `ollama serve` y `ollama pull <modelo>`).",
}


class TerminalUI:
    def __init__(self, interactive: bool | None = None):
        self.interactive = sys.stdin.isatty() if interactive is None else interactive

    def info(self, msg: str) -> None:
        print(msg, file=sys.stderr)

    def ask(self, question: str, default: str = "", choices: list[str] | None = None) -> str:
        if not self.interactive:
            return default
        opts = f" [{'/'.join(choices)}]" if choices else ""
        while True:
            raw = input(f"{question}{opts}{f' ({default})' if default else ''}: ").strip()
            value = raw or default
            if not choices or value in choices:
                return value
            print(f"Opción no válida; elige una de: {', '.join(choices)}", file=sys.stderr)

    def confirm(self, question: str, default: bool = True) -> bool:
        if not self.interactive:
            return default
        raw = input(f"{question} [{'S/n' if default else 's/N'}]: ").strip().lower()
        return default if not raw else raw in {"s", "si", "sí", "y", "yes"}


def _load_user_cfg() -> dict[str, Any]:
    try:
        return acfg.load_agents_config()
    except acfg.AgentConfigError as exc:
        raise SystemExit(f"ERROR en {acfg.agents_path()}: {exc}")


# ── devflow agentes ─────────────────────────────────────────────────────────────

def cmd_agentes(args) -> int:
    ui = TerminalUI()
    cfg = _load_user_cfg()
    action = args.action
    try:
        if action == "list":
            return _print_agents(cfg, check=False)
        if action == "doctor":
            return _print_agents(cfg, check=True)
        if action == "add":
            kind = args.kind
            if kind not in acfg.TEMPLATES:
                print(f"ERROR: tipo inválido; usa uno de: {', '.join(acfg.TEMPLATES)}")
                return 2
            overrides: dict[str, Any] = {"model": args.model, "base_url": args.base_url, "api_key_env": args.api_key_env,
                                         "permission_mode": args.permission_mode, "sandbox": args.sandbox}
            if args.command_line:
                overrides["command"] = args.command_line.split() if kind == "command" else args.command_line
            pcfg = acfg.new_provider(kind, **overrides)
            if acfg.is_dangerous(pcfg) and not args.allow_danger:
                print("ERROR: ese modo desactiva el sandbox/permisos del agente. Repite con --allow-danger si de verdad lo quieres.")
                return 2
            pid = args.id or acfg.DEFAULT_IDS[kind]
            cfg, needs_choice = acfg.add_provider(cfg, pid, pcfg, make_base=True if args.base else None)
            if needs_choice:
                if ui.interactive:
                    choice = ui.ask("Hay varios agentes. ¿Cuál es el modelo base (el que conversa, pregunta y reparte)?", cfg["base"], list(cfg["providers"]))
                    cfg = acfg.set_base(cfg, choice)
                else:
                    print(f"Modelo base se mantiene: {cfg['base']} (cámbialo con `devflow agentes base <id>`).")
            path = acfg.save_agents_config(cfg)
            print(f"Agente {pid} ({kind}) agregado en {path}. Base: {cfg['base']}")
            health = build_provider(pid, pcfg).available()
            if not health.available:
                print(f"Aviso: {health.detail}. {INSTALL_HINTS.get(kind, '')}")
            return 0
        if action == "remove":
            cfg, needs_choice = acfg.remove_provider(cfg, _need(args.name, "remove <id>"))
            if needs_choice and ui.interactive:
                cfg = acfg.set_base(cfg, ui.ask("Quitaste el modelo base. ¿Cuál queda como base?", cfg["base"], list(cfg["providers"])))
            acfg.save_agents_config(cfg)
            print(f"Agente {args.name} quitado. Base: {cfg['base'] or '(ninguno)'}")
            return 0
        if action == "base":
            cfg = acfg.set_base(cfg, _need(args.name, "base <id>"))
            acfg.save_agents_config(cfg)
            print(f"Modelo base: {cfg['base']}")
            return 0
        if action == "route":
            kind, pid = _need(args.name, "route <kind> <id>"), _need(args.value, "route <kind> <id>")
            if kind not in TASK_KINDS:
                print(f"ERROR: kind inválido; usa uno de: {', '.join(TASK_KINDS)}")
                return 2
            cfg.setdefault("routing", {}).setdefault("by_kind", {})[kind] = pid
            acfg.save_agents_config(cfg)
            print(f"Tareas {kind} → {pid}")
            return 0
    except acfg.AgentConfigError as exc:
        print(f"ERROR: {exc}")
        return 2
    return 2


def _need(value: str | None, usage: str) -> str:
    if not value:
        raise acfg.AgentConfigError(f"uso: devflow agentes {usage}")
    return value


def _print_agents(cfg: dict[str, Any], *, check: bool) -> int:
    providers = cfg.get("providers") or {}
    if not providers:
        print("No hay agentes configurados. Ejemplos:\n  devflow agentes add claude_code\n  devflow agentes add codex\n"
              "  devflow agentes add openai_compatible --id local --model qwen2.5-coder:14b --base-url http://localhost:11434/v1")
        return 0
    rc = 0
    print(f"Config: {acfg.agents_path()}")
    for pid, p in providers.items():
        mark = "★ base" if pid == cfg.get("base") else "      "
        line = f"{mark} {pid:<12} {p['type']:<18} modelo={p.get('model') or 'default'}"
        if check:
            h = build_provider(pid, p).available()
            line += f"  {'OK' if h.available else 'NO DISPONIBLE'} {h.version or ''} {'' if h.available else h.detail}"
            rc = rc if h.available else 1
        print(line)
    by_kind = (cfg.get("routing") or {}).get("by_kind") or {}
    if by_kind:
        print("Rutas por tipo: " + ", ".join(f"{k}→{v}" for k, v in by_kind.items()))
    return rc


# ── shared setup ────────────────────────────────────────────────────────────────

def _setup(args, ui: TerminalUI) -> tuple[Orchestrator, dict[str, Any]] | int:
    root = Path(args.target).resolve()
    project_cfg = load_config(root) or {}
    cfg = acfg.effective_config(_load_user_cfg(), project_cfg)
    if not cfg["providers"]:
        print("ERROR: no hay agentes disponibles (configura con `devflow agentes add …` o revisa agents.allowed en .devflow.yml).")
        return 2
    if getattr(args, "base", None):
        if args.base not in cfg["providers"]:
            print(f"ERROR: agente base desconocido {args.base}")
            return 2
        cfg["base"] = args.base
    stellar = None
    stellar_enabled = bool((project_cfg.get("stellarcode") or {}).get("enabled"))
    if (args.stellar or stellar_enabled) and not args.offline:
        stellar = StellarLink(root)
        try:
            stellar.check()
        except StellarError as exc:
            print(f"StellarCode no disponible: {exc}", file=sys.stderr)
            if args.stellar and not ui.confirm("¿Continuar sin StellarCode (queda pending_sync; luego `devflow orquestar --sync <run>`)?", default=not ui.interactive):
                return 5
            stellar = None
    try:
        orch = Orchestrator(root, cfg, ui=ui, stellar=stellar, project_cfg=project_cfg, detected=detect_stack(root))
    except (OrchestratorError, WorkspaceError) as exc:
        print(f"ERROR: {exc}")
        return 2
    return orch, cfg


def _danger_guard(orch: Orchestrator, cfg: dict[str, Any], tasks: list[AgentTask], args, ui: TerminalUI) -> bool:
    risky = sorted({t.provider for t in tasks if acfg.is_dangerous(cfg["providers"][t.provider])})
    if not risky:
        return True
    if args.yes or not ui.interactive:
        print(f"ERROR: {', '.join(risky)} corre sin sandbox/permisos; requiere confirmación interactiva (no se permite con --yes).")
        return False
    return ui.confirm(f"{', '.join(risky)} corre SIN sandbox. ¿Continuar?", default=False)


def _finish(run: dict[str, Any], args) -> int:
    if args.json:
        print(json.dumps(run, ensure_ascii=False, indent=2, default=str))
    else:
        print(summary_markdown(run))
        print(f"Registro: ops/agent-runs/{run['run_id']}/run.json")
    return 0 if run["status"] == "completed" else 1


def _print_plan(tasks: list[AgentTask], base: str) -> None:
    print(f"\nPlan del modelo base ({base}):", file=sys.stderr)
    for t in tasks:
        deps = f" ← {', '.join(t.depends_on)}" if t.depends_on else ""
        print(f"  {t.id:<6} [{t.kind:<8}] → {t.provider:<10} {t.title}{deps}", file=sys.stderr)


# ── devflow delegar ─────────────────────────────────────────────────────────────

def cmd_delegar(args) -> int:
    ui = TerminalUI()
    setup = _setup(args, ui)
    if isinstance(setup, int):
        return setup
    orch, cfg = setup
    task = AgentTask(id="t1", title=args.task[:200], instructions=args.instructions or args.task, kind=args.kind,
                     acceptance=args.acceptance or [], context_files=args.file or [])
    try:
        orch.assign([task], forced=args.to)
        if not _danger_guard(orch, cfg, [task], args, ui):
            return 2
        run = orch.new_run(args.task, mode="delegate")
        run = orch.execute(run, [task], verify=args.verify, stellar_task_ids={"t1": args.task_id} if args.task_id else None,
                           max_cost_usd=getattr(args, "max_cost", None), replan=0)
    except (OrchestratorError, WorkspaceError) as exc:
        print(f"ERROR: {exc}")
        return 2
    return _finish(run, args)


# ── devflow orquestar ───────────────────────────────────────────────────────────

def cmd_orquestar(args) -> int:
    root = Path(args.target).resolve()
    if args.list:
        runs = list_runs(root)
        if not runs:
            print("No hay runs todavía.")
        for r in runs[:30]:
            print(f"{r['run_id']}  {r['status']:<10} {r.get('mode','orchestrate'):<11} tareas={len(r['tasks'])} base={r.get('base')}  {r['goal'][:60]}")
        return 0
    if args.show:
        run = load_run(root, args.show)
        print(json.dumps(run, ensure_ascii=False, indent=2) if args.json else summary_markdown(run))
        return 0
    if args.cleanup:
        removed = cleanup_run(root, args.cleanup)
        print(f"Worktrees eliminados: {len(removed)} (las ramas devflow/{args.cleanup}/* se conservan)")
        return 0
    if args.sync:
        return _resync(root, args.sync)
    if getattr(args, "integrate", None):
        return _integrate(root, args)
    if getattr(args, "follow", None):
        from .orchestrator import follow_run
        try:
            status = follow_run(root, args.follow, print)
        except KeyboardInterrupt:
            return 130
        return 0 if status == "completed" else 1

    ui = TerminalUI()
    goal = args.goal or (ui.ask("¿Qué quieres lograr?") if ui.interactive else "")
    if not goal:
        print("ERROR: indica el objetivo: devflow orquestar \"<objetivo>\"")
        return 2
    setup = _setup(args, ui)
    if isinstance(setup, int):
        return setup
    orch, cfg = setup
    try:
        run = orch.new_run(goal, mode="orchestrate")
        tasks = orch.plan(goal, run)
        orch.assign(tasks, ask=args.ask)
        _print_plan(tasks, orch.base)
        if not args.yes and ui.interactive:
            choice = ui.ask("¿Ejecutar? (s = sí, e = elegir agente por tarea, n = cancelar)", "s", ["s", "e", "n"])
            if choice == "n":
                print("Cancelado; no se ejecutó nada.")
                return 0
            if choice == "e":
                orch.assign(tasks, ask=True)
                _print_plan(tasks, orch.base)
        elif not args.yes and not ui.interactive:
            print("ERROR: sin terminal interactiva hace falta --yes para ejecutar el plan (o revisa el plan con --dry-run).")
            return 2
        if args.dry_run:
            print(json.dumps({"assumptions": run["assumptions"], "tasks": [t.to_dict() for t in tasks]}, ensure_ascii=False, indent=2))
            return 0
        if not _danger_guard(orch, cfg, tasks, args, ui):
            return 2
        run = orch.execute(run, tasks, parallel=max(1, args.parallel), verify=args.verify,
                           max_cost_usd=getattr(args, "max_cost", None), replan=getattr(args, "replan", None))
    except (OrchestratorError, WorkspaceError) as exc:
        print(f"ERROR: {exc}")
        return 2
    return _finish(run, args)


def _integrate(root: Path, args) -> int:
    from .integrate import integrate_run, pick_resolver

    ui = TerminalUI()
    project_cfg = load_config(root) or {}
    cfg = acfg.effective_config(_load_user_cfg(), project_cfg)
    providers = {pid: build_provider(pid, p) for pid, p in cfg["providers"].items()}
    resolve = not args.no_resolve
    try:
        resolver = pick_resolver(providers, args.resolver, cfg.get("base")) if resolve else None
    except OrchestratorError as exc:
        print(f"ERROR: {exc}")
        return 2
    if resolver and acfg.is_dangerous(cfg["providers"][resolver]):
        if args.yes or not ui.interactive or not ui.confirm(f"{resolver} corre SIN sandbox y resolvería conflictos. ¿Continuar?", default=False):
            print(f"ERROR: {resolver} corre sin sandbox; usa --resolver con otro agente o --sin-resolver.")
            return 2
    stellar = None
    if (args.stellar or (project_cfg.get("stellarcode") or {}).get("enabled")) and not args.offline:
        stellar = StellarLink(root)
        try:
            stellar.check()
        except StellarError as exc:
            print(f"StellarCode no disponible (la integración queda solo local): {exc}", file=sys.stderr)
            stellar = None
    try:
        run = integrate_run(root, args.integrate, providers, base=cfg.get("base"), resolver=resolver, resolve=resolve,
                            onto=args.onto, verify=args.verify, ui=ui, stellar=stellar)
    except (OrchestratorError, WorkspaceError) as exc:
        print(f"ERROR: {exc}")
        return 2
    integ = run["integration"]
    if args.json:
        print(json.dumps(integ, ensure_ascii=False, indent=2, default=str))
    else:
        from .integrate import integration_markdown
        print(integration_markdown(integ))
    return 0 if integ["status"] == "integrated" else 1


def _resync(root: Path, run_id: str) -> int:
    run = load_run(root, run_id)
    link = StellarLink(root)
    try:
        link.check()
    except StellarError as exc:
        print(f"ERROR: {exc}")
        return 5
    link.start_run(run)
    for rec in run["tasks"]:
        link.plan_task(run, rec)
        link.record_task(run, rec)
    link.complete_run(run)
    link.close()
    run["sync"] = {"stellar": "pending_sync" if link.errors else "synced", "errors": link.errors}
    from .orchestrator import runs_dir
    (runs_dir(root) / run_id / "run.json").write_text(json.dumps(run, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"Run {run_id}: {run['sync']['stellar']} ({link.calls} llamadas MCP, {len(link.errors)} errores)")
    return 0 if not link.errors else 5


def register(sub) -> None:
    ag = sub.add_parser("agentes", help="Configura agentes (Claude Code, Codex, modelos locales) y el modelo base")
    ag.add_argument("action", nargs="?", choices=["list", "add", "remove", "base", "route", "doctor"], default="list")
    ag.add_argument("name", nargs="?", help="add: tipo (claude_code|codex|openai_compatible|command); remove/base: id; route: kind")
    ag.add_argument("value", nargs="?", help="route: id del agente")
    ag.add_argument("--id"); ag.add_argument("--model"); ag.add_argument("--base-url"); ag.add_argument("--api-key-env", help="NOMBRE de la variable con la clave (nunca el valor)")
    ag.add_argument("--command", dest="command_line", help="Binario o comando del agente")
    ag.add_argument("--permission-mode", help="claude_code: default|acceptEdits|plan|…"); ag.add_argument("--sandbox", help="codex: read-only|workspace-write|…")
    ag.add_argument("--base", action="store_true", help="Marca este agente como modelo base")
    ag.add_argument("--allow-danger", action="store_true", help="Permite modos sin sandbox (bypassPermissions / danger-full-access)")
    ag.set_defaults(func=_agentes_entry)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--target", default=".")
        p.add_argument("--verify", help="Comando que DevFlow ejecuta en el worktree tras cada tarea (evidencia verificada)")
        p.add_argument("--stellar", action="store_true", help="Exige vincular con StellarCode (por defecto se vincula si el proyecto está enlazado)")
        p.add_argument("--offline", action="store_true", help="No sincronizar con StellarCode (queda local)")
        p.add_argument("--yes", action="store_true", help="No pedir confirmación")
        p.add_argument("--json", action="store_true", help="Salida JSON (para agentes)")
        p.add_argument("--presupuesto", dest="max_cost", type=float, metavar="USD",
                       help="Tope de costo reportado por los agentes; al alcanzarlo, las tareas restantes se omiten")

    dl = sub.add_parser("delegar", help="Delega una tarea a un agente en un worktree aislado")
    dl.add_argument("task", help="Título/descripción corta de la tarea")
    dl.add_argument("--to", help="Id del agente (por defecto: ruta por tipo o modelo base)")
    dl.add_argument("--instructions"); dl.add_argument("--kind", choices=list(TASK_KINDS), default="code")
    dl.add_argument("--acceptance", action="append"); dl.add_argument("--file", action="append", help="Archivo de contexto (útil para modelos que devuelven parches)")
    dl.add_argument("--task-id", type=int, help="Vincular a una tarea existente del Kanban StellarCode")
    common(dl)
    dl.set_defaults(func=cmd_delegar)

    oq = sub.add_parser("orquestar", help="El modelo base planifica, pregunta y reparte tareas entre agentes")
    oq.add_argument("goal", nargs="?")
    oq.add_argument("--base", help="Usa otro agente como base solo en este run")
    oq.add_argument("--ask", action="store_true", help="Preguntar qué agente hace cada tarea")
    oq.add_argument("--parallel", type=int, default=1, help="Tareas independientes en paralelo")
    oq.add_argument("--dry-run", action="store_true", help="Solo planificar; no ejecutar")
    oq.add_argument("--list", action="store_true"); oq.add_argument("--show", metavar="RUN"); oq.add_argument("--cleanup", metavar="RUN"); oq.add_argument("--sync", metavar="RUN", help="Reenvía un run a StellarCode")
    oq.add_argument("--replanificar", dest="replan", type=int, metavar="N", help="Rondas de re-planificación si hay tareas fallidas (0-3; por defecto agents.yml/.devflow.yml)")
    oq.add_argument("--seguir", dest="follow", metavar="RUN", help="Muestra el progreso de un run en curso (p. ej. lanzado por MCP)")
    oq.add_argument("--integrar", dest="integrate", metavar="RUN", help="Integra las ramas con éxito del run en devflow/<run>/integracion (no toca tu rama)")
    oq.add_argument("--resolver", help="--integrar: agente que resuelve conflictos (por defecto el base si edita archivos)")
    oq.add_argument("--sin-resolver", dest="no_resolve", action="store_true", help="--integrar: no resolver conflictos con agentes (la rama en conflicto queda fuera)")
    oq.add_argument("--sobre", dest="onto", metavar="REF", help="--integrar: integrar sobre esta ref (por defecto la base del run)")
    common(oq)
    oq.set_defaults(func=cmd_orquestar)


def _agentes_entry(args) -> int:
    # `devflow agentes add codex` → name holds the kind.
    if args.action == "add":
        args.kind = args.name
        if not args.kind:
            print(f"uso: devflow agentes add <{'|'.join(acfg.TEMPLATES)}>")
            return 2
    return cmd_agentes(args)


# ── devflow chat (also `devflow` with no arguments) ─────────────────────────────

def cmd_chat(args) -> int:
    from .chat import Repl, action_namespace

    root = Path(getattr(args, "target", ".") or ".").resolve()
    project_cfg = load_config(root) or {}
    cfg = acfg.effective_config(_load_user_cfg(), project_cfg)
    if not cfg["providers"]:
        print("DevFlow no tiene agentes configurados todavía.\n"
              "  devflow agentes add claude_code   # usa tu sesión de Claude Code\n"
              "  devflow agentes add codex         # usa tu sesión de Codex\n"
              "  devflow agentes add openai_compatible --model <modelo>   # Ollama / LM Studio / vLLM\n"
              "Luego ejecuta `devflow` otra vez. `devflow --help` lista todos los comandos.")
        return 2
    if getattr(args, "base", None):
        if args.base not in cfg["providers"]:
            print(f"ERROR: agente base desconocido {args.base}")
            return 2
        cfg["base"] = args.base
    providers = {pid: build_provider(pid, p) for pid, p in cfg["providers"].items()}
    try:
        from .briefs import repo_context
        ctx = repo_context(root, project_cfg, detect_stack(root))
    except Exception:  # noqa: BLE001 - context is a nicety, never a blocker
        ctx = ""

    repl: Repl

    def dispatch(action) -> int:
        ns = action_namespace(action, target=str(root), base=repl.base)
        try:
            return cmd_orquestar(ns) if action.action == "orquestar" else cmd_delegar(ns)
        except SystemExit as exc:  # argparse-style exits inside the flow must not kill the REPL
            return int(exc.code or 0) if isinstance(exc.code, int) else 1

    repl = Repl(root, cfg, providers, project_ctx=ctx, dispatch=dispatch, list_runs=lambda: list_runs(root))
    return repl.run()


def register_chat(sub) -> None:
    ch = sub.add_parser("chat", help="Conversa con el modelo base; propone y lanza orquestar/delegar (también `devflow` sin argumentos)")
    ch.add_argument("--target", default=".")
    ch.add_argument("--base", help="Otro agente como base solo en esta sesión")
    ch.set_defaults(func=cmd_chat)

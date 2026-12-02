"""Multi-agent orchestrator: plan with the base model, assign, run each task in an isolated worktree, consolidate evidence."""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from ..providers import ProviderErrorCode as E
from ..utils import now_iso, slugify
from . import workspace as ws
from .adapters import build_provider
from .base import (
    CAP_CODE_EDIT, CAP_CODE_PATCH, AgentResult, AgentTask, can_handle, extract_diff,
    parse_plan, redact_obj, redact_text,
)
from .briefs import planning_prompt, repo_context, task_brief
from .stellar_link import StellarLink

RUN_SCHEMA = "devflow.agent-run"
_GIT_LOCK = threading.Lock()  # concurrent `git worktree add`/merge on one repo can race on .git locks
MAX_QUESTION_ROUNDS = 2


class OrchestratorError(RuntimeError):
    pass


class UI(Protocol):
    interactive: bool
    def info(self, msg: str) -> None: ...
    def ask(self, question: str, default: str = "", choices: list[str] | None = None) -> str: ...
    def confirm(self, question: str, default: bool = True) -> bool: ...


class SilentUI:
    """Non-interactive: defaults everywhere, messages to a list."""

    interactive = False

    def __init__(self) -> None:
        self.messages: list[str] = []

    def info(self, msg: str) -> None:
        self.messages.append(msg)

    def ask(self, question: str, default: str = "", choices: list[str] | None = None) -> str:
        return default

    def confirm(self, question: str, default: bool = True) -> bool:
        return default


def new_run_id(goal: str) -> str:
    return f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{slugify(goal)[:24].strip('-') or 'run'}"


def runs_dir(root: Path) -> Path:
    return root / "ops" / "agent-runs"


def load_run(root: Path, run_id: str) -> dict[str, Any]:
    path = runs_dir(root) / run_id / "run.json"
    if not path.exists():
        raise OrchestratorError(f"no existe el run {run_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def list_runs(root: Path) -> list[dict[str, Any]]:
    out = []
    base = runs_dir(root)
    if not base.exists():
        return out
    for path in sorted(base.glob("*/run.json"), reverse=True):
        try:
            out.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def save_run(root: Path, run: dict[str, Any]) -> Path:
    d = runs_dir(root) / run["run_id"]
    d.mkdir(parents=True, exist_ok=True)
    ignore = runs_dir(root) / ".gitignore"
    if not ignore.exists():
        # Local run records are not versioned: shared state lives in StellarCode, code lives in the run branches.
        ignore.write_text("*\n", encoding="utf-8")
    (d / "run.json").write_text(json.dumps(redact_obj(run), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (d / "summary.md").write_text(summary_markdown(run), encoding="utf-8")
    return d


class Orchestrator:
    def __init__(self, root: Path, cfg: dict[str, Any], *, ui: UI | None = None, stellar: StellarLink | None = None,
                 providers: dict[str, Any] | None = None, project_cfg: dict[str, Any] | None = None, detected: dict[str, Any] | None = None):
        self.root = root
        self.repo = ws.repo_root(root)
        self.cfg = cfg
        self.ui = ui or SilentUI()
        self.stellar = stellar
        self.project_cfg = project_cfg or {}
        self.detected = detected
        if providers is None:
            providers = {pid: build_provider(pid, p) for pid, p in (cfg.get("providers") or {}).items()}
        self.providers = providers
        if not self.providers:
            raise OrchestratorError("no hay agentes configurados: `devflow agentes add claude_code` (o codex / openai_compatible)")
        self.base = cfg.get("base") if cfg.get("base") in self.providers else next(iter(self.providers))

    # ── helpers ──
    def agents_summary(self) -> list[dict[str, Any]]:
        return [{"id": pid, "type": p.type, "model": p.model, "capabilities": p.capabilities()} for pid, p in self.providers.items()]

    def _save(self, run: dict[str, Any]) -> Path:
        return save_run(self.root, run)

    # ── 1. plan ──
    def plan(self, goal: str, run: dict[str, Any]) -> list[AgentTask]:
        base = self.providers[self.base]
        context = repo_context(self.repo, self.project_cfg, self.detected)
        answers: list[dict[str, str]] = run.setdefault("answers", [])
        no_more_questions = False
        for round_ in range(MAX_QUESTION_ROUNDS + 1):
            allow_q = round_ < MAX_QUESTION_ROUNDS and not no_more_questions
            prompt = planning_prompt(goal, context, self.agents_summary(), answers, base_id=self.base, allow_questions=allow_q)
            self.ui.info(f"[{self.base}] planificando…")
            result = base.run(prompt, self.repo, timeout_s=min(int(getattr(base, "timeout_s", 600)), 900), read_only=True)
            if not result.ok:
                raise OrchestratorError(f"el modelo base {self.base} falló al planificar: {result.error}")
            plan = parse_plan(result.output)
            if plan is None:
                raise OrchestratorError(f"el modelo base {self.base} no devolvió un bloque DEVFLOW_PLAN válido:\n{result.output[:1500]}")
            questions = [str(q) for q in plan.get("questions") or [] if str(q).strip()][:4]
            run["assumptions"] = [str(a) for a in plan.get("assumptions") or []]
            tasks = [AgentTask.from_dict(t, i) for i, t in enumerate(plan.get("tasks") or []) if isinstance(t, dict)]
            if questions and allow_q:
                if not self.ui.interactive:
                    answers += [{"question": q, "answer": "(sin respuesta: modo no interactivo; decide con supuestos explícitos)"} for q in questions]
                    no_more_questions = True
                    if not tasks:
                        continue
                else:
                    for q in questions:
                        answers.append({"question": q, "answer": self.ui.ask(f"[{self.base}] {q}", "")})
                    continue
            if tasks:
                return _dedupe_ids(tasks)
            if not questions:
                break
        raise OrchestratorError(f"el modelo base {self.base} no propuso tareas")

    # ── 2. assign ──
    def assign(self, tasks: list[AgentTask], *, ask: bool = False, forced: str | None = None) -> None:
        by_kind = (self.cfg.get("routing") or {}).get("by_kind") or {}
        ask = ask or bool((self.cfg.get("routing") or {}).get("ask_per_task"))
        for t in tasks:
            if forced:
                t.provider = forced
            elif len(self.providers) == 1:
                t.provider = self.base
            elif t.provider not in self.providers:
                t.provider = by_kind.get(t.kind) if by_kind.get(t.kind) in self.providers else self.base
            if ask and len(self.providers) > 1 and self.ui.interactive:
                t.provider = self.ui.ask(f"¿Qué agente hace «{t.title}» ({t.kind})?", t.provider or self.base, list(self.providers))
            if t.provider not in self.providers:
                raise OrchestratorError(f"agente desconocido {t.provider!r} para {t.id}")
            if not can_handle(self.providers[t.provider], t):
                fallback = next((pid for pid, p in self.providers.items() if can_handle(p, t)), None)
                if not fallback:
                    raise OrchestratorError(f"ningún agente puede hacer la tarea {t.id} ({t.kind}): requiere code.edit o code.patch")
                self.ui.info(f"{t.provider} no puede editar código; {t.id} pasa a {fallback}")
                t.provider = fallback
        ids = {t.id for t in tasks}
        for t in tasks:
            unknown = [d for d in t.depends_on if d not in ids]
            if unknown:
                raise OrchestratorError(f"{t.id} depende de tareas inexistentes: {unknown}")
        _topological_waves(tasks)  # raises on cycles

    # ── 3. execute ──
    def new_run(self, goal: str, *, mode: str) -> dict[str, Any]:
        return {
            "schema": RUN_SCHEMA, "schema_version": 1, "run_id": new_run_id(goal), "mode": mode, "goal": goal,
            "base": self.base, "repo": str(self.repo), "base_ref": ws.head_ref(self.repo), "created_at": now_iso(),
            "status": "planning", "tasks": [], "answers": [], "assumptions": [],
            "sync": {"stellar": "disabled", "errors": []},
        }

    def execute(self, run: dict[str, Any], tasks: list[AgentTask], *, parallel: int = 1, verify: str | None = None,
                stellar_task_ids: dict[str, int] | None = None) -> dict[str, Any]:
        verify = verify or self.cfg.get("verify")
        dirty = ws.dirty_files(self.repo)
        if dirty:
            run["assumptions"].append(f"Cambios sin commit en el árbol del usuario NO se incluyen en los worktrees ({len(dirty)} archivos)")
            self.ui.info(f"Aviso: {len(dirty)} archivos sin commit no llegan a los agentes (parten de {run['base_ref'][:8]}).")
        run["tasks"] = [{**t.to_dict(), "model": self.providers[t.provider].model, "status": "planned", "branch": None, "worktree": None,
                         "commit": None, "diff_stat": None, "verification": None, "evidence": [], "result": None,
                         "stellar_task_id": (stellar_task_ids or {}).get(t.id)} for t in tasks]
        recs = {r["id"]: r for r in run["tasks"]}
        run["status"] = "running"
        run["verify"] = verify
        if self.stellar:
            run["sync"]["stellar"] = "linked"
            self.stellar.start_run(run)
            for r in run["tasks"]:
                self.stellar.plan_task(run, r)
        self._save(run)

        for wave in _topological_waves(tasks):
            runnable = []
            for t in wave:
                failed_deps = [d for d in t.depends_on if recs[d]["status"] != "succeeded"]
                if failed_deps:
                    recs[t.id]["status"] = "skipped"
                    recs[t.id]["result"] = {"error": {"code": "DEPENDENCY_FAILED", "message": f"dependencias sin éxito: {failed_deps}"}}
                else:
                    runnable.append(t)
            if parallel > 1 and len(runnable) > 1:
                with ThreadPoolExecutor(max_workers=parallel) as pool:
                    list(pool.map(lambda t: self._run_task(run, t, recs, verify), runnable))
            else:
                for t in runnable:
                    self._run_task(run, t, recs, verify)
            self._save(run)

        counts: dict[str, int] = {}
        for r in run["tasks"]:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        run["counts"] = counts
        ok = counts.get("succeeded", 0)
        run["status"] = "completed" if ok == len(run["tasks"]) else "failed" if ok == 0 else "partial"
        run["finished_at"] = now_iso()
        if self.stellar:
            self.stellar.complete_run(run)
            self.stellar.close()
            run["sync"]["errors"] = self.stellar.errors
            run["sync"]["stellar"] = "pending_sync" if self.stellar.errors else "synced"
        self._save(run)
        return run

    def _run_task(self, run: dict[str, Any], task: AgentTask, recs: dict[str, dict[str, Any]], verify: str | None) -> None:
        rec = recs[task.id]
        provider = self.providers[task.provider]
        started = time.monotonic()
        rec["started_at"] = now_iso()
        try:
            base_ref = run["base_ref"]
            if task.depends_on:
                base_ref = recs[task.depends_on[0]]["commit"] or base_ref
            with _GIT_LOCK:
                worktree, branch = ws.create_worktree(self.repo, run["run_id"], task.id, base_ref)
            rec.update(worktree=str(worktree), branch=branch, base_ref=base_ref, status="running")
            for extra in task.depends_on[1:]:
                if recs[extra].get("branch") and recs[extra].get("commit"):
                    merge = ws._git([*ws.COMMIT_AUTHOR, "merge", "--no-edit", "-q", recs[extra]["branch"]], worktree, check=False)
                    if merge.returncode != 0:
                        ws._git(["merge", "--abort"], worktree, check=False)
                        raise OrchestratorError(f"{E.CONFLICT.value}: no se pudo combinar {recs[extra]['branch']} para {task.id}")
            if self.stellar:
                self.stellar.task_status(rec, "running")
            self.ui.info(f"[{task.provider}] {task.id}: {task.title}")
            prompt = task_brief(task, goal=run["goal"], run_id=run["run_id"], provider_caps=provider.capabilities(), workdir=worktree)
            result: AgentResult = provider.run(prompt, worktree)
            if result.ok and task.edits and CAP_CODE_EDIT not in provider.capabilities() and CAP_CODE_PATCH in provider.capabilities():
                diff = extract_diff(result.output)
                if not diff:
                    result = AgentResult.failure(provider.id, E.INVALID_INPUT, "el agente no devolvió un diff aplicable", output=result.output, duration_s=result.duration_s)
                else:
                    applied, msg = ws.apply_patch(worktree, diff)
                    rec["evidence"].append({"kind": "patch_apply", "passed": applied, "detail": msg[:500]})
                    if not applied:
                        result = AgentResult.failure(provider.id, E.CONFLICT, f"git apply falló: {msg}", output=result.output, duration_s=result.duration_s)
            # Review/analysis tasks should not edit, but if they did the change is recorded rather than lost.
            commit = ws.commit_all(worktree, f"devflow({run['run_id']}): {task.title}\n\nAgente: {task.provider}\nTarea: {task.id}")
            rec["commit"] = commit
            if commit:
                rec["diff_stat"] = ws.diff_stat(worktree, base_ref)
                rec["evidence"].append({"kind": "git", "commit": commit, "branch": branch, **{k: rec["diff_stat"][k] for k in ("files_changed", "insertions", "deletions")}})
            if verify and result.ok:
                rec["verification"] = ws.run_verify(worktree, verify)
                rec["evidence"].append({"kind": "devflow_verified", "command": verify, "passed": rec["verification"]["passed"], "exit_code": rec["verification"]["exit_code"]})
            report = result.report or {}
            for t in report.get("tests_run") or []:
                if isinstance(t, dict):
                    rec["evidence"].append({"kind": "agent_claimed", "command": str(t.get("command"))[:300], "result": str(t.get("result"))[:40]})
            rec["result"] = {"ok": result.ok, "output": redact_text(result.output), "report": result.report, "error": result.error,
                             "cost_usd": result.cost_usd, "session_id": result.session_id}
            passed_verify = rec["verification"]["passed"] if rec.get("verification") else True
            if task.edits and result.ok and not commit:
                rec["evidence"].append({"kind": "git", "note": "el agente terminó sin cambios en archivos"})
            rec["status"] = "succeeded" if result.ok and passed_verify else "failed"
        except (ws.WorkspaceError, OrchestratorError, OSError) as exc:
            rec["status"] = "failed"
            rec["result"] = {"ok": False, "error": {"code": "WORKSPACE_ERROR", "message": str(exc)[:1500]}}
        rec["duration_s"] = round(time.monotonic() - started, 1)
        rec["finished_at"] = now_iso()
        self.ui.info(f"[{task.provider}] {task.id} → {rec['status']} ({rec['duration_s']}s)")
        if self.stellar:
            self.stellar.record_task(run, rec)


def _dedupe_ids(tasks: list[AgentTask]) -> list[AgentTask]:
    seen: set[str] = set()
    for i, t in enumerate(tasks):
        if t.id in seen:
            t.id = f"{t.id}-{i + 1}"
        seen.add(t.id)
    return tasks


def _topological_waves(tasks: list[AgentTask]) -> list[list[AgentTask]]:
    pending = {t.id: t for t in tasks}
    done: set[str] = set()
    waves = []
    while pending:
        wave = [t for t in pending.values() if all(d in done for d in t.depends_on)]
        if not wave:
            raise OrchestratorError(f"dependencias circulares entre: {sorted(pending)}")
        waves.append(wave)
        for t in wave:
            done.add(t.id)
            del pending[t.id]
    return waves


def cleanup_run(root: Path, run_id: str) -> list[str]:
    run = load_run(root, run_id)
    repo = Path(run["repo"])
    removed = []
    paths = [t.get("worktree") for t in run["tasks"]] + [i.get("worktree") for i in run.get("integrations") or []]
    for path in paths:
        if path and ws.remove_worktree(repo, Path(path)):
            removed.append(path)
    return removed


def summary_markdown(run: dict[str, Any]) -> str:
    lines = [f"# DevFlow agent run {run['run_id']}", "", f"- Objetivo: {run['goal']}", f"- Modelo base: {run.get('base')}",
             f"- Estado: **{run['status']}**", f"- Base: `{str(run.get('base_ref'))[:12]}`", f"- StellarCode: {run.get('sync', {}).get('stellar')}"]
    if run.get("assumptions"):
        lines += ["", "## Supuestos", *[f"- {a}" for a in run["assumptions"]]]
    if run.get("answers"):
        lines += ["", "## Preguntas y respuestas", *[f"- **{a['question']}** — {a['answer'] or '(sin respuesta)'}" for a in run["answers"]]]
    lines += ["", "## Tareas", "", "| Tarea | Agente | Estado | Rama | Commit | Verificación |", "|---|---|---|---|---|---|"]
    for t in run["tasks"]:
        v = t.get("verification")
        vtxt = "—" if not v else ("OK" if v["passed"] else f"FALLÓ (exit {v['exit_code']})")
        key = f" ({t['stellar_task_key']})" if t.get("stellar_task_key") else ""
        lines.append(f"| {t['id']}{key} {t['title']} | {t.get('provider')} | {t['status']} | `{t.get('branch') or '-'}` | `{(t.get('commit') or '-')[:10]}` | {vtxt} |")
    for t in run["tasks"]:
        rep = ((t.get("result") or {}).get("report") or {})
        err = (t.get("result") or {}).get("error")
        if rep.get("summary") or err:
            lines += ["", f"### {t['id']} — {t['title']}"]
            if rep.get("summary"):
                lines.append(f"Agente: {rep['summary']}")
            for tr in rep.get("tests_run") or []:
                if isinstance(tr, dict):
                    lines.append(f"- test declarado por el agente (no verificado): `{tr.get('command')}` → {tr.get('result')}")
            if err:
                lines.append(f"Error: `{err.get('code')}` {str(err.get('message'))[:400]}")
    if run.get("integration"):
        from .integrate import integration_markdown
        lines += ["", integration_markdown(run["integration"]).rstrip()]
        return "\n".join(lines) + "\n"
    branches = [t["branch"] for t in run["tasks"] if t.get("commit")]
    if branches:
        lines += ["", "## Integración (manual, fuera del orquestador)", "", "Revisa y luego mergea o abre PR por rama:", "", "```bash",
                  *[f"git log --stat -1 {b}\ngit merge --no-ff {b}   # o: gh pr create --head {b}" for b in branches], "```",
                  "", f"O intégralas todas en una rama nueva (con resolución asistida de conflictos): `devflow orquestar --integrar {run['run_id']}`",
                  "", f"Limpieza de worktrees: `devflow orquestar --cleanup {run['run_id']}` (las ramas se conservan)."]
    return "\n".join(lines) + "\n"

"""Multi-agent orchestrator: plan with the base model, assign, run each task in an isolated worktree, consolidate evidence."""
from __future__ import annotations

import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from ..providers import ProviderErrorCode as E
from .. import task_log
from ..utils import now_iso, slugify
from . import workspace as ws
from .adapters import build_provider
from .base import (
    CAP_CODE_EDIT, CAP_CODE_PATCH, AgentResult, AgentTask, can_handle, extract_diff,
    parse_plan, redact_obj, redact_text,
)
from .briefs import planning_prompt, replan_prompt, repo_context, task_brief
from .stellar_link import StellarLink

RUN_SCHEMA = "devflow.agent-run"
_GIT_LOCK = threading.Lock()  # concurrent `git worktree add`/merge on one repo can race on .git locks
_EVENT_LOCK = threading.Lock()
MAX_REPLAN_TASKS = 4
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
            self.event(run, "planning", base=self.base, round=round_)
            result = base.run(prompt, self.repo, timeout_s=min(int(getattr(base, "timeout_s", 600)), 900), read_only=True)
            run["cost_usd"] = round(float(run.get("cost_usd") or 0) + float(result.cost_usd or 0), 6)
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
            "status": "planning", "tasks": [], "answers": [], "assumptions": [], "cost_usd": 0.0,
            "sync": {"stellar": "disabled", "errors": []},
        }

    def execute(self, run: dict[str, Any], tasks: list[AgentTask], *, parallel: int = 1, verify: str | None = None,
                stellar_task_ids: dict[str, int] | None = None, max_cost_usd: float | None = None,
                replan: int | None = None) -> dict[str, Any]:
        verify = verify or self.cfg.get("verify")
        run["max_cost_usd"] = max_cost_usd if max_cost_usd is not None else self.cfg.get("max_cost_usd")
        rounds = self.cfg.get("replan", 0) if replan is None else replan
        run.setdefault("cost_usd", 0.0)
        dirty = ws.dirty_files(self.repo)
        if dirty:
            run["assumptions"].append(f"Cambios sin commit en el árbol del usuario NO se incluyen en los worktrees ({len(dirty)} archivos)")
            self.ui.info(f"Aviso: {len(dirty)} archivos sin commit no llegan a los agentes (parten de {run['base_ref'][:8]}).")
        run["tasks"] = []
        recs: dict[str, dict[str, Any]] = {}
        self._add_records(run, recs, tasks, stellar_task_ids)
        run["status"] = "running"
        run["verify"] = verify
        if self.stellar:
            run["sync"]["stellar"] = "linked"
            self.stellar.start_run(run)
            for r in run["tasks"]:
                self.stellar.plan_task(run, r)
        self._save(run)
        self.event(run, "run_started", tasks=[t.id for t in tasks], max_cost_usd=run["max_cost_usd"], replan=rounds)

        self._run_waves(run, tasks, recs, parallel, verify)
        for round_ in range(1, max(0, int(rounds or 0)) + 1):
            if not self._needs_replan(run) or self._over_budget(run):
                break
            new_tasks = self.replan(run, recs, round_)
            if not new_tasks:
                break
            self._add_records(run, recs, new_tasks, None)
            if self.stellar:
                for t in new_tasks:
                    self.stellar.plan_task(run, recs[t.id])
            self._save(run)
            self._run_waves(run, new_tasks, recs, parallel, verify)

        counts: dict[str, int] = {}
        for r in run["tasks"]:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        run["counts"] = counts
        live = [r for r in run["tasks"] if not r.get("superseded_by")]
        ok = sum(1 for r in live if r["status"] == "succeeded")
        run["status"] = "completed" if live and ok == len(live) else "failed" if ok == 0 else "partial"
        run["finished_at"] = now_iso()
        if self.stellar:
            self.stellar.complete_run(run)
            self.stellar.close()
            run["sync"]["errors"] = self.stellar.errors
            run["sync"]["stellar"] = "pending_sync" if self.stellar.errors else "synced"
        self._save(run)
        self.event(run, "run_finished", status=run["status"], counts=counts, cost_usd=round(run["cost_usd"], 4))
        return run

    def _add_records(self, run: dict[str, Any], recs: dict[str, dict[str, Any]], tasks: list[AgentTask],
                     stellar_task_ids: dict[str, int] | None) -> None:
        for t in tasks:
            rec = {**t.to_dict(), "model": self.providers[t.provider].model, "status": "planned", "branch": None, "worktree": None,
                   "commit": None, "diff_stat": None, "verification": None, "evidence": [], "result": None,
                   "stellar_task_id": (stellar_task_ids or {}).get(t.id)}
            run["tasks"].append(rec)
            recs[t.id] = rec

    def _run_waves(self, run: dict[str, Any], tasks: list[AgentTask], recs: dict[str, dict[str, Any]], parallel: int,
                   verify: str | None) -> None:
        done_before = {rid for rid, r in recs.items() if r["status"] not in {"planned"}}
        for wave in _topological_waves(tasks, done=done_before):
            runnable = []
            for t in wave:
                failed_deps = [d for d in t.depends_on if recs[d]["status"] != "succeeded"]
                if failed_deps:
                    recs[t.id]["status"] = "skipped"
                    recs[t.id]["result"] = {"error": {"code": "DEPENDENCY_FAILED", "message": f"dependencias sin éxito: {failed_deps}"}}
                    self.event(run, "task_skipped", task=t.id, reason="dependency_failed", deps=failed_deps)
                else:
                    runnable.append(t)
            if parallel > 1 and len(runnable) > 1:
                with ThreadPoolExecutor(max_workers=parallel) as pool:
                    list(pool.map(lambda t: self._run_task(run, t, recs, verify), runnable))
            else:
                for t in runnable:
                    self._run_task(run, t, recs, verify)
            self._save(run)

    # ── progress events (streamed to events.jsonl; `devflow orquestar --seguir <run>`) ──
    def event(self, run: dict[str, Any], name: str, /, **data: Any) -> None:
        d = runs_dir(self.root) / run["run_id"]
        d.mkdir(parents=True, exist_ok=True)
        line = json.dumps(redact_obj({"ts": now_iso(), "event": name, **data}), ensure_ascii=False, default=str)
        with _EVENT_LOCK, (d / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    # ── cost budget ──
    def _add_cost(self, run: dict[str, Any], cost: float | None) -> None:
        with _EVENT_LOCK:
            if cost is None:
                run["cost_unknown"] = run.get("cost_unknown", 0) + 1
            else:
                run["cost_usd"] = round(float(run.get("cost_usd") or 0) + float(cost), 6)

    def _over_budget(self, run: dict[str, Any]) -> bool:
        limit = run.get("max_cost_usd")
        return bool(limit) and float(run.get("cost_usd") or 0) >= float(limit)

    # ── 4. re-plan after failures ──
    def _needs_replan(self, run: dict[str, Any]) -> bool:
        return any(r["status"] in {"failed", "skipped"} and not r.get("superseded_by") for r in run["tasks"])

    def replan(self, run: dict[str, Any], recs: dict[str, dict[str, Any]], round_: int) -> list[AgentTask]:
        """Ask the base (read-only) for replacement tasks given what succeeded and what failed."""
        base = self.providers[self.base]
        open_ids = [r["id"] for r in run["tasks"] if r["status"] in {"failed", "skipped"} and not r.get("superseded_by")]
        prompt = replan_prompt(run, self.agents_summary(), base_id=self.base, round_=round_)
        self.ui.info(f"[{self.base}] re-planificando ({len(open_ids)} tarea(s) sin éxito, ronda {round_})…")
        self.event(run, "replan_started", round=round_, open=open_ids)
        result = base.run(prompt, self.repo, timeout_s=min(int(getattr(base, "timeout_s", 600)), 900), read_only=True)
        self._add_cost(run, result.cost_usd)
        plan = parse_plan(result.output) if result.ok else None
        entry: dict[str, Any] = {"round": round_, "open": open_ids, "tasks": [], "notes": []}
        run.setdefault("replans", []).append(entry)
        if not plan:
            entry["notes"].append("el base no devolvió un DEVFLOW_PLAN válido" if result.ok else f"el base falló: {result.error}")
            self.event(run, "replan_finished", round=round_, tasks=[], note=entry["notes"][-1])
            return []
        entry["notes"] = [str(a) for a in plan.get("assumptions") or []][:10]
        succeeded = {rid for rid, r in recs.items() if r["status"] == "succeeded"}
        new: list[AgentTask] = []
        replaces: dict[str, list[str]] = {}
        raw_tasks = [x for x in plan.get("tasks") or [] if isinstance(x, dict)][:MAX_REPLAN_TASKS]
        id_map = {str(x.get("id") or f"t{i + 1}"): f"r{round_}-{AgentTask.from_dict(x, i).id}" for i, x in enumerate(raw_tasks)}
        for i, raw in enumerate(raw_tasks):
            t = AgentTask.from_dict(raw, i)
            t.id = id_map[str(raw.get("id") or f"t{i + 1}")]
            t.depends_on = [id_map.get(d, d) for d in t.depends_on]
            bad = [d for d in t.depends_on if d not in succeeded and d not in id_map.values()]
            if bad:
                entry["notes"].append(f"{t.id} descartada: depende de {bad} (solo se admiten tareas con éxito o nuevas)")
                continue
            new.append(t)
            replaces[t.id] = [str(x) for x in raw.get("replaces") or [] if str(x) in open_ids]
        try:
            self.assign(new)
            self._enforce_safe_providers(run, new)
        except OrchestratorError as exc:
            entry["notes"].append(f"plan descartado: {exc}")
            self.event(run, "replan_finished", round=round_, tasks=[], note=str(exc))
            return []
        for t in new:
            for old in replaces[t.id]:
                recs[old].setdefault("superseded_by", []).append(t.id)
        # Failed/skipped tasks the model did not explicitly replace are considered covered by this round.
        if new and not any(replaces.values()):
            for old in open_ids:
                recs[old]["superseded_by"] = [t.id for t in new]
        entry["tasks"] = [t.to_dict() | {"replaces": replaces[t.id]} for t in new]
        self.event(run, "replan_finished", round=round_, tasks=[t.id for t in new])
        return new

    def _enforce_safe_providers(self, run: dict[str, Any], tasks: list[AgentTask]) -> None:
        """Re-planned tasks run without a new human confirmation, so they may only use agents that were
        already part of the confirmed run, or sandboxed ones."""
        from . import config as acfg
        approved = {r["provider"] for r in run["tasks"]}
        for t in tasks:
            pcfg = (self.cfg.get("providers") or {}).get(t.provider) or {}
            if acfg.is_dangerous(pcfg) and t.provider not in approved:
                raise OrchestratorError(f"{t.provider} corre sin sandbox y no estaba en el run confirmado")

    def _run_task(self, run: dict[str, Any], task: AgentTask, recs: dict[str, dict[str, Any]], verify: str | None) -> None:
        rec = recs[task.id]
        provider = self.providers[task.provider]
        if self._over_budget(run):
            rec["status"] = "skipped"
            rec["result"] = {"ok": False, "error": {"code": "BUDGET_EXCEEDED",
                                                    "message": f"presupuesto agotado: ${run['cost_usd']:.4f} de ${float(run['max_cost_usd']):.2f}"}}
            self.ui.info(f"[{task.provider}] {task.id} → omitida (presupuesto agotado)")
            self.event(run, "task_skipped", task=task.id, reason="budget_exceeded", cost_usd=run["cost_usd"])
            if self.stellar:
                self.stellar.record_task(run, rec)
            return
        started = time.monotonic()
        rec["started_at"] = now_iso()
        logged: dict[str, Any] | None = None
        self.event(run, "task_started", task=task.id, title=task.title, provider=task.provider, kind=task.kind)
        try:
            base_ref = run["base_ref"]
            if task.depends_on:
                base_ref = recs[task.depends_on[0]]["commit"] or base_ref
            with _GIT_LOCK:
                worktree, branch = ws.create_worktree(self.repo, run["run_id"], task.id, base_ref)
            rec.update(worktree=str(worktree), branch=branch, base_ref=base_ref, status="running")
            # When the title is the prompt itself (delegar without --instrucciones) it is not logged.
            logged = {"cwd": worktree, "project_id": task_log.local_project_id(self.root), "task_id": rec.get("stellar_task_id"),
                      "titulo": task.title if task.title != task.instructions[:200] else None}
            # Same session in start and end, so readers can pair them: the agent's own (chosen beforehand) or the one running DevFlow.
            own_session = str(uuid.uuid4()) if getattr(provider, "accepts_new_session", False) else None
            logged["session_id"] = own_session or task_log.env_session_id()
            task_log.record("inicio", **logged)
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
            result: AgentResult = provider.run(prompt, worktree, **({"new_session_id": own_session} if own_session else {}))
            self._add_cost(run, result.cost_usd)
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
        finally:
            if logged:
                task_log.record("fin", **logged)
        rec["duration_s"] = round(time.monotonic() - started, 1)
        rec["finished_at"] = now_iso()
        self.ui.info(f"[{task.provider}] {task.id} → {rec['status']} ({rec['duration_s']}s)")
        self.event(run, "task_finished", task=task.id, status=rec["status"], duration_s=rec["duration_s"], commit=rec.get("commit"),
                   verification=(rec.get("verification") or {}).get("passed"), cost_usd=(rec.get("result") or {}).get("cost_usd"),
                   run_cost_usd=run.get("cost_usd"))
        if self.stellar:
            self.stellar.record_task(run, rec)


def _dedupe_ids(tasks: list[AgentTask]) -> list[AgentTask]:
    seen: set[str] = set()
    for i, t in enumerate(tasks):
        if t.id in seen:
            t.id = f"{t.id}-{i + 1}"
        seen.add(t.id)
    return tasks


def _topological_waves(tasks: list[AgentTask], done: set[str] | None = None) -> list[list[AgentTask]]:
    pending = {t.id: t for t in tasks}
    done = set(done or ())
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


def read_events(root: Path, run_id: str, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    """Events appended after byte `offset`; returns (events, new_offset). Partial trailing lines wait for the next read."""
    path = runs_dir(root) / run_id / "events.jsonl"
    if not path.exists():
        return [], offset
    with path.open("rb") as fh:
        fh.seek(offset)
        chunk = fh.read()
    complete = chunk[: chunk.rfind(b"\n") + 1]
    events = []
    for line in complete.decode("utf-8", errors="replace").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events, offset + len(complete)


def format_event(ev: dict[str, Any]) -> str:
    ts = str(ev.get("ts", ""))[11:19]
    kind = ev.get("event")
    if kind == "planning":
        return f"{ts} … {ev.get('base')} planificando"
    if kind == "run_started":
        extra = f" · tope ${ev['max_cost_usd']}" if ev.get("max_cost_usd") else ""
        return f"{ts} ▶ run iniciado: {len(ev.get('tasks') or [])} tarea(s){extra}"
    if kind == "task_started":
        return f"{ts} → {ev['task']} [{ev.get('kind')}] {ev.get('provider')}: {ev.get('title')}"
    if kind == "task_finished":
        v = ev.get("verification")
        vtxt = "" if v is None else (" · verificación OK" if v else " · verificación FALLÓ")
        cost = f" · ${ev['cost_usd']:.4f}" if isinstance(ev.get("cost_usd"), (int, float)) else ""
        return f"{ts} ✓ {ev['task']} {ev.get('status')} ({ev.get('duration_s')}s){vtxt}{cost}" if ev.get("status") == "succeeded" \
            else f"{ts} ✗ {ev['task']} {ev.get('status')} ({ev.get('duration_s')}s){vtxt}{cost}"
    if kind == "task_skipped":
        return f"{ts} · {ev['task']} omitida ({ev.get('reason')})"
    if kind == "replan_started":
        return f"{ts} ↻ re-planificando ronda {ev.get('round')}: {', '.join(ev.get('open') or [])}"
    if kind == "replan_finished":
        return f"{ts} ↻ ronda {ev.get('round')}: {', '.join(ev.get('tasks') or []) or 'sin tareas nuevas'}" + (f" ({ev['note']})" if ev.get("note") else "")
    if kind == "run_finished":
        return f"{ts} ■ run {ev.get('status')} · costo reportado ${float(ev.get('cost_usd') or 0):.4f}"
    return f"{ts} {kind}"


def follow_run(root: Path, run_id: str, emit, *, poll_s: float = 1.0, timeout_s: float | None = None, sleep=time.sleep) -> str | None:
    """Print events of a run as they are written (from another process, e.g. an MCP-launched run) until it finishes."""
    offset, waited = 0, 0.0
    while True:
        events, offset = read_events(root, run_id, offset)
        for ev in events:
            emit(format_event(ev))
            if ev.get("event") == "run_finished":
                return ev.get("status")
        if timeout_s is not None and waited >= timeout_s:
            return None
        sleep(poll_s)
        waited += poll_s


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
    if run.get("cost_usd") or run.get("max_cost_usd"):
        cap = f" de ${float(run['max_cost_usd']):.2f}" if run.get("max_cost_usd") else ""
        unknown = f" ({run['cost_unknown']} llamada(s) sin costo reportado)" if run.get("cost_unknown") else ""
        lines.append(f"- Costo reportado por los agentes: ${float(run.get('cost_usd') or 0):.4f}{cap}{unknown}")
    if run.get("assumptions"):
        lines += ["", "## Supuestos", *[f"- {a}" for a in run["assumptions"]]]
    if run.get("answers"):
        lines += ["", "## Preguntas y respuestas", *[f"- **{a['question']}** — {a['answer'] or '(sin respuesta)'}" for a in run["answers"]]]
    for rp in run.get("replans") or []:
        lines += ["", f"## Re-planificación ronda {rp['round']}", f"- Sin éxito: {', '.join(rp['open'])}",
                  f"- Tareas nuevas: {', '.join(t['id'] for t in rp['tasks']) or 'ninguna'}", *[f"- {n}" for n in rp.get("notes") or []]]
    lines += ["", "## Tareas", "", "| Tarea | Agente | Estado | Rama | Commit | Verificación |", "|---|---|---|---|---|---|"]
    for t in run["tasks"]:
        v = t.get("verification")
        vtxt = "—" if not v else ("OK" if v["passed"] else f"FALLÓ (exit {v['exit_code']})")
        key = f" ({t['stellar_task_key']})" if t.get("stellar_task_key") else ""
        status = t["status"] + (f" → {', '.join(t['superseded_by'])}" if t.get("superseded_by") else "")
        lines.append(f"| {t['id']}{key} {t['title']} | {t.get('provider')} | {status} | `{t.get('branch') or '-'}` | `{(t.get('commit') or '-')[:10]}` | {vtxt} |")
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

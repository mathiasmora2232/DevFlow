"""Assisted integration of a run's branches (DEVFLOW-ORQ-011).

`devflow orquestar --integrar <run>` merges the branches of the successful tasks into ONE new
branch `devflow/<run>/integracion`, in its own worktree, in dependency order. When a merge
conflicts, a code-editing agent can resolve the conflict markers in place; DevFlow only accepts
the resolution if no markers remain, then runs the verification command on the integrated tree.

The user's branch is never touched and nothing is pushed: the result is a branch to review/PR.
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from ..utils import now_iso
from . import workspace as ws
from .base import CAP_CODE_EDIT, AgentProvider, AgentTask
from .briefs import RULES
from .orchestrator import UI, OrchestratorError, SilentUI, _topological_waves, load_run, save_run

INTEGRATION_ID = "integracion"
MARKER_RE = re.compile(r"^(<{7}|>{7})( |$)|^={7}$", re.M)


def conflict_files(worktree: Path) -> list[str]:
    out = ws._git(["diff", "--name-only", "--diff-filter=U"], worktree, check=False).stdout
    return [line for line in out.splitlines() if line.strip()]


def files_with_markers(worktree: Path, files: list[str]) -> list[str]:
    left = []
    for rel in files:
        path = worktree / rel
        try:
            if path.is_file() and MARKER_RE.search(path.read_text(encoding="utf-8", errors="replace")):
                left.append(rel)
        except OSError:
            left.append(rel)
    return left


def resolution_brief(run: dict[str, Any], rec: dict[str, Any], files: list[str], merged: list[dict[str, Any]]) -> str:
    done = "\n".join(f"- {m['task']}: {m['title']}" for m in merged) or "- (ninguna todavía)"
    return f"""DevFlow · run {run['run_id']} · integración de ramas

Objetivo general del run: {run['goal']}

Estás en un worktree aislado con un `git merge` EN CURSO de la rama {rec['branch']}
(tarea {rec['id']}: {rec['title']}) sobre la integración de estas tareas ya combinadas:
{done}

Archivos en conflicto:
{chr(10).join(f'- {f}' for f in files)}

Qué hacer:
- Resuelve los conflictos de esos archivos conservando la intención de AMBOS lados (lo ya integrado y la tarea {rec['id']}).
- Elimina todos los marcadores <<<<<<< ======= >>>>>>>.
- No toques otros archivos salvo que sea imprescindible para que compile.
- NO hagas `git add`, `git commit`, `git merge --abort` ni cambies de rama: DevFlow cierra el merge.

{RULES}

Al terminar, explica en 1-3 frases cómo resolviste cada archivo."""


def pick_resolver(providers: dict[str, AgentProvider], preferred: str | None, base: str | None) -> str | None:
    if preferred:
        if preferred not in providers:
            raise OrchestratorError(f"agente resolvedor desconocido: {preferred}")
        if CAP_CODE_EDIT not in providers[preferred].capabilities():
            raise OrchestratorError(f"{preferred} no edita archivos (code.edit); no puede resolver conflictos")
        return preferred
    order = ([base] if base in providers else []) + [p for p in providers if p != base]
    return next((p for p in order if CAP_CODE_EDIT in providers[p].capabilities()), None)


def _integration_branch(repo: Path, run_id: str) -> tuple[str, str]:
    for n in range(1, 50):
        task_id = INTEGRATION_ID if n == 1 else f"{INTEGRATION_ID}-{n}"
        branch = ws.branch_name(run_id, task_id)
        exists = ws._git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo, check=False).returncode == 0
        if not exists and not (ws.worktrees_base(repo) / run_id / task_id).exists():
            return task_id, branch
    raise OrchestratorError("demasiadas integraciones para este run; borra ramas devflow/<run>/integracion-* antiguas")


def integrate_run(root: Path, run_id: str, providers: dict[str, AgentProvider], *, base: str | None = None,
                  resolver: str | None = None, resolve: bool = True, onto: str | None = None, verify: str | None = None,
                  ui: UI | None = None, stellar: Any = None) -> dict[str, Any]:
    ui = ui or SilentUI()
    run = load_run(root, run_id)
    repo = Path(run["repo"])
    recs = {t["id"]: t for t in run["tasks"]}
    ready = [t for t in run["tasks"] if t.get("status") == "succeeded" and t.get("commit") and t.get("branch")]
    if not ready:
        raise OrchestratorError(f"el run {run_id} no tiene tareas con éxito y commit que integrar")
    order = [t.id for wave in _topological_waves(_as_tasks(ready)) for t in wave]
    resolver_id = pick_resolver(providers, resolver, base) if resolve else None

    onto_ref = onto or run["base_ref"]
    onto_sha = ws._git(["rev-parse", onto_ref], repo).stdout.strip()
    task_id, _ = _integration_branch(repo, run_id)
    worktree, branch = ws.create_worktree(repo, run_id, task_id, onto_sha)
    integ: dict[str, Any] = {"branch": branch, "worktree": str(worktree), "onto": onto_ref, "onto_sha": onto_sha, "started_at": now_iso(),
                             "resolver": resolver_id, "merged": [], "conflicts": [], "skipped": [], "verification": None, "status": "running"}
    started = time.monotonic()
    ui.info(f"Integrando {len(order)} rama(s) en {branch} (sobre {onto_ref[:12]})")

    for tid in order:
        rec = recs[tid]
        if ws._git(["merge-base", "--is-ancestor", rec["commit"], "HEAD"], worktree, check=False).returncode == 0:
            integ["skipped"].append({"task": tid, "reason": "ya incluida (rama de una tarea dependiente)"})
            continue
        msg = f"devflow({run_id}): integra {tid} — {rec['title'][:120]}"
        merge = ws._git([*ws.COMMIT_AUTHOR, "merge", "--no-ff", "-m", msg, rec["branch"]], worktree, check=False)
        if merge.returncode == 0:
            integ["merged"].append({"task": tid, "title": rec["title"], "branch": rec["branch"], "conflicts": []})
            ui.info(f"  ✓ {tid} {rec['branch']}")
            continue
        files = conflict_files(worktree)
        if not files:  # merge failed for another reason (e.g. unrelated histories)
            ws._git(["merge", "--abort"], worktree, check=False)
            integ["conflicts"].append({"task": tid, "branch": rec["branch"], "files": [], "resolved": False,
                                       "error": (merge.stderr or merge.stdout).strip()[-500:]})
            continue
        entry: dict[str, Any] = {"task": tid, "branch": rec["branch"], "files": files, "resolved": False}
        if resolver_id:
            ui.info(f"  ! {tid}: conflicto en {len(files)} archivo(s); resuelve {resolver_id}…")
            result = providers[resolver_id].run(resolution_brief(run, rec, files, integ["merged"]), worktree)
            entry.update(resolver=resolver_id, resolver_ok=result.ok, resolver_summary=(result.output or "")[-800:],
                         cost_usd=result.cost_usd)
            left = files_with_markers(worktree, files) if result.ok else files
            if result.ok and not left and ws._git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], worktree, check=False).returncode == 0:
                ws._git(["add", "-A"], worktree)
                ws._git([*ws.COMMIT_AUTHOR, "commit", "--no-verify", "-q", "-m", f"{msg}\n\nConflictos resueltos por {resolver_id}: {', '.join(files)}"], worktree)
                entry["resolved"] = True
                integ["merged"].append({"task": tid, "title": rec["title"], "branch": rec["branch"], "conflicts": files, "resolver": resolver_id})
                ui.info(f"  ✓ {tid} (conflicto resuelto por {resolver_id})")
            else:
                entry["markers_left"] = left
                if not result.ok:
                    entry["error"] = result.error
        if not entry["resolved"]:
            ws._git(["merge", "--abort"], worktree, check=False)
            ui.info(f"  ✗ {tid}: conflicto sin resolver ({', '.join(files[:5])}); queda fuera de la integración")
        integ["conflicts"].append(entry)

    integ["commit"] = ws._git(["rev-parse", "HEAD"], worktree).stdout.strip()
    integ["diff_stat"] = ws.diff_stat(worktree, onto_sha)
    verify = verify or run.get("verify")
    if verify and integ["merged"]:
        integ["verification"] = ws.run_verify(worktree, verify)
    unresolved = [c for c in integ["conflicts"] if not c["resolved"]]
    if not integ["merged"]:
        integ["status"] = "failed"
    elif integ["verification"] and not integ["verification"]["passed"]:
        integ["status"] = "verify_failed"
    else:
        integ["status"] = "partial" if unresolved else "integrated"
    integ["duration_s"] = round(time.monotonic() - started, 1)
    integ["finished_at"] = now_iso()
    run.setdefault("integrations", []).append(integ)
    run["integration"] = integ
    save_run(root, run)
    if stellar is not None:
        stellar.record_integration(run, integ)
        stellar.close()
    return run


def _as_tasks(recs: list[dict[str, Any]]) -> list[AgentTask]:
    """Tasks restricted to the ones being integrated (dependencies outside the set are dropped)."""
    ids = {r["id"] for r in recs}
    tasks = []
    for i, r in enumerate(recs):
        t = AgentTask.from_dict(r, i)
        t.depends_on = [d for d in t.depends_on if d in ids]
        tasks.append(t)
    return tasks


def integration_markdown(integ: dict[str, Any]) -> str:
    lines = ["## Integración", "", f"- Rama: `{integ['branch']}` (sobre `{str(integ['onto'])[:12]}`)", f"- Estado: **{integ['status']}**"]
    if integ.get("resolver"):
        lines.append(f"- Resolvedor de conflictos: {integ['resolver']}")
    for m in integ["merged"]:
        extra = f" — conflictos resueltos por {m['resolver']}: {', '.join(m['conflicts'])}" if m.get("conflicts") else ""
        lines.append(f"- ✓ {m['task']} `{m['branch']}`{extra}")
    for c in integ["conflicts"]:
        if not c["resolved"]:
            lines.append(f"- ✗ {c['task']} `{c['branch']}` — conflicto sin resolver en {', '.join(c['files']) or c.get('error', '?')}")
    for s in integ["skipped"]:
        lines.append(f"- · {s['task']}: {s['reason']}")
    v = integ.get("verification")
    if v:
        status = "OK" if v["passed"] else f"FALLÓ (exit {v['exit_code']})"
        lines.append(f"- Verificación: `{v['command']}` → {status}")
    lines += ["", "Nada se fusionó en tu rama. Revisa y abre PR:", "", "```bash", f"git log --oneline {integ['onto_sha'][:12]}..{integ['branch']}",
              f"gh pr create --head {integ['branch']}", "```"]
    return "\n".join(lines) + "\n"

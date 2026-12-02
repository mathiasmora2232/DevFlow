"""StellarCode MCP linkage for agent runs.

Uses the agent-run tools when the MCP exposes them (start_agent_run, record_agent_task,
complete_agent_run) and degrades to Kanban + evidence tools otherwise. Never moves a task to
`completed`: merge != deploy != verified != closed.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

from ..mcp_session import McpSession
from ..stellar import StellarError, stellar_config, stellar_token

AGENT_TOOLS = {"start_agent_run", "record_agent_task", "complete_agent_run"}
KANBAN_STATUS = {"planned": "pending", "running": "in_progress", "succeeded": "review", "failed": "blocked"}

CallFn = Callable[[str, dict[str, Any]], dict[str, Any]]


class StellarLink:
    def __init__(self, root: Path, *, call: CallFn | None = None, tools: set[str] | None = None, project_id: int | None = None):
        self.root = root
        self._mcp: McpSession | None = None
        self._call = call or (lambda tool, args: self._session().call(tool, args))
        self._tools = tools
        self._project_id = project_id
        self._lock = threading.Lock()
        self.errors: list[dict[str, str]] = []
        self.calls = 0

    @property
    def project_id(self) -> int:
        if self._project_id is None:
            self._project_id = int(stellar_config(self.root)["project_id"])
        return self._project_id

    def _session(self) -> McpSession:
        """One persistent MCP session per run (avoids the per-IP rate limit on bursts of calls)."""
        if self._mcp is None:
            stellar = stellar_config(self.root)
            self._mcp = McpSession(stellar["mcp_url"], stellar_token(stellar), stellar.get("client_name") or "devflow-cli", min_interval_s=0.5)
        return self._mcp

    def close(self) -> None:
        if self._mcp is not None:
            self._mcp.close()
            self._mcp = None

    @property
    def tools(self) -> set[str]:
        if self._tools is None:
            self._tools = set(self._session().list_tools())
        return self._tools

    @property
    def native(self) -> bool:
        return AGENT_TOOLS.issubset(self.tools)

    def _safe(self, tool: str, args: dict[str, Any]) -> dict[str, Any] | None:
        if tool not in self.tools:
            return None
        # MCP schemas use optional (not nullable) fields: drop None instead of sending null.
        args = {k: v for k, v in args.items() if v is not None}
        with self._lock:
            try:
                self.calls += 1
                return self._call(tool, args)
            except StellarError as exc:
                self.errors.append({"tool": tool, "error": str(exc)[:500]})
                return None

    def check(self) -> None:
        """Fail fast (before any agent runs) if StellarCode is not reachable/bound."""
        _ = self.project_id
        _ = self.tools

    # ── run ──
    def start_run(self, run: dict[str, Any]) -> None:
        self._safe("start_agent_run", {
            "project_id": self.project_id, "run_ref": run["run_id"], "goal": run["goal"][:2000],
            "base_provider": run.get("base") or "", "providers": sorted({t["provider"] for t in run["tasks"] if t.get("provider")}),
        })

    def plan_task(self, run: dict[str, Any], rec: dict[str, Any]) -> None:
        if rec.get("stellar_task_id"):
            self._safe("update_task", {"task_id": rec["stellar_task_id"], "assigned_agent": rec["provider"]})
            return
        res = self._safe("create_roadmap_task", {
            "project_id": self.project_id,
            "title": rec["title"][:200],
            "description": f"{rec['instructions'][:3000]}\n\nCriterios:\n" + "\n".join(f"- {a}" for a in rec.get("acceptance") or [])
                           + f"\n\nDevFlow run {run['run_id']} · agente {rec['provider']}",
            "priority": "medium",
            "status": "pending",
            "ref_externa": f"{run['run_id']}:{rec['id']}"[:80],
            "assigned_agent": rec["provider"],
        })
        task = (res or {}).get("task") or {}
        if task.get("id"):
            rec["stellar_task_id"] = int(task["id"])
            rec["stellar_task_key"] = task.get("task_key")

    def task_status(self, rec: dict[str, Any], status: str) -> None:
        kanban = KANBAN_STATUS.get(status)
        if rec.get("stellar_task_id") and kanban:
            self._safe("update_task_status", {"task_id": rec["stellar_task_id"], "status": kanban})

    def typed_evidence(self, run: dict[str, Any], rec: dict[str, Any]) -> None:
        """Structured evidence (StellarCode STU-006) when the server offers it: the DevFlow-run verification as
        `devflow_verified`, tests the agent only claims as `agent_claimed`, and the task commit. Idempotent keys."""
        base = {"project_id": self.project_id, "task_id": rec.get("stellar_task_id"), "branch": rec.get("branch"), "commit_sha": rec.get("commit")}
        v = rec.get("verification")
        if v:
            self._safe("record_test_evidence", {
                **base, "command": v["command"][:2000], "passed": bool(v["passed"]),
                "exit_code": v["exit_code"] if isinstance(v["exit_code"], int) else None,
                "output_tail": (v.get("output_tail") or "")[-4000:] or None, "origin": "devflow_verified", "run_ref": run["run_id"][:80],
                "idempotency_key": f"devflow:{run['run_id']}:{rec['id']}:verify"[:200],
            })
        report = (rec.get("result") or {}).get("report") or {}
        for i, t in enumerate(report.get("tests_run") or []):
            if isinstance(t, dict) and t.get("command") and t.get("result") in {"passed", "failed"}:
                self._safe("record_test_evidence", {
                    **base, "command": str(t["command"])[:2000], "passed": t["result"] == "passed", "origin": "agent_claimed",
                    "run_ref": run["run_id"][:80], "idempotency_key": f"devflow:{run['run_id']}:{rec['id']}:claimed:{i}"[:200],
                })
        if rec.get("commit"):
            ds = rec.get("diff_stat") or {}
            self._safe("record_commit_evidence", {
                **base, "message": f"devflow({run['run_id']}): {rec['title']}"[:2000], "author": f"DevFlow · {rec.get('provider')}"[:160],
                "files_changed": ds.get("files_changed"), "insertions": ds.get("insertions"), "deletions": ds.get("deletions"),
                "files": (ds.get("files") or [])[:200] or None, "origin": "devflow_verified",
            })

    def record_task(self, run: dict[str, Any], rec: dict[str, Any]) -> None:
        self.task_status(rec, rec["status"])
        self.typed_evidence(run, rec)
        result = rec.get("result") or {}
        if self.native:
            self._safe("record_agent_task", {
                "project_id": self.project_id, "run_ref": run["run_id"], "task_ref": rec["id"], "title": rec["title"][:200],
                "provider": rec["provider"], "model": rec.get("model"), "kind": rec["kind"], "status": rec["status"],
                **({"task_id": rec["stellar_task_id"]} if rec.get("stellar_task_id") else {}),
                "branch": rec.get("branch"), "commit": rec.get("commit"), "diff_stat": rec.get("diff_stat"),
                "duration_seconds": int(rec.get("duration_s") or 0),
                **({"verification": {"command": rec["verification"]["command"][:2000],
                                     "exit_code": rec["verification"]["exit_code"] if isinstance(rec["verification"]["exit_code"], int) else -1,
                                     "passed": bool(rec["verification"]["passed"])}} if rec.get("verification") else {}),
                "report": result.get("report"), "evidence": rec.get("evidence") or [], "error": result.get("error"),
            })
            return
        self._safe("add_project_evidence", {
            "project_id": self.project_id, "kind": "note",
            "title": f"DevFlow agente {rec['provider']} · {rec.get('stellar_task_key') or rec['id']} · {rec['status']}"[:200],
            "note": task_evidence_note(run, rec),
        })

    def complete_run(self, run: dict[str, Any]) -> None:
        summary = {"tasks": len(run["tasks"]), "by_status": run.get("counts"), "branches": [t.get("branch") for t in run["tasks"] if t.get("commit")]}
        if self.native:
            self._safe("complete_agent_run", {"project_id": self.project_id, "run_ref": run["run_id"], "status": run["status"], "summary": summary})
            return
        self._safe("add_project_evidence", {
            "project_id": self.project_id, "kind": "note", "title": f"DevFlow run {run['run_id']} · {run['status']}"[:200],
            "note": f"Objetivo: {run['goal'][:1500]}\nBase: {run.get('base')}\nTareas: {summary['by_status']}\nRamas: {', '.join(b for b in summary['branches'] if b) or '-'}",
        })

    def record_integration(self, run: dict[str, Any], integ: dict[str, Any]) -> None:
        """Integration result as project evidence (the run tasks stay in `review`: merge != deploy != verified)."""
        v = integ.get("verification")
        lines = [f"run={run['run_id']} rama={integ['branch']} sobre={str(integ['onto'])[:12]} estado={integ['status']} commit={integ.get('commit') or '-'}",
                 "integradas: " + (", ".join(m["task"] + (f" (conflicto resuelto por {m['resolver']})" if m.get("conflicts") else "") for m in integ["merged"]) or "-")]
        unresolved = [c for c in integ["conflicts"] if not c["resolved"]]
        if unresolved:
            lines.append("sin resolver: " + ", ".join(f"{c['task']} [{', '.join(c['files'])}]" for c in unresolved))
        if v:
            lines.append(f"verificación DevFlow: `{v['command']}` exit={v['exit_code']} → {'OK' if v['passed'] else 'FALLÓ'}")
            self._safe("record_test_evidence", {
                "project_id": self.project_id, "branch": integ["branch"], "commit_sha": integ.get("commit"), "command": v["command"][:2000],
                "passed": bool(v["passed"]), "exit_code": v["exit_code"] if isinstance(v["exit_code"], int) else None,
                "output_tail": (v.get("output_tail") or "")[-4000:] or None, "origin": "devflow_verified", "run_ref": run["run_id"][:80],
                "idempotency_key": f"devflow:{run['run_id']}:{integ['branch'].rsplit('/', 1)[-1]}:verify"[:200],
            })
        self._safe("add_project_evidence", {
            "project_id": self.project_id, "kind": "note",
            "title": f"DevFlow integración {run['run_id']} · {integ['status']}"[:200], "note": "\n".join(lines),
        })


def task_evidence_note(run: dict[str, Any], rec: dict[str, Any]) -> str:
    result = rec.get("result") or {}
    report = result.get("report") or {}
    lines = [
        f"run={run['run_id']} task={rec['id']} kind={rec['kind']} agente={rec['provider']} estado={rec['status']}",
        f"rama={rec.get('branch') or '-'} commit={rec.get('commit') or '-'}",
    ]
    ds = rec.get("diff_stat") or {}
    if ds:
        lines.append(f"diff: {ds.get('files_changed', 0)} archivos +{ds.get('insertions', 0)} -{ds.get('deletions', 0)}")
    if rec.get("verification"):
        v = rec["verification"]
        lines.append(f"verificación DevFlow: `{v['command']}` exit={v['exit_code']} → {'OK' if v['passed'] else 'FALLÓ'}")
    if report.get("summary"):
        lines.append(f"resumen del agente: {str(report['summary'])[:800]}")
    for t in report.get("tests_run") or []:
        if isinstance(t, dict):
            lines.append(f"test declarado por el agente (agent_claimed, no verificado): {t.get('command')} → {t.get('result')}")
    if result.get("error"):
        lines.append(f"error: {result['error'].get('code')}: {str(result['error'].get('message'))[:500]}")
    return "\n".join(lines)

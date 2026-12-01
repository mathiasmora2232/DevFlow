"""Git worktree isolation for delegated agents.

Each task runs in its own worktree under ``$DEVFLOW_HOME/worktrees/<repo>/<run>/<task>`` on branch
``devflow/<run>/<task>``. Worktrees live outside the repository so agents do not pick up nested
instructions twice and the user's working tree is never touched.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path
from typing import Any

from ..stellar_auth import devflow_home
from ..utils import slugify

COMMIT_AUTHOR = ["-c", "user.name=DevFlow Orchestrator", "-c", "user.email=devflow@localhost"]


class WorkspaceError(RuntimeError):
    pass


def _git(args: list[str], cwd: Path, *, check: bool = True, timeout: int = 120, stdin: str | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout, input=stdin)
    if check and proc.returncode != 0:
        raise WorkspaceError(f"git {' '.join(args[:3])}… falló: {(proc.stderr or proc.stdout).strip()[-800:]}")
    return proc


def repo_root(path: Path) -> Path:
    proc = _git(["rev-parse", "--show-toplevel"], path, check=False)
    if proc.returncode != 0:
        raise WorkspaceError(f"{path} no es un repositorio git; el orquestador necesita git para aislar a los agentes")
    return Path(proc.stdout.strip())


def head_ref(repo: Path) -> str:
    proc = _git(["rev-parse", "HEAD"], repo, check=False)
    if proc.returncode != 0:
        raise WorkspaceError("el repositorio no tiene commits; haz un commit inicial antes de orquestar")
    return proc.stdout.strip()


def dirty_files(repo: Path) -> list[str]:
    out = _git(["status", "--porcelain"], repo).stdout
    return [line[3:] for line in out.splitlines() if line.strip()]


def worktrees_base(repo: Path) -> Path:
    digest = hashlib.sha1(str(repo.resolve()).encode()).hexdigest()[:8]
    return devflow_home() / "worktrees" / f"{slugify(repo.name)}-{digest}"


def branch_name(run_id: str, task_id: str) -> str:
    return f"devflow/{run_id}/{re.sub(r'[^a-zA-Z0-9._-]+', '-', task_id)}"


def create_worktree(repo: Path, run_id: str, task_id: str, base_ref: str) -> tuple[Path, str]:
    path = worktrees_base(repo) / run_id / task_id
    branch = branch_name(run_id, task_id)
    if path.exists():
        raise WorkspaceError(f"el worktree ya existe: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(["worktree", "add", "-b", branch, str(path), base_ref], repo)
    return path, branch


def apply_patch(worktree: Path, diff: str) -> tuple[bool, str]:
    check = _git(["apply", "--check", "--whitespace=nowarn", "-"], worktree, check=False, stdin=diff)
    if check.returncode != 0:
        # Models often get hunk offsets slightly wrong; try a 3-way merge before giving up.
        proc = _git(["apply", "--3way", "--whitespace=nowarn", "-"], worktree, check=False, stdin=diff)
        return proc.returncode == 0, (proc.stderr or check.stderr).strip()[-800:]
    proc = _git(["apply", "--whitespace=nowarn", "-"], worktree, check=False, stdin=diff)
    return proc.returncode == 0, (proc.stderr or "").strip()[-800:]


def commit_all(worktree: Path, message: str) -> str | None:
    _git(["add", "-A"], worktree)
    if _git(["diff", "--cached", "--quiet"], worktree, check=False).returncode == 0:
        return None
    _git([*COMMIT_AUTHOR, "commit", "--no-verify", "-q", "-m", message], worktree)
    return _git(["rev-parse", "HEAD"], worktree).stdout.strip()


def diff_stat(worktree: Path, base_ref: str) -> dict[str, Any]:
    out = _git(["diff", "--numstat", f"{base_ref}..HEAD"], worktree, check=False).stdout
    files, ins, dels = [], 0, 0
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        a, d, name = parts
        ins += int(a) if a.isdigit() else 0
        dels += int(d) if d.isdigit() else 0
        files.append(name)
    return {"files_changed": len(files), "insertions": ins, "deletions": dels, "files": files[:200]}


def run_verify(worktree: Path, command: str, timeout_s: int = 900) -> dict[str, Any]:
    """Run a verification command chosen by the user/repo policy. This is DevFlow-verified evidence."""
    try:
        proc = subprocess.run(command, cwd=str(worktree), shell=True, capture_output=True, text=True, timeout=timeout_s)  # noqa: S602 - user-provided verify command
    except subprocess.TimeoutExpired:
        return {"command": command, "exit_code": None, "passed": False, "output_tail": f"timeout {timeout_s}s"}
    tail = ((proc.stdout or "") + (proc.stderr or ""))[-3000:]
    return {"command": command, "exit_code": proc.returncode, "passed": proc.returncode == 0, "output_tail": tail}


def remove_worktree(repo: Path, path: Path) -> bool:
    if not path.exists():
        return False
    _git(["worktree", "remove", "--force", str(path)], repo, check=False)
    _git(["worktree", "prune"], repo, check=False)
    return not path.exists()

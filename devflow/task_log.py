"""Local task log used to attribute agent spend to tasks.

One JSON line per task start/end in `~/.local/state/devflow/tareas.jsonl`. It never depends on
StellarCode, never stores prompts or credentials, and a write failure never breaks the command.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .utils import now_iso

VERSION = 1
MAX_TITLE = 200


def log_path() -> Path:
    override = os.getenv("DEVFLOW_TASK_LOG")  # tests
    return Path(override) if override else Path.home() / ".local" / "state" / "devflow" / "tareas.jsonl"


def env_session_id() -> str | None:
    return os.getenv("CLAUDE_CODE_SESSION_ID") or None


def local_project_id(root: Path) -> int | None:
    """project_id from the local .devflow.yml (no network); None when unknown."""
    try:
        from .config import load_config
        value = ((load_config(root) or {}).get("stellarcode") or {}).get("project_id")
        return int(value) if value is not None else None
    except Exception:
        return None


def record(evento: str, *, cwd: Path | str, project_id: int | None = None, task_id: int | None = None,
           titulo: str | None = None, session_id: str | None = None) -> bool:
    """Append one event. Returns False (and stays silent) on any failure."""
    try:
        from .agents.base import redact_text
        title = redact_text(" ".join(titulo.split()))[:MAX_TITLE] if titulo else None
        line = json.dumps({"v": VERSION, "ts": now_iso(), "evento": evento, "session_id": session_id, "cwd": str(cwd),
                           "project_id": project_id, "task_id": task_id, "titulo": title or None}, ensure_ascii=False) + "\n"
        path = log_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            data = line.encode("utf-8")
            return os.write(fd, data) == len(data)  # a single O_APPEND write: concurrent lines do not mix
        finally:
            os.close(fd)
    except Exception:
        return False

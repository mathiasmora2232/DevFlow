"""Provider-neutral agent contracts: tasks, results, health and the DEVFLOW_REPORT/PLAN blocks."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..providers import ProviderErrorCode

# Capabilities an agent provider can declare.
CAP_CHAT = "chat"            # answers in text
CAP_PLAN = "plan"            # can act as base model / produce DEVFLOW_PLAN
CAP_CODE_EDIT = "code.edit"  # edits files in its working directory itself
CAP_CODE_PATCH = "code.patch"  # returns a unified diff DevFlow applies
CAP_CODE_RUN = "code.run"    # can run commands (tests) in its sandbox
CAP_SESSION = "chat.session"  # can resume a previous conversation by session id (cheaper multi-turn chat)

TASK_KINDS = ("code", "test", "review", "docs", "analysis", "refactor")
# Kinds that are expected to modify the repository.
EDITING_KINDS = {"code", "test", "docs", "refactor"}

MAX_OUTPUT_CHARS = 20_000


class AgentError(RuntimeError):
    def __init__(self, code: ProviderErrorCode | str, message: str):
        self.code = code.value if isinstance(code, ProviderErrorCode) else str(code)
        super().__init__(f"{self.code}: {message}")
        self.message = message


@dataclass(slots=True)
class AgentTask:
    id: str
    title: str
    instructions: str
    kind: str = "code"
    acceptance: list[str] = field(default_factory=list)
    context_files: list[str] = field(default_factory=list)
    provider: str | None = None
    depends_on: list[str] = field(default_factory=list)

    @property
    def edits(self) -> bool:
        return self.kind in EDITING_KINDS

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any], index: int = 0) -> "AgentTask":
        tid = str(data.get("id") or f"t{index + 1}")
        tid = re.sub(r"[^a-zA-Z0-9_-]+", "-", tid).strip("-")[:40] or f"t{index + 1}"
        kind = str(data.get("kind") or "code").lower()
        if kind not in TASK_KINDS:
            kind = "code"
        return cls(
            id=tid,
            title=str(data.get("title") or tid)[:200],
            instructions=str(data.get("instructions") or data.get("title") or ""),
            kind=kind,
            acceptance=[str(x) for x in data.get("acceptance") or []],
            context_files=[str(x) for x in data.get("context_files") or []],
            provider=(str(data["provider"]) if data.get("provider") else None),
            depends_on=[str(x) for x in data.get("depends_on") or []],
        )


@dataclass(slots=True)
class AgentHealth:
    provider: str
    available: bool
    detail: str = ""
    version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class AgentResult:
    ok: bool
    provider: str
    output: str = ""
    report: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    duration_s: float = 0.0
    cost_usd: float | None = None
    session_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def failure(cls, provider: str, code: ProviderErrorCode | str, message: str, **kw: Any) -> "AgentResult":
        code_s = code.value if isinstance(code, ProviderErrorCode) else str(code)
        return cls(ok=False, provider=provider, error={"code": code_s, "message": message[:2000]}, **kw)


class AgentProvider(Protocol):
    id: str
    type: str
    model: str | None

    def capabilities(self) -> set[str]: ...
    def available(self) -> AgentHealth: ...
    def run(self, prompt: str, workdir: Path, *, timeout_s: int | None = None, read_only: bool = False,
            session_id: str | None = None) -> AgentResult:
        """read_only: the agent must not modify `workdir` (planning/chat in the user's checkout).
        session_id: resume that conversation (only providers declaring CAP_SESSION use it)."""
        ...


def can_handle(provider: AgentProvider, task: AgentTask) -> bool:
    caps = provider.capabilities()
    if task.edits:
        return bool(caps & {CAP_CODE_EDIT, CAP_CODE_PATCH})
    return CAP_CHAT in caps


# ── Structured blocks ─────────────────────────────────────────────────────────

def _fenced_block(text: str, tag: str) -> str | None:
    """Last ```TAG ... ``` block in text (agents may echo the template first)."""
    matches = re.findall(rf"```{tag}\s*\n(.*?)```", text or "", flags=re.DOTALL)
    return matches[-1].strip() if matches else None


def _loads_obj(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            value = json.loads(raw[start:end + 1])
        except json.JSONDecodeError:
            return None
    return value if isinstance(value, dict) else None


def parse_report(text: str) -> dict[str, Any] | None:
    return _loads_obj(_fenced_block(text, "DEVFLOW_REPORT"))


def parse_plan(text: str) -> dict[str, Any] | None:
    plan = _loads_obj(_fenced_block(text, "DEVFLOW_PLAN"))
    if plan is None:
        # Some models answer with a plain ```json block.
        plan = _loads_obj(_fenced_block(text, "json"))
        if plan is not None and "tasks" not in plan and "questions" not in plan:
            plan = None
    return plan


def extract_diff(text: str) -> str | None:
    """Unified diff from a ```diff/```patch block, or a bare diff starting with 'diff --git'/'--- '."""
    for tag in ("diff", "patch"):
        block = _fenced_block(text, tag)
        if block and ("+++ " in block or "diff --git" in block):
            return block + "\n"
    m = re.search(r"^(diff --git .*|--- (?:a/)?\S+\n\+\+\+ .*)", text or "", flags=re.MULTILINE | re.DOTALL)
    return (m.group(0).rstrip("`\n") + "\n") if m else None


def clip(text: str | None, limit: int = MAX_OUTPUT_CHARS) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit // 2] + "\n…[recortado]…\n" + text[-limit // 2:]


def redact_text(text: str | None) -> str:
    """Mask credential-looking values before writing run records or sending evidence."""
    from ..secrets_scan import PATTERNS

    out = text or ""
    for _name, _sev, pattern in PATTERNS:
        out = pattern.sub(lambda m: m.group(0)[:4] + "…[REDACTED]", out)
    return out


def redact_obj(value: Any, depth: int = 0) -> Any:
    if depth > 10:
        return None
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_obj(v, depth + 1) for v in value]
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if re.search(r"(?i)(secret|token|password|api[_-]?key|authorization)", str(k)) and not isinstance(v, (dict, list)) else redact_obj(v, depth + 1)) for k, v in value.items()}
    return value

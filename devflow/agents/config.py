"""Agent provider configuration (~/.devflow/agents.yml) and base-model rules.

Rules (docs/AGENT_ORCHESTRATION.md §4.2):
1. A single provider receives everything.
2. The first provider configured becomes the base model.
3. Adding another provider keeps the base unless the caller decides otherwise (interactive CLI asks).
4. Removing the base: one left -> it becomes base; several left -> caller must choose (default: first).
"""
from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

import yaml

from ..stellar_auth import devflow_home
from .adapters import ADAPTERS

SCHEMA = "devflow.agents"
SCHEMA_VERSION = 1

TEMPLATES: dict[str, dict[str, Any]] = {
    "claude_code": {"type": "claude_code", "command": "claude", "model": None, "permission_mode": "acceptEdits", "allowed_tools": [], "timeout_s": 1800},
    "codex": {"type": "codex", "command": "codex", "model": None, "sandbox": "workspace-write", "timeout_s": 1800},
    "openai_compatible": {"type": "openai_compatible", "base_url": "http://localhost:11434/v1", "model": None, "api_key_env": None, "timeout_s": 600},
    "command": {"type": "command", "command": [], "timeout_s": 1800},
}
DEFAULT_IDS = {"claude_code": "claude", "codex": "codex", "openai_compatible": "local", "command": "custom"}
DANGEROUS = {"permission_mode": {"bypassPermissions"}, "sandbox": {"danger-full-access"}}
# Keys that must never hold a secret value in YAML.
FORBIDDEN_KEYS = re.compile(r"(?i)^(api[_-]?key|token|secret|password|authorization)$")


class AgentConfigError(ValueError):
    pass


def agents_path() -> Path:
    return devflow_home() / "agents.yml"


def empty_config() -> dict[str, Any]:
    return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "base": None, "providers": {}, "routing": {"ask_per_task": False, "by_kind": {}}}


def load_agents_config(path: Path | None = None) -> dict[str, Any]:
    path = path or agents_path()
    if not path.exists():
        return empty_config()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg = empty_config()
    cfg.update({k: v for k, v in data.items() if k in cfg})
    cfg["providers"] = dict(cfg.get("providers") or {})
    cfg["routing"] = {**empty_config()["routing"], **(cfg.get("routing") or {})}
    errors = validate_agents_config(cfg)
    if errors:
        raise AgentConfigError("; ".join(errors))
    return cfg


def save_agents_config(cfg: dict[str, Any], path: Path | None = None) -> Path:
    errors = validate_agents_config(cfg)
    if errors:
        raise AgentConfigError("; ".join(errors))
    path = path or agents_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


def validate_agents_config(cfg: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    providers = cfg.get("providers") or {}
    for pid, p in providers.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", str(pid)):
            errors.append(f"id de proveedor inválido: {pid!r}")
        if not isinstance(p, dict) or p.get("type") not in ADAPTERS:
            errors.append(f"{pid}: type debe ser uno de {', '.join(ADAPTERS)}")
            continue
        for key in p:
            if FORBIDDEN_KEYS.match(str(key)):
                errors.append(f"{pid}.{key}: no guardes credenciales en agents.yml; usa api_key_env con el nombre de una variable")
        if p["type"] == "openai_compatible" and not p.get("model"):
            errors.append(f"{pid}: openai_compatible requiere model")
    base = cfg.get("base")
    if providers and base not in providers:
        errors.append(f"base {base!r} no es un proveedor configurado")
    for kind, pid in ((cfg.get("routing") or {}).get("by_kind") or {}).items():
        if pid not in providers:
            errors.append(f"routing.by_kind.{kind} apunta a {pid!r}, que no está configurado")
    return errors


def is_dangerous(pcfg: dict[str, Any]) -> bool:
    return any(pcfg.get(k) in vals for k, vals in DANGEROUS.items()) or bool(pcfg.get("danger"))


def new_provider(kind: str, **overrides: Any) -> dict[str, Any]:
    if kind not in TEMPLATES:
        raise AgentConfigError(f"tipo desconocido {kind!r}; válidos: {', '.join(TEMPLATES)}")
    p = copy.deepcopy(TEMPLATES[kind])
    p.update({k: v for k, v in overrides.items() if v is not None})
    return p


def add_provider(cfg: dict[str, Any], pid: str, pcfg: dict[str, Any], *, make_base: bool | None = None) -> tuple[dict[str, Any], bool]:
    """Returns (cfg, needs_base_choice). needs_base_choice=True when the caller should ask which provider is base."""
    cfg = copy.deepcopy(cfg)
    providers = cfg.setdefault("providers", {})
    if pid in providers:
        raise AgentConfigError(f"ya existe un proveedor {pid!r}; usa otro --id o quítalo primero")
    providers[pid] = pcfg
    if len(providers) == 1 or make_base:
        cfg["base"] = pid
        return cfg, False
    return cfg, make_base is None


def remove_provider(cfg: dict[str, Any], pid: str) -> tuple[dict[str, Any], bool]:
    cfg = copy.deepcopy(cfg)
    providers = cfg.get("providers") or {}
    if pid not in providers:
        raise AgentConfigError(f"no existe el proveedor {pid!r}")
    del providers[pid]
    by_kind = (cfg.get("routing") or {}).get("by_kind") or {}
    for kind in [k for k, v in by_kind.items() if v == pid]:
        del by_kind[kind]
    needs_choice = False
    if cfg.get("base") == pid:
        remaining = list(providers)
        cfg["base"] = remaining[0] if remaining else None
        needs_choice = len(remaining) > 1
    return cfg, needs_choice


def set_base(cfg: dict[str, Any], pid: str) -> dict[str, Any]:
    if pid not in (cfg.get("providers") or {}):
        raise AgentConfigError(f"no existe el proveedor {pid!r}")
    cfg = copy.deepcopy(cfg)
    cfg["base"] = pid
    return cfg


MAX_REPLAN = 3


def effective_config(user_cfg: dict[str, Any], project_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge user providers with the repository policy (`.devflow.yml: agents`). The repo can restrict, never add providers."""
    cfg = copy.deepcopy(user_cfg)
    policy = (project_cfg or {}).get("agents") or {}
    allowed = policy.get("allowed")
    if allowed:
        cfg["providers"] = {k: v for k, v in cfg["providers"].items() if k in set(allowed)}
    if policy.get("base") in cfg["providers"]:
        cfg["base"] = policy["base"]
    elif cfg.get("base") not in cfg["providers"]:
        cfg["base"] = next(iter(cfg["providers"]), None)
    routing = cfg.setdefault("routing", {"ask_per_task": False, "by_kind": {}})
    p_routing = policy.get("routing") or {}
    routing["by_kind"] = {k: v for k, v in {**(routing.get("by_kind") or {}), **(p_routing.get("by_kind") or {})}.items() if v in cfg["providers"]}
    if "ask_per_task" in p_routing:
        routing["ask_per_task"] = bool(p_routing["ask_per_task"])
    cfg["verify"] = policy.get("verify")
    # Cost ceiling / re-planning rounds: the repo policy can only tighten what the user allows.
    limits = [float(x) for x in (cfg.get("max_cost_usd"), policy.get("max_cost_usd")) if isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0]
    cfg["max_cost_usd"] = min(limits) if limits else None
    replan = [int(x) for x in (cfg.get("replan"), policy.get("replan")) if isinstance(x, int) and not isinstance(x, bool) and x >= 0]
    cfg["replan"] = min(min(replan), MAX_REPLAN) if replan else 0
    return cfg

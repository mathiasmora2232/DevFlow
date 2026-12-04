"""Agent provider adapters.

Each adapter calls the *official* tool with the user's own session (``claude``, ``codex``) or a
user-configured OpenAI-compatible endpoint. DevFlow never reads or forwards subscription tokens;
for HTTP endpoints only the *name* of an environment variable is configured.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from ..providers import ProviderErrorCode as E
from .base import (
    CAP_CHAT, CAP_CODE_EDIT, CAP_CODE_PATCH, CAP_CODE_RUN, CAP_PLAN, CAP_SESSION,
    AgentError, AgentHealth, AgentResult, clip, parse_report,
)

DEFAULT_TIMEOUT_S = 1800
AUTH_HINTS = ("not logged in", "please log in", "please login", "login required", "unauthorized", "401", "invalid api key", "authentication")


def _auth_problem(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in AUTH_HINTS)


def _run(cmd: list[str], *, cwd: Path, stdin: str | None, timeout_s: int, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), input=stdin, capture_output=True, text=True, timeout=timeout_s, env=env)


class _CliAdapter:
    type = "cli"
    default_command = ""
    caps: set[str] = set()

    def __init__(self, pid: str, cfg: dict[str, Any]):
        self.id = pid
        self.cfg = cfg
        self.model = cfg.get("model") or None
        self.command = str(cfg.get("command") or self.default_command)
        self.timeout_s = int(cfg.get("timeout_s") or DEFAULT_TIMEOUT_S)

    def capabilities(self) -> set[str]:
        return set(self.caps)

    def _binary(self) -> str | None:
        return shutil.which(self.command)

    def available(self) -> AgentHealth:
        binary = self._binary()
        if not binary:
            return AgentHealth(self.id, False, f"`{self.command}` no está instalado o no está en PATH")
        try:
            proc = _run([binary, "--version"], cwd=Path.cwd(), stdin=None, timeout_s=20)
            version = (proc.stdout or proc.stderr).strip().splitlines()[0] if (proc.stdout or proc.stderr).strip() else None
        except (OSError, subprocess.TimeoutExpired) as exc:
            return AgentHealth(self.id, False, f"no responde a --version: {exc}")
        return AgentHealth(self.id, True, binary, version)

    def _exec(self, cmd: list[str], workdir: Path, stdin: str | None, timeout_s: int | None,
              env: dict[str, str] | None = None) -> tuple[subprocess.CompletedProcess | None, AgentResult | None, float]:
        start = time.monotonic()
        try:
            proc = _run(cmd, cwd=workdir, stdin=stdin, timeout_s=timeout_s or self.timeout_s, env=env)
        except FileNotFoundError:
            return None, AgentResult.failure(self.id, E.PROVIDER_UNAVAILABLE, f"`{cmd[0]}` no encontrado"), 0.0
        except subprocess.TimeoutExpired:
            return None, AgentResult.failure(self.id, E.TIMEOUT, f"superó {timeout_s or self.timeout_s}s", duration_s=time.monotonic() - start), time.monotonic() - start
        return proc, None, time.monotonic() - start

    def _fail_from_proc(self, proc: subprocess.CompletedProcess, duration: float, output: str = "") -> AgentResult:
        detail = (proc.stderr or proc.stdout or "").strip()
        code = E.AUTHENTICATION_FAILED if _auth_problem(detail) else E.PROVIDER_UNAVAILABLE
        hint = ""
        if code == E.AUTHENTICATION_FAILED:
            hint = f" — inicia sesión con el CLI oficial (`{self.command} login` o abre `{self.command}` una vez)."
        return AgentResult.failure(self.id, code, f"exit={proc.returncode}: {detail[-1500:]}{hint}", output=clip(output), duration_s=duration)


class ClaudeCodeAdapter(_CliAdapter):
    """`claude -p` (print mode) using the user's Claude Code login/subscription."""

    type = "claude_code"
    default_command = "claude"
    caps = {CAP_CHAT, CAP_PLAN, CAP_CODE_EDIT, CAP_CODE_RUN, CAP_SESSION}

    accepts_new_session = True  # the caller may choose the id of a new session

    def build_command(self, *, read_only: bool = False, session_id: str | None = None, new_session_id: str | None = None) -> list[str]:
        cmd = [self._binary() or self.command, "-p", "--output-format", "json"]
        mode = "plan" if read_only else (self.cfg.get("permission_mode") or "acceptEdits")
        cmd += ["--permission-mode", str(mode)]
        if session_id:
            cmd += ["--resume", str(session_id)]
        elif new_session_id:
            cmd += ["--session-id", new_session_id]
        if self.model:
            cmd += ["--model", str(self.model)]
        tools = self.cfg.get("allowed_tools") or []
        if tools:
            cmd += ["--allowedTools", ",".join(str(t) for t in tools)]
        return cmd

    def run(self, prompt: str, workdir: Path, *, timeout_s: int | None = None, read_only: bool = False,
            session_id: str | None = None, new_session_id: str | None = None) -> AgentResult:
        cmd = self.build_command(read_only=read_only, session_id=session_id, new_session_id=new_session_id)
        proc, failed, duration = self._exec(cmd, workdir, prompt, timeout_s)
        if failed:
            return failed
        assert proc is not None
        data: dict[str, Any] = {}
        try:
            data = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            data = {"result": proc.stdout}
        output = str(data.get("result") or "")
        if proc.returncode != 0 or data.get("is_error"):
            if not (proc.stderr or "").strip() and output:
                proc = subprocess.CompletedProcess(proc.args, proc.returncode or 1, proc.stdout, output)
            failure = self._fail_from_proc(proc, duration, output)
            failure.session_id = data.get("session_id")  # a failed session also spends
            return failure
        return AgentResult(
            ok=True, provider=self.id, output=clip(output), report=parse_report(output), duration_s=duration,
            cost_usd=data.get("total_cost_usd"), session_id=data.get("session_id"),
            raw={k: data.get(k) for k in ("subtype", "num_turns", "duration_ms") if k in data},
        )


class CodexAdapter(_CliAdapter):
    """`codex exec` (non-interactive) using the user's Codex login."""

    type = "codex"
    default_command = "codex"
    caps = {CAP_CHAT, CAP_PLAN, CAP_CODE_EDIT, CAP_CODE_RUN}

    def build_command(self, workdir: Path, last_message: Path, *, read_only: bool = False) -> list[str]:
        sandbox = "read-only" if read_only else str(self.cfg.get("sandbox") or "workspace-write")
        cmd = [self._binary() or self.command, "exec", "-C", str(workdir), "-s", sandbox,
               "--skip-git-repo-check", "-o", str(last_message)]
        if self.model:
            cmd += ["-m", str(self.model)]
        cmd.append("-")  # prompt from stdin
        return cmd

    def run(self, prompt: str, workdir: Path, *, timeout_s: int | None = None, read_only: bool = False,
            session_id: str | None = None) -> AgentResult:
        with tempfile.TemporaryDirectory(prefix="devflow-codex-") as tmp:
            last = Path(tmp) / "last.txt"
            proc, failed, duration = self._exec(self.build_command(workdir, last, read_only=read_only), workdir, prompt, timeout_s)
            if failed:
                return failed
            assert proc is not None
            output = last.read_text(encoding="utf-8", errors="replace") if last.exists() else (proc.stdout or "")
        if proc.returncode != 0:
            return self._fail_from_proc(proc, duration, output)
        return AgentResult(ok=True, provider=self.id, output=clip(output), report=parse_report(output), duration_s=duration)


class CommandAdapter(_CliAdapter):
    """Any CLI agent. `command` may be a list; `{prompt_file}` is replaced, otherwise the prompt goes to stdin."""

    type = "command"
    caps = {CAP_CHAT, CAP_CODE_EDIT}

    def __init__(self, pid: str, cfg: dict[str, Any]):
        super().__init__(pid, cfg)
        raw = cfg.get("command") or []
        self.argv = [str(x) for x in raw] if isinstance(raw, list) else str(raw).split()
        self.command = self.argv[0] if self.argv else ""
        if cfg.get("capabilities"):
            self.caps = set(cfg["capabilities"])

    def available(self) -> AgentHealth:
        if not self.argv:
            return AgentHealth(self.id, False, "command vacío")
        found = shutil.which(self.command)
        return AgentHealth(self.id, bool(found), found or f"`{self.command}` no está en PATH")

    def run(self, prompt: str, workdir: Path, *, timeout_s: int | None = None, read_only: bool = False,
            session_id: str | None = None) -> AgentResult:
        # Generic CLIs have no portable read-only switch: DEVFLOW_READ_ONLY=1 tells wrappers to honor it.
        with tempfile.TemporaryDirectory(prefix="devflow-cmd-") as tmp:
            pfile = Path(tmp) / "prompt.md"
            pfile.write_text(prompt, encoding="utf-8")
            uses_file = any("{prompt_file}" in a for a in self.argv)
            cmd = [a.replace("{prompt_file}", str(pfile)) for a in self.argv]
            env = {**os.environ, "DEVFLOW_READ_ONLY": "1"} if read_only else None
            proc, failed, duration = self._exec(cmd, workdir, None if uses_file else prompt, timeout_s, env)
        if failed:
            return failed
        assert proc is not None
        if proc.returncode != 0:
            return self._fail_from_proc(proc, duration, proc.stdout)
        return AgentResult(ok=True, provider=self.id, output=clip(proc.stdout), report=parse_report(proc.stdout), duration_s=duration)


HttpPost = Callable[[str, dict[str, Any], dict[str, str], int], dict[str, Any]]


def _http_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout: int) -> dict[str, Any]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - user-configured endpoint
        return json.loads(resp.read().decode())


def _http_get(url: str, headers: dict[str, str], timeout: int) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode())


class OpenAICompatibleAdapter:
    """Self-hosted / OpenAI-compatible chat endpoint (Ollama, LM Studio, vLLM, llama.cpp…).

    It cannot touch files: editing tasks return a unified diff that the orchestrator applies with
    ``git apply`` inside the task worktree.
    """

    type = "openai_compatible"

    def __init__(self, pid: str, cfg: dict[str, Any], *, post: HttpPost | None = None, get: Callable[..., dict[str, Any]] | None = None):
        self.id = pid
        self.cfg = cfg
        self.model = cfg.get("model") or None
        self.base_url = str(cfg.get("base_url") or "http://localhost:11434/v1").rstrip("/")
        self.timeout_s = int(cfg.get("timeout_s") or 600)
        self._post = post or _http_post
        self._get = get or _http_get

    def capabilities(self) -> set[str]:
        return {CAP_CHAT, CAP_PLAN, CAP_CODE_PATCH}

    def _headers(self) -> dict[str, str]:
        env = self.cfg.get("api_key_env")
        key = os.getenv(str(env)) if env else None
        return {"Authorization": f"Bearer {key}"} if key else {}

    def available(self) -> AgentHealth:
        try:
            data = self._get(f"{self.base_url}/models", self._headers(), 5)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return AgentHealth(self.id, False, f"{self.base_url} no responde: {exc}")
        models = [m.get("id") for m in data.get("data", []) if isinstance(m, dict)]
        if self.model and models and self.model not in models:
            return AgentHealth(self.id, False, f"modelo {self.model} no está en el endpoint (hay: {', '.join(models[:8])})")
        return AgentHealth(self.id, True, self.base_url, self.model)

    def run(self, prompt: str, workdir: Path, *, timeout_s: int | None = None, read_only: bool = False,
            session_id: str | None = None) -> AgentResult:
        # No file access at all, so read_only always holds; sessions are replayed by the caller.
        if not self.model:
            return AgentResult.failure(self.id, E.INVALID_INPUT, "falta `model` en la configuración del proveedor")
        body = {"model": self.model, "messages": [{"role": "user", "content": prompt}], "temperature": float(self.cfg.get("temperature", 0.2))}
        start = time.monotonic()
        try:
            data = self._post(f"{self.base_url}/chat/completions", body, self._headers(), timeout_s or self.timeout_s)
        except urllib.error.HTTPError as exc:
            code = E.AUTHENTICATION_FAILED if exc.code in (401, 403) else E.RATE_LIMITED if exc.code == 429 else E.PROVIDER_UNAVAILABLE
            return AgentResult.failure(self.id, code, f"HTTP {exc.code}", duration_s=time.monotonic() - start)
        except TimeoutError:
            return AgentResult.failure(self.id, E.TIMEOUT, "timeout", duration_s=time.monotonic() - start)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return AgentResult.failure(self.id, E.PROVIDER_UNAVAILABLE, str(exc), duration_s=time.monotonic() - start)
        try:
            output = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            return AgentResult.failure(self.id, E.PROVIDER_UNAVAILABLE, "respuesta sin choices[0].message.content")
        return AgentResult(ok=True, provider=self.id, output=clip(output), report=parse_report(output), duration_s=time.monotonic() - start,
                           raw={"usage": data.get("usage")})


ADAPTERS: dict[str, type] = {
    "claude_code": ClaudeCodeAdapter,
    "codex": CodexAdapter,
    "openai_compatible": OpenAICompatibleAdapter,
    "command": CommandAdapter,
}


def build_provider(pid: str, cfg: dict[str, Any]):
    kind = cfg.get("type")
    if kind not in ADAPTERS:
        raise AgentError(E.INVALID_INPUT, f"tipo de proveedor desconocido: {kind!r} (válidos: {', '.join(ADAPTERS)})")
    return ADAPTERS[kind](pid, cfg)

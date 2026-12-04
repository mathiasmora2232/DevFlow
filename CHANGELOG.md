# Changelog

All notable changes to DevFlow. Format: [Keep a Changelog](https://keepachangelog.com/). Each `## [x.y.z]` section becomes the notes of its GitHub Release (see `docs/RELEASING.md`).

## [Unreleased]

### Added

- Local task log `~/.local/state/devflow/tareas.jsonl` (0600): `devflow time start/stop`, `delegar` and `orquestar` append one JSON line per task start/end to attribute spend per task. No prompts or secrets; works without StellarCode; a write failure never breaks the command.
- Stack detection: Rust (`Cargo.toml`), Node servers without a framework, plain static frontends and `Containerfile`.

### Changed

- `devflow time start/stop` send `session_key` (the Claude session, or `--session-key`), so several sessions can run timers at once with one shared token. Without a session id a stable key per machine, folder and task is used, with a warning. Not sent if the server's tool does not accept it.
- StellarCode defaults (MCP, API, web) use `stellarcodestudio.com`. Old-domain URLs in `.devflow.yml`, flags, environment or stored credentials are replaced before any request, so the token never reaches the old domain; `.devflow.yml` prints a warning.
- `stellar-login --horas`: default and maximum are now 336 (two weeks). The lifetime granted by the server is the one stored and shown.

### Fixed

- Stack detection skips directories ignored by git, so other projects stored inside (e.g. `data/`) no longer define the stack.
- A failed Claude Code task keeps its `session_id`.

## [0.5.2] - 2026-12-02

### Added

- Multi-agent orchestration MVP (`devflow agentes`, `devflow delegar`, `devflow orquestar`): Claude Code, Codex and OpenAI-compatible (Ollama…) providers called through their official CLIs/endpoints with the user's own session; base model plans, asks and dispatches; one git worktree/branch per task; DevFlow-run verification; evidence by origin; run records in `ops/agent-runs/`; StellarCode Kanban/evidence/agent-run linkage. See `docs/AGENT_ORCHESTRATION.md`.
- `.devflow.yml` `agents` policy section (allowed providers, base override, default verify, routing).
- `devflow skills instalar` publishes DevFlow skills for Claude Code discovery; new `orquestar` skill.
- Versioned releases: GitHub Releases built by `.github/workflows/release.yml` on `v*` tags (wheel, sdist, installers, `SHA256SUMS`), with notes taken from this changelog.
- One-line installers: `install.sh` (Linux/macOS/Git Bash) and `install.ps1` (Windows); pipx when available, private venv in `~/.devflow/venv` otherwise.
- The wheel now bundles the canonical skills, so `devflow skills instalar` works from a pipx install.
- `devflow version [--check] [--json]`: installed version and latest published release.
- `devflow` without arguments (or `devflow chat`) opens a conversation with the base model; it proposes `orquestar`/`delegar` actions that run only after confirmation (DEVFLOW-ORQ-009).
- `devflow mcp-server`: DevFlow as a stdio MCP server so Claude Code/Codex delegate by tool call (`claude mcp add devflow -- devflow mcp-server`) (DEVFLOW-ORQ-010).
- `devflow orquestar --integrar <run>` (and MCP `devflow_integrate`): merges a run's successful branches into a new `devflow/<run>/integracion` branch in its own worktree; conflicts can be resolved by a code-editing agent and are accepted only when no markers remain; then runs verification. The user's branch is never touched (DEVFLOW-ORQ-011).
- Orchestrator cost budget (`--presupuesto`, `max_cost_usd`), live progress (`ops/agent-runs/<run>/events.jsonl`, `devflow orquestar --seguir <run>`, events in `devflow_run`) and opt-in re-planning after failures (`--replanificar N`, `replan`), where the base proposes replacement tasks in read-only mode (DEVFLOW-ORQ-012).
- `devflow stellar-login --agente <nombre> --solo-proyecto <id>` requests a StellarCode service token whose agent label and project scope are enforced server-side (STU-005).
- StellarCode linkage sends typed evidence when the server offers it (`record_test_evidence` with `devflow_verified`/`agent_claimed` origin, `record_commit_evidence`), including the integration verification (STU-006).
- Licensed under MIT (`LICENSE`).

### Changed

- The base model plans and chats in read-only mode (`claude --permission-mode plan`, `codex -s read-only`, `DEVFLOW_READ_ONLY=1` for command agents); previously planning could edit the checkout.

### Fixed

- `McpSession.close()` shuts down cleanly (no pending-task warnings) and JSON-RPC errors (unknown tool, invalid params) fail fast without retries.
- StellarCode MCP: orchestrator runs reuse one persistent MCP session (`devflow.mcp_session.McpSession`) with backoff/reconnect on HTTP 429 instead of opening a session per call; rate-limit errors are reported as `RATE_LIMITED` with a clear hint (production limits `/mcp` to 120 requests per 15 min per IP).

## [0.5.1]

### Added

- `devflow stellar-login`: StellarCode login through the web approval flow (Google sign-in supported) with an agent-friendly two-step mode (`--no-wait --json`, then `--wait`); token stored in `~/.devflow/stellar.env` (0600), compatible with StellarCode Studio `npm run devflow:login`.
- `devflow stellar-auth`, `devflow stellar-logout` and `devflow inicio` (session bootstrap, `--install-hook` for a Claude Code SessionStart hook).
- StellarCode token resolution now falls back to the local login store after `token_env`, `STELLARCODE_TOKEN` and `STELLAR_MCP_TOKEN`.
- `stellar-login` skill with the agent login protocol; router and `stellarcode-sync` skills route auth failures to it.
- Project discovery/adoption snapshot, StellarCode adoption (`stellar-adopt`) and discovery sync (`stellar-sync`) with capability detection.

## [0.5.0]

### Added

- DevFlow CLI v0.5 Foundations.
- Canonical domain contracts and service-account-ready Principal model.
- Persistent Finding lifecycle with stable fingerprints, reconciliation, regressions and waivers.
- `/findings` lifecycle command.
- Config schema v2, `/validar`, `config show` and config migration framework.
- Provider capability abstraction, normalized errors/results and registry.
- Sync authority/conflict model, event contract and idempotency store.
- Deterministic quality gates/profiles through `/gate`.
- Versioned JSON schemas for machine-readable contracts.

## [0.4.0]

### Added

- DevFlow CLI v0.4.
- StellarCode MCP integration with secure project binding.
- `/stellar-status`, `/kanban`, `/siguiente`, `stellar-bind`, `/planificar --stellar` and `/traza --stellar`.
- Remote-first backlog synchronization.
- JWT token lookup via environment variable only; tokens are never stored in project config.
- GitHub Actions CI for DevFlow tests.

## [0.3.0]

### Added

- DevFlow CLI v0.3.
- `/doctor`: readiness de entorno, tooling y espacio libre.
- `/docs`: auditoría de documentación con score y quality gate opcional.
- `/secretos`: escaneo de secretos con redacción y `--fail-on` para CI.

## [0.2.0]

### Added

- DevFlow CLI v0.2 (`devflow`).
- Spanish slash-style CLI aliases and English aliases.
- Interactive/non-interactive `/nuevo-proyecto` initialization.
- Automatic stack detection for FastAPI, Go, Node.js, Quarkus, PHP, Angular, Next.js, React, PostgreSQL, MariaDB, SQLite and core infra signals.
- Static `/auditar` engine with evidence-aware Project Health scoring.
- `/puntuar` with Health, Stack Fit and Evidence Confidence.
- `/revisar-stack` report and proportionality warnings.
- `/planificar` persistent work IDs and backlog/trace entries.
- `/traza` Git snapshot synchronization.
- `/estado` summary command.
- Automated tests for detection, scoring, trace IDs, initialization and audit generation.
- Conservative `N/A` handling for runtime server load without evidence.
- DevFlow workflow model, scorecards, stack catalog, templates, Codex/Claude adapters and MCP roadmap.

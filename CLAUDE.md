# DevFlow Core — Claude Instructions

This repository is the canonical source for DevFlow engineering workflows.

## Start here

Read in this order before implementing a new DevFlow version:

1. `DEVFLOW_ROADMAP.md`
2. `docs/CLAUDE_HANDOFF.md`
3. `docs/DOMAIN_MODEL.md`
4. `docs/PROJECT_DISCOVERY.md`
5. `docs/STELLARCODE_HUB_CONTRACT.md`
6. `docs/FINDING_LIFECYCLE.md`
7. `docs/PROVIDER_CONTRACT.md`
8. `docs/SYNC_MODEL.md`
9. `docs/CONFIG_AND_VERSIONING.md`
10. `docs/QUALITY_GATES.md`
11. relevant `skills/*/SKILL.md`
12. `ops/BACKLOG.md`

Use `docs/COMMANDS.md` for slash-command routing. Multi-agent orchestration contract: `docs/AGENT_ORCHESTRATION.md`.

## Sources of truth

- `DEVFLOW_ROADMAP.md`: global scope/status/version plan.
- `skills/*/SKILL.md`: canonical workflow behavior.
- `.devflow.yml`: project-specific policy/configuration.
- Git: technical evidence.
- StellarCode: shared operational state.
- Runtime providers: runtime evidence.

Conversation memory is never a source of truth.

## Engineering rules

- StellarCode is the mandatory operational hub for managed projects; local-only runs are offline/pending-sync mode.
- New-project onboarding must distinguish internal vs external client ownership and greenfield vs migration/refactor/modernization/maintenance/audit-only engagement.
- Existing repositories must be discovered first; detected stack, audits, findings, environment/config metadata and infra observations must be synchronized as structured MCP data.
- Greenfield projects define objectives/scope/stack before implementation; existing systems establish a current-state baseline before proposing target-state changes.
- Time tracking is mandatory for managed work and synchronizes to StellarCode MCP.

- Evidence over assumptions.
- Keep Project Health, Stack Fit and Evidence Confidence separate.
- Preserve provider-neutral core logic.
- Use capability/provider adapters rather than scattered provider conditionals.
- Findings require stable fingerprints and lifecycle reconciliation.
- Scores, gates and approvals are different concepts.
- Never fabricate runtime, CI, deployment, security or performance evidence.
- Never store access credentials in repository config or Markdown.
- Preserve server-side RBAC; client-side hiding is not authorization.
- Production/destructive/shared consequential operations remain approval-gated.
- Merge != deploy != verified != closed.
- Keep DevFlow usable offline for local analysis.

## Development workflow

- Work on a feature branch.
- Follow the active version scope in `DEVFLOW_ROADMAP.md`.
- Add tests with behavior changes.
- Run the complete test suite before PR.
- Update docs in the same PR when contracts change.
- Update `IMPLEMENTATION_STATUS.md` when capability status changes.
- Update `CHANGELOG.md` for release-facing behavior.
- Do not mark designed functionality as implemented.

## Current recommended next version

The next milestone is **v0.6 Analyzers**.

v0.5 Foundations is implemented and provides:

1. canonical domain contracts;
2. Finding model + stable fingerprint + reconciliation;
3. config schema/validation/migrations;
4. provider capability interface and registry;
5. sync/conflict/idempotency/event primitives;
6. quality-gate engine + profiles;
7. user/service-account principal model;
8. versioned machine-readable contracts.

For v0.6, implement analyzers through the v0.5 contracts. Every analyzer must emit canonical findings with stable fingerprints; do not bypass the provider/gate/config abstractions.

## Production

Code completion does not authorize deployment.

Do not deploy, run destructive DB migrations, enable production writes, change DNS or mutate shared infrastructure unless explicitly authorized.

---
name: orquestar
description: Úsala cuando el trabajo convenga repartirlo entre varios agentes de código (Claude Code, Codex, modelos locales) o delegar una tarea aislada a otro agente; también ante "orquesta", "reparte", "delega", "que Codex haga…", "usa el modelo local para…". Planifica con el modelo base, ejecuta cada tarea en su worktree y registra evidencia y estado en StellarCode.
---

# orquestar

Contrato completo: `docs/AGENT_ORCHESTRATION.md`.

## Antes de empezar

1. `devflow inicio` (config, vínculo StellarCode, sesión). Si no hay sesión → skill `stellar-login`.
2. `devflow agentes doctor`: qué agentes hay, cuál es el **modelo base** y si están disponibles. Si no hay ninguno, propón `devflow agentes add claude_code` (o `codex`, `openai_compatible --model … --base-url …`). Nunca pidas ni guardes tokens: los CLIs usan la sesión del usuario y los endpoints HTTP usan `--api-key-env NOMBRE_VARIABLE`.
3. Ten el árbol limpio o avisa: los cambios sin commit no llegan a los worktrees de los agentes.

## Elegir el modo

| Situación | Comando |
|---|---|
| Una tarea concreta para un agente concreto | `devflow delegar "<tarea>" --to <id> --acceptance "…" --verify "<tests>" --json` |
| Ligar a una tarea Kanban existente | añade `--task-id <id StellarCode>` |
| Objetivo amplio, varias piezas | `devflow orquestar "<objetivo>" --verify "<tests>"` |
| Solo ver qué propondría el base | `devflow orquestar "<objetivo>" --dry-run --yes` |
| Desde un agente sin TTY | añade `--yes --json`; las preguntas del base quedan como supuestos en el run |
| Persona en su terminal, sin objetivo claro aún | `devflow` (chat con el base: conversa en solo lectura y propone `orquestar`/`delegar`, que solo corren tras confirmar) |

Si tienes las tools `devflow_*` (servidor `devflow mcp-server`), úsalas en lugar de la CLI: `devflow_agents` → `devflow_plan` → `devflow_orchestrate(tasks=…)` o `devflow_delegate` → `devflow_integrate(run_id)` para juntar las ramas en una sola de integración; devuelven JSON con ramas, commits, verificación y evidencia.

No lances `devflow` sin argumentos ni `devflow chat` desde un agente: es interactivo. Usa `delegar`/`orquestar` con `--yes --json`.

Si eres un agente (p. ej. Claude Code) actuando como modelo base dentro de tu propia sesión: decide tú la división del trabajo y usa `devflow delegar` por tarea, eligiendo `--to` según capacidades (`codex`/`claude` editan y ejecutan; `openai_compatible` solo devuelve parches: dale `--file` con los archivos relevantes y tareas acotadas). Pregunta al usuario qué agente usar solo si su preferencia cambia el resultado.

## Después del run

1. Lee `ops/agent-runs/<run>/summary.md` o el JSON de `--json`.
2. Evidencia por origen — **no las mezcles al informar**:
   - `git` (commit/diff en la rama) y `devflow_verified` (el `--verify` que corrió DevFlow) = evidencia real.
   - `agent_claimed` = lo que el agente *dice* que probó: nunca lo presentes como test pasado.
3. Revisa el diff de cada rama (`git log -p -1 devflow/<run>/<task>`) antes de proponer integrarlo.
4. Integrar (merge/PR) es un paso aparte que confirma el usuario. Nunca merge, push, deploy ni `completed` en el Kanban como efecto del run.
5. Si StellarCode quedó `pending_sync`: `devflow orquestar --sync <run>`.
6. Limpieza: `devflow orquestar --cleanup <run>` (borra worktrees, conserva ramas).

## Estado en StellarCode

- Cada subtarea es una tarea Kanban (`ref_externa = <run>:<task>`) con `assigned_agent`.
- `pending → in_progress → review` (éxito) o `blocked` (fallo). Pasar a `completed` requiere merge + verificación, fuera del orquestador.
- Con MCP que tenga `start_agent_run/record_agent_task/complete_agent_run` se guarda run, rama, commit, verificación y reporte estructurados; si no, queda como evidencia en nota.

## Reglas compartidas

- Evidencia > suposición; marca `[Inferencia]`.
- No uses modos sin sandbox (`bypassPermissions`, `danger-full-access`) salvo pedido explícito del usuario.
- Tareas pequeñas y verificables; no orquestes lo que harías en dos minutos tú mismo.
- Respeta approval gates y `.devflow.yml: agents` (agentes permitidos, verify por defecto).

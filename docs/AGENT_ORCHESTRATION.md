# Orquestación multiagente

> Estado: **MVP implementado** (v0.5.2, `devflow.agents`). Lo marcado como *diseñado* todavía no existe en código. Las tools MCP nativas de agent runs están en la rama `feat/mcp-agent-runs` de StellarCode Studio (sin desplegar).
>
> Contrato canónico del orquestador. Si el código contradice este documento, el documento manda y el código es el bug (o se actualiza este documento en el mismo PR).

## 1. Objetivo

DevFlow es la puerta de entrada al trabajo de ingeniería: el usuario habla con **un** modelo (el *modelo base*) y ese modelo reparte trabajo a otros agentes de código, cada uno aislado en su propio worktree. DevFlow junta resultados y evidencia y los sincroniza con StellarCode (Kanban, tareas, evidencia, tiempo).

```text
Usuario
  │  objetivo / respuestas
  ▼
Modelo base (orquestador) ── preguntas ──► Usuario
  │  plan: tareas + agente sugerido
  ▼
DevFlow Orchestrator ─────────────────────────────► StellarCode MCP
  │  por tarea: worktree + rama + brief             (tarea, estado, evidencia, tiempo)
  ├──► Claude Code  (claude -p)       en worktree A
  ├──► Codex        (codex exec)      en worktree B
  └──► Modelo local (OpenAI-compat)   en worktree C  (parche → git apply)
  │
  ▼
Resultados: rama + commit + diff + reporte del agente + verificación ejecutada por DevFlow
```

## 2. Principios

1. **CLIs oficiales con la sesión del usuario.** DevFlow invoca `claude` y `codex` como procesos hijos. Nunca lee, extrae, copia ni reenvía tokens de sus suscripciones. Si el CLI no tiene sesión, falla con el error del propio CLI y DevFlow lo reporta como `AUTHENTICATION_FAILED`.
2. **Credenciales fuera de config.** Para endpoints OpenAI-compatibles la clave se toma de una variable de entorno (`api_key_env`); el YAML solo guarda el *nombre* de la variable.
3. **Aislamiento obligatorio.** Ningún agente delegado escribe en el árbol de trabajo del usuario. Cada tarea corre en un `git worktree` propio sobre una rama `devflow/<run>/<task>`.
4. **Integrar ≠ mergear ≠ desplegar.** El orquestador deja ramas con commits locales. Mergear a la rama principal, abrir PR o desplegar son pasos explícitos, separados y sujetos a las approval gates existentes.
5. **Evidencia separada por origen.** Lo que el agente *dice* (`agent_claimed`) nunca se presenta como verificado. Solo lo que DevFlow ejecuta (`--verify`) o lee de Git produce evidencia `devflow_verified` / `git`.
6. **Capacidades, no condicionales.** El núcleo pide capacidades (`code.edit`, `code.patch`, `chat`, …); cada adaptador declara las suyas. Mismo patrón que `docs/PROVIDER_CONTRACT.md`.
7. **Offline primero.** Sin StellarCode el orquestador funciona y deja el run en `pending_sync`.

## 3. Proveedores de agentes

Un *agent provider* es una instancia configurada de un adaptador.

| Tipo (`type`) | Cómo se invoca | Capacidades | Notas |
|---|---|---|---|
| `claude_code` | `claude -p <brief> --output-format json --permission-mode <modo> [--model] [--allowedTools]` con `cwd` = worktree | `chat`, `plan`, `code.edit`, `code.run` | Usa la suscripción/sesión del usuario. Modo por defecto `acceptEdits`. Nunca `--dangerously-skip-permissions` por defecto. |
| `codex` | `codex exec <brief> -C <worktree> -s <sandbox> --skip-git-repo-check -o <archivo> [-m]` | `chat`, `plan`, `code.edit`, `code.run` | Sandbox por defecto `workspace-write`. Requiere `codex login` previo hecho por el usuario. |
| `openai_compatible` | `POST {base_url}/chat/completions` (Ollama, LM Studio, vLLM, llama.cpp…) | `chat`, `plan`, `code.patch` | No edita archivos: devuelve un diff unificado que DevFlow aplica con `git apply` en el worktree. |
| `command` | Comando arbitrario; el brief llega por stdin | `chat`, `code.edit` | Para otros CLIs (aider, gemini…) y para tests. |

### Interfaz

```text
AgentProvider
  id, type, capabilities
  available() -> AgentHealth        # binario instalado / endpoint vivo
  run(AgentTask, workdir) -> AgentResult
```

```text
AgentTask                      AgentResult
  id, title, kind                ok, provider, output (texto final)
  instructions                   report (DEVFLOW_REPORT parseado | null)
  acceptance[]                   error {code, message}
  context_files[]                duration_s, cost_usd?, session_id?
  provider (asignado)            raw (metadatos saneados)
  depends_on[]
```

Los errores usan los códigos normalizados de `ProviderErrorCode` (`TIMEOUT`, `PROVIDER_UNAVAILABLE`, `AUTHENTICATION_FAILED`, …).

## 4. Configuración

### 4.1 Global de usuario: `~/.devflow/agents.yml`

Los proveedores dependen de la máquina y de las suscripciones de la persona, no del repo, así que viven en `$DEVFLOW_HOME/agents.yml` (por defecto `~/.devflow`).

```yaml
schema: devflow.agents
schema_version: 1
base: claude                       # modelo base / orquestador
providers:
  claude:
    type: claude_code
    command: claude
    model: null                    # null = el que tenga el CLI por defecto
    permission_mode: acceptEdits
    allowed_tools: []              # vacío = defaults del CLI en ese modo
    timeout_s: 1800
  codex:
    type: codex
    command: codex
    model: null
    sandbox: workspace-write
    timeout_s: 1800
  local:
    type: openai_compatible
    base_url: http://localhost:11434/v1
    model: qwen2.5-coder:14b
    api_key_env: null              # nombre de variable, nunca el valor
    timeout_s: 600
max_cost_usd: 5                    # tope de costo reportado por run (opcional)
replan: 1                          # rondas de re-planificación tras fallos (0-3; por defecto 0)
routing:
  ask_per_task: false              # true = preguntar agente por cada tarea
  by_kind:                         # sugerencias por tipo de tarea
    review: codex
    docs: local
```

### 4.2 Reglas del modelo base

1. **Un solo proveedor** → todo va a ese, sin preguntas.
2. **El primero que se configura** queda como `base`.
3. **Al agregar un segundo o posterior** en modo interactivo, DevFlow pregunta *"¿Cuál es el modelo base (orquestador)?"* mostrando los configurados, con el actual como predeterminado. En modo no interactivo se conserva el base actual salvo `--base`.
4. **Al quitar el base**: si queda uno, pasa a ser base; si quedan varios, se pregunta (o se toma el primero en modo no interactivo y se avisa).
5. `devflow agentes base <id>` cambia el base en cualquier momento.

### 4.3 Política de proyecto: `.devflow.yml` → `agents`

El repo puede restringir, nunca agregar credenciales:

```yaml
agents:
  allowed: [claude, codex]         # proveedores permitidos en este repo (omitir = todos)
  base: codex                      # override del base para este repo (opcional)
  verify: "python -m pytest -q"    # verificación por defecto tras cada tarea
  max_cost_usd: 2                  # solo puede bajar el tope del usuario
  replan: 1                        # solo puede bajar las rondas del usuario
  routing:
    by_kind: {review: codex}
```

Precedencia: flags CLI > `.devflow.yml: agents` > `~/.devflow/agents.yml`.

## 5. Flujo de reparto

### 5.1 Comandos

| Comando | Qué hace |
|---|---|
| `devflow` (sin argumentos) / `devflow chat [--base id]` | Conversa con el modelo base (ver 5.5). |
| `devflow agentes list` | Proveedores configurados, base, disponibilidad. |
| `devflow agentes add <tipo> [--id] [--model] [--base-url] [--api-key-env] [--base]` | Agrega proveedor y aplica las reglas de 4.2. |
| `devflow agentes remove <id>` / `base <id>` | Quitar / cambiar base. |
| `devflow agentes doctor` | Verifica binarios, versión y endpoint de cada proveedor. |
| `devflow delegar "<tarea>" [--to <id>] [--verify CMD] [--stellar]` | Primitiva: una tarea a un agente, en worktree aislado. |
| `devflow orquestar "<objetivo>" [--yes] [--ask] [--parallel N] [--verify CMD] [--stellar]` | El base planifica, pregunta, reparte y consolida. |
| `devflow orquestar --list` / `--show <run>` / `--cleanup <run>` / `--sync <run>` | Historial, detalle, limpieza de worktrees y reenvío a StellarCode. |
| `devflow orquestar "<objetivo>" --presupuesto USD --replanificar N` | Tope de costo y rondas de re-planificación (ver 5.8). |
| `devflow orquestar --seguir <run>` | Progreso en vivo de un run (también uno lanzado por MCP). |
| `devflow orquestar --integrar <run> [--resolver id] [--sin-resolver] [--sobre REF] [--verify CMD]` | Integra las ramas con éxito en `devflow/<run>/integracion` (ver 5.7). |
| `devflow agentes route <kind> <id>` | Ruta por defecto por tipo de tarea (p. ej. `review → codex`). |
| `devflow mcp-server` | Servidor MCP stdio para delegar por tool-call (ver 5.6). |
| `devflow skills instalar [--scope user]` | Publica las skills en `.claude/skills/devflow-*` para que Claude Code las descubra. |

Vinculación con StellarCode: automática si `.devflow.yml` tiene `stellarcode.enabled`; `--stellar` la exige (si falla, pregunta si seguir offline) y `--offline` la omite. Sin conexión el run queda `pending_sync`.

### 5.2 Ciclo de `orquestar`

```text
1. Resolver proveedores y base (config + política del repo).
2. Plan: el base recibe objetivo + contexto del repo (stack detectado, .devflow.yml,
   agentes disponibles y sus capacidades) y responde un bloque DEVFLOW_PLAN (JSON):
     { "questions": [...], "tasks": [{id, title, kind, instructions,
       acceptance[], provider, depends_on[]}] }
3. Si hay `questions` y hay TTY → se le pregunta al usuario, se re-planifica con las
   respuestas (máx. 2 rondas). Sin TTY → se registran como supuestos del run.
4. Asignación: provider sugerido por el base → routing.by_kind → base.
   Con --ask (o routing.ask_per_task) se pregunta el agente por tarea.
   Se valida capacidad: una tarea que edita código no puede ir a un proveedor sin
   code.edit ni code.patch.
5. Confirmación del plan (salvo --yes).
6. StellarCode (--stellar): una tarea Kanban por subtarea (create_roadmap_task) → in_progress.
7. Ejecución por orden topológico de depends_on; independientes en paralelo hasta N.
   Por tarea:
     a. git worktree add $DEVFLOW_HOME/worktrees/<repo>/<run>/<task> -b devflow/<run>/<task>
        (base = HEAD, o la rama de su única dependencia)
     b. brief = reglas DevFlow + tarea + criterios + formato DEVFLOW_REPORT
     c. provider.run(task, worktree)   (openai_compatible: git apply del diff)
     d. DevFlow: git add -A && git commit (si hubo cambios) en la rama de la tarea
     e. DevFlow: ejecutar --verify en el worktree → evidencia devflow_verified
     f. Registrar duración, diff stat, commit, reporte del agente
     g. StellarCode: estado → review (ok) o blocked (fallo); evidencia; tiempo
8. Consolidación: ops/agent-runs/<run>/run.json + summary.md, y una evidencia
   resumen del run en StellarCode.
9. Integración: `devflow orquestar --integrar <run>` arma una rama de integración
   (ver 5.7); fusionar en la rama del usuario o abrir el PR queda en sus manos.
```

### 5.3 Brief y reporte

Todo brief incluye: objetivo del run, la tarea, criterios de aceptación, que el agente trabaja **solo** en su worktree, que no haga push/merge/deploy, que no guarde secretos y que **no haga commit** (lo hace DevFlow para tener un registro uniforme). Al final debe imprimir:

````text
```DEVFLOW_REPORT
{"summary": "...", "files_changed": [...], "tests_run": [{"command": "...", "result": "passed|failed|not_run"}],
 "risks": [...], "follow_ups": [...]}
```
````

Si falta el bloque, el resultado se registra con `report: null` y la evidencia del agente queda como `none`. `tests_run` siempre se guarda como `agent_claimed`.

### 5.4 Evidencia

| Fuente | `evidence.kind` | Confianza |
|---|---|---|
| Diff/commit en la rama | `git` | alta |
| Comando `--verify` ejecutado por DevFlow | `devflow_verified` | alta |
| `tests_run` del reporte del agente | `agent_claimed` | baja: nunca cuenta como test pasado en gates |
| Texto libre del agente | `agent_output` | informativa |

### 5.5 Conversación con el base (`devflow` / `devflow chat`)

`devflow` sin argumentos, en una terminal, abre un chat con el modelo base (sin terminal imprime la ayuda; sin agentes explica cómo agregarlos).

- El base conversa **en solo lectura** sobre el checkout del usuario: `claude --permission-mode plan`, `codex -s read-only`, los modelos OpenAI-compatibles no tienen acceso a archivos y los `command` reciben `DEVFLOW_READ_ONLY=1`. La planificación de `orquestar` también corre en solo lectura.
- Memoria: si el proveedor declara `chat.session` (Claude Code), DevFlow reanuda la sesión (`--resume <session_id>`); si no, reenvía un transcript acotado (12 turnos / 24 000 caracteres).
- Cuando el usuario pide trabajo, el base termina su respuesta con un bloque `DEVFLOW_ACTION` (`{"action": "orquestar", "goal", "parallel"}` o `{"action": "delegar", "task", "instructions", "kind", "to"}`). DevFlow valida el bloque (acciones permitidas, `kind` y `to` conocidos, `parallel` ≤ 8), lo muestra y **solo tras confirmación** ejecuta el mismo flujo que `devflow orquestar`/`delegar` (plan visible, confirmación del plan, worktrees, verificación, StellarCode).
- Comandos: `/ayuda`, `/agentes`, `/base <id>` (solo esta sesión), `/runs`, `/orquestar <objetivo>`, `/delegar <tarea>`, `/nuevo`, `/salir`.

### 5.6 Servidor MCP de DevFlow (`devflow mcp-server`)

Para que un agente base (Claude Code, Codex…) delegue por tool-call en vez de por CLI:

```bash
claude mcp add devflow -- devflow mcp-server
```

| Tool | Qué hace |
|---|---|
| `devflow_agents(target, check)` | Agentes, base, capacidades; `check` añade disponibilidad. |
| `devflow_plan(goal, target, base)` | El base propone tareas; no ejecuta nada. |
| `devflow_delegate(task, instructions, kind, to, acceptance, files, verify, target, stellar, stellar_task_id)` | Una tarea en su worktree/rama. |
| `devflow_orchestrate(goal, target, base, parallel, verify, tasks, stellar, max_cost_usd, replan)` | Planifica (o usa `tasks` ya revisadas) y ejecuta; `parallel` ≤ 4. |
| `devflow_integrate(run_id, target, resolve, resolver, onto, verify, stellar)` | Integración asistida (5.7); rechaza resolvedores sin sandbox. |
| `devflow_runs(target, limit)` / `devflow_run(run_id, target, events_limit)` | Historial y detalle (ramas, commits, verificación, evidencia, costo, re-planificaciones, últimos eventos). |

Mismo flujo y registros que la CLI, en modo no interactivo (las preguntas del base pasan a supuestos). Se rechazan agentes sin sandbox (`bypassPermissions`, `danger-full-access`) porque requieren confirmación humana. El stdout del transporte se protege (la salida de los flujos va a un buffer). Nada se fusiona ni despliega: el resultado son ramas `devflow/<run>/<tarea>`.

### 5.7 Integración asistida (`--integrar`)

```text
1. Toma las tareas `succeeded` con commit, en orden de dependencias.
2. Crea `devflow/<run>/integracion` (o `-2`, `-3`… si ya existe) en su propio worktree,
   sobre la base del run o sobre `--sobre REF` (p. ej. `main` actualizado).
3. Por rama: `git merge --no-ff`. Si la rama ya está contenida (dependiente que parte de
   otra), se omite.
4. Conflicto → un agente con code.edit (por defecto el base; `--resolver id`) recibe el
   merge en curso y la lista de archivos. DevFlow acepta la resolución solo si el agente
   terminó bien y no quedan marcadores <<<<<<< ======= >>>>>>>; entonces cierra el merge
   con un commit que nombra al resolvedor. Si no, `git merge --abort` y la rama queda fuera
   (estado `partial`). `--sin-resolver` no llama a ningún agente.
5. `--verify` (o el verify del run) sobre el árbol integrado.
6. Estado: integrated | partial | verify_failed | failed. Se guarda en run.json
   (`integration`, historial en `integrations`) y summary.md; con StellarCode, evidencia
   de proyecto. Las tareas del Kanban siguen en review.
```

Nunca toca la rama del usuario ni hace push. `--cleanup <run>` también borra los worktrees de integración (las ramas se conservan). Un resolvedor sin sandbox pide confirmación interactiva y está prohibido con `--yes` y por MCP.

### 5.8 Presupuesto, progreso y re-planificación

- **Presupuesto** (`--presupuesto USD`, `max_cost_usd`): DevFlow suma el costo que reporta cada agente (plan, tareas, re-planificación). Al alcanzar el tope, las tareas que aún no empezaron quedan `skipped` con `BUDGET_EXCEEDED`; las que ya corren terminan. Solo cuenta lo que el CLI reporta (Claude Code informa `total_cost_usd`; Codex y los `command` no), y las llamadas sin costo se cuentan aparte (`cost_unknown`). No es un límite de facturación.
- **Progreso**: cada run escribe `events.jsonl` (planning, run_started, task_started, task_finished, task_skipped, replan_started/finished, run_finished, con costo acumulado). `devflow orquestar --seguir <run>` los muestra en vivo desde otra terminal; `devflow_run` devuelve los últimos.
- **Re-planificación** (`--replanificar N`, `replan`; 0 por defecto, máx. 3): si al terminar las olas hay tareas fallidas u omitidas, el base (en solo lectura) recibe lo que tuvo éxito y los errores/verificaciones fallidas, y propone hasta 4 tareas nuevas `r<ronda>-<id>` con `replaces`. Solo pueden depender de tareas con éxito o nuevas; los agentes sin sandbox que no estaban en el run confirmado se rechazan. Las tareas reemplazadas quedan `failed → r1-…` y el estado del run se calcula sobre las vigentes. No corre si se agotó el presupuesto. `delegar` no re-planifica.

## 6. StellarCode

Herramientas usadas (detectadas con `list_tools`; si faltan se degrada a `pending_sync`):

| Momento | Tool MCP (nativo, StellarCode `feat/mcp-agent-runs`) | Fallback (MCP sin agent tools) |
|---|---|---|
| Inicio del run | `start_agent_run` {project_id, run_ref, goal, base_provider, providers[]} | — |
| Crear subtarea Kanban | `create_roadmap_task` con `ref_externa=<run>:<task>` y `assigned_agent` | igual (campo ignorado si el server no lo conoce) |
| Ligar tarea existente (`--task-id`) | `update_task` {task_id, assigned_agent} | igual |
| Cambiar estado | `update_task_status` (`in_progress` → `review` / `blocked`) | igual |
| Resultado por subtarea | `record_agent_task` {run_ref, task_ref, provider, model, kind, status, task_id, branch, commit, diff_stat, duration_seconds, verification, report, evidence, error} | `add_project_evidence` (nota) |
| Cierre | `complete_agent_run` {run_ref, status, summary} | `add_project_evidence` (nota) |
| Consulta | `list_agent_runs` (lectura) | — |
| Evidencia tipada (si existe) | `record_test_evidence` (verificación DevFlow → `devflow_verified`; tests declarados → `agent_claimed`), `record_commit_evidence` por subtarea; verificación de la integración | — (se omite) |
| Integración | `add_project_evidence` (nota con ramas integradas, conflictos y verificación) | igual |

Permisos en StellarCode: `list_agent_runs` → `task.read`; escrituras → `task.update`. Todas las escrituras existen solo con escrituras MCP habilitadas, pasan por `sanitizar()`/`controlarTamano()` y quedan en el registro de auditoría. Upserts idempotentes por `(project_id, run_ref)` y `(run, task_ref)`: `devflow orquestar --sync <run>` puede reenviar un run sin duplicar (salvo en el fallback de evidencia, que crea notas nuevas).

Tiempo: la duración de cada agente se guarda en `record_agent_task.duration_seconds`; **no** se crea `time_entry` automáticamente, porque el tiempo de máquina no es tiempo humano facturable. El tiempo humano del run se registra con `devflow time start/stop` como siempre.

Si las ramas `devflow/<run>/*` se suben a GitHub, el webhook de StellarCode vincula sus commits con la tarea Kanban de cada subtarea (y la rama de integración, por «integra <tarea>»), y la pestaña Agentes las marca como publicadas.

Tokens de servicio: `devflow stellar-login --agente devflow:<agente> --solo-proyecto <id>` pide un token cuyo agente y alcance fija el servidor (auditoría `agente:<nombre>@<cliente>`; no actúa fuera del proyecto).

El orquestador **nunca** mueve una tarea a `completed`: eso requiere merge + verificación (ver `docs/FINDING_LIFECYCLE.md` y regla Merge ≠ deploy ≠ verified ≠ closed).

## 7. Registro local del run

```text
ops/agent-runs/<run_id>/
  run.json      # schema devflow.agent-run v1: objetivo, base, plan, preguntas/respuestas,
                # tareas con provider, rama, worktree, commit, diff_stat, duración,
                # resultado, reporte, evidencia, estado de sync
  summary.md    # resumen legible + comandos de integración
  events.jsonl  # progreso en vivo (ver 5.8)
```

`run_id` = `YYYYMMDD-HHMMSS-<slug>`. La carpeta lleva su propio `.gitignore` (`*`): los registros locales no se versionan; lo compartido va a StellarCode y el código a las ramas del run. Nunca se guardan tokens ni salidas crudas sin sanear (se recorta y se pasa por la redacción de `secrets_scan`).

## 8. Seguridad

- Claude Code corre con `--permission-mode acceptEdits` por defecto: edita archivos dentro del worktree; comandos de shell solo si el usuario los habilita con `allowed_tools`.
- Codex corre con `--sandbox workspace-write`.
- `danger: true` en un proveedor (para `bypassPermissions` / `danger-full-access`) exige confirmación interactiva en cada run y está prohibido con `--yes`.
- El brief prohíbe push, merge, deploy y migraciones; aun así, la protección real es el sandbox del CLI + que la rama es local.
- Las salidas se recortan y redactan antes de escribir `run.json` o enviar evidencia.

## 9. Fuera del MVP (diseñado, no implementado)

- Streaming token a token de la salida de cada agente (`stream-json`): hoy el progreso es por evento de tarea.

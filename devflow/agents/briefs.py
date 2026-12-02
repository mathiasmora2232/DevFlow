"""Prompts sent to agents: the base-model planning prompt and per-task briefs."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .base import CAP_CODE_EDIT, CAP_CODE_PATCH, TASK_KINDS, AgentTask

MAX_CONTEXT_FILE_CHARS = 12_000
MAX_CONTEXT_TOTAL = 40_000

RULES = """Reglas DevFlow (obligatorias):
- Evidencia > suposición. Marca como [Inferencia] lo que no hayas comprobado.
- No inventes resultados de tests, CI, deploy, seguridad ni performance.
- No hagas push, merge, deploy, migraciones de base de datos ni cambios de DNS/infra.
- No guardes secretos ni tokens en archivos, commits ni en tu respuesta.
- Cambios mínimos y proporcionales; nada de sobrearquitectura."""

REPORT_FORMAT = """Al terminar, imprime EXACTAMENTE un bloque así (JSON válido):
```DEVFLOW_REPORT
{"summary": "qué hiciste en 1-3 frases", "files_changed": ["ruta"], "tests_run": [{"command": "...", "result": "passed|failed|not_run"}], "risks": ["..."], "follow_ups": ["..."]}
```"""


def repo_context(root: Path, project_cfg: dict[str, Any] | None, detected: dict[str, Any] | None) -> str:
    project = (project_cfg or {}).get("project") or {}
    entries = sorted(p.name + ("/" if p.is_dir() else "") for p in root.iterdir() if not p.name.startswith(".git"))[:60]
    lines = [
        f"Repositorio: {project.get('name') or root.name}",
        f"Etapa: {project.get('stage', 'desconocida')} · engagement: {project.get('engagement', 'desconocido')}",
    ]
    if detected:
        lines.append("Stack detectado: " + ", ".join(f"{k}={v}" for k, v in detected.items() if k in {"backend", "frontend", "database", "project_type", "infra"} and v))
    lines.append("Raíz: " + " ".join(entries))
    for doc in ("CLAUDE.md", "AGENTS.md"):
        if (root / doc).exists():
            lines.append(f"El repo tiene {doc}: los agentes deben respetarlo.")
    return "\n".join(lines)


def planning_prompt(goal: str, context: str, agents: list[dict[str, Any]], answers: list[dict[str, str]] | None = None, *, base_id: str, allow_questions: bool = True) -> str:
    agent_lines = "\n".join(
        f"- {a['id']} (tipo {a['type']}{', modelo ' + a['model'] if a.get('model') else ''}): capacidades {', '.join(sorted(a['capabilities']))}"
        + (" — NO edita archivos solo; devuelve parches" if CAP_CODE_PATCH in a["capabilities"] and CAP_CODE_EDIT not in a["capabilities"] else "")
        for a in agents
    )
    qa = ""
    if answers:
        qa = "\nRespuestas del usuario a tus preguntas anteriores:\n" + "\n".join(f"- P: {x['question']}\n  R: {x['answer']}" for x in answers)
    questions_rule = (
        "Si te falta información imprescindible para planificar bien, devuelve `questions` (máx. 4, concretas) y `tasks` vacío o tentativo."
        if allow_questions else "No hagas más preguntas: planifica con supuestos explícitos en `assumptions`."
    )
    return f"""Eres {base_id}, el modelo base (orquestador) de DevFlow. No implementes nada todavía: tu trabajo es planificar y repartir.

Objetivo del usuario:
{goal}

Contexto del repositorio:
{context}

Agentes disponibles (cada tarea corre aislada en su propio git worktree y rama):
{agent_lines}
{qa}
Instrucciones:
- Divide el objetivo en 1 a 6 tareas pequeñas y verificables. Prefiere tareas independientes, pero si una tarea necesita ejecutar, probar, revisar o modificar el resultado de otra, DEBE declararla en depends_on (cada tarea parte de un worktree limpio y solo ve el código de sus dependencias).
- Elige el agente más adecuado para cada tarea según sus capacidades (`provider` = id del agente). Los agentes que solo devuelven parches sirven para cambios acotados en pocos archivos: indica esos archivos en `context_files`.
- kind ∈ {', '.join(TASK_KINDS)}. Las tareas review/analysis no modifican archivos.
- No incluyas tareas de merge, push, PR, deploy ni migraciones: eso queda fuera del orquestador.
- {questions_rule}

{RULES}

Responde SOLO con este bloque (JSON válido):
```DEVFLOW_PLAN
{{"questions": [], "assumptions": [], "tasks": [{{"id": "t1", "title": "...", "kind": "code", "provider": "{base_id}", "instructions": "qué hacer y dónde", "acceptance": ["criterio verificable"], "context_files": ["ruta/opcional"], "depends_on": []}}]}}
```"""


def replan_prompt(run: dict[str, Any], agents: list[dict[str, Any]], *, base_id: str, round_: int) -> str:
    """Second-chance plan after failures: the base sees results (not code) and proposes replacement tasks."""
    agent_lines = "\n".join(f"- {a['id']} (tipo {a['type']}): capacidades {', '.join(sorted(a['capabilities']))}" for a in agents)
    lines = []
    for r in run["tasks"]:
        if r.get("superseded_by"):
            continue
        res = r.get("result") or {}
        rep = res.get("report") or {}
        line = f"- {r['id']} [{r['kind']}] «{r['title']}» → {r['status']} (agente {r.get('provider')})"
        if r["status"] == "succeeded":
            line += f"; rama {r.get('branch')}" + (f"; resumen: {str(rep.get('summary'))[:300]}" if rep.get("summary") else "")
        else:
            err = res.get("error") or {}
            if err:
                line += f"; error {err.get('code')}: {str(err.get('message'))[:400]}"
            v = r.get("verification")
            if v and not v.get("passed"):
                line += f"; verificación `{v['command']}` exit {v['exit_code']}: {str(v.get('output_tail'))[-600:]}"
            if rep.get("summary"):
                line += f"; el agente dijo: {str(rep['summary'])[:300]}"
        lines.append(line)
    return f"""Eres {base_id}, el modelo base de DevFlow. Re-planificación (ronda {round_}) de un run en curso.

Objetivo del run:
{run['goal']}

Resultado hasta ahora:
{chr(10).join(lines)}

Agentes disponibles:
{agent_lines}

Instrucciones:
- Propón SOLO las tareas nuevas necesarias para completar lo que falló o quedó omitido (máx. 4). No repitas lo que ya tuvo éxito.
- Cambia el enfoque si el error lo sugiere (otro agente, instrucciones más precisas, dividir la tarea, corregir lo que rompió la verificación).
- `depends_on` solo puede apuntar a tareas con éxito de arriba o a tareas nuevas tuyas; la tarea partirá del código de esa dependencia.
- `replaces`: ids de las tareas fallidas u omitidas que esta tarea sustituye.
- Si no tiene arreglo sin intervención humana, devuelve `tasks` vacío y explica por qué en `assumptions`.
- No incluyas merge, push, PR, deploy ni migraciones.

{RULES}

Responde SOLO con este bloque (JSON válido):
```DEVFLOW_PLAN
{{"assumptions": [], "tasks": [{{"id": "t1", "title": "...", "kind": "code", "provider": "{base_id}", "instructions": "...", "acceptance": ["..."], "depends_on": [], "replaces": ["id-fallida"]}}]}}
```"""


def _context_files_block(workdir: Path, files: list[str]) -> str:
    chunks, total = [], 0
    for rel in files:
        path = (workdir / rel).resolve()
        if not str(path).startswith(str(workdir.resolve())) or not path.is_file():
            chunks.append(f"### {rel}\n(no existe todavía)")
            continue
        body = path.read_text(encoding="utf-8", errors="replace")[:MAX_CONTEXT_FILE_CHARS]
        if total + len(body) > MAX_CONTEXT_TOTAL:
            chunks.append(f"### {rel}\n(omitido: límite de contexto)")
            continue
        total += len(body)
        chunks.append(f"### {rel}\n```\n{body}\n```")
    return "\n\n".join(chunks)


def task_brief(task: AgentTask, *, goal: str, run_id: str, provider_caps: set[str], workdir: Path) -> str:
    acceptance = "\n".join(f"- {a}" for a in task.acceptance) or "- (sin criterios explícitos: deja el cambio verificable)"
    patch_mode = task.edits and CAP_CODE_EDIT not in provider_caps and CAP_CODE_PATCH in provider_caps
    if patch_mode:
        how = (
            "No puedes editar archivos directamente. Devuelve TODOS los cambios como UN diff unificado aplicable con `git apply` "
            "desde la raíz del repo (rutas a/ y b/), dentro de un bloque ```diff. Para archivos nuevos usa `--- /dev/null`."
        )
        files = _context_files_block(workdir, task.context_files)
        if files:
            how += "\n\nArchivos relevantes (contenido actual):\n\n" + files
    elif task.edits:
        how = "Trabaja SOLO dentro del directorio actual (tu worktree aislado). Edita los archivos necesarios. NO hagas commit: DevFlow hace el commit de tu rama."
    else:
        how = "Esta tarea NO modifica archivos: analiza y responde. No edites nada."
    return f"""DevFlow · run {run_id} · tarea {task.id} ({task.kind})

Objetivo general del run: {goal}

Tu tarea: {task.title}
{task.instructions}

Criterios de aceptación:
{acceptance}

Cómo trabajar:
{how}

{RULES}

{REPORT_FORMAT}"""


def plan_to_json(plan: dict[str, Any]) -> str:
    return json.dumps(plan, ensure_ascii=False, indent=2)

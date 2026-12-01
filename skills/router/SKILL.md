---
name: router
description: Enruta comandos e intención hacia el skill canónico correcto.
---

# router

## Flujo

1. Identifica la intención principal.
2. Usa `docs/COMMANDS.md` para comandos explícitos.
3. Si varias skills aplican, selecciona una primaria y encadena solo las necesarias.
4. Al iniciar trabajo en un proyecto gestionado, ejecuta `devflow inicio`; si reporta `Auth: sin sesión` o un comando StellarCode falla por token, aplica `stellar-login` antes de continuar.
5. Intenciones como "conectar", "loguear", "iniciar sesión", "login MCP/Stellar" → `stellar-login`.
6. Intenciones como "orquesta", "reparte entre agentes", "delega a Codex/Claude/modelo local", "configura agentes", "modelo base" → `orquestar`.
7. Si eres un agente de código, ejecuta los comandos CLI con `--json` cuando existan y trata su salida como evidencia; no reinterpretes estados (`agent_claimed` ≠ verificado).
8. No ejecutes deploy, migraciones destructivas o carga productiva como efecto secundario de una consulta.

## Reglas compartidas

- Leer `.devflow.yml` cuando exista.
- Evidencia > suposición.
- Marcar `[Inferencia]` cuando una conclusión no esté confirmada.
- No declarar tests/CI/deploy/producción/seguridad/performance como exitosos sin evidencia.
- Mantener `ops/TRACE.md` después de trabajo significativo.
- Respetar approval gates.
- No guardar secretos en Markdown.
- Preferir soluciones simples y proporcionales.
- Evitar sobrearquitectura.
- Distinguir salud técnica de alineación personal de stack.

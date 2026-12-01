# Releasing DevFlow

Una release = un tag `vX.Y.Z` en `main`. El workflow `.github/workflows/release.yml` hace el resto.

## Pasos

1. En una rama: subir la versión en `devflow/__init__.py` (`__version__`; `pyproject.toml` la lee de ahí).
2. En `CHANGELOG.md`, mover lo de `[Unreleased]` a `## [X.Y.Z] - AAAA-MM-DD`. Esa sección es el texto de la release y lo que muestra StellarCode Studio.
3. Verificar en local:
   ```bash
   python -m devflow.release check vX.Y.Z
   python -m pytest -q
   python -m build && python -m zipfile -l dist/*.whl | grep _bundled/skills/router
   ```
4. PR → merge a `main` (con aprobación).
5. Tag y push del tag (con aprobación; es público):
   ```bash
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```

Tags con guion (`v0.6.0-rc.1`) se publican como prerelease.

## Qué publica el workflow

Antes de publicar comprueba que el tag coincide con `__version__`, que el CHANGELOG tiene la sección, que pasan los tests, y que el wheel incluye las skills y se instala en un venv limpio.

| Asset | Para qué |
|---|---|
| `devflow_core-X.Y.Z-py3-none-any.whl` | paquete instalable (pipx/pip), skills incluidas en `devflow/_bundled/skills` |
| `devflow_core-X.Y.Z.tar.gz` | sdist |
| `install.sh`, `install.ps1` | instaladores de una línea, copia fija de esta versión |
| `SHA256SUMS` | los instaladores se niegan a instalar sin checksum válido |

Las notas = sección del CHANGELOG + comandos de instalación.

## Cómo llega a StellarCode Studio

Studio expone `GET /api/devflow/releases` (público). Lee `https://api.github.com/repos/mathiasmora2232/DevFlow/releases` con caché en servidor y la página «Descargar DevFlow» muestra la última versión, los comandos y las novedades de cada release. No hace falta webhook ni secreto: publicar el tag basta. La release puede tardar hasta lo que dure la caché (10 min por defecto) en aparecer.

Contrato de la respuesta (lo que consume la web):

```json
{
  "repo": "mathiasmora2232/DevFlow",
  "fetched_at": "ISO-8601",
  "stale": false,
  "latest": { "version": "0.5.2", "tag": "v0.5.2", "name": "DevFlow v0.5.2", "published_at": "ISO-8601", "prerelease": false,
              "url": "https://github.com/…/releases/tag/v0.5.2", "notes_markdown": "…",
              "assets": { "wheel": "https://…whl", "sha256sums": "https://…/SHA256SUMS" } },
  "releases": [ "…mismos campos, más recientes primero, máx. 20…" ],
  "install": { "sh": "curl -fsSL …/install.sh | sh", "ps1": "irm …/install.ps1 | iex", "pipx": "pipx install <wheel>" }
}
```

Si GitHub no responde, Studio sirve la última respuesta en caché con `"stale": true`; si nunca tuvo datos, `latest: null` y la web muestra solo los comandos de instalación, que siempre instalan la última versión.

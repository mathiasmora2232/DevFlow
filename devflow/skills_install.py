"""Publish DevFlow canonical skills where Claude Code discovers them (`.claude/skills`).

Each skill is copied to `<dest>/devflow-<name>/SKILL.md` with the frontmatter name prefixed, so it
never collides with the user's own skills (e.g. a generic `docs` or `deploy`). A marker file makes
re-installation idempotent and guarantees only DevFlow-managed folders are replaced.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path

MARKER = ".devflow-managed"
PREFIX = "devflow-"


def skills_source() -> Path:
    """Repository checkout first (editable installs, freshest), then the copy bundled in the wheel."""
    here = Path(__file__).resolve().parent
    for candidate in (here.parent / "skills", here / "_bundled" / "skills"):
        if candidate.is_dir() and any(candidate.glob("*/SKILL.md")):
            return candidate
    raise FileNotFoundError("no se encontraron las skills de DevFlow; reinstala DevFlow (install.sh o pipx)")


def list_skills(src: Path | None = None) -> list[tuple[str, str]]:
    src = src or skills_source()
    out = []
    for skill in sorted(src.glob("*/SKILL.md")):
        text = skill.read_text(encoding="utf-8")
        m = re.search(r"^description:\s*(.+)$", text, flags=re.MULTILINE)
        out.append((skill.parent.name, m.group(1).strip() if m else ""))
    return out


def _rewrite(text: str, name: str) -> str:
    text = re.sub(r"^name:\s*.+$", f"name: {PREFIX}{name}", text, count=1, flags=re.MULTILINE)
    rel = f"skills/{name}/SKILL.md"
    note = f"\n> Copia generada por `devflow skills instalar` desde DevFlow (`{rel}`). La fuente canónica es esa; no edites esta copia.\n"
    parts = text.split("---", 2)
    return f"---{parts[1]}---{note}{parts[2]}" if len(parts) == 3 else note + text


def install_skills(dest: Path, src: Path | None = None) -> dict[str, list[str]]:
    src = src or skills_source()
    dest.mkdir(parents=True, exist_ok=True)
    result: dict[str, list[str]] = {"installed": [], "skipped": [], "removed": []}
    names = set()
    for name, _desc in list_skills(src):
        names.add(name)
        target = dest / f"{PREFIX}{name}"
        if target.exists() and not (target / MARKER).exists():
            result["skipped"].append(target.name)  # user-owned folder with the same name: never overwrite
            continue
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        (target / "SKILL.md").write_text(_rewrite((src / name / "SKILL.md").read_text(encoding="utf-8"), name), encoding="utf-8")
        (target / MARKER).write_text("managed by devflow skills instalar\n", encoding="utf-8")
        result["installed"].append(target.name)
    for stale in dest.glob(f"{PREFIX}*"):
        if (stale / MARKER).exists() and stale.name[len(PREFIX):] not in names:
            shutil.rmtree(stale)
            result["removed"].append(stale.name)
    return result

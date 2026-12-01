"""Release helpers: changelog notes per version and the latest published GitHub Release.

Used by the release workflow (`python -m devflow.release notes <version>`) and by `devflow version --check`.
The same public GitHub Releases API feeds StellarCode Studio's "Descargar DevFlow" page.
"""
from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from . import __version__

REPO = "mathiasmora2232/DevFlow"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
USER_AGENT = f"devflow-cli/{__version__} (+https://github.com/{REPO})"
INSTALL_SH = f"curl -fsSL https://raw.githubusercontent.com/{REPO}/main/install.sh | sh"
INSTALL_PS1 = f"irm https://raw.githubusercontent.com/{REPO}/main/install.ps1 | iex"

HEADING = re.compile(r"^## \[(?P<v>[^\]]+)\](?P<rest>.*)$", re.MULTILINE)


def parse_version(value: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", value.lstrip("v").split("-")[0])
    return tuple(int(n) for n in nums[:3]) + (0,) * (3 - min(3, len(nums)))


def release_notes(changelog: str, version: str) -> str:
    """Body of the `## [version]` section (without its heading). Raises if missing or empty."""
    version = version.lstrip("v")
    matches = list(HEADING.finditer(changelog))
    for i, m in enumerate(matches):
        if m.group("v").strip() == version:
            end = matches[i + 1].start() if i + 1 < len(matches) else len(changelog)
            body = changelog[m.end():end].strip()
            if not body:
                raise ValueError(f"la sección [{version}] del CHANGELOG está vacía")
            return body
    raise ValueError(f"CHANGELOG.md no tiene sección [{version}]")


def check_release_ready(root: Path, tag: str) -> list[str]:
    """Pre-flight for the release workflow: tag == package version and changelog section present."""
    errors = []
    version = tag.lstrip("v")
    if version != __version__:
        errors.append(f"el tag {tag} no coincide con devflow.__version__ = {__version__}")
    try:
        release_notes((root / "CHANGELOG.md").read_text(encoding="utf-8"), version)
    except (OSError, ValueError) as exc:
        errors.append(str(exc))
    return errors


def _get_json(url: str, timeout: float = 8.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed public GitHub API URL
        return json.loads(resp.read().decode())


def latest_release(get: Callable[[str], dict[str, Any]] | None = None) -> dict[str, Any]:
    data = (get or _get_json)(API_LATEST)
    tag = str(data.get("tag_name") or "")
    wheel = next((a.get("browser_download_url") for a in data.get("assets") or [] if str(a.get("name", "")).endswith(".whl")), None)
    return {"tag": tag, "version": tag.lstrip("v"), "url": data.get("html_url"), "published_at": data.get("published_at"), "wheel_url": wheel}


def version_status(get: Callable[[str], dict[str, Any]] | None = None) -> dict[str, Any]:
    status: dict[str, Any] = {"installed": __version__, "latest": None, "update_available": None, "install": {"sh": INSTALL_SH, "ps1": INSTALL_PS1}}
    try:
        latest = latest_release(get)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        status["error"] = f"no se pudo consultar GitHub Releases: {exc}"
        return status
    status["latest"] = latest
    if latest["version"]:
        status["update_available"] = parse_version(latest["version"]) > parse_version(__version__)
    return status


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] == "notes":
        print(release_notes(Path("CHANGELOG.md").read_text(encoding="utf-8"), argv[1]))
        return 0
    if len(argv) == 2 and argv[0] == "check":
        errors = check_release_ready(Path("."), argv[1])
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        return 1 if errors else 0
    print("uso: python -m devflow.release notes <version> | check <tag>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

"""StellarCode moved from stellarcodelabs.lat to stellarcodestudio.com: no request (and no token) goes to the old domain."""
from __future__ import annotations

import sys
from typing import Any
from urllib.parse import urlsplit, urlunsplit

OLD_DOMAIN = "stellarcodelabs.lat"
NEW_DOMAIN = "stellarcodestudio.com"
DEFAULT_MCP_URL = f"https://api.{NEW_DOMAIN}/mcp"
_warned: set[str] = set()


def modern_url(url: str | None) -> str | None:
    """Same URL on the new domain when it points at the old one; anything else is returned untouched."""
    if not isinstance(url, str):
        return url
    try:
        parts = urlsplit(url.strip() if "//" in url else f"https://{url.strip()}")
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return url
    if host != OLD_DOMAIN and not host.endswith(f".{OLD_DOMAIN}"):
        return url
    return urlunsplit(("https", host[: -len(OLD_DOMAIN)] + NEW_DOMAIN, parts.path, parts.query, parts.fragment))


def modern_config(data: dict[str, Any], source: str) -> dict[str, Any]:
    """Replace old-domain URLs of the `stellarcode` section in memory and warn once per file (stderr)."""
    section = data.get("stellarcode")
    if not isinstance(section, dict):
        return data
    changed = {k: modern_url(v) for k, v in section.items() if isinstance(v, str) and k.endswith("_url") and modern_url(v) != v}
    if not changed:
        return data
    if source not in _warned:
        _warned.add(source)
        print(f"AVISO: {source} usa el dominio viejo {OLD_DOMAIN}; DevFlow usa {NEW_DOMAIN}. Cámbialo en {', '.join(f'stellarcode.{k}' for k in changed)}.",
              file=sys.stderr)
    return {**data, "stellarcode": {**section, **changed}}

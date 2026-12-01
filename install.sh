#!/bin/sh
# DevFlow installer (Linux, macOS, Git Bash/WSL).
#   curl -fsSL https://raw.githubusercontent.com/mathiasmora2232/DevFlow/main/install.sh | sh
# Options (env): DEVFLOW_VERSION=0.5.2 (default: latest release) · DEVFLOW_INSTALL_MODE=pipx|venv
# Installs the wheel published in GitHub Releases after verifying its SHA-256. Never asks for credentials.
set -eu

REPO="mathiasmora2232/DevFlow"
VERSION="${DEVFLOW_VERSION:-latest}"
MODE="${DEVFLOW_INSTALL_MODE:-auto}"
HOME_DIR="${DEVFLOW_HOME:-$HOME/.devflow}"

say() { printf '%s\n' "devflow-install: $*"; }
die() { printf '%s\n' "devflow-install: ERROR: $*" >&2; exit 1; }

fetch() { # url dest
  if command -v curl >/dev/null 2>&1; then curl -fsSL -A "devflow-installer" "$1" -o "$2"
  elif command -v wget >/dev/null 2>&1; then wget -q -U "devflow-installer" "$1" -O "$2"
  else die "se necesita curl o wget"; fi
}

PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then PY="$c"; break; fi
done
[ -n "$PY" ] || die "DevFlow necesita Python 3.10 o superior (python3)."

TMP="$(mktemp -d 2>/dev/null || mktemp -d -t devflow)"
trap 'rm -rf "$TMP"' EXIT INT TERM

if [ "$VERSION" = "latest" ]; then API="https://api.github.com/repos/$REPO/releases/latest"
else API="https://api.github.com/repos/$REPO/releases/tags/v${VERSION#v}"; fi
API="${DEVFLOW_RELEASE_API:-$API}"  # override only for testing mirrors
fetch "$API" "$TMP/release.json" || die "no se pudo leer la release ($API)"

eval "$("$PY" - "$TMP/release.json" <<'PYEOF'
import json, shlex, sys
d = json.load(open(sys.argv[1]))
assets = {a["name"]: a["browser_download_url"] for a in d.get("assets", [])}
wheel = next((n for n in assets if n.endswith(".whl")), "")
print("TAG=" + shlex.quote(d.get("tag_name", "")))
print("WHEEL_NAME=" + shlex.quote(wheel))
print("WHEEL_URL=" + shlex.quote(assets.get(wheel, "")))
print("SUMS_URL=" + shlex.quote(assets.get("SHA256SUMS", "")))
PYEOF
)"
[ -n "$WHEEL_URL" ] || die "la release ${TAG:-?} no tiene wheel publicado"
say "instalando DevFlow $TAG"

fetch "$WHEEL_URL" "$TMP/$WHEEL_NAME"
if [ -n "$SUMS_URL" ]; then
  fetch "$SUMS_URL" "$TMP/SHA256SUMS"
  EXPECTED="$(grep " $WHEEL_NAME\$" "$TMP/SHA256SUMS" | awk '{print $1}')"
  [ -n "$EXPECTED" ] || die "SHA256SUMS no lista $WHEEL_NAME"
  ACTUAL="$("$PY" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$TMP/$WHEEL_NAME")"
  [ "$EXPECTED" = "$ACTUAL" ] || die "checksum incorrecto para $WHEEL_NAME"
  say "checksum SHA-256 verificado"
else
  die "la release no publica SHA256SUMS; no instalo un paquete sin verificar"
fi

if [ "$MODE" = "auto" ]; then
  if command -v pipx >/dev/null 2>&1; then MODE=pipx; else MODE=venv; fi
fi

if [ "$MODE" = "pipx" ]; then
  pipx install --force "$TMP/$WHEEL_NAME"
  BIN="devflow"
else
  VENV="$HOME_DIR/venv"
  "$PY" -m venv "$VENV" || die "no se pudo crear el entorno en $VENV (en Debian/Ubuntu: sudo apt install python3-venv)"
  if [ -x "$VENV/bin/python" ]; then VPY="$VENV/bin/python"; VBIN="$VENV/bin"; else VPY="$VENV/Scripts/python.exe"; VBIN="$VENV/Scripts"; fi
  "$VPY" -m pip install --quiet --upgrade pip
  "$VPY" -m pip install --quiet --force-reinstall "$TMP/$WHEEL_NAME"
  mkdir -p "$HOME/.local/bin"
  ln -sf "$VBIN/devflow" "$HOME/.local/bin/devflow" 2>/dev/null || cp "$VBIN/devflow"* "$HOME/.local/bin/" 2>/dev/null || true
  BIN="$HOME/.local/bin/devflow"
  case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) say "agrega ~/.local/bin a tu PATH: export PATH=\"\$HOME/.local/bin:\$PATH\"";; esac
fi

"$BIN" --version || true
say "listo. Siguiente: devflow stellar-login · devflow agentes add claude_code · devflow skills instalar"

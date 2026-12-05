#!/usr/bin/env bash
# macOS one-click launcher for WeChat 4.x AI Auto-Responder
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="$ROOT/.venv/bin/python3"

# Pick a Python 3.10+ interpreter (macOS system python3 is often 3.9, which lacks dataclass slots=True)
PY_BIN=""
for cand in python3.13 python3.12 python3.11 python3.10 /opt/homebrew/bin/python3 /usr/local/bin/python3 python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
      PY_BIN="$(command -v "$cand")"
      break
    fi
  fi
done

if [ -z "$PY_BIN" ]; then
  echo "[Error] Python 3.10+ is required (macOS built-in python3 is often 3.9). Install via: brew install python@3.12" >&2
  exit 1
fi

if [ ! -x "$VENV_PY" ]; then
  echo "[Init] Creating Python virtual environment with $PY_BIN..."
  "$PY_BIN" -m venv --system-site-packages "$ROOT/.venv"
  "$VENV_PY" -m pip install --upgrade pip
  "$VENV_PY" -m pip install -r "$ROOT/requirements.txt"
fi

if [ ! -f "$ROOT/config.yaml" ]; then
  cp "$ROOT/config.example.yaml" "$ROOT/config.yaml"
  # Configure macOS-friendly defaults on first launch
  "$VENV_PY" - "$ROOT/config.yaml" <<'PY'
import sys
from pathlib import Path
import yaml

cfg_path = Path(sys.argv[1])
data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
data.setdefault("sender", {})["process_names"] = ["WeChat", "Weixin"]
plugin_dir = Path.home() / ".gemini" / "config" / "plugins" / "wechat-readonly" / "server"
if not plugin_dir.is_dir():
    data.setdefault("listener", {})["mode"] = "uia"
cfg_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
PY
  echo "[Init] Created macOS-ready config.yaml from config.example.yaml"
fi

# Read configured host/port from config.yaml (fall back to 127.0.0.1:8765)
HOST_PORT="$("$VENV_PY" - "$ROOT/config.yaml" <<'PY'
import sys
from pathlib import Path
import yaml

host, port = "127.0.0.1", 8765
try:
    data = yaml.safe_load(Path(sys.argv[1]).read_text(encoding="utf-8")) or {}
    srv = data.get("server") or {}
    host = str(srv.get("host") or host).strip() or host
    port = int(srv.get("port") or port)
except Exception:
    pass
open_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
print(f"{open_host} {port}")
PY
)"
OPEN_HOST="${HOST_PORT%% *}"
PORT="${HOST_PORT##* }"
URL="http://${OPEN_HOST}:${PORT}"

echo "================================================================="
echo "  WeChat 4.x AI Auto-Responder (macOS)"
echo "  Console URL : $URL"
echo "  Reminder    : Grant Accessibility permission to your Terminal"
echo "                (System Settings -> Privacy & Security -> Accessibility)"
echo "================================================================="

if [ "${NO_BROWSER:-0}" != "1" ] && command -v open >/dev/null 2>&1; then
  (
    "$VENV_PY" - "$OPEN_HOST" "$PORT" <<'PY'
import socket, sys, time
host, port = sys.argv[1], int(sys.argv[2])
deadline = time.time() + 30.0
while time.time() < deadline:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            raise SystemExit(0)
    except OSError:
        time.sleep(0.35)
raise SystemExit(1)
PY
    if [ $? -eq 0 ]; then
      open "$URL"
    fi
  ) >/dev/null 2>&1 &
fi

cd "$ROOT"
exec "$VENV_PY" -m app.main

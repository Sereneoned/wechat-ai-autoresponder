#!/usr/bin/env bash
# macOS one-click launcher for WeChat 4.x AI Auto-Responder
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="$ROOT/.venv/bin/python3"
CFG_PATH="${WX_RESPONDER_CONFIG:-$ROOT/config.yaml}"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[Error] python3 not found. Please install Python 3.10+ (e.g. brew install python@3.12)." >&2
  exit 1
fi

if [ ! -x "$VENV_PY" ]; then
  echo "[Init] Creating Python virtual environment..."
  python3 -m venv --system-site-packages "$ROOT/.venv"
  "$VENV_PY" -m pip install --upgrade pip
  "$VENV_PY" -m pip install -r "$ROOT/requirements.txt"
fi

if [ ! -f "$CFG_PATH" ]; then
  mkdir -p "$(dirname "$CFG_PATH")"
  cp "$ROOT/config.example.yaml" "$CFG_PATH"
  "$VENV_PY" - "$CFG_PATH" <<'PY'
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
  echo "[Init] Created macOS-ready config at $CFG_PATH"
fi

# Resolve actual host & port from config.yaml (with optional HOST / PORT env overrides)
read -r RESOLVED_HOST RESOLVED_PORT <<EOF
$("$VENV_PY" - "$CFG_PATH" <<'PY'
import os, sys
from pathlib import Path
import yaml

cfg_path = Path(sys.argv[1])
data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
srv = data.get("server") or {}
host = os.environ.get("WX_RESPONDER_HOST") or os.environ.get("HOST") or str(srv.get("host") or "127.0.0.1")
port = os.environ.get("WX_RESPONDER_PORT") or os.environ.get("PORT") or str(srv.get("port") or 8765)
print(host, port)
PY
)
EOF

export WX_RESPONDER_CONFIG="$CFG_PATH"
export WX_RESPONDER_HOST="$RESOLVED_HOST"
export WX_RESPONDER_PORT="$RESOLVED_PORT"

# Preflight port bind check before launching app lifespan or opening browser
"$VENV_PY" - "$RESOLVED_HOST" "$RESOLVED_PORT" <<'PY'
import errno, socket, sys
host, port = sys.argv[1], int(sys.argv[2])
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    s.bind((host, port))
except OSError as exc:
    if exc.errno in (errno.EADDRINUSE, 48, 98, 10048):
        print(
            f"[Error] Port {host}:{port} is already in use.\n"
            f"        Tip: edit server.port in config.yaml, or start on another port:\n"
            f"        PORT=18766 ./start_mac.sh",
            file=sys.stderr,
        )
    else:
        print(f"[Error] Cannot bind {host}:{port}: {exc}", file=sys.stderr)
    sys.exit(1)
finally:
    s.close()
PY

URL="http://${RESOLVED_HOST}:${RESOLVED_PORT}"
echo "================================================================="
echo "  WeChat 4.x AI Auto-Responder (macOS)"
echo "  Config File : $CFG_PATH"
echo "  Console URL : $URL"
echo "  Reminder    : Grant Accessibility permission to your Terminal"
echo "                (System Settings -> Privacy & Security -> Accessibility)"
echo "================================================================="

# Open browser ONLY after this server's /api/status is actually ready
if [ "${NO_BROWSER:-0}" != "1" ] && command -v open >/dev/null 2>&1; then
  (
    for _ in $(seq 1 40); do
      if curl -fsS --max-time 1 "${URL}/api/status" >/dev/null 2>&1; then
        open "$URL" >/dev/null 2>&1 || true
        exit 0
      fi
      sleep 0.5
    done
  ) &
fi

cd "$ROOT"
exec "$VENV_PY" -m app.main

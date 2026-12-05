#!/usr/bin/env bash
# macOS one-click launcher for WeChat 4.x AI Auto-Responder
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="$ROOT/.venv/bin/python3"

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

URL="http://127.0.0.1:8765"
echo "================================================================="
echo "  WeChat 4.x AI Auto-Responder (macOS)"
echo "  Console URL : $URL"
echo "  Reminder    : Grant Accessibility permission to your Terminal"
echo "                (System Settings -> Privacy & Security -> Accessibility)"
echo "================================================================="

if [ "${NO_BROWSER:-0}" != "1" ] && command -v open >/dev/null 2>&1; then
  (sleep 2 && open "$URL") >/dev/null 2>&1 &
fi

cd "$ROOT"
exec "$VENV_PY" -m app.main

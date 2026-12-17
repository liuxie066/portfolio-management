#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOCTOR_JSON="$("$ROOT/pm" config doctor --require-secure-feishu --json)"
if [[ -n "$DOCTOR_JSON" ]]; then
  printf '%s\n' "$DOCTOR_JSON"
fi

PY_BIN="$ROOT/.venv/bin/python"
if [[ ! -x "$PY_BIN" ]]; then
  PY_BIN="python3"
fi
BACKEND="$("$PY_BIN" -c '
import json, sys
raw = sys.stdin.read().strip()
try:
    payload = json.loads(raw) if raw else {}
except ValueError:
    payload = {}
print(payload.get("storage_backend", "feishu") if isinstance(payload, dict) else "feishu")
' <<<"$DOCTOR_JSON")"
if [[ "$BACKEND" == "feishu" ]]; then
  "$ROOT/pm" events status --json
fi

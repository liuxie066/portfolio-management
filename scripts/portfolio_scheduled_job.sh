#!/usr/bin/env bash
set -uo pipefail

MODE="${1:-}"
PM_BIN="${PORTFOLIO_PM_BIN:-/usr/local/bin/pm}"

if [[ "$MODE" != "morning" && "$MODE" != "evening" && "$MODE" != "morning-resume" && "$MODE" != "sqlite-backup" ]]; then
  echo "usage: $0 morning|evening|morning-resume|sqlite-backup" >&2
  exit 2
fi
if [[ ! -x "$PM_BIN" ]]; then
  echo "pm launcher is not executable: $PM_BIN" >&2
  exit 1
fi

if [[ "$MODE" == "sqlite-backup" ]]; then
  QUIESCE_MODE="${PM_BACKUP_QUIESCE_MODE-online}"
  if [[ "$QUIESCE_MODE" != "online" && "$QUIESCE_MODE" != "maintenance" ]]; then
    echo "unsupported PM_BACKUP_QUIESCE_MODE: $QUIESCE_MODE (expected online or maintenance)" >&2
    exit 2
  fi
  TIMEOUT="${PM_BACKUP_TIMEOUT-30}"
  if [[ -z "$TIMEOUT" ]]; then
    echo "invalid PM_BACKUP_TIMEOUT: must be a finite non-negative number" >&2
    exit 2
  fi
  BACKUP_ROOT="${PM_BACKUP_DIR:-${PM_DATA_DIR:-${HOME}/.portfolio-management/.data}/backups}"
  STAMP="$(date -u +%Y%m%dT%H%M%SZ)-$$"
  OUT_DIR="${BACKUP_ROOT}/consistent-recovery-${STAMP}"
  exec "$PM_BIN" storage backup \
    --mode consistent-recovery \
    --out "$OUT_DIR" \
    --quiesce-mode "$QUIESCE_MODE" \
    --timeout "$TIMEOUT" \
    --json
fi

if [[ "$MODE" == "morning-resume" ]]; then
  exec "$PM_BIN" daily-job --accounts lx,hb,sy --write --confirm --json --no-service
fi

sync_failed=0
"$PM_BIN" futu sync --account lx --write --confirm --json --no-service || sync_failed=1

"$PM_BIN" futu sync --account sy --write --confirm --json --no-service || sync_failed=1

if [[ "$sync_failed" -ne 0 ]]; then
  echo "Futu holdings sync failed; NAV job was not started" >&2
  exit 1
fi

if [[ "$MODE" == "morning" ]]; then
  exec "$PM_BIN" daily-job --accounts lx,hb,sy --write --confirm --json --no-service
fi

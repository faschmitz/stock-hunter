#!/usr/bin/env bash
# Daily scan + publish. Safe to run more than once a day: the scan upserts and the
# publisher refuses to repeat a post for a scan date it has already published.
#
# cron (inside WSL, only fires while the distro is running):
#   30 19 * * 1-5 /mnt/c/Projects/stock-hunter/scripts/run_daily.sh
#
# Windows Task Scheduler (more reliable - starts WSL if needed):
#   wsl.exe -d <distro> -e /mnt/c/Projects/stock-hunter/scripts/run_daily.sh
#
# Set STOCK_HUNTER_POST_LIVE=1 to actually post to X. Anything else stays a dry run.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"
cd "$PROJECT_DIR"

DATA_DIR="${STOCK_HUNTER_DATA_DIR:-$HOME/.local/share/stock-hunter}"
LOG_DIR="$DATA_DIR/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/run_daily.log"

log() { printf '%s %s\n' "$(date -Iseconds)" "$*" | tee -a "$LOG_FILE"; }

if ! command -v uv >/dev/null 2>&1; then
    log "ERROR: uv not found on PATH. Install it: curl -LsSf https://astral.sh/uv/install.sh | sh"
    exit 1
fi

log "=== scan starting ==="
if uv run stock-hunter scan >>"$LOG_FILE" 2>&1; then
    log "scan OK"
else
    status=$?
    log "ERROR: scan failed with status $status - skipping the post"
    exit "$status"
fi

if [[ "${STOCK_HUNTER_POST_LIVE:-0}" == "1" ]]; then
    log "posting to X (live)"
    POST_FLAG="--live"
else
    log "posting to X (dry run; set STOCK_HUNTER_POST_LIVE=1 to go live)"
    POST_FLAG="--dry-run"
fi

if uv run stock-hunter post "$POST_FLAG" >>"$LOG_FILE" 2>&1; then
    log "post step OK"
else
    log "WARNING: post step failed - the scan is still saved"
fi

log "=== done ==="

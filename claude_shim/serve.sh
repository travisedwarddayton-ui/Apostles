#!/usr/bin/env bash
# Launch the Claude Code subscription shim on the host (background, logged).
# Mirrors the local-LLM serve.sh pattern: no systemd, just nohup + a logfile.
set -euo pipefail
cd "$(dirname "$0")"

export CLAUDE_SHIM_HOST="${CLAUDE_SHIM_HOST:-0.0.0.0}"
export CLAUDE_SHIM_PORT="${CLAUDE_SHIM_PORT:-8099}"
export CLAUDE_MODEL="${CLAUDE_MODEL:-haiku}"
# Global model override — forces this model for EVERY call regardless of what
# the app requests. Opus 4.8 is the strongest tier entitled on this Claude Code
# subscription (Fable 5 is NOT — the CLI silently downgrades it to Opus 4.8).
# Set to '' to disable the force and honour per-call model requests.
export CLAUDE_FORCE_MODEL="${CLAUDE_FORCE_MODEL-claude-opus-4-8}"

LOG="${CLAUDE_SHIM_LOG:-$PWD/shim.log}"

if ss -ltn 2>/dev/null | grep -q ":${CLAUDE_SHIM_PORT}\b"; then
  echo "port ${CLAUDE_SHIM_PORT} already in use — is the shim already running?" >&2
  exit 1
fi

echo "starting claude_shim on ${CLAUDE_SHIM_HOST}:${CLAUDE_SHIM_PORT} (model=${CLAUDE_FORCE_MODEL:-$CLAUDE_MODEL}${CLAUDE_FORCE_MODEL:+ [FORCED]}) → ${LOG}"
nohup python3 server.py >>"$LOG" 2>&1 &
echo "pid $! — tail -f ${LOG}"

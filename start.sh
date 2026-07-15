#!/bin/bash
# ═══════════════════════════════════════════════════════════════════════════
# OutboundAI production startup
# Launches uvicorn (port 8000) + LiveKit agent worker (port 8081 internal).
# Works on macOS bash 3.2 and Linux bash 4+.
# ═══════════════════════════════════════════════════════════════════════════
set -e
cd "$(dirname "$0")"

# ── Load .env safely — handles values with special chars like *, #, spaces ──
if [ -f ".env" ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

# ── Kill any orphan processes still holding our ports ────────────────────────
kill_port() {
  local port=$1
  local pids
  pids=$(lsof -ti tcp:"$port" 2>/dev/null || true)
  if [ -n "$pids" ]; then
    echo "🔪 Freeing port $port (killing PIDs: $pids)"
    # shellcheck disable=SC2086
    kill -9 $pids 2>/dev/null || true
    sleep 0.5
  fi
}

kill_port 8000
kill_port 8081

echo "🚀 Starting OutboundAI..."
echo "   LiveKit:  ${LIVEKIT_URL:-<unset>}"
echo "   Gemini:   ${GEMINI_MODEL:-gemini-3.1-flash-live-preview}"
echo "   Supabase: ${SUPABASE_URL:-<unset>}"
echo "   Trunk:    ${OUTBOUND_TRUNK_ID:-<unset>}"
echo ""

# ── Cleanup on any exit (Ctrl+C, crash, normal shutdown) ─────────────────────
SERVER_PID=""
cleanup() {
  local exit_code=$?
  echo ""
  echo "🛑 Shutting down..."
  if [ -n "$SERVER_PID" ]; then
    kill "$SERVER_PID" 2>/dev/null || true
    sleep 0.3
    kill -9 "$SERVER_PID" 2>/dev/null || true
  fi
  # Best-effort cleanup of anything still on our ports.
  kill_port 8000
  kill_port 8081
  exit $exit_code
}
trap cleanup INT TERM EXIT

# ── Start FastAPI in background ─────────────────────────────────────────────
echo "🌐 FastAPI on port 8000…"
uvicorn server:app --host 0.0.0.0 --port 8000 &
SERVER_PID=$!

sleep 2

# ── Start LiveKit agent in foreground ───────────────────────────────────────
# When agent exits (Ctrl+C or crash), the EXIT trap fires and kills uvicorn.
echo "🤖 LiveKit agent worker (agent_name=outbound-caller, health port 8081)…"
python agent.py start

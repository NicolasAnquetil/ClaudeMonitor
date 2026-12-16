#!/usr/bin/env bash
# Start Claude Code with full OpenTelemetry recording to local files.
# Starts the local OTLP receiver (port 4318) if it is not already running,
# then runs `claude` from the current directory with the telemetry variables.
# Extra arguments are passed to claude.
# Output: <this dir>/data/{logs,metrics,traces}.ndjson, and at exit one zip
# per session in <this dir>/archives/ (archive-session.sh)
# (override with CLAUDE_TELEMETRY_DATA and CLAUDE_TELEMETRY_PORT, e.g. for tests)
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
DATA="${CLAUDE_TELEMETRY_DATA:-$DIR/data}"
PORT="${CLAUDE_TELEMETRY_PORT:-4318}"
mkdir -p "$DATA"

if ! ss -ltn | grep -qE ":$PORT\b"; then
  nohup python3 -I "$DIR/otlp-receiver.py" "$DATA" "$PORT" >"$DATA/receiver.log" 2>&1 &
  sleep 1
  ss -ltn | grep -qE ":$PORT\b" || { echo "OTLP receiver failed to start, see $DATA/receiver.log"; exit 1; }
  echo "OTLP receiver started on :$PORT -> $DATA"
fi

export CLAUDE_CODE_ENABLE_TELEMETRY=1
export OTEL_LOGS_EXPORTER=otlp
export OTEL_METRICS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_PROTOCOL=http/json
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:$PORT
export OTEL_LOGS_EXPORT_INTERVAL=1000
export OTEL_METRIC_EXPORT_INTERVAL=10000
# Content: prompts, responses, tool parameters
export OTEL_LOG_USER_PROMPTS=1
export OTEL_LOG_ASSISTANT_RESPONSES=1
export OTEL_LOG_TOOL_DETAILS=1
# Traces (beta): spans per interaction / API call / tool
export CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1
export OTEL_TRACES_EXPORTER=otlp
export OTEL_TRACES_EXPORT_INTERVAL=1000
export OTEL_METRICS_INCLUDE_VERSION=true

# When claude exits, stop the receiver unless another recorded session still
# uses it. The receiver flushes each request to disk as it arrives, so nothing
# is lost; the short wait lets claude's last export land first.
USERS="$DATA/.sessions"
mkdir -p "$USERS"
touch "$USERS/$$"
stop_receiver() {
  rm -f "$USERS/$$"
  local f others=0
  for f in "$USERS"/*; do
    [ -e "$f" ] || continue
    if kill -0 "$(basename "$f")" 2>/dev/null; then others=1; else rm -f "$f"; fi
  done
  if [ "$others" = 0 ]; then
    pkill -f "otlp-receiver\.py $DATA" && echo "OTLP receiver stopped."
  else
    echo "OTLP receiver left running: another recorded session uses it."
  fi
}
# Also archive the session(s) of this run: archives/<session-id>.zip (see
# archive-session.sh); the file $USERS/$$, created at start, dates the run.
DEBUG_LOG="$DATA/claude-debug-$(date +%Y%m%d-%H%M%S).log"
on_exit() {
  sleep 2   # let claude's last export land
  "$DIR/archive-session.sh" --debug-log "$DEBUG_LOG" --since "$USERS/$$" \
    || echo "Archiving failed; run archive-session.sh <session-id> by hand."
  stop_receiver
}
trap on_exit EXIT
# Transcripts of this run live in claude's project folder for the current
# directory (path with / and . turned into -); archive-session.sh reads it.
export CLAUDE_TELEMETRY_PROJECTS="${CLAUDE_TELEMETRY_PROJECTS:-$HOME/.claude/projects/$(pwd | sed 's#[/.]#-#g')}"

claude --debug-file "$DEBUG_LOG" "$@"

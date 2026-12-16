#!/usr/bin/env bash
# Merge the OpenTelemetry data of recorded Claude Code sessions with their
# session transcripts, and export the result as CSV files.
#
# Usage: merge-telemetry.sh [--session <id>] [--out <dir>] [--live]
#   --session <id>  export only this session (repeatable; default: all sessions
#                   found in the telemetry data)
#   --out <dir>     output directory (default: data/export-<timestamp>/)
#   Also: --data <dir> (telemetry data, default: data/ next to this script)
#         --projects <dir> (transcripts, default:
#         the session's folder under ~/.claude/projects)
#
# Sources:
#   - data/{logs,traces}.ndjson written by otlp-receiver.py (see claude-telemetry.sh)
#   - transcripts <projects>/<session-id>.jsonl and
#     <projects>/<session-id>/subagents/*.jsonl
#   Joined exactly on request_id (model calls), tool_use_id (tool calls) and
#   prompt.id (prompts).
#
# Output files:
#   api_calls.csv   one row per model call:
#                   - exact tokens: input, output, cache read, cache write,
#                     plus thinking tokens;
#                   - cost, latency, model and effort;
#                   - what the call produced (e.g. tool_use:Bash+tool_use:Read),
#                     and whether it came from a subagent.
#   tool_calls.csv  one row per tool call:
#                   - tool name and a short summary of what it did (the Bash
#                     command, the file path, the Pharo code);
#                   - duration, success, input and result sizes;
#                   - which model call issued it.
#   prompts.csv     one row per prompt the user typed: wall time, number of
#                   model and tool calls, token and cost totals, subagent share.
#   timeline.csv    everything in order of start time. Telemetry stamps each
#                   event when it ends, so start = end timestamp - duration_ms.
#   spans.csv       the timing spans; they split a tool's time into waiting for
#                   the user's permission (tool.blocked_on_user) and actually
#                   running (tool.execution).
#   agents.csv      one row per subagent: type, model, who called it, start/end,
#                   tokens, cost, tools used, its instructions and final report.
#   agents.md       the same as a readable report: a table per session, then
#                   each agent with its instructions and report in full.
#   summary.txt     totals per session (also printed).
#
# A session with a transcript but no telemetry (not started with
# claude-telemetry.sh) can still be passed with --session: you get its agents,
# without cost or durations.
#
# Archives: when every --session given has a zip in archives/ (written by
# archive-session.sh at the end of a recorded session) and neither --data nor
# --projects is given, the data is read from those zips (unzipped in a
# temporary directory) instead of data/ and the live transcripts.
# --live forces the live data.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
ARCHIVES="${CLAUDE_TELEMETRY_ARCHIVES:-$DIR/archives}"

ARGS=() SESSIONS=() explicit=0 live=0 out=0
while [ $# -gt 0 ]; do
  case "$1" in
    --live) live=1; shift ;;
    --session) SESSIONS+=("$2"); ARGS+=("$1" "$2"); shift 2 ;;
    --out) out=1; ARGS+=("$1" "$2"); shift 2 ;;
    --data|--projects) explicit=1; ARGS+=("$1" "$2"); shift 2 ;;
    *) ARGS+=("$1"); shift ;;
  esac
done

use_archives=0
if [ "$live" = 0 ] && [ "$explicit" = 0 ] && [ ${#SESSIONS[@]} -gt 0 ]; then
  use_archives=1
  for id in "${SESSIONS[@]}"; do [ -f "$ARCHIVES/$id.zip" ] || use_archives=0; done
fi

if [ "$use_archives" = 1 ]; then
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' EXIT
  mkdir -p "$tmp/data" "$tmp/projects"
  for id in "${SESSIONS[@]}"; do
    unzip -q "$ARCHIVES/$id.zip" -d "$tmp/$id"
    for f in "$tmp/$id"/data/*.ndjson; do cat "$f" >> "$tmp/data/$(basename "$f")"; done
    cp -r "$tmp/$id"/projects/. "$tmp/projects/"
  done
  # default output next to the live data, not in the temporary directory
  [ "$out" = 1 ] || ARGS+=(--out "$DIR/data/export-$(date +%Y%m%d-%H%M%S)")
  echo "Reading archives: ${SESSIONS[*]}"
  python3 -I "$DIR/merge-telemetry.py" --data "$tmp/data" --projects "$tmp/projects" "${ARGS[@]}"
else
  exec python3 -I "$DIR/merge-telemetry.py" "${ARGS[@]}"
fi

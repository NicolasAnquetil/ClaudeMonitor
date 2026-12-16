#!/usr/bin/env bash
# Archive recorded Claude Code sessions, one zip per session:
#   archives/<session-id>.zip
#     data/{logs,metrics,traces}.ndjson   lines of the telemetry mentioning the session
#     data/claude-debug-*.log             debug log(s) given with --debug-log
#     projects/<session-id>.jsonl         transcript
#     projects/<session-id>/              subagent transcripts (if any)
# merge-telemetry.sh reads these archives back (--session <id>).
#
# Usage: archive-session.sh [--debug-log FILE] <session-id>...
#        archive-session.sh [--debug-log FILE] --since FILE
#   --since FILE  archive every session whose transcript changed after FILE
#                 (used by claude-telemetry.sh at the end of a session)
# An existing archive of a session is replaced (a resumed session grows).
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
DATA="${CLAUDE_TELEMETRY_DATA:-$DIR/data}"
PROJECTS="${CLAUDE_TELEMETRY_PROJECTS:-$HOME/.claude/projects/$(pwd | sed 's#[/.]#-#g')}"
ARCHIVES="${CLAUDE_TELEMETRY_ARCHIVES:-$DIR/archives}"

DEBUG_LOGS=()
SESSIONS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --debug-log) DEBUG_LOGS+=("$2"); shift 2 ;;
    --since)
      while IFS= read -r f; do SESSIONS+=("$(basename "$f" .jsonl)"); done \
        < <(find "$PROJECTS" -maxdepth 1 -name '*.jsonl' -newer "$2")
      shift 2 ;;
    *) SESSIONS+=("$1"); shift ;;
  esac
done
[ ${#SESSIONS[@]} -gt 0 ] || { echo "No session to archive."; exit 0; }
mkdir -p "$ARCHIVES"

for id in "${SESSIONS[@]}"; do
  tmp="$(mktemp -d)"
  mkdir -p "$tmp/data" "$tmp/projects"
  for f in logs metrics traces; do
    [ -f "$DATA/$f.ndjson" ] && { grep -F "$id" "$DATA/$f.ndjson" > "$tmp/data/$f.ndjson" || true; }
  done
  for f in "${DEBUG_LOGS[@]}"; do [ -f "$f" ] && cp "$f" "$tmp/data/"; done
  [ -f "$PROJECTS/$id.jsonl" ] && cp "$PROJECTS/$id.jsonl" "$tmp/projects/"
  [ -d "$PROJECTS/$id" ] && cp -r "$PROJECTS/$id" "$tmp/projects/"
  rm -f "$ARCHIVES/$id.zip"
  (cd "$tmp" && zip -qr "$ARCHIVES/$id.zip" data projects)
  rm -rf "$tmp"
  echo "Archived session $id -> $ARCHIVES/$id.zip ($(du -h "$ARCHIVES/$id.zip" | cut -f1))"
done

# Telemetry of Claude Code sessions

Records the time, tokens and cost of Claude Code sessions (OpenTelemetry), and
exports them as CSV files joined with the session transcripts.

## Record a session

    telemetry/claude-telemetry.sh [claude arguments]

- Starts the local OTLP receiver (`otlp-receiver.py`, port 4318) if needed, then
  `claude` from the current directory.
- The data goes to `data/{logs,metrics,traces}.ndjson` (all sessions) and
  `data/claude-debug-<date>.log`.
- At exit, each session of the run is archived in `archives/<session-id>.zip`
  (`archive-session.sh`), and the receiver stops unless another recorded
  session still uses it.

## Archive by hand

    telemetry/archive-session.sh <session-id>...

For a session not archived automatically (e.g. one started before this script
existed). The zip holds:

- `data/`: the lines of the `.ndjson` files mentioning the session, and the debug log;
- `projects/`: the transcript `<session-id>.jsonl` and its subagents.

## Export

    telemetry/merge-telemetry.sh --session <session-id> [--out DIR] [--live]

- Reads `archives/<session-id>.zip` when every session asked for has one,
  otherwise (or with `--live`) the live data and transcripts.
- Without `--session`: every session of the live data.
- Output (default `data/export-<date>/`):
  - `api_calls.csv`: one row per model call (tokens, cost, latency, model).
  - `tool_calls.csv`: one row per tool call (summary, duration, success).
  - `prompts.csv`: one row per user prompt (time, calls, tokens, cost).
  - `timeline.csv`: all events in time order.
  - `spans.csv`: tool time split into waiting for permission and running.
  - `agents.csv` and `agents.md`: one entry per subagent (instructions, report, cost).
  - `summary.txt`: totals per session.

## Browse the sessions

    telemetry/session-viewer.py [--port 8765] [--open]

A local web page (http://127.0.0.1:8765/, read-only):
- left, every recorded session (live data or archive): date, duration, transcript
  size, prompts, tool calls, cost, title and first prompt; filter and sort;
- right, the session: each prompt with its cost and tokens, then the assistant's
  text and tool calls (click one for its input and result). Links `#<id>/<n>`
  open prompt n directly.

## Recovering

Copying `archives/` is enough: each zip holds everything the export needs for its session.

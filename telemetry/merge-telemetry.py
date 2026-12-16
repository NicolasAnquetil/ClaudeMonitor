#!/usr/bin/env python3
"""Merge Claude Code OpenTelemetry data with session transcripts into CSV files.

Sources
  - <data>/logs.ndjson, <data>/traces.ndjson written by otlp-receiver.py
  - transcripts <projects>/<session-id>.jsonl and <projects>/<session-id>/subagents/*.jsonl

Join keys: api_request.request_id = transcript assistant.requestId,
           tool_result.tool_use_id = transcript tool_use block id,
           prompt.id = transcript user.promptId.

Output (in --out, default <data>/export-<timestamp>/):
  (start = end timestamp - duration_ms; timestamp is when the event ended)
  api_calls.csv   one row per model call: exact tokens, cost, latency, what it produced
  tool_calls.csv  one row per tool call: duration, success, sizes, what it did
  prompts.csv     one row per user prompt: wall time and totals of its calls
  timeline.csv    every prompt, model call, tool call, subagent and error, in time order
  spans.csv       trace spans (beta): name, ids, start, end, duration
  agents.csv      one row per subagent: type, model, caller, times, tokens, cost, tools,
                  the instructions it received and its final report
  agents.md       the same, readable: a table per session, then each agent in full
  summary.txt     totals per session

A --session with a transcript but no telemetry is still exported (agents from the
transcripts; no cost or durations).

Usage: merge-telemetry.py [--data DIR] [--projects DIR] [--session ID ...] [--out DIR]
"""
import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLAUDE_PROJECTS = Path.home() / ".claude/projects"


def projects_of(session_id):
    """Claude's project folder holding the session's transcript: Claude keeps one
    folder per directory it was started from, so every one of them is searched.
    Falls back on CLAUDE_PROJECTS itself, where the transcript does not exist."""
    found = sorted(CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl"))
    return found[0].parent if found else CLAUDE_PROJECTS
SUMMARY_LEN = 300


# ---------------------------------------------------------------- telemetry

def otlp_value(v):
    if "stringValue" in v:
        return v["stringValue"]
    if "intValue" in v:
        return int(v["intValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "boolValue" in v:
        return v["boolValue"]
    if "arrayValue" in v:
        return [otlp_value(x) for x in v["arrayValue"].get("values", [])]
    if "kvlistValue" in v:
        return otlp_attrs(v["kvlistValue"].get("values", []))
    return None


def otlp_attrs(kvs):
    return {kv["key"]: otlp_value(kv.get("value", {})) for kv in kvs or []}


def ns_to_iso(ns):
    return datetime.fromtimestamp(int(ns) / 1e9, timezone.utc).isoformat()


def read_ndjson(path):
    if not path.exists():
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                yield json.loads(line)["body"]


def read_events(data):
    events = []
    for body in read_ndjson(data / "logs.ndjson"):
        for rl in body.get("resourceLogs", []):
            res = otlp_attrs(rl.get("resource", {}).get("attributes"))
            for sl in rl.get("scopeLogs", []):
                for rec in sl.get("logRecords", []):
                    a = dict(res)
                    a.update(otlp_attrs(rec.get("attributes")))
                    name = a.get("event.name") or (rec.get("body") or {}).get("stringValue", "")
                    a["_name"] = name.removeprefix("claude_code.")
                    a["_ts"] = a.get("event.timestamp") or ns_to_iso(rec.get("timeUnixNano", 0))
                    events.append(a)
    events.sort(key=lambda e: (e["_ts"], e.get("event.sequence", 0)))
    return events


def read_spans(data):
    spans = []
    for body in read_ndjson(data / "traces.ndjson"):
        for rs in body.get("resourceSpans", []):
            res = otlp_attrs(rs.get("resource", {}).get("attributes"))
            for ss in rs.get("scopeSpans", []):
                for s in ss.get("spans", []):
                    a = dict(res)
                    a.update(otlp_attrs(s.get("attributes")))
                    start, end = int(s["startTimeUnixNano"]), int(s["endTimeUnixNano"])
                    spans.append({
                        "start": ns_to_iso(start), "end": ns_to_iso(end),
                        "duration_ms": round((end - start) / 1e6, 1),
                        "name": s["name"], "trace_id": s.get("traceId"),
                        "span_id": s.get("spanId"), "parent_span_id": s.get("parentSpanId", ""),
                        "session_id": a.get("session.id", ""),
                        "attributes": json.dumps({k: v for k, v in a.items()
                                                  if k not in res}, default=str),
                    })
    spans.sort(key=lambda s: s["start"])
    return spans


# --------------------------------------------------------------- transcripts

def text_of(content):
    if isinstance(content, str):
        return content
    parts = []
    for c in content or []:
        if isinstance(c, dict) and c.get("type") == "text":
            parts.append(c.get("text", ""))
    return "\n".join(parts)


def size_of(content):
    if isinstance(content, str):
        return len(content)
    return len(json.dumps(content, ensure_ascii=False))


def tool_summary(name, inp):
    if not isinstance(inp, dict):
        return str(inp)[:SUMMARY_LEN]
    for key in ("description", "command", "code", "file_path", "pattern", "query",
                "prompt", "url", "skill", "className", "selector"):
        if key in inp and inp[key]:
            s = f"{key}: {inp[key]}"
            if key == "description" and "command" in inp:
                s += f" | {inp['command']}"
            return " ".join(s.split())[:SUMMARY_LEN]
    return " ".join(json.dumps(inp, ensure_ascii=False).split())[:SUMMARY_LEN]


class Transcripts:
    def __init__(self):
        self.calls = {}        # requestId -> dict
        self.tool_uses = {}    # tool_use_id -> dict
        self.tool_results = {}  # tool_use_id -> dict
        self.prompts = {}      # promptId -> dict
        self.agents = {}       # agent id -> what the agent's own transcript says
        self.spawns = {}       # tool_use_id of an Agent call -> its input, caller and result
        self.files = []

    def load(self, projects, session_id):
        main = projects / f"{session_id}.jsonl"
        files = [main] if main.exists() else []
        files += sorted((projects / session_id / "subagents").glob("*.jsonl"))
        for f in files:
            self.files.append(f)
            agent = "" if f == main else f.stem
            if agent:
                meta_file = f.with_suffix(".meta.json")
                try:
                    meta = json.loads(meta_file.read_text()) if meta_file.exists() else {}
                except ValueError:
                    meta = {}
                self.agents[agent_key(agent)] = {
                    "session_id": session_id, "meta": meta, "first_ts": "", "last_ts": "",
                    "requests": {}, "tools": defaultdict(int), "tool_errors": 0,
                    "first_prompt": "", "last_text": ""}
            with open(f) as fh:
                for line in fh:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    self.entry(e, agent)

    def entry(self, e, agent):
        msg = e.get("message")
        if not isinstance(msg, dict):
            return
        ag = self.agents.get(agent_key(agent)) if agent else None
        if ag is not None:
            self.track_agent(ag, e, msg)
        if e.get("type") == "assistant" and e.get("requestId"):
            c = self.calls.setdefault(e["requestId"], {
                "first_ts": e.get("timestamp"), "blocks": [], "thinking_tokens": 0,
                "text_chars": 0, "stop_reason": "", "message_id": msg.get("id", ""),
                "transcript_usage": {}, "agent_file": agent})
            usage = msg.get("usage") or {}
            if usage:
                c["transcript_usage"] = usage
                c["thinking_tokens"] = (usage.get("output_tokens_details") or {}).get("thinking_tokens", 0) or 0
            c["stop_reason"] = msg.get("stop_reason") or c["stop_reason"]
            for b in msg.get("content") or []:
                if not isinstance(b, dict):
                    continue
                t = b.get("type")
                if t == "tool_use":
                    c["blocks"].append(f"tool_use:{b.get('name')}")
                    self.tool_uses[b["id"]] = {"request_id": e["requestId"], "name": b.get("name"),
                                               "summary": tool_summary(b.get("name"), b.get("input")),
                                               "ts": e.get("timestamp")}
                    if b.get("name") in AGENT_TOOLS:
                        self.spawns[b["id"]] = {"input": b.get("input") or {}, "ts": e.get("timestamp"),
                                                "caller": agent_key(agent) if agent else "main",
                                                "result": ""}
                elif t in ("text", "thinking", "redacted_thinking"):
                    if t == "text":
                        c["text_chars"] += len(b.get("text", ""))
                    if not c["blocks"] or c["blocks"][-1] != t:
                        c["blocks"].append(t)
        elif e.get("type") == "user":
            content = msg.get("content")
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        self.tool_results[b.get("tool_use_id")] = {
                            "ts": e.get("timestamp"), "chars": size_of(b.get("content")),
                            "is_error": bool(b.get("is_error"))}
                        spawn = self.spawns.get(b.get("tool_use_id"))
                        if spawn is not None:
                            spawn["result"] = text_of(b.get("content")).strip()
            pid = e.get("promptId")
            text = text_of(content).strip()
            if pid and text and pid not in self.prompts and not e.get("isSidechain"):
                self.prompts[pid] = {"ts": e.get("timestamp"), "text": text}

    @staticmethod
    def track_agent(ag, e, msg):
        """Per-agent totals from the agent's own transcript."""
        ts = e.get("timestamp")
        if ts:
            ag["first_ts"] = min(ag["first_ts"] or ts, ts)
            ag["last_ts"] = max(ag["last_ts"], ts)
        content = msg.get("content")
        if e.get("type") == "assistant":
            if e.get("requestId") and msg.get("usage"):
                ag["requests"][e["requestId"]] = msg["usage"]  # one usage per call, repeated per block
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    ag["tools"][b.get("name")] += 1
                    if b.get("name") in HANDBACK_TOOLS:  # the agent's report, sent as a tool call
                        ag["handback"] = ((b.get("input") or {}).get("message") or "").strip()
                elif b.get("type") == "text" and b.get("text", "").strip():
                    ag["last_text"] = b["text"].strip()
        elif e.get("type") == "user":
            if isinstance(content, list):
                ag["tool_errors"] += sum(1 for b in content if isinstance(b, dict)
                                         and b.get("type") == "tool_result" and b.get("is_error"))
            text = text_of(content).strip()
            if text and not ag["first_prompt"] and not e.get("isMeta"):
                ag["first_prompt"] = text


AGENT_TOOLS = ("Agent", "Task")
HANDBACK_TOOLS = ("SubagentHandback",)


def agent_key(name):
    """Transcript files are agent-<id>.jsonl; telemetry may give <id> or agent-<id>."""
    return (name or "").removeprefix("agent-")


def seconds_between(a, b):
    try:
        return round((datetime.fromisoformat(b.replace("Z", "+00:00"))
                      - datetime.fromisoformat(a.replace("Z", "+00:00"))).total_seconds(), 1)
    except (TypeError, ValueError, AttributeError):
        return ""


def agent_rows(tr, api_rows, tool_rows):
    """One row per subagent: who it was, what it was asked, what it reported, what it cost."""
    tel_api, tel_tools = defaultdict(list), defaultdict(list)
    for r in api_rows:
        if r.get("agent_id"):
            tel_api[agent_key(r["agent_id"])].append(r)
    for r in tool_rows:
        if r.get("agent_id"):
            tel_tools[agent_key(r["agent_id"])].append(r)
    rows = []
    for aid, ag in tr.agents.items():
        meta = ag["meta"]
        spawn = tr.spawns.get(meta.get("toolUseId"), {})
        inp = spawn.get("input", {})
        usage = ag["requests"].values()
        tok = {k: sum(int(num(u.get(src))) for u in usage) for k, src in (
            ("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"),
            ("cache_read_tokens", "cache_read_input_tokens"),
            ("cache_write_tokens", "cache_creation_input_tokens"))}
        api, tools = tel_api.get(aid, []), tel_tools.get(aid, [])
        rows.append(dict(
            session_id=ag["session_id"], agent_id=aid,
            agent_type=meta.get("agentType") or inp.get("subagent_type", ""),
            model=meta.get("model", "") or (api[0]["model"] if api else ""),
            description=meta.get("description") or inp.get("description", ""),
            called_by=spawn.get("caller", ""), spawn_depth=meta.get("spawnDepth", ""),
            run_mode=meta.get("requestShape", ""), finished=meta.get("finished", ""),
            start=ag["first_ts"], end=ag["last_ts"],
            duration_s=seconds_between(ag["first_ts"], ag["last_ts"]),
            model_calls=len(ag["requests"]), **tok,
            total_tokens=sum(tok.values()),
            cost_usd=round(sum(num(r.get("cost_usd")) for r in api), 6) if api else "",
            api_seconds=round(sum(num(r.get("duration_ms")) for r in api) / 1000, 1) if api else "",
            tool_seconds=round(sum(num(r.get("duration_ms")) for r in tools) / 1000, 1) if tools else "",
            tool_calls=sum(ag["tools"].values()),
            tools=" ".join(f"{n}:{c}" for n, c in sorted(ag["tools"].items(), key=lambda x: -x[1])),
            tool_errors=ag["tool_errors"],
            instructions=inp.get("prompt") or ag["first_prompt"],
            # handback > last text > Agent result: the Agent result may only point to the handback
            report=ag.get("handback") or ag["last_text"] or spawn.get("result", "")))
    rows.sort(key=lambda r: (r["session_id"], r["start"]))
    return rows


AGENT_FIELDS = [
    "session_id", "agent_id", "agent_type", "model", "description", "called_by", "spawn_depth",
    "run_mode", "finished", "start", "end", "duration_s", "model_calls", "input_tokens",
    "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens", "cost_usd",
    "api_seconds", "tool_seconds", "tool_calls", "tools", "tool_errors", "instructions", "report"]


def quoted(text):
    return "\n".join("> " + line if line.strip() else ">" for line in (text or "(none)").splitlines())


def write_agents_md(path, rows):
    out = ["# Agents", ""]
    if not rows:
        out.append("No subagent ran in these sessions.")
    for session in dict.fromkeys(r["session_id"] for r in rows):
        srows = [r for r in rows if r["session_id"] == session]
        out += [f"## Session {session}", "",
                "| # | Type | Description | Model | Start | Duration | Tokens | Cost | Tools |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        for i, r in enumerate(srows, 1):
            cost = f"${r['cost_usd']:.4f}" if r["cost_usd"] != "" else "—"
            out.append(f"| {i} | {r['agent_type']} | {r['description'].replace('|', '/')} | {r['model']} "
                       f"| {r['start'][:19].replace('T', ' ')} | {r['duration_s']}s | {r['total_tokens']:,} "
                       f"| {cost} | {r['tool_calls']} |")
        out.append("")
        for i, r in enumerate(srows, 1):
            caller = "main session" if r["called_by"] == "main" else f"agent {r['called_by'] or '?'}"
            out += [f"### {i}. {r['agent_type']} — {r['description']}", "",
                    f"- Agent `{r['agent_id']}`, model {r['model'] or '?'}, called by {caller}, "
                    f"{r['run_mode'] or 'mode ?'}, finished: {r['finished']}",
                    f"- {r['start']} → {r['end']} ({r['duration_s']}s)",
                    f"- {r['model_calls']} model calls; tokens: input {r['input_tokens']:,}, "
                    f"output {r['output_tokens']:,}, cache read {r['cache_read_tokens']:,}, "
                    f"cache write {r['cache_write_tokens']:,}"
                    + (f"; cost ${r['cost_usd']:.4f}" if r["cost_usd"] != "" else ""),
                    f"- {r['tool_calls']} tool calls ({r['tools'] or 'none'}), {r['tool_errors']} errors",
                    "", "**Instructions**", "", quoted(r["instructions"]), "",
                    "**Report**", "", quoted(r["report"]), ""]
    path.write_text("\n".join(out) + "\n")


# -------------------------------------------------------------------- output

def write_csv(path, rows, fields):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def started(ts, duration_ms):
    """Events are stamped when they end: start = end - duration."""
    try:
        end = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return (end.timestamp() - float(duration_ms) / 1000)
    except (TypeError, ValueError, AttributeError):
        return None


def iso_ms(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, default=HERE / "data")
    ap.add_argument("--projects", type=Path, help="transcripts folder (default: the session's folder under ~/.claude/projects)")
    ap.add_argument("--session", action="append", help="session id(s) to keep (default: all)")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    events = read_events(args.data)
    spans = read_spans(args.data)
    sessions = sorted({e.get("session.id") for e in events if e.get("session.id")})
    if args.session:
        # a session with a transcript but no telemetry still gets agents.csv/.md
        sessions = [s for s in args.session
                    if s in sessions or ((args.projects or projects_of(s)) / f"{s}.jsonl").exists()]
        events = [e for e in events if e.get("session.id") in sessions]
        spans = [s for s in spans if s["session_id"] in sessions]
    if not sessions:
        sys.exit(f"No telemetry events or transcripts found for {args.session or 'any session'}")

    tr = Transcripts()
    for s in sessions:
        tr.load(args.projects or projects_of(s), s)

    out = args.out or args.data / f"export-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    out.mkdir(parents=True, exist_ok=True)

    api_rows, tool_rows, timeline = [], [], []
    for e in events:
        n = e["_name"]
        st = started(e["_ts"], e.get("duration_ms")) if n in ("api_request", "tool_result") else None
        base = {"timestamp": e["_ts"], "start": iso_ms(st) if st else e["_ts"], "session_id": e.get("session.id", ""),
                "prompt_id": e.get("prompt.id", ""), "agent_id": e.get("agent_id", ""),
                "agent_name": e.get("agent.name", "")}
        if n == "api_request":
            c = tr.calls.get(e.get("request_id"), {})
            r = dict(base, kind="api_call", model=e.get("model"), request_id=e.get("request_id"),
                     query_source=e.get("query_source", ""), effort=e.get("effort", ""),
                     duration_ms=e.get("duration_ms"), input_tokens=e.get("input_tokens"),
                     output_tokens=e.get("output_tokens"), cache_read_tokens=e.get("cache_read_tokens"),
                     cache_creation_tokens=e.get("cache_creation_tokens"),
                     cache_creation_5m_tokens=e.get("cache_creation_5m_tokens", ""),
                     cache_creation_1h_tokens=e.get("cache_creation_1h_tokens", ""),
                     cost_usd=round(num(e.get("cost_usd")), 8), thinking_tokens=c.get("thinking_tokens", ""),
                     text_chars=c.get("text_chars", ""), stop_reason=c.get("stop_reason", ""),
                     produced="+".join(c.get("blocks", [])), in_transcript=bool(c))
            r["name"] = r["model"]
            r["detail"] = r["produced"]
            r["total_tokens"] = sum(int(num(r[k])) for k in ("input_tokens", "output_tokens",
                                                             "cache_read_tokens", "cache_creation_tokens"))
            api_rows.append(r)
            timeline.append(r)
        elif n == "tool_result":
            tid = e.get("tool_use_id", "")
            u, res = tr.tool_uses.get(tid, {}), tr.tool_results.get(tid, {})
            params = e.get("tool_parameters")
            r = dict(base, kind="tool_call", tool_use_id=tid, tool_name=e.get("tool_name"),
                     success=e.get("success"), duration_ms=e.get("duration_ms"),
                     decision_source=e.get("decision_source", ""), error=e.get("error", ""),
                     input_bytes=e.get("tool_input_size_bytes", ""),
                     result_bytes=e.get("tool_result_size_bytes", ""),
                     result_chars_in_transcript=res.get("chars", ""),
                     emitted_by_request_id=u.get("request_id") or e.get("request_id", ""),
                     summary=u.get("summary") or (str(params)[:SUMMARY_LEN] if params else ""))
            r["name"] = r["tool_name"]
            r["detail"] = r["summary"]
            tool_rows.append(r)
            timeline.append(r)
        elif n == "user_prompt":
            p = tr.prompts.get(e.get("prompt.id"), {})
            text = e.get("prompt") if e.get("prompt") not in (None, "<REDACTED>") else p.get("text", "")
            timeline.append(dict(base, kind="prompt", name=e.get("command_name", ""),
                                 detail=" ".join((text or "").split())[:SUMMARY_LEN]))
        elif n in ("api_error", "api_refusal", "subagent_completed", "tool_decision",
                   "mcp_server_connection", "permission_mode_changed"):
            if n == "tool_decision" and e.get("decision") == "accept" and e.get("source") == "config":
                continue  # automatic approvals add nothing; keep prompts and rejections
            detail = {k: e.get(k) for k in ("error", "status_code", "agent_type", "total_tokens",
                                            "total_tool_uses", "decision", "source", "status",
                                            "server_name", "from_mode", "to_mode") if e.get(k) is not None}
            timeline.append(dict(base, kind=n, name=e.get("tool_name") or e.get("model") or e.get("agent_type", ""),
                                 duration_ms=e.get("duration_ms", ""), detail=json.dumps(detail)))

    timeline.sort(key=lambda r: r["start"])

    # prompts: totals of what each prompt caused
    per = defaultdict(lambda: defaultdict(float))
    first, last = {}, {}
    for r in timeline:
        pid = r.get("prompt_id")
        if not pid:
            continue
        first[pid] = min(first.get(pid, r["timestamp"]), r["timestamp"])
        last[pid] = max(last.get(pid, r["timestamp"]), r["timestamp"])
        if r["kind"] == "api_call":
            a = per[pid]
            a["api_calls"] += 1
            for k in ("duration_ms", "input_tokens", "output_tokens", "cache_read_tokens",
                      "cache_creation_tokens", "cost_usd"):
                a["api_" + k if k == "duration_ms" else k] += num(r.get(k))
            if r.get("agent_id"):
                a["subagent_cost_usd"] += num(r.get("cost_usd"))
        elif r["kind"] == "tool_call":
            per[pid]["tool_calls"] += 1
            per[pid]["tool_duration_ms"] += num(r.get("duration_ms"))
    prompt_rows = []
    for r in timeline:
        if r["kind"] != "prompt" or r["prompt_id"] in {p["prompt_id"] for p in prompt_rows}:
            continue
        pid, a = r["prompt_id"], per[r["prompt_id"]]
        wall = (datetime.fromisoformat(last[pid].replace("Z", "+00:00"))
                - datetime.fromisoformat(first[pid].replace("Z", "+00:00"))).total_seconds()
        prompt_rows.append(dict(prompt_id=pid, session_id=r["session_id"], timestamp=r["timestamp"],
                                prompt=r["detail"], wall_seconds=round(wall, 1),
                                **{k: (round(v, 6) if k.endswith("usd") else int(v)) for k, v in a.items()}))

    write_csv(out / "api_calls.csv", api_rows, [
        "start", "timestamp", "session_id", "prompt_id", "agent_id", "agent_name", "query_source", "model",
        "effort", "request_id", "duration_ms", "input_tokens", "output_tokens", "cache_read_tokens",
        "cache_creation_tokens", "cache_creation_5m_tokens", "cache_creation_1h_tokens", "total_tokens",
        "thinking_tokens", "cost_usd", "stop_reason", "produced", "text_chars", "in_transcript"])
    write_csv(out / "tool_calls.csv", tool_rows, [
        "start", "timestamp", "session_id", "prompt_id", "agent_id", "tool_use_id", "tool_name", "success",
        "duration_ms", "decision_source", "input_bytes", "result_bytes", "result_chars_in_transcript",
        "emitted_by_request_id", "error", "summary"])
    write_csv(out / "prompts.csv", prompt_rows, [
        "timestamp", "session_id", "prompt_id", "prompt", "wall_seconds", "api_calls", "api_duration_ms",
        "tool_calls", "tool_duration_ms", "input_tokens", "output_tokens", "cache_read_tokens",
        "cache_creation_tokens", "cost_usd", "subagent_cost_usd"])
    write_csv(out / "timeline.csv", timeline, [
        "start", "timestamp", "session_id", "prompt_id", "agent_id", "kind", "name", "duration_ms",
        "total_tokens", "cost_usd", "detail"])
    write_csv(out / "spans.csv", spans, [
        "start", "end", "duration_ms", "name", "session_id", "trace_id", "span_id",
        "parent_span_id", "attributes"])

    agents = agent_rows(tr, api_rows, tool_rows)
    write_csv(out / "agents.csv", agents, AGENT_FIELDS)
    write_agents_md(out / "agents.md", agents)

    lines = []
    for s in sessions:
        a = [r for r in api_rows if r["session_id"] == s]
        t = [r for r in tool_rows if r["session_id"] == s]
        unmatched = sum(1 for r in a if not r["in_transcript"])
        types = Counter(r["agent_type"] for r in agents if r["session_id"] == s)
        lines += [f"session {s}" + ("" if a else "  (transcript only, no telemetry)"),
                  f"  agents         {sum(types.values())}  ("
                  + (", ".join(f"{n}×{c}" for n, c in sorted(types.items())) or "none") + ")",
                  f"  prompts        {sum(1 for p in prompt_rows if p['session_id'] == s)}",
                  f"  model calls    {len(a)}  (api time {sum(num(r['duration_ms']) for r in a)/1000:.1f}s,"
                  f" {unmatched} not found in transcript)",
                  f"  tool calls     {len(t)}  (tool time {sum(num(r['duration_ms']) for r in t)/1000:.1f}s)",
                  f"  tokens         input {sum(int(num(r['input_tokens'])) for r in a)}"
                  f"  output {sum(int(num(r['output_tokens'])) for r in a)}"
                  f"  cache read {sum(int(num(r['cache_read_tokens'])) for r in a)}"
                  f"  cache write {sum(int(num(r['cache_creation_tokens'])) for r in a)}",
                  f"  cost           ${sum(num(r['cost_usd']) for r in a):.4f}"]
    lines.append(f"transcripts read: {len(tr.files)}")
    lines.append(f"output: {out}")
    (out / "summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()

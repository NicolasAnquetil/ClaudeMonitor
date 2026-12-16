#!/usr/bin/env python3
"""Browse the recorded Claude Code sessions in a web page (local only).

Sessions: every session in the live telemetry (data/logs.ndjson) or archived
(archives/<session-id>.zip). For each one the list shows its date, duration,
size (transcript bytes, prompts, tool calls), cost and first prompt. Opening a
session shows its prompts in order, each with the assistant's text and tool
calls (input, result, duration), and the cost and tokens of the prompt.

Sources, per session:
  transcript  ~/.claude/projects/*/<id>.jsonl, else
              projects/<id>.jsonl in its archive; none: prompts and tool calls
              come from the telemetry alone.
  telemetry   data/logs.ndjson when the session is there, else data/logs.ndjson
              in its archive. Joined on prompt.id and tool_use_id.

Usage: session-viewer.py [--port 8765] [--open]
       then open http://127.0.0.1:8765/
       stop it with Ctrl-C or the page's "stop" button (POST /api/stop)
Read-only, except "remove" on a session: it then moves everything about the
session (telemetry lines, archive, transcript, subagent transcripts) into
trash/<session-id>.zip, recoverable by hand, and drops it from data/*.ndjson,
archives/ and the transcripts. A session active in the last RECENT_MINUTES is
not removed (the receiver may still be appending its lines).
"""
import argparse
import io
import json
import os
import re
import shutil
import threading
import webbrowser
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
ARCHIVES = HERE / "archives"
TRASH = HERE / "trash"
RECENT_MINUTES = 10
CLAUDE_PROJECTS = Path.home() / ".claude/projects"


def projects_of(session_id):
    """Claude's project folder holding the session's transcript: Claude keeps one
    folder per directory it was started from, so every one of them is searched.
    Falls back on CLAUDE_PROJECTS itself, where the transcript does not exist."""
    found = sorted(CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl"))
    return found[0].parent if found else CLAUDE_PROJECTS
TEXT_LIMIT = 4000          # characters kept of a tool input or result
KEPT_EVENTS = ("user_prompt", "api_request", "tool_result", "compaction")


# ------------------------------------------------------------------ telemetry

def otlp_value(v):
    for key in ("stringValue", "boolValue"):
        if key in v:
            return v[key]
    if "intValue" in v:
        return int(v["intValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    return None


def parse_logs(lines, sessions=None):
    """Telemetry events of KEPT_EVENTS, grouped by session id, in time order.
    With sessions, adds the events to it."""
    sessions = defaultdict(list) if sessions is None else sessions
    for line in lines:
        line = line.strip()
        if not line:
            continue
        body = json.loads(line)["body"]
        for rl in body.get("resourceLogs", []):
            for sl in rl.get("scopeLogs", []):
                for rec in sl.get("logRecords", []):
                    a = {kv["key"]: otlp_value(kv.get("value", {}))
                         for kv in rec.get("attributes", [])}
                    if a.get("event.name") in KEPT_EVENTS:
                        a.pop("tool_parameters", None)
                        sessions[a.get("session.id")].append(a)
    for events in sessions.values():
        events.sort(key=lambda e: (e.get("event.timestamp", ""), e.get("event.sequence", 0)))
    return sessions


class Cache:
    """Values computed from a file, recomputed when its size or date changes."""

    def __init__(self):
        self.lock = threading.Lock()
        self.entries = {}

    def get(self, key, path, compute):
        st = path.stat()
        stamp = (st.st_size, st.st_mtime)
        with self.lock:
            hit = self.entries.get(key)
            if hit and hit[0] == stamp:
                return hit[1]
        value = compute()
        with self.lock:
            self.entries[key] = (stamp, value)
        return value


CACHE = Cache()


class LiveLogs:
    """data/logs.ndjson, read once, then only the lines appended since the last read
    (the receiver appends while sessions are recorded). Read again whole if it shrank."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.offset = 0
        self.sessions = defaultdict(list)

    def get(self):
        with self.lock:
            if not self.path.exists():
                return {}
            size = self.path.stat().st_size
            if size < self.offset:
                self.offset, self.sessions = 0, defaultdict(list)
            if size > self.offset:
                with open(self.path, "rb") as f:
                    f.seek(self.offset)
                    chunk = f.read(size - self.offset)
                end = chunk.rfind(b"\n") + 1          # leave a partly written line for later
                parse_logs(chunk[:end].decode("utf-8").splitlines(), self.sessions)
                self.offset += end
            return self.sessions


LIVE = LiveLogs(DATA / "logs.ndjson")


def live_telemetry():
    return LIVE.get()


def archive_path(sid):
    return ARCHIVES / f"{sid}.zip"


def read_archive_member(sid, member):
    """Lines of a file of the session's archive, or None."""
    path = archive_path(sid)
    if not path.exists():
        return None
    with zipfile.ZipFile(path) as z:
        if member not in z.namelist():
            return None
        return io.TextIOWrapper(io.BytesIO(z.read(member)), encoding="utf-8").readlines()


def telemetry_of(sid):
    live = live_telemetry()
    if sid in live:
        return live[sid]
    if archive_path(sid).exists():
        return CACHE.get(("zip-tel", sid), archive_path(sid), lambda: parse_logs(
            read_archive_member(sid, "data/logs.ndjson") or [])).get(sid, [])
    return []


# ---------------------------------------------------------------- transcripts

def transcript_source(sid):
    """(path, member) of the session's transcript: live file first, then archive."""
    live = projects_of(sid) / f"{sid}.jsonl"
    if live.exists():
        return live, None
    if archive_path(sid).exists():
        member = f"projects/{sid}.jsonl"
        with zipfile.ZipFile(archive_path(sid)) as z:
            if member in z.namelist():
                return archive_path(sid), member
    return None, None


def transcript_lines(sid):
    path, member = transcript_source(sid)
    if path is None:
        return None
    if member is None:
        return open(path, encoding="utf-8").readlines()
    return read_archive_member(sid, member)


def transcript_size(sid):
    path, member = transcript_source(sid)
    if path is None:
        return 0
    if member is None:
        return path.stat().st_size
    with zipfile.ZipFile(path) as z:
        return z.getinfo(member).file_size


COMMAND = re.compile(r"<command-name>(.*?)</command-name>", re.S)
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
BARE_COMMAND = re.compile(r"/\S+$")   # /clear, /login, /plugin: says nothing of the session
TAGS = re.compile(r"<(command-message|command-name|command-args|local-command-\w+)>.*?</\1>", re.S)


def prompt_text(content):
    """What the user typed, or None for tool results and other non-typed messages."""
    if isinstance(content, str):
        text = content
    else:
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content or []):
            return None
        text = "\n".join(b.get("text", "") for b in content or []
                         if isinstance(b, dict) and b.get("type") == "text")
    command = COMMAND.search(text)
    if command:
        args = COMMAND_ARGS.search(text)
        text = command.group(1) + (" " + args.group(1).strip() if args and args.group(1).strip() else "")
    else:
        text = TAGS.sub("", text)
    text = text.strip()
    return text or None


def is_prompt(e):
    return (e.get("type") == "user" and not e.get("isMeta") and not e.get("isSidechain")
            and not e.get("isCompactSummary")
            and prompt_text(e.get("message", {}).get("content")) is not None)


def clip(text):
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, indent=1)
    if len(text) > TEXT_LIMIT:
        return text[:TEXT_LIMIT] + f"\n… [{len(text) - TEXT_LIMIT} more characters]"
    return text


def result_text(content):
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if isinstance(b, dict):
            parts.append(b.get("text") if b.get("type") == "text" else f"[{b.get('type')}]")
    return "\n".join(p for p in parts if p)


def tool_summary(name, inp):
    if not isinstance(inp, dict):
        return ""
    for key in ("description", "command", "file_path", "pattern", "query", "skill",
                "prompt", "url", "code", "className", "selector", "path"):
        if inp.get(key):
            return str(inp[key]).splitlines()[0][:200]
    return ""


# ----------------------------------------------------------------- sessions

def telemetry_summary(events):
    prompts = [e for e in events if e.get("event.name") == "user_prompt"]
    api = [e for e in events if e.get("event.name") == "api_request"]
    stamps = [e["event.timestamp"] for e in events if e.get("event.timestamp")]
    return {
        "start": min(stamps) if stamps else None,
        "end": max(stamps) if stamps else None,
        "cost": round(sum(float(e.get("cost_usd") or 0) for e in api), 4),
        "api_calls": len(api),
        "first_prompt": next((e.get("prompt") for e in prompts
                              if e.get("prompt") and not BARE_COMMAND.match(e["prompt"])),
                             next((e.get("prompt") for e in prompts if e.get("prompt")), None)),
        "prompts": len(prompts),
        "tool_calls": sum(1 for e in events if e.get("event.name") == "tool_result"),
    }


def transcript_summary(sid):
    lines = transcript_lines(sid)
    if lines is None:
        return None
    title, first, prompts, tools, stamps = None, None, 0, 0, []
    for line in lines:
        e = json.loads(line)
        if e.get("type") == "ai-title":
            title = e.get("aiTitle") or e.get("title") or title
        if e.get("timestamp") and e.get("type") in ("user", "assistant"):
            stamps.append(e["timestamp"])
        if is_prompt(e):
            prompts += 1
            text = prompt_text(e["message"]["content"])
            if not first or (BARE_COMMAND.match(first) and not BARE_COMMAND.match(text)):
                first = text
        if e.get("type") == "assistant" and not e.get("isSidechain"):
            tools += sum(1 for b in e.get("message", {}).get("content") or []
                         if isinstance(b, dict) and b.get("type") == "tool_use")
    return {"title": title, "first_prompt": first, "prompts": prompts, "tool_calls": tools,
            "start": min(stamps) if stamps else None, "end": max(stamps) if stamps else None}


def session_ids():
    ids = set(live_telemetry()) | {p.stem for p in ARCHIVES.glob("*.zip")}
    ids.discard(None)
    return ids


def session_summary(sid):
    tel = telemetry_summary(telemetry_of(sid))
    path, member = transcript_source(sid)
    tr = None
    if path is not None:
        tr = CACHE.get(("tr-sum", sid), path, lambda: transcript_summary(sid))
    s = {"id": sid, "archived": archive_path(sid).exists(), "has_transcript": tr is not None,
         "size": transcript_size(sid), "cost": tel["cost"], "api_calls": tel["api_calls"],
         "has_telemetry": tel["start"] is not None,
         "title": tr and tr["title"]}
    src = tr or tel
    s.update(first_prompt=src["first_prompt"], prompts=src["prompts"], tool_calls=src["tool_calls"],
             start=(tr and tr["start"]) or tel["start"], end=max(filter(None, [tel["end"], tr and tr["end"]]), default=None))
    return s


def list_sessions():
    sessions = [session_summary(sid) for sid in session_ids()]
    sessions.sort(key=lambda s: s["start"] or "", reverse=True)
    return sessions


def prompt_costs(events):
    """Telemetry per prompt.id (cost, tokens, model calls) and per tool_use_id (duration)."""
    per_prompt = defaultdict(lambda: {"cost": 0.0, "input": 0, "output": 0, "cache_read": 0,
                                      "cache_write": 0, "api_calls": 0})
    tools = {}
    for e in events:
        if e.get("event.name") == "api_request":
            p = per_prompt[e.get("prompt.id")]
            p["cost"] += float(e.get("cost_usd") or 0)
            p["input"] += int(e.get("input_tokens") or 0)
            p["output"] += int(e.get("output_tokens") or 0)
            p["cache_read"] += int(e.get("cache_read_tokens") or 0)
            p["cache_write"] += int(e.get("cache_creation_tokens") or 0)
            p["api_calls"] += 1
        elif e.get("event.name") == "tool_result":
            tools[e.get("tool_use_id")] = {"duration_ms": e.get("duration_ms"),
                                           "success": str(e.get("success")) == "true"}
    return per_prompt, tools


def session_detail(sid):
    events = telemetry_of(sid)
    per_prompt, tool_tel = prompt_costs(events)
    lines = transcript_lines(sid)
    turns = transcript_turns(lines, tool_tel) if lines is not None else telemetry_turns(events)
    for t in turns:
        cost = per_prompt.get(t.pop("prompt_id", None))
        t["telemetry"] = cost and dict(cost, cost=round(cost["cost"], 4))
    return {"summary": session_summary(sid), "turns": turns}


def transcript_turns(lines, tool_tel):
    turns, current, pending = [], None, {}
    for line in lines:
        e = json.loads(line)
        if e.get("isSidechain"):
            continue
        kind = e.get("type")
        if kind == "system" and e.get("subtype") == "compact_boundary":
            if current:
                current["items"].append({"kind": "compaction", "time": e.get("timestamp")})
            continue
        if is_prompt(e):
            current = {"time": e.get("timestamp"), "prompt": prompt_text(e["message"]["content"]),
                       "prompt_id": e.get("promptId"), "items": []}
            turns.append(current)
            continue
        if current is None:
            continue
        content = e.get("message", {}).get("content")
        if kind == "assistant":
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text", "").strip():
                    current["items"].append({"kind": "text", "time": e.get("timestamp"), "text": b["text"]})
                elif b.get("type") == "tool_use":
                    item = {"kind": "tool", "time": e.get("timestamp"), "name": b.get("name"),
                            "summary": tool_summary(b.get("name"), b.get("input")),
                            "input": clip(b.get("input")), "result": None, "error": False}
                    item.update(tool_tel.get(b.get("id"), {}))
                    pending[b.get("id")] = item
                    current["items"].append(item)
        elif kind == "user" and isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in pending:
                    item = pending.pop(b["tool_use_id"])
                    item["result"] = clip(result_text(b.get("content")))
                    item["error"] = bool(b.get("is_error"))
    for t in turns:
        stamps = [i["time"] for i in t["items"] if i.get("time")]
        t["end"] = max(stamps) if stamps else t["time"]
    return turns


def telemetry_turns(events):
    """Turns rebuilt from telemetry alone (no transcript): prompts and tool calls."""
    turns, current = [], None
    for e in events:
        name = e.get("event.name")
        if name == "user_prompt":
            current = {"time": e.get("event.timestamp"), "prompt": e.get("prompt") or "(prompt not recorded)",
                       "prompt_id": e.get("prompt.id"), "items": [], "end": e.get("event.timestamp")}
            turns.append(current)
        elif current and name == "tool_result":
            current["items"].append({"kind": "tool", "time": e.get("event.timestamp"), "name": e.get("tool_name"),
                                     "summary": "", "input": clip(e.get("tool_input") or ""),
                                     "result": None, "error": str(e.get("success")) != "true",
                                     "duration_ms": e.get("duration_ms")})
            current["end"] = e.get("event.timestamp")
        elif current and name == "compaction":
            current["items"].append({"kind": "compaction", "time": e.get("event.timestamp")})
    return turns


# --------------------------------------------------------------------- removal

REMOVE_LOCK = threading.Lock()


def remove_session(sid):
    """Move the session into trash/<sid>.zip and drop it from every source.
    Returns an error message, or None."""
    with REMOVE_LOCK:
        end = session_summary(sid)["end"]
        if end and datetime.fromisoformat(end.replace("Z", "+00:00")) > \
                datetime.now(timezone.utc) - timedelta(minutes=RECENT_MINUTES):
            return f"session active in the last {RECENT_MINUTES} minutes: not removed"
        TRASH.mkdir(exist_ok=True)
        trash = TRASH / f"{sid}.zip"
        members = {}
        if trash.exists():
            with zipfile.ZipFile(trash) as z:
                members.update((n, z.read(n)) for n in z.namelist())
        if archive_path(sid).exists():
            with zipfile.ZipFile(archive_path(sid)) as z:
                members.update((n, z.read(n)) for n in z.namelist())
        kept = {}
        for name in ("logs", "metrics", "traces"):
            f = DATA / f"{name}.ndjson"
            if not f.exists():
                continue
            lines = f.read_bytes().splitlines(keepends=True)
            mine = [l for l in lines if sid.encode() in l]
            if mine:
                members[f"data/{name}.ndjson"] = members.get(f"data/{name}.ndjson", b"") + b"".join(mine)
                kept[f] = [l for l in lines if sid.encode() not in l]
        projects = projects_of(sid)
        transcript, subagents = projects / f"{sid}.jsonl", projects / sid
        if transcript.exists():
            members[f"projects/{sid}.jsonl"] = transcript.read_bytes()
        if subagents.is_dir():
            for f in subagents.rglob("*"):
                if f.is_file():
                    members[f"projects/{f.relative_to(projects)}"] = f.read_bytes()
        tmp = trash.with_suffix(".tmp")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            for n, b in members.items():
                z.writestr(n, b)
        os.replace(tmp, trash)
        for f, lines in kept.items():
            part = f.with_suffix(".tmp")
            part.write_bytes(b"".join(lines))
            os.replace(part, f)
        archive_path(sid).unlink(missing_ok=True)
        transcript.unlink(missing_ok=True)
        if subagents.is_dir():
            shutil.rmtree(subagents)
        return None


# --------------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            self.send(200, "text/html; charset=utf-8", PAGE.encode())
        elif path == "/api/sessions":
            self.send_json(list_sessions())
        elif path.startswith("/api/session/"):
            sid = path.rsplit("/", 1)[1]
            if sid not in session_ids():
                self.send(404, "text/plain", b"unknown session")
            else:
                self.send_json(session_detail(sid))
        else:
            self.send(404, "text/plain", b"not found")

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/stop":
            self.send_json({"stopped": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        m = re.fullmatch(r"/api/session/([0-9a-f-]+)/remove", path)
        if not m or m.group(1) not in session_ids():
            self.send(404, "text/plain", b"unknown session")
            return
        error = remove_session(m.group(1))
        if error:
            self.send(409, "text/plain; charset=utf-8", error.encode())
        else:
            self.send_json({"removed": m.group(1)})

    def send_json(self, value):
        self.send(200, "application/json", json.dumps(value, ensure_ascii=False).encode())

    def send(self, code, kind, body):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


PAGE = (HERE / "session-viewer.html").read_text(encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="open the page in the browser")
    args = ap.parse_args()
    url = f"http://127.0.0.1:{args.port}/"
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Reading the telemetry…", flush=True)
    live_telemetry()
    print(f"Session viewer on {url} (Ctrl-C to stop)", flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Minimal OTLP/HTTP (JSON) receiver for Claude Code telemetry.

Listens on 127.0.0.1:<port> (default 4318) and appends every request it gets
on /v1/logs, /v1/metrics or /v1/traces to <outdir>/<signal>.ndjson, one line
per request: {"received_at": ISO-8601, "signal": ..., "body": <OTLP JSON>}.

Usage: otlp-receiver.py <outdir> [port]
"""
import gzip
import json
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

OUT = Path(sys.argv[1])
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 4318
SIGNALS = {"/v1/logs": "logs", "/v1/metrics": "metrics", "/v1/traces": "traces"}
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        signal = SIGNALS.get(self.path.split("?")[0])
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.headers.get("Content-Encoding", "").lower() == "gzip":
            raw = gzip.decompress(raw)
        if signal is None:
            self.send_response(404)
            self.end_headers()
            return
        try:
            body = json.loads(raw)
        except ValueError:
            # Not JSON (e.g. protobuf by mistake): keep a trace of it anyway.
            body = {"unparsed_bytes": len(raw),
                    "content_type": self.headers.get("Content-Type")}
        line = json.dumps({"received_at": datetime.now(timezone.utc).isoformat(),
                           "signal": signal, "body": body})
        with LOCK, open(OUT / f"{signal}.ndjson", "a") as f:
            f.write(line + "\n")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()

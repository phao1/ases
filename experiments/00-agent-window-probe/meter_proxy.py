"""Metering proxy: forwards OpenAI-compatible requests to DeepSeek, logs per-request token usage.
The real API key lives only here; clients send a dummy key."""
import http.client, json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = os.environ["DEEPSEEK_API_KEY"]
LOG = sys.argv[2] if len(sys.argv) > 2 else "meter.jsonl"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 18080
WINDOW = int(os.environ.get("WINDOW", "0"))
NO_PARALLEL = os.environ.get("NO_PARALLEL") == "1"
NO_THINK = os.environ.get("NO_THINK") == "1"  # hard cap on prompt tokens; 0 = off

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self): self._fwd(None)
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); raw = self.rfile.read(n)
        self._fwd(raw)
    def _fwd(self, raw):
        req = {}
        if raw:
            try:
                req = json.loads(raw)
                if NO_THINK and "messages" in req:
                    req["thinking"] = {"type": "disabled"}
                if NO_PARALLEL and req.get("tools"):
                    req["parallel_tool_calls"] = False
                if req.get("stream"):
                    req.setdefault("stream_options", {})["include_usage"] = True
                raw = json.dumps(req).encode()
            except Exception: pass
        path = self.path if self.path.startswith("/v1") else "/v1" + self.path
        c = http.client.HTTPSConnection("api.deepseek.com", timeout=600)
        t0 = time.time()
        c.request(self.command, path, body=raw, headers={"Authorization": f"Bearer {KEY}",
                  "Content-Type": "application/json", "Accept": self.headers.get("Accept", "*/*")})
        r = c.getresponse(); body = r.read()
        usage = None
        for line in body.splitlines():
            s = line.strip()
            if s.startswith(b"data:"): s = s[5:].strip()
            if b'"usage"' in s:
                try:
                    u = json.loads(s).get("usage")
                    if u: usage = u
                except Exception: pass
        rejected = bool(WINDOW and usage and usage.get("prompt_tokens", 0) > WINDOW)
        if raw:
            rec = {"rejected": rejected, "t": round(t0, 1), "path": path, "status": r.status, "model": req.get("model"),
                   "n_msgs": len(req.get("messages", [])), "n_tools": len(req.get("tools", []) or []),
                   "req_bytes": len(raw), "max_tokens": req.get("max_tokens") or req.get("max_completion_tokens"),
                   "usage": usage, "secs": round(time.time() - t0, 1)}
            with open(LOG, "a") as f: f.write(json.dumps(rec) + "\n")
        if rejected:
            n = usage["prompt_tokens"]
            err = json.dumps({"error": {"message": f"This model's maximum context length is {WINDOW} tokens. However, you requested {n} tokens in the messages. Please reduce the length of the messages.", "type": "invalid_request_error", "code": "context_length_exceeded"}}).encode()
            self.send_response(400); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err))); self.end_headers(); self.wfile.write(err); return
        self.send_response(r.status)
        for k, v in r.getheaders():
            if k.lower() not in ("transfer-encoding", "content-length", "connection", "content-encoding"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()

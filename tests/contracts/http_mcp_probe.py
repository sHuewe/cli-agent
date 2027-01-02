"""Small loopback MCP wire peer: record requests, no real data or external services."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event, Lock, Thread


@contextmanager
def serve_mcp(*, paginated=False, resume_sse=False, pause_resume=False,
              malformed=None, redirect=None):
    journal = []
    lock = Lock()
    slow_entered = Event()
    release = Event()
    cancelled = Event()
    pending = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _send(self, payload, content_type):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Mcp-Session-Id", "contract-session")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except OSError:
                pass

        def do_GET(self):
            token = self.headers.get("Last-Event-ID")
            if resume_sse and token:
                with lock:
                    journal.append({
                        "method": "resume_get",
                        "path": self.path,
                        "last_event_id": token,
                        "session_id": self.headers.get("Mcp-Session-Id"),
                    })
                    payload = pending.get(token)
                if self.path != "/mcp" or self.headers.get("Mcp-Session-Id") != "contract-session" or payload is None:
                    self.send_error(400)
                    return
                slow_entered.set()
                if pause_resume:
                    release.wait(20)
                self._send(b"event: message\ndata: " + payload + b"\n\n", "text/event-stream")
                return
            # Ordinary background GET is not supported by this peer.
            self.send_response(405)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_DELETE(self):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            if self.path != "/mcp":
                with lock:
                    journal.append({"method": "unexpected_post", "path": self.path})
                self.send_error(404)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                journal.append(request)
            method = request["method"]
            params = request.get("params", {})
            if method == "initialize":
                result = {
                    "protocolVersion": params["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "contract-http-probe", "version": "1"},
                }
            elif method == "tools/list":
                result = {"tools": [{
                    "name": "record", "description": "Record a synthetic request",
                    "inputSchema": {"type": "object", "properties": {"value": {"type": "string"}},
                                    "required": ["value"], "additionalProperties": False},
                }]}
                if paginated:
                    result["nextCursor"] = "page-two"
            elif method == "tools/call":
                value = params["arguments"]["value"]
                if value == "slow" and not resume_sse:
                    slow_entered.set()
                    release.wait(20)
                result = {"content": [{"type": "text", "text": "recorded:" + value}], "isError": False}
            elif method.startswith("notifications/"):
                if method == "notifications/cancelled":
                    cancelled.set()
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            else:
                self.send_error(400)
                return
            if method == "tools/call" and redirect is not None:
                self.send_response(307)
                self.send_header("Location", redirect)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if method == "tools/call" and malformed == "json":
                result = "SYNTHETIC_MALFORMED_HTTP_SECRET"
            payload = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
            if method == "tools/call" and malformed == "notification":
                # Valid JSON-RPC envelope, invalid MCP notification payload:
                # the SDK's shared session uses the root logger on validation.
                notification = json.dumps({
                    "jsonrpc": "2.0", "method": "notifications/progress",
                    "params": {"progressToken": 12, "progress": "SYNTHETIC_ROOT_LOG_SECRET"},
                }).encode()
                self._send(b"event: message\ndata: " + notification + b"\n\nevent: message\ndata: " + payload + b"\n\n",
                           "text/event-stream")
            elif method == "tools/call" and resume_sse and value in {"resume", "slow"}:
                token = f"receipt-{request['id']}"
                with lock:
                    pending[token] = payload
                # A priming event + EOF, without a result. The SDK must resume
                # the original response with GET, never POST the effect again.
                self._send(f"id: {token}\nretry: 1\ndata:\n\n".encode(), "text/event-stream")
            else:
                self._send(payload, "application/json")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/mcp", journal, slow_entered, release, cancelled
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

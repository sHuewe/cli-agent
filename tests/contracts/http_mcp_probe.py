"""Small loopback MCP wire peer: record requests, no real data or external services."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event, Lock, Thread


@contextmanager
def serve_mcp(*, paginated=False):
    journal = []
    lock = Lock()
    slow_entered = Event()
    release = Event()
    cancelled = Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            # This peer supports JSON POST replies but no separate SSE stream.
            self.send_response(405)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_DELETE(self):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            if self.path != "/mcp":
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
                if value == "slow":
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
            payload = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", "contract-session")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except OSError:
                # The client may have cancelled while the peer was paused.
                pass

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

"""Wire-level test doubles, independent of cli-agent's agent implementation.

Only the model and optional embedding providers are replaced. Requests go
through a real loopback HTTP socket, and MCP servers, runtime, configuration and security
policy are not mocked. Synthetic responses can deliberately violate the tool
catalog to exercise authorization at dispatch, not just tool advertisement.
"""
from __future__ import annotations

import json
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from typing import Any
from uuid import uuid4


def call(name: str, arguments: dict | str) -> dict:
    return {
        "id": "call_" + uuid4().hex,
        "type": "function",
        "function": {
            "name": name,
            "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments),
        },
    }


def calls(*items: dict) -> dict:
    return {"role": "assistant", "content": None, "tool_calls": list(items)}


def offered(request: dict) -> set[str]:
    return {tool["function"]["name"] for tool in request.get("tools", ())
            if tool.get("type") == "function"}


def contains(request: dict, value: str) -> bool:
    return value in json.dumps(request.get("messages", []), ensure_ascii=False)


class ScriptedProvider:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.pending = deque()
        self.failures: list[str] = []
        self.lock = Lock()
        self.url = ""

    def script(self, *replies: Any) -> None:
        with self.lock:
            self.pending.extend(replies)

    def respond(self, request: dict, *, ollama: bool = False, embedding: bool = False) -> tuple[int, dict, dict]:
        with self.lock:
            self.requests.append(request)
            try:
                reply = self.pending.popleft()
                if callable(reply):
                    reply = reply(request)
                if isinstance(reply, tuple):  # explicit HTTP status, headers
                    status, headers = reply
                    return status, headers, {"error": {"message": "synthetic provider failure"}}
                if embedding:
                    if not isinstance(reply, dict):
                        raise ValueError("Expected an embedding response object")
                    return 200, {}, reply
                message = ({"role": "assistant", "content": reply}
                           if isinstance(reply, str) else reply)
                if ollama:
                    # Native Ollama uses object arguments rather than JSON strings.
                    if message.get("tool_calls"):
                        message = {**message, "tool_calls": [
                            {"function": {**item["function"], "arguments": json.loads(item["function"]["arguments"])}}
                            for item in message["tool_calls"]
                        ]}
                    return 200, {}, {
                        "model": request.get("model", "contract-model"), "message": message,
                        "done": True, "done_reason": "stop",
                        "prompt_eval_count": 10, "eval_count": 5,
                    }
                return 200, {}, {
                    "id": "chatcmpl-" + uuid4().hex,
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": request.get("model", "contract-model"),
                    "choices": [{"index": 0, "message": message,
                                 "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
            except Exception as exc:
                self.failures.append(f"{type(exc).__name__}: {exc}")
                return 400, {}, {"error": {"message": "Unexpected scripted request"}}

    def assert_complete(self) -> None:
        # This helper is not a pytest test module and must also run under -O.
        if self.failures:
            raise AssertionError(self.failures)
        if self.pending:
            raise AssertionError(f"{len(self.pending)} scripted model responses unused")


@contextmanager
def serve_provider():
    provider = ScriptedProvider()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            if self.path not in {"/v1/chat/completions", "/api/chat", "/api/embed"}:
                provider.failures.append(f"Unexpected POST {self.path}")
                self.send_error(404)
                return
            try:
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                status, headers, payload = provider.respond(
                    request, ollama=self.path == "/api/chat", embedding=self.path == "/api/embed",
                )
                encoded = json.dumps(payload).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
            except (BrokenPipeError, ConnectionResetError):
                return

        def do_GET(self):
            provider.failures.append(f"Unexpected GET {self.path}")
            self.send_error(404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    provider.url = f"http://127.0.0.1:{server.server_port}/v1"
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield provider
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

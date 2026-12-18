"""HTTPS client for administrator-selected external sandbox executors."""
from __future__ import annotations

import asyncio
from typing import Mapping, Sequence

import httpx

from cli_agent.sandbox.runtime import ExecutionResult, SandboxError
from cli_agent.sandbox.protocol import (
    MAX_WIRE_BYTES, decode_result, parse_wire, request_payload, wire_json,
)
from cli_agent.security.tls import create_tls_context
from cli_agent.settings.sandbox_config import RemoteSandboxConfig, RuntimeConfig


class RemoteSandboxExecutor:
    def __init__(self, config: RemoteSandboxConfig, *, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self._transport = transport

    async def execute(self, runtime: RuntimeConfig, argv: Sequence[str],
                      files: Mapping[str, bytes]) -> ExecutionResult:
        body = wire_json(request_payload(runtime, argv, files))

        async def run() -> ExecutionResult:
            async with httpx.AsyncClient(
                verify=create_tls_context(self.config.url, (self.config.trust,)),
                trust_env=False, follow_redirects=False, transport=self._transport,
                timeout=runtime.timeout_seconds + 20,
            ) as client:
                async with client.stream(
                    "POST", self.config.url, content=body,
                    headers={"Authorization": "Bearer " + self.config.token,
                             "Content-Type": "application/json",
                             "Accept": "application/json", "Accept-Encoding": "identity"},
                ) as response:
                    if (response.status_code != 200
                            or response.headers.get("content-encoding", "identity").lower() != "identity"
                            or response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"):
                        raise SandboxError("Remote sandbox rejected execution or returned an invalid response.")
                    raw = bytearray()
                    async for chunk in response.aiter_raw():
                        if len(raw) + len(chunk) > MAX_WIRE_BYTES:
                            raise SandboxError("Remote sandbox response exceeds quota.")
                        raw.extend(chunk)
                    return decode_result(parse_wire(bytes(raw)))
        try:
            return await asyncio.wait_for(run(), timeout=runtime.timeout_seconds + 20)
        except (httpx.HTTPError, TimeoutError, OSError, ValueError):
            raise SandboxError("Remote sandbox execution failed or timed out.") from None

"""Independent, administrator-configured OTLP/HTTP JSON security log sink.

No OpenTelemetry global provider or environment-derived exporter configuration.
Transport is best effort; the local audit stream remains independent.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from cli_agent.security.tls import create_tls_context

logger = logging.getLogger("cli_agent.security.audit_remote")
_QUEUE_SIZE = 256
_BATCH_SIZE = 32
_SHUTDOWN_SECONDS = 3.0
_MAX_RESPONSE_BYTES = 65536


@dataclass(frozen=True)
class RemoteAuditConfig:
    enabled: bool = False
    protocol: str = "otlp-http"
    endpoint: str = ""
    timeout_seconds: float = 3.0
    ca_file: str | None = None
    token_env: str | None = None

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("Admin security_audit.remote.enabled must be a boolean.")
        if self.protocol != "otlp-http":
            raise ValueError("Admin security_audit.remote.protocol must be otlp-http.")
        if (type(self.timeout_seconds) not in (int, float)
                or not 0.1 <= self.timeout_seconds <= 30):
            raise ValueError("Admin security_audit.remote.timeout_seconds must be between 0.1 and 30.")
        if not isinstance(self.endpoint, str):
            raise ValueError("Admin security_audit.remote.endpoint must be a string.")
        if self.enabled or self.endpoint:
            try:
                parsed = urlsplit(self.endpoint)
                port = parsed.port
                if (
                    parsed.scheme != "https" or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or "?" in self.endpoint or "#" in self.endpoint
                    or "\\" in self.endpoint
                    or any(ord(c) <= 32 or ord(c) == 127 for c in self.endpoint)
                    or port == 0
                    or not parsed.path.startswith("/") or parsed.path == "/"
                ):
                    raise ValueError
                httpx.URL(self.endpoint)
            except (ValueError, httpx.InvalidURL):
                raise ValueError(
                    "Admin security_audit.remote.endpoint must be a complete HTTPS log URL "
                    "without credentials, query, or fragment."
                ) from None
        if self.ca_file is not None and (
            not isinstance(self.ca_file, str) or not Path(self.ca_file).is_absolute()
        ):
            raise ValueError("Admin security_audit.remote.ca_file must be an absolute path.")
        if self.token_env is not None and (
            not isinstance(self.token_env, str)
            or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.token_env) is None
        ):
            raise ValueError("Admin security_audit.remote.token_env must be an environment variable name.")


def parse_remote_audit_config(values: Any) -> RemoteAuditConfig:
    if not isinstance(values, dict) or set(values) - {
        "enabled", "protocol", "endpoint", "timeout_seconds", "ca_file", "token_env",
    }:
        raise ValueError("Unknown or invalid [security_audit.remote] admin settings.")
    return RemoteAuditConfig(**values)


def _client(config: RemoteAuditConfig) -> httpx.Client:
    context = create_tls_context()
    if config.ca_file is not None:
        try:
            context.load_verify_locations(cafile=config.ca_file)
        except (OSError, ValueError):
            raise ValueError("Cannot load admin security audit CA file.") from None
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if config.token_env is not None:
        token = os.environ.get(config.token_env, "")
        if not token or len(token) > 8192 or any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError("Missing or invalid configured security audit bearer token.")
        headers["Authorization"] = "Bearer " + token
    return httpx.Client(
        verify=context,
        trust_env=False,
        follow_redirects=False,
        timeout=config.timeout_seconds,
        headers=headers,
    )


def _payload(records: list[str]) -> dict[str, Any]:
    """OTLP/HTTP JSON ExportLogsServiceRequest; preserve exact audit JSON in body."""
    logs = []
    for line in records:
        record = json.loads(line)
        timestamp = datetime.fromisoformat(record["timestamp"])
        delta = timestamp - datetime(1970, 1, 1, tzinfo=timezone.utc)
        nanos = ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1000
        logs.append({
            "timeUnixNano": str(nanos),
            "body": {"stringValue": line.rstrip("\n")},
        })
    return {"resourceLogs": [{
        "resource": {"attributes": [
            {"key": "service.name", "value": {"stringValue": "cli-agent"}},
        ]},
        "scopeLogs": [{
            "scope": {"name": "cli-agent.security-audit"},
            "logRecords": logs,
        }],
    }]}


class OtlpAuditSink:
    """One bounded queue and daemon worker per effective admin configuration."""

    def __init__(self, config: RemoteAuditConfig) -> None:
        if not config.enabled:
            raise ValueError("Cannot initialize disabled security audit remote sink.")
        self._config = config
        self._client = _client(config)
        self._queue: queue.Queue[str] = queue.Queue(maxsize=_QUEUE_SIZE)
        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self.dropped = 0
        self._reported_dropped = 0
        self.failed = 0
        self._worker = threading.Thread(
            target=self._run, name="cli-agent-security-audit", daemon=True,
        )
        self._worker.start()

    def emit(self, line: str) -> None:
        # Never perform network I/O on the agent's execution thread.
        with self._state_lock:
            if not self._stop.is_set():
                try:
                    self._queue.put_nowait(line)
                    return
                except queue.Full:
                    self.dropped += 1
                    return
            self.dropped += 1

    def report_drops(self) -> None:
        with self._state_lock:
            count = self.dropped - self._reported_dropped
            self._reported_dropped = self.dropped
        if count:
            logger.warning("Security audit remote queue dropped %d record(s).", count)

    def _send(self, records: list[str]) -> int:
        # The response is untrusted. Do not retain or log its body or error text.
        with self._client.stream(
            "POST", self._config.endpoint, json=_payload(records),
        ) as response:
            if response.status_code != 200:
                return len(records)
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                return len(records)
            body = bytearray()
            for chunk in response.iter_raw():
                if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                    return len(records)
                body.extend(chunk)
            result = json.loads(body)
            if not isinstance(result, dict):
                return len(records)
            partial = result.get("partialSuccess", {})
            if not isinstance(partial, dict):
                return len(records)
            rejected = partial.get("rejectedLogRecords", 0)
            if type(rejected) not in (int, str):
                return len(records)
            rejected = int(rejected)
            if not 0 <= rejected <= len(records):
                return len(records)
            if partial.get("errorMessage") and not rejected:
                logger.warning("Security audit collector reported a partial-success warning.")
            return rejected

    def _run(self) -> None:
        try:
            while not self._stop.is_set() or not self._queue.empty():
                try:
                    first = self._queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                batch = [first]
                while len(batch) < _BATCH_SIZE:
                    try:
                        batch.append(self._queue.get_nowait())
                    except queue.Empty:
                        break
                try:
                    failed = self._send(batch)
                except Exception:
                    # No raw network errors, token, endpoint or response data in logs.
                    failed = len(batch)
                if failed:
                    with self._state_lock:
                        self.failed += failed
                    logger.warning("Security audit remote delivery failed for %d record(s).", failed)
                for _ in batch:
                    self._queue.task_done()
                self.report_drops()
        finally:
            self._client.close()

    def request_shutdown(self) -> None:
        with self._state_lock:
            self._stop.set()

    def wait(self, timeout: float) -> bool:
        self._worker.join(timeout=max(0.0, timeout))
        return not self._worker.is_alive()

    def close(self, timeout: float = _SHUTDOWN_SECONDS) -> bool:
        self.request_shutdown()
        return self.wait(timeout)


_SINKS: dict[RemoteAuditConfig, OtlpAuditSink] = {}
_SINKS_LOCK = threading.Lock()


def remote_audit_sink(config: RemoteAuditConfig | None) -> OtlpAuditSink | None:
    if config is None or not config.enabled:
        return None
    with _SINKS_LOCK:
        sink = _SINKS.get(config)
        if sink is None:
            sink = OtlpAuditSink(config)
            _SINKS[config] = sink
        return sink


def _shutdown() -> None:
    with _SINKS_LOCK:
        sinks = tuple(_SINKS.values())
    deadline = time.monotonic() + _SHUTDOWN_SECONDS
    for sink in sinks:
        sink.request_shutdown()
    for sink in sinks:
        if not sink.wait(deadline - time.monotonic()):
            logger.warning("Security audit remote shutdown timed out; records may be lost.")
        sink.report_drops()


atexit.register(_shutdown)

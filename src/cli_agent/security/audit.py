"""Metadata-only application security events, separate from diagnostic logs.

The stderr stream is an integration point, not a protected audit store.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import uuid
from datetime import datetime, timezone
from typing import Protocol

from cli_agent.security.audit_remote import RemoteAuditConfig, remote_audit_sink

_LOCK = threading.Lock()
_EVENTS = {
    "policy_active", "mcp_connection", "mcp_contract", "tool_rejected", "a2a_request", "a2a_connection",
    "tool_approval", "tool_dispatch", "tool_result", "native_tool_result",
    "system_prompt_override", "phase_agent_override", "phase_agent_export",
}
_OUTCOMES = {
    "active", "connected", "blocked", "failed", "missing", "mismatch",
    "invalid_arguments", "disabled", "unknown", "schema_rejected",
    "denied", "session", "admin_contract", "approved", "started",
    "success", "error",
}


def validate_audit_revision(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value) is None:
        raise ValueError("Admin security_audit.revision must be a non-secret identifier (1-64 ASCII characters).")
    return value


class SecurityAuditSink(Protocol):
    def emit(self, line: str) -> None: ...


class StderrAuditSink:
    def emit(self, line: str) -> None:
        written = sys.stderr.write(line)
        if written != len(line):
            raise OSError("Incomplete audit record")
        sys.stderr.flush()


class SecurityAudit:
    """One runtime instance; only fixed events and bounded metadata are emitted."""

    def __init__(self, revision: str, remote: RemoteAuditConfig | None = None) -> None:
        self.revision = validate_audit_revision(revision)
        self.session = uuid.uuid4().hex
        self.sequence = 0
        self.write_failures = 0
        self._local_sink: SecurityAuditSink = StderrAuditSink()
        self._remote_sink: SecurityAuditSink | None = remote_audit_sink(remote)

    def emit(self, event: str, outcome: str, *, identifier: str | None = None) -> None:
        if event not in _EVENTS or outcome not in _OUTCOMES:
            raise ValueError("Unknown security audit event or outcome.")
        # Never output model-controlled names verbatim. Unknown names are not
        # needed for triage; callers omit them entirely.
        name_hash = None
        if isinstance(identifier, str) and len(identifier) <= 256:
            name_hash = hashlib.sha256(identifier.encode("utf-8", errors="surrogatepass")).hexdigest()
        with _LOCK:
            self.sequence += 1
            record = {
                "schema": "cli-agent.security-audit.v1",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "session": self.session,
                "sequence": self.sequence,
                "policy_revision": self.revision,
                "event": event,
                "outcome": outcome,
            }
            if name_hash is not None:
                record["identifier_sha256"] = name_hash
            if self.write_failures:
                record["previous_write_failures"] = self.write_failures
            # A single bounded JSON line. No arguments, results, paths, URLs,
            # exceptions, credentials or user identities are serialized.
            line = json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\n"
            try:
                self._local_sink.emit(line)
            except Exception:
                # The process cannot guarantee stderr delivery. Do not retry
                # or change a tool's outcome after it may have had side effects.
                self.write_failures += 1
            else:
                self.write_failures = 0
            if self._remote_sink is not None:
                self._remote_sink.emit(line)


def initialize_security_audit(owner: object, policy: object) -> None:
    """Apply the administrator's audit policy before a prepared agent starts."""
    if getattr(policy, "security_audit_enabled", False) is True:
        audit = SecurityAudit(
            policy.security_audit_revision, getattr(policy, "security_audit_remote", None),
        )
        owner._security_audit = audit
        audit.emit("policy_active", "active")


def record_security_event(owner: object, event: str, outcome: str, *, identifier: str | None = None) -> None:
    from cli_agent.runtime.debug_trace import trace_event
    trace_event(owner, "security.event", action=event, outcome=outcome, identifier=identifier)
    audit = getattr(owner, "_security_audit", None)
    if isinstance(audit, SecurityAudit):
        audit.emit(event, outcome, identifier=identifier)

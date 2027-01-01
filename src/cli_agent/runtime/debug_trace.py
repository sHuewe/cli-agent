"""Private, bounded JSONL diagnostics; never use the application/audit sinks."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Any
import uuid

from cli_agent.models.model import request_with_phase_usage
from cli_agent.runtime.context_diagnostics import checkpoint_context
from cli_agent.security.filesystem_security import path_entry_is_symlink_or_reparse, regular_file_has_multiple_links

logger = logging.getLogger(__name__)
MAX_TRACE_BYTES = 64 * 1024 * 1024


def _trace_payload(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_trace_payload(item) for item in value]
    if isinstance(value, dict):
        if (
            value.get("type") in ("image", "audio")
            or value.get("mime_type") in ("image/png", "image/jpeg", "image/webp")
        ) and isinstance(value.get("data"), str):
            return {"type": value.get("type"), "mime_type": value.get("mime_type", value.get("mimeType")),
                    "data": "[binary payload omitted]", "base64_chars": len(value["data"])}
        if value.get("type") == "resource" and isinstance(value.get("resource"), dict):
            resource = value["resource"]
            if isinstance(resource.get("blob"), str):
                return {**value, "resource": {**resource, "blob": "[binary payload omitted]"}}
        return {key: _trace_payload(item) for key, item in value.items()}
    return value


def _ensure_trace_gitignore(dump_directory: Path) -> None:
    gitignore = dump_directory / ".gitignore"
    if path_entry_is_symlink_or_reparse(gitignore):
        raise RuntimeError(
            "Debug trace refused: .cli-agent/.gitignore must not be a "
            "symlink or reparse point."
        )

    if gitignore.exists():
        if not gitignore.is_file():
            raise RuntimeError(
                "Debug trace refused: .cli-agent/.gitignore must be "
                "a regular file."
            )
        try:
            if regular_file_has_multiple_links(gitignore):
                raise RuntimeError(
                    "Debug trace refused: .cli-agent/.gitignore "
                    "has multiple hardlinks."
                )

            size = gitignore.stat().st_size
            with gitignore.open("rb") as handle:
                if size > 8192:
                    handle.seek(-8192, os.SEEK_END)
                tail = handle.read()
            last_line = tail.splitlines()[-1] if tail.splitlines() else b""
            if last_line == b"*":
                return

            needs_newline = size > 0 and not tail.endswith((b"\n", b"\r"))
            with gitignore.open("ab") as handle:
                if needs_newline:
                    handle.write(b"\n")
                handle.write(b"*\n")
            return
        except OSError as exc:
            raise RuntimeError(
                "Debug trace could not safely "
                "check or update .cli-agent/.gitignore."
            ) from exc

    try:
        with gitignore.open("xb") as handle:
            handle.write(b"*\n")
    except FileExistsError:
        # A concurrent creator won the race. Re-run validation so an
        # existing permissive file is never silently accepted.
        _ensure_trace_gitignore(dump_directory)
    except OSError as exc:
        raise RuntimeError(
            "Debug trace could not create .cli-agent/.gitignore."
        ) from exc


class DebugTrace:
    """One exclusively created file per live agent session, with a hard size cap."""

    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve()
        self.session_id = uuid.uuid4().hex
        self.path: Path | None = None
        self._file = None
        self._size = 0
        self._seq = 0
        self.stopped = False

    def _open(self) -> None:
        parent = self.workspace / ".cli-agent"
        directory = parent / "traces"
        for folder in (parent, directory):
            if path_entry_is_symlink_or_reparse(folder):
                raise OSError("Unsafe trace directory")
            folder.mkdir(mode=0o700, exist_ok=True)
            if path_entry_is_symlink_or_reparse(folder) or not folder.is_dir():
                raise OSError("Unsafe trace directory")
        if directory.resolve(strict=True) != directory:
            raise OSError("Unsafe trace directory")
        # No capture until ignore rules have been established. This does not
        # modify project.toml tracking or ignore unrelated workspace files.
        _ensure_trace_gitignore(directory)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
        name = f"{stamp}_{self.session_id}.jsonl"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        if os.name == "posix" and os.open in os.supports_dir_fd:
            # Anchor creation at the actual directory, not a mutable filename.
            dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
            parent_fd = os.open(parent, dir_flags)
            try:
                dir_fd = os.open("traces", dir_flags, dir_fd=parent_fd)
                try:
                    fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
                finally:
                    os.close(dir_fd)
            finally:
                os.close(parent_fd)
        else:
            fd = os.open(directory / name, flags, 0o600)
        self._file = os.fdopen(fd, "wb")
        self.path = directory / name
        logger.warning("Sensitive debug trace enabled (workspace/.cli-agent/traces/).")

    def _line(self, kind: str, payload: dict[str, Any]) -> bytes:
        return (json.dumps({
            "version": 1,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": self.session_id,
            "sequence": self._seq,
            "event": kind,
            "data": _trace_payload(payload),
        }, ensure_ascii=False, default=lambda obj: {"omitted_type": type(obj).__name__}) + "\n").encode("utf-8")

    def emit(self, kind: str, **payload: Any) -> None:
        if self.stopped:
            return
        try:
            if self._file is None:
                self._open()
            self._seq += 1
            line = self._line(kind, payload)
            limit = self._line("trace.limit_reached", {"max_bytes": MAX_TRACE_BYTES})
            # Reserve space for an explicit truncation marker.
            if self._size + len(line) + len(limit) > MAX_TRACE_BYTES:
                if self._size + len(limit) <= MAX_TRACE_BYTES:
                    self._file.write(limit)
                self.close()
                logger.warning("Debug trace size limit reached; no further content recorded.")
                return
            self._file.write(line)
            self._file.flush()
            self._size += len(line)
        except Exception:
            # Debug recording must not change the result of a tool that may
            # already have performed side effects. Never log exception content.
            self.close()
            logger.warning("Debug trace stopped: local trace could not be written safely.")

    def close(self) -> None:
        self.stopped = True
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            finally:
                self._file = None


def trace_event(agent: Any, kind: str, **payload: Any) -> None:
    trace = getattr(agent, "_debug_trace", None)
    if isinstance(trace, DebugTrace):
        trace.emit(kind, **payload)


async def traced_chat(agent: Any, phase: str, *args: Any, client: Any = None, **kwargs: Any) -> Any:
    """Capture logical model requests/responses, never HTTP credentials or wire headers."""
    client = agent.model_client if client is None else client
    return await trace_model_request(
        agent, phase, client, lambda: client.chat(*args, **kwargs),
        lambda: {
            "messages": args[0] if args else kwargs.get("messages"),
            "tools": args[1] if len(args) > 1 else kwargs.get("tools"),
            "response_schema": kwargs.get("response_schema"),
        },
        lambda result: result,
    )


async def trace_model_request(agent, phase, client, send, request_view, response_view):
    """Account for model usage; generate detached views only with debug tracing."""
    # Save the latest UI-visible context before a potentially long provider call.
    # This is independent of the full JSONL debug trace and a no-op normally.
    checkpoint_context(agent, f"{phase}.model_request")
    trace = getattr(agent, "_debug_trace", None)
    if not isinstance(trace, DebugTrace) or trace.stopped:
        return await request_with_phase_usage(agent, phase, client, send)
    call_id = uuid.uuid4().hex
    start = time.monotonic()
    trace.emit("llm.request", phase=phase, call_id=call_id,
               model=getattr(client, "model", None), **request_view())
    try:
        result = await request_with_phase_usage(agent, phase, client, send)
    except BaseException as exc:
        trace.emit("llm.error", phase=phase, call_id=call_id,
                   error_type=type(exc).__name__, duration_ms=round((time.monotonic()-start)*1000))
        raise
    usage = getattr(client, "last_usage", None)
    trace.emit("llm.response", phase=phase, call_id=call_id, message=response_view(result),
               duration_ms=round((time.monotonic()-start)*1000),
               usage={key: getattr(usage, key, None) for key in ("input_tokens", "output_tokens", "total_tokens")})
    return result


def trace_mcp_result(agent: Any, result: Any, **metadata: Any) -> None:
    """Capture the original MCP response before host compression or mutation."""
    trace = getattr(agent, "_debug_trace", None)
    if not isinstance(trace, DebugTrace) or trace.stopped:
        return
    try:
        # Only the tool response, not the transport envelope or credentials.
        dump = getattr(result, "model_dump", None)
        if callable(dump):
            payload = dump(mode="json", by_alias=True)
        else:
            payload = {
                "structuredContent": getattr(result, "structuredContent", None),
                "content": [{"text": item.text} for item in getattr(result, "content", ())
                            if isinstance(getattr(item, "text", None), str)],
                "isError": bool(getattr(result, "isError", False)),
            }
        trace.emit("tool.raw_result", result=payload, **metadata)
    except Exception as exc:
        trace.emit("tool.raw_result_unavailable", error_type=type(exc).__name__, **metadata)

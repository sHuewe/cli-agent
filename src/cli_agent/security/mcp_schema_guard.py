"""Process-isolated JSON Schema validation for untrusted MCP data.

JSON Schema validation can become computationally expensive even when all regexes
are handled by RE2. Runtime MCP schema checks therefore execute ``jsonschema`` in
a persistent disposable Python worker. The worker is started once, but every
validation request still has a hard wall-clock timeout; a timed-out or broken
worker is killed and replaced on the next request.
"""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import logging
import os
import queue
# Worker isolates expensive untrusted schema validation from the agent.
import subprocess  # nosec B404
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any, Callable, TypeVar

MCP_SCHEMA_WORKER_START_TIMEOUT_SECONDS = 10.0
MCP_SCHEMA_METADATA_TIMEOUT_SECONDS = 5.0
MCP_SCHEMA_ARGUMENT_TIMEOUT_SECONDS = 3.0
MAX_MCP_SCHEMA_WORKER_REQUEST_BYTES = 64_000_000
MAX_MCP_SCHEMA_WORKER_RESPONSE_BYTES = 64_000
MAX_MCP_VALIDATION_ERROR_CHARS = 8_000
MAX_MCP_SCHEMA_PARENT_NODES = 25_000
MAX_MCP_SCHEMA_PARENT_DEPTH = 128
MAX_MCP_SCHEMA_VALIDATOR_CACHE_ENTRIES = 32

_WORKER_ENV_NAMES = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "PYTHONIOENCODING",
)

# This cache is only used by the validator worker. Each entry stores the
# canonical schema text together with its already checked validator. Keeping the
# canonical text guards against the (extremely unlikely) possibility of a digest
# collision while the fixed entry count keeps memory bounded.
_WORKER_VALIDATOR_CACHE: OrderedDict[str, tuple[str, Any]] = OrderedDict()


def _worker_environment() -> dict[str, str]:
    environment = {
        name: os.environ[name]
        for name in _WORKER_ENV_NAMES
        if os.environ.get(name) is not None
    }
    environment["PYTHONSAFEPATH"] = "1"
    return environment


def _validate_parent_structure(value: Any, *, label: str) -> None:
    """Bound work done before the untrusted value reaches the worker."""

    nodes = 0
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if nodes > MAX_MCP_SCHEMA_PARENT_NODES:
            raise RuntimeError(
                f"{label} exceeds the node limit "
                f"({nodes} > {MAX_MCP_SCHEMA_PARENT_NODES})."
            )
        if depth > MAX_MCP_SCHEMA_PARENT_DEPTH:
            raise RuntimeError(
                f"{label} exceeds the depth limit "
                f"({depth} > {MAX_MCP_SCHEMA_PARENT_DEPTH})."
            )
        if isinstance(current, dict):
            stack.extend((child, depth + 1) for child in current.values())
        elif isinstance(current, list):
            stack.extend((child, depth + 1) for child in current)


def _truncate_validation_error(message: str | None) -> str | None:
    """Keep schema rejections useful without overflowing the worker response."""

    if message is None or len(message) <= MAX_MCP_VALIDATION_ERROR_CHARS:
        return message
    marker = " … [validation error truncated] … "
    remaining = MAX_MCP_VALIDATION_ERROR_CHARS - len(marker)
    head = remaining // 2
    tail = remaining - head
    return f"{message[:head]}{marker}{message[-tail:]}"


def _decode_worker_response(raw: bytes, *, operation: str) -> dict[str, Any]:
    if len(raw) > MAX_MCP_SCHEMA_WORKER_RESPONSE_BYTES:
        raise RuntimeError(f"{operation} returned an unexpectedly large response.")
    try:
        response = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{operation} did not return a valid response.") from exc
    if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
        raise RuntimeError(f"{operation} did not return a valid response.")
    if not response["ok"]:
        message = response.get("error")
        if not isinstance(message, str) or not message:
            message = f"{operation} ist fehlgeschlagen."
        raise RuntimeError(message)
    return response


def _timeout_error(operation: str, timeout_seconds: float) -> RuntimeError:
    return RuntimeError(
        f"{operation} exceeds the time limit of "
        f"{timeout_seconds:g} seconds."
    )


class _PersistentSchemaWorker:
    """Serialize requests through one reusable process with per-call deadlines."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._responses: queue.Queue[bytes | None] | None = None
        self._reader: threading.Thread | None = None
        self._owner_pid = os.getpid()

    @staticmethod
    def _reader_loop(
        process: subprocess.Popen[bytes],
        responses: queue.Queue[bytes | None],
    ) -> None:
        stdout = process.stdout
        if stdout is None:
            responses.put(None)
            return
        try:
            while True:
                line = stdout.readline(MAX_MCP_SCHEMA_WORKER_RESPONSE_BYTES + 2)
                if not line:
                    break
                responses.put(line)
        except (OSError, ValueError):
            pass
        finally:
            responses.put(None)

    def _discard_inherited_state_unlocked(self) -> None:
        """Drop inherited pipe handles without killing the parent's worker."""

        process = self._process
        if process is not None:
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass
        self._process = None
        self._responses = None
        self._reader = None
        self._owner_pid = os.getpid()

    def _after_fork_child(self) -> None:
        """Reset synchronization and worker state in a forked child process."""

        # A mutex may have been held by a thread that does not exist in the
        # child. Never acquire the inherited lock here; replace it first.
        self._lock = threading.Lock()
        self._discard_inherited_state_unlocked()

    def _discard_inherited_state_locked(self) -> None:
        """Fallback PID check for environments without register_at_fork()."""

        if self._owner_pid != os.getpid():
            self._discard_inherited_state_unlocked()

    def _stop_locked(self) -> None:
        process = self._process
        self._process = None
        self._responses = None
        self._reader = None
        if process is None:
            return
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

    def _start_locked(self) -> None:
        self._discard_inherited_state_locked()
        process = self._process
        if process is not None and process.poll() is None:
            return
        self._stop_locked()

        try:
            # Fixed module and interpreter, no shell; reduced environment
            # with PYTHONSAFEPATH. Untrusted JSON crosses stdin, not argv.
            process = subprocess.Popen(  # nosec B603
                [sys.executable, "-m", "cli_agent.security.mcp_schema_guard"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                env=_worker_environment(),
            )
        except OSError as exc:
            raise RuntimeError(
                "MCP-JSON-Schema-Worker konnte nicht gestartet werden."
            ) from exc

        responses: queue.Queue[bytes | None] = queue.Queue()
        reader = threading.Thread(
            target=self._reader_loop,
            args=(process, responses),
            name="cli-agent-mcp-schema-worker-reader",
            daemon=True,
        )
        self._process = process
        self._responses = responses
        self._reader = reader
        reader.start()

        try:
            ready = responses.get(timeout=MCP_SCHEMA_WORKER_START_TIMEOUT_SECONDS)
        except queue.Empty as exc:
            self._stop_locked()
            raise RuntimeError(
                "MCP JSON Schema worker exceeded the startup timeout of "
                f"{MCP_SCHEMA_WORKER_START_TIMEOUT_SECONDS:g} seconds."
            ) from exc

        if ready is None:
            self._stop_locked()
            raise RuntimeError("MCP-JSON-Schema-Worker wurde unerwartet beendet.")
        try:
            handshake = json.loads(ready.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            self._stop_locked()
            raise RuntimeError(
                "MCP JSON Schema worker did not provide a valid startup handshake."
            ) from exc
        if handshake != {"ready": True}:
            self._stop_locked()
            raise RuntimeError(
                "MCP JSON Schema worker did not provide a valid startup handshake."
            )

    def _write_payload_locked(
        self,
        process: subprocess.Popen[bytes],
        payload: bytes,
        *,
        deadline: float,
        operation: str,
        timeout_seconds: float,
    ) -> bool:
        """Write one request without allowing pipe backpressure past the deadline."""

        stdin = process.stdin
        if stdin is None:
            return False
        completed: queue.Queue[BaseException | None] = queue.Queue(maxsize=1)

        def writer() -> None:
            error: BaseException | None = None
            try:
                message = payload + b"\n"
                offset = 0
                while offset < len(message):
                    written = stdin.write(message[offset:])
                    if written is None or written <= 0:
                        raise BrokenPipeError(
                            "JSON-Schema-Worker-Pipe akzeptiert keine weiteren Daten."
                        )
                    offset += written
                stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                error = exc
            try:
                completed.put_nowait(error)
            except queue.Full:  # pragma: no cover - defensive
                pass

        thread = threading.Thread(
            target=writer,
            name="cli-agent-mcp-schema-worker-writer",
            daemon=True,
        )
        thread.start()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._stop_locked()
            raise _timeout_error(operation, timeout_seconds)
        try:
            error = completed.get(timeout=remaining)
        except queue.Empty as exc:
            # Killing/closing the worker unblocks a writer stuck on pipe
            # backpressure. The daemon thread is then harmless even if shutdown
            # takes a moment on a particular platform.
            self._stop_locked()
            raise _timeout_error(operation, timeout_seconds) from exc
        if error is not None:
            self._stop_locked()
            return False
        return True

    def request(
        self,
        request: dict[str, Any],
        *,
        timeout_seconds: float,
        operation: str,
    ) -> dict[str, Any]:
        _validate_parent_structure(request, label=operation)
        try:
            payload = json.dumps(
                request,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
            raise RuntimeError(
                f"{operation}: Validierungsdaten sind nicht sicher serialisierbar."
            ) from exc

        if len(payload) > MAX_MCP_SCHEMA_WORKER_REQUEST_BYTES:
            raise RuntimeError(
                f"{operation}: validation data exceed the process limit "
                f"({len(payload)} > {MAX_MCP_SCHEMA_WORKER_REQUEST_BYTES} Bytes)."
            )

        # Worker startup has its own bounded timeout because interpreter/import
        # startup is intentionally excluded from the short validation budget.
        # Waiting behind another validation, request transmission and response
        # processing all consume the per-request budget.
        wait_started = time.monotonic()
        if not self._lock.acquire(timeout=max(timeout_seconds, 0.0)):
            raise _timeout_error(operation, timeout_seconds)
        lock_wait = time.monotonic() - wait_started
        try:
            self._discard_inherited_state_locked()
            self._start_locked()
            deadline = time.monotonic() + max(timeout_seconds - lock_wait, 0.0)

            for attempt in range(2):
                process = self._process
                responses = self._responses
                if process is None or responses is None:
                    self._stop_locked()
                    raise RuntimeError(
                        f"{operation}: JSON Schema worker is unavailable."
                    )
                if self._write_payload_locked(
                    process,
                    payload,
                    deadline=deadline,
                    operation=operation,
                    timeout_seconds=timeout_seconds,
                ):
                    break
                if attempt:
                    raise RuntimeError(
                        f"{operation}: JSON-Schema-Worker wurde unerwartet beendet."
                    )
                self._start_locked()
            else:  # pragma: no cover - defensive
                raise RuntimeError(
                    f"{operation}: JSON Schema worker is unavailable."
                )

            responses = self._responses
            if responses is None:
                self._stop_locked()
                raise RuntimeError(
                    f"{operation}: JSON Schema worker is unavailable."
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._stop_locked()
                raise _timeout_error(operation, timeout_seconds)
            try:
                raw = responses.get(timeout=remaining)
            except queue.Empty as exc:
                self._stop_locked()
                raise _timeout_error(operation, timeout_seconds) from exc

            if raw is None:
                self._stop_locked()
                raise RuntimeError(f"{operation} wurde unerwartet beendet.")
            try:
                return _decode_worker_response(raw, operation=operation)
            except RuntimeError:
                # A malformed/oversized protocol response makes the stream
                # untrustworthy; discard the process before propagating.
                self._stop_locked()
                raise
        finally:
            self._lock.release()

    def close(self) -> None:
        with self._lock:
            self._discard_inherited_state_locked()
            self._stop_locked()


_SCHEMA_WORKER = _PersistentSchemaWorker()
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_SCHEMA_WORKER._after_fork_child)


def close_schema_worker() -> None:
    """Stop the reusable validator worker, primarily for shutdown/tests."""

    _SCHEMA_WORKER.close()


atexit.register(close_schema_worker)


def _run_worker(
    request: dict[str, Any],
    *,
    timeout_seconds: float,
    operation: str,
) -> dict[str, Any]:
    return _SCHEMA_WORKER.request(
        request,
        timeout_seconds=timeout_seconds,
        operation=operation,
    )


def validate_mcp_server_metadata(
    *,
    server_name: str,
    instructions: str | None,
    tools: list[Any],
) -> None:
    """Apply cheap parent-side limits, then validate schemas in the worker."""

    from cli_agent.security import mcp_limits

    if instructions is not None and len(instructions) > mcp_limits.MAX_MCP_INSTRUCTIONS_CHARS:
        raise RuntimeError(
            f"MCP-Server {server_name!r} provides oversized instructions "
            f"({len(instructions)} > {mcp_limits.MAX_MCP_INSTRUCTIONS_CHARS} characters)."
        )
    if len(tools) > mcp_limits.MAX_MCP_TOOLS_PER_SERVER:
        raise RuntimeError(
            f"MCP-Server {server_name!r} bietet zu viele Tools an "
            f"({len(tools)} > {mcp_limits.MAX_MCP_TOOLS_PER_SERVER})."
        )

    total_metadata_chars = 0
    seen_tool_names: set[str] = set()
    schemas: list[dict[str, Any]] = []
    for tool in tools:
        tool_name = str(getattr(tool, "name", "<unbekannt>"))
        if any(0xD800 <= ord(character) <= 0xDFFF for character in tool_name):
            raise RuntimeError(
                f"MCP-Server {server_name!r} provides a tool name containing "
                "an invalid Unicode surrogate."
            )
        if len(tool_name) > mcp_limits.MAX_MCP_TOOL_NAME_CHARS:
            raise RuntimeError(
                f"MCP-Server {server_name!r} liefert einen zu langen Toolnamen "
                f"({len(tool_name)} > {mcp_limits.MAX_MCP_TOOL_NAME_CHARS} characters)."
            )
        if tool_name in seen_tool_names:
            raise RuntimeError(
                f"MCP-Server {server_name!r} bietet den Toolnamen {tool_name!r} mehrfach an."
            )
        seen_tool_names.add(tool_name)

        description = str(getattr(tool, "description", None) or "")
        if len(description) > mcp_limits.MAX_MCP_TOOL_DESCRIPTION_CHARS:
            raise RuntimeError(
                f"MCP-Tool {server_name}__{tool_name} has an oversized description "
                f"({len(description)} > {mcp_limits.MAX_MCP_TOOL_DESCRIPTION_CHARS} characters)."
            )
        schema = getattr(tool, "inputSchema", {})
        if not isinstance(schema, dict):
            raise RuntimeError(
                f"MCP-Tool {server_name}__{tool_name} liefert kein JSON-Objekt als Input-Schema."
            )
        _validate_parent_structure(
            schema,
            label=f"MCP-Tool {server_name}__{tool_name}: Input-Schema",
        )
        try:
            schema_text = json.dumps(
                schema,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
            raise RuntimeError(
                f"MCP-Tool {server_name}__{tool_name} does not provide a valid serializable schema."
            ) from exc
        if len(schema_text) > mcp_limits.MAX_MCP_TOOL_SCHEMA_CHARS:
            raise RuntimeError(
                f"MCP-Tool {server_name}__{tool_name} has an oversized schema "
                f"({len(schema_text)} > {mcp_limits.MAX_MCP_TOOL_SCHEMA_CHARS} characters)."
            )
        total_metadata_chars += len(description) + len(schema_text)
        if total_metadata_chars > mcp_limits.MAX_MCP_TOTAL_TOOL_METADATA_CHARS:
            raise RuntimeError(
                f"MCP-Server {server_name!r} liefert insgesamt zu viele Tool-Metadaten "
                f"({total_metadata_chars} > {mcp_limits.MAX_MCP_TOTAL_TOOL_METADATA_CHARS} characters)."
            )
        schemas.append(
            {
                "tool_name": f"{server_name}__{tool_name}",
                "schema": schema,
            }
        )

    if schemas:
        _run_worker(
            {"operation": "validate_schemas", "schemas": schemas},
            timeout_seconds=MCP_SCHEMA_METADATA_TIMEOUT_SECONDS,
            operation=f"MCP-Server {server_name!r}: JSON Schema validation",
        )


def validate_mcp_tool_arguments(
    *,
    tool_name: str,
    schema: dict[str, Any],
    arguments: dict[str, Any],
) -> str | None:
    _validate_parent_structure(
        schema,
        label=f"MCP-Tool {tool_name}: Input-Schema",
    )
    _validate_parent_structure(
        arguments,
        label=f"MCP-Tool {tool_name}: Argumente",
    )
    response = _run_worker(
        {
            "operation": "validate_arguments",
            "tool_name": tool_name,
            "schema": schema,
            "arguments": arguments,
        },
        timeout_seconds=MCP_SCHEMA_ARGUMENT_TIMEOUT_SECONDS,
        operation=f"MCP-Tool {tool_name}: JSON-Schema-Validierung",
    )
    validation_error = response.get("validation_error")
    if validation_error is not None and not isinstance(validation_error, str):
        raise RuntimeError(
            f"MCP-Tool {tool_name}: JSON Schema validation returned "
            "an invalid response."
        )
    return validation_error


# Exactly one admitted async validation per process. Do not enqueue an
# unbounded number of requests (or threads waiting on the worker mutex).
# A cancelled awaiter never releases admission while its validation runs.
_T = TypeVar("_T")
_ASYNC_ADMISSION = threading.BoundedSemaphore(1)
_ASYNC_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cli-agent-schema")


def _reset_async_worker_after_fork() -> None:
    global _ASYNC_ADMISSION, _ASYNC_EXECUTOR
    _ASYNC_ADMISSION = threading.BoundedSemaphore(1)
    _ASYNC_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cli-agent-schema")


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_async_worker_after_fork)


async def _validate_async(
    validate: Callable[[], _T], *, timeout_seconds: float, operation: str,
) -> _T:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    admission = _ASYNC_ADMISSION
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise _timeout_error(operation, timeout_seconds)
        if admission.acquire(blocking=False):
            break
        # Admission wait is cancellable and bounded; no executor job yet.
        await asyncio.sleep(min(0.02, remaining))
    try:
        # The synchronous guard retains its own startup/validation deadlines.
        # Release only when the underlying concurrent future actually finishes.
        future = _ASYNC_EXECUTOR.submit(validate)
    except BaseException:
        admission.release()
        raise
    future.add_done_callback(lambda _: admission.release())
    # asyncio cancellation cancels an unstarted future, but cannot interrupt a
    # running validation. Its result is discarded and no tool is dispatched.
    return await asyncio.wrap_future(future)


async def validate_mcp_server_metadata_async(
    *, server_name: str, instructions: str | None, tools: list[Any],
) -> None:
    await _validate_async(
        partial(validate_mcp_server_metadata, server_name=server_name,
                instructions=instructions, tools=tools),
        timeout_seconds=MCP_SCHEMA_METADATA_TIMEOUT_SECONDS,
        operation="MCP metadata validation admission",
    )


async def validate_mcp_tool_arguments_async(
    *, tool_name: str, schema: dict[str, Any], arguments: dict[str, Any],
) -> str | None:
    return await _validate_async(
        partial(validate_mcp_tool_arguments, tool_name=tool_name,
                schema=schema, arguments=arguments),
        timeout_seconds=MCP_SCHEMA_ARGUMENT_TIMEOUT_SECONDS,
        operation="MCP argument validation admission",
    )


def check_draft202012_schemas(schemas: list[dict[str, Any]]) -> None:
    """Check generic frontend schemas with the existing isolated worker."""
    if schemas:
        _run_worker(
            {"operation": "check_draft202012_schemas", "schemas": schemas},
            timeout_seconds=MCP_SCHEMA_METADATA_TIMEOUT_SECONDS,
            operation="Frontend tool JSON Schema validation",
        )


async def check_draft202012_schemas_async(schemas: list[dict[str, Any]]) -> None:
    if schemas:
        await _validate_async(
            partial(check_draft202012_schemas, schemas),
            timeout_seconds=MCP_SCHEMA_METADATA_TIMEOUT_SECONDS,
            operation="Frontend tool schema validation admission",
        )


def _canonical_schema_text(schema: dict[str, Any]) -> str:
    return json.dumps(
        schema,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _worker_schema_validator(
    schema: dict[str, Any],
    *,
    tool_name: str,
):
    """Return a checked validator from the worker-local bounded LRU cache."""

    from cli_agent.security import mcp_limits

    schema_text = _canonical_schema_text(schema)
    digest = hashlib.sha256(schema_text.encode("utf-8")).hexdigest()
    cached = _WORKER_VALIDATOR_CACHE.get(digest)
    if cached is not None and cached[0] == schema_text:
        _WORKER_VALIDATOR_CACHE.move_to_end(digest)
        return cached[1]

    validator = mcp_limits._schema_validator(schema, tool_name=tool_name)
    _WORKER_VALIDATOR_CACHE[digest] = (schema_text, validator)
    _WORKER_VALIDATOR_CACHE.move_to_end(digest)
    while len(_WORKER_VALIDATOR_CACHE) > MAX_MCP_SCHEMA_VALIDATOR_CACHE_ENTRIES:
        _WORKER_VALIDATOR_CACHE.popitem(last=False)
    return validator


def _handle_request(request: Any) -> dict[str, Any]:
    from cli_agent.security import mcp_limits

    if not isinstance(request, dict):
        raise RuntimeError("Invalid JSON Schema worker request.")

    operation = request.get("operation")
    if operation == "validate_schemas":
        schemas = request.get("schemas")
        if not isinstance(schemas, list):
            raise RuntimeError("Invalid JSON Schema worker request.")
        for item in schemas:
            if not isinstance(item, dict):
                raise RuntimeError("Invalid JSON Schema worker request.")
            tool_name = item.get("tool_name")
            schema = item.get("schema")
            if not isinstance(tool_name, str) or not isinstance(schema, dict):
                raise RuntimeError("Invalid JSON Schema worker request.")
            _worker_schema_validator(schema, tool_name=tool_name)
        return {"ok": True}

    if operation == "check_draft202012_schemas":
        from jsonschema import Draft202012Validator
        schemas = request.get("schemas")
        if not isinstance(schemas, list) or any(not isinstance(schema, dict) for schema in schemas):
            raise RuntimeError("Invalid frontend schema request.")
        for schema in schemas:
            Draft202012Validator.check_schema(schema)
        return {"ok": True}

    if operation == "validate_arguments":
        tool_name = request.get("tool_name")
        schema = request.get("schema")
        arguments = request.get("arguments")
        if (
            not isinstance(tool_name, str)
            or not isinstance(schema, dict)
            or not isinstance(arguments, dict)
        ):
            raise RuntimeError("Invalid JSON Schema worker request.")
        validator = _worker_schema_validator(schema, tool_name=tool_name)
        validation_error = mcp_limits.validate_mcp_tool_arguments(
            tool_name=tool_name,
            schema=schema,
            arguments=arguments,
            validator=validator,
            redact_values=True,
        )
        return {
            "ok": True,
            "validation_error": _truncate_validation_error(validation_error),
        }

    raise RuntimeError("Unbekannte JSON-Schema-Worker-Operation.")


def _encode_worker_response(response: dict[str, Any]) -> bytes:
    encoded = json.dumps(response, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_MCP_SCHEMA_WORKER_RESPONSE_BYTES:
        encoded = json.dumps(
            {
                "ok": False,
                "error": "JSON Schema worker response exceeds the limit.",
            }
        ).encode("utf-8")
    return encoded


def _worker_main() -> int:
    logging.disable(logging.CRITICAL)

    # Import expensive validator dependencies before the readiness handshake.
    # Startup time is deliberately separate from per-validation deadlines.
    try:
        from cli_agent.security import mcp_limits as _mcp_limits  # noqa: F401
    except Exception:
        return 1

    sys.stdout.buffer.write(b'{"ready":true}\n')
    sys.stdout.buffer.flush()

    while True:
        raw = sys.stdin.buffer.readline(MAX_MCP_SCHEMA_WORKER_REQUEST_BYTES + 2)
        if not raw:
            return 0
        if len(raw) > MAX_MCP_SCHEMA_WORKER_REQUEST_BYTES + 1:
            return 1
        if not raw.endswith(b"\n"):
            return 1

        try:
            request = json.loads(raw[:-1].decode("utf-8"))
            response = _handle_request(request)
        except RuntimeError as exc:
            response = {"ok": False, "error": str(exc)}
        except (
            UnicodeError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
            RecursionError,
        ):
            response = {
                "ok": False,
                "error": "Invalid JSON Schema worker request.",
            }
        except Exception:
            # Do not expose parser/validator internals or argument content.
            response = {
                "ok": False,
                "error": "JSON-Schema-Worker ist fehlgeschlagen.",
            }

        sys.stdout.buffer.write(_encode_worker_response(response) + b"\n")
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    raise SystemExit(_worker_main())

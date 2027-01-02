"""Session-scoped workspace artifacts for opt-in MCP tool results.

The MCP server controls the metadata shown to the model, but never a target
filename or a filesystem operation. Only files created by this store are
eligible for cleanup.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat as stat_module
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from cli_agent.settings.config import McpServerConfig
from cli_agent.platform.os_operations import AllowedPath, Workspace, WorkspaceError, WorkspaceOptions
from cli_agent.security.filesystem_security import path_entry_is_symlink_or_reparse, read_bounded_regular_file

logger = logging.getLogger("cli_agent.security.mcp_result_artifacts")

ONLY_METADATA_TO_LLM_KEY = "io.github.shuewe.cli-agent/only_metadata_to_llm"
METADATA_FOR_LLM_KEY = "io.github.shuewe.cli-agent/meta_data_for_llm"
MAX_ARTIFACT_BYTES = 20_000_000
MAX_SESSION_ARTIFACT_BYTES = 200_000_000
MAX_MODEL_METADATA_CHARS = 100_000
MAX_ARTIFACT_REGISTRY_BYTES = 16 * 1024 * 1024


class ArtifactError(RuntimeError):
    """An opted-in tool result cannot safely be represented as an artifact."""


@dataclass(frozen=True)
class _ArtifactRegistration:
    identity: tuple[int, int]
    size: int
    sha256: bytes


def _read_verified_file(workspace: Workspace, path: Path, registration: _ArtifactRegistration) -> bytes:
    relative = path.relative_to(workspace.directory).as_posix()
    workspace._reject_protected_read(path)
    # Reuse the pinned bounded descriptor reader: identity, regular type,
    # link count and maximum size are checked on the actual opened object.
    # The digest authenticates the bytes we return, not just its pathname.
    try:
        payload = read_bounded_regular_file(
            workspace.directory, relative,
            max_bytes=max(1, registration.size),
            expected_identity=registration.identity,
        )
    except (OSError, ValueError) as exc:
        raise ArtifactError("Session artifact was modified or is unavailable.") from exc
    if len(payload) != registration.size or hashlib.sha256(payload).digest() != registration.sha256:
        raise ArtifactError("Session artifact was modified.")
    return payload


class RegisteredArtifactReader:
    """Worker-side, read-only view of host-authenticated current artifacts.

    Registry transport is private and fixed by the host, never a tool argument.
    Only exact workspace_path references are accepted. Ordinary workspace file
    access (if enabled) is handled separately, with no private-directory grant.
    """

    def __init__(self, workspace: Workspace, registry_file: Path) -> None:
        # Do not let a generic workspace path grant act as a registry root.
        grants = workspace.allowed_paths
        if (len(grants) != 1 or grants[0].access != "read"
                or grants[0].path.parent != workspace.directory / ".cli-agent"
                or not grants[0].path.name.startswith("mcp-data-")):
            raise ArtifactError("Invalid session artifact root.")
        self.workspace = workspace
        self.directory = grants[0].path
        self.registry_file = registry_file

    def read(self, relative: str) -> bytes | None:
        try:
            with self.registry_file.open("rb") as handle:
                raw = handle.read(MAX_ARTIFACT_REGISTRY_BYTES + 1)
            if len(raw) > MAX_ARTIFACT_REGISTRY_BYTES:
                raise ValueError("Oversized registry")
            entries = json.loads(raw)
            entry = entries.get(relative)
            if entry is None:
                return None
            registration = _ArtifactRegistration(
                tuple(entry["identity"]), entry["size"], bytes.fromhex(entry["sha256"]),
            )
            if (len(registration.identity) != 2 or not 0 <= registration.size <= MAX_ARTIFACT_BYTES
                    or len(registration.sha256) != 32):
                raise ValueError("Invalid registration")
            path = self.workspace.resolve_direct_path(relative)
            if path.parent != self.directory or relative != path.relative_to(self.workspace.directory).as_posix():
                raise ValueError("Artifact is outside its registered session root.")
            return _read_verified_file(self.workspace, path, registration)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, WorkspaceError, ArtifactError):
            raise ArtifactError("Registered session artifact is unavailable or modified.") from None


def _protected_paths(servers: tuple[McpServerConfig, ...]) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Honor the path restrictions of all configured built-in workspace MCPs."""
    protected: list[Path] = []
    mutation_protected: list[Path] = []
    for server in servers:
        if server.name not in {"os", "data"} or not server.built_in:
            continue
        arguments = tuple(server.literal_args)
        for index, value in enumerate(arguments[:-1]):
            if value == "--protected-path":
                protected.append(Path(arguments[index + 1]))
            elif value == "--mutation-protected-path":
                mutation_protected.append(Path(arguments[index + 1]))
    return tuple(protected), tuple(mutation_protected)


class McpResultArtifacts:
    def __init__(self, workspace_directory: Path, servers: tuple[McpServerConfig, ...]) -> None:
        protected, mutation_protected = _protected_paths(servers)
        self.session_directory = workspace_directory.resolve() / ".cli-agent" / f"mcp-data-{uuid.uuid4().hex[:16]}"
        self.workspace = Workspace.from_directory(
            workspace_directory,
            McpServerConfig(name="artifact", command="unused", built_in=True),
            protected_paths=protected,
            mutation_protected_paths=mutation_protected,
            # Reject a hostile symlinked .cli-agent parent on first use,
            # without blocking agent construction for unrelated operations.
            allowed_paths=(
                () if path_entry_is_symlink_or_reparse(workspace_directory.resolve() / ".cli-agent")
                else (AllowedPath(self.session_directory, "write"),)
            ),
        )
        # Workspace imports must never inherit the private registry grant.
        # Preserve the same validated root and protected-path policy.
        self.import_workspace = replace(self.workspace, allowed_paths=())
        self._directory: Path | None = None
        self._directory_identity: tuple[int, int] | None = None
        self._files: dict[Path, _ArtifactRegistration] = {}
        self._bytes_written = 0
        self._memory_files: dict[str, bytes] = {}

    def save_binary_batch(self, files: dict[str, bytes]) -> dict[str, str]:
        """Register sandbox results without granting workspace write access."""
        if (len(files) + len(self._memory_files) > 512
                or any(not isinstance(data, bytes) or len(data) > MAX_ARTIFACT_BYTES
                       for data in files.values())
                or self._bytes_written + sum(map(len, files.values())) > MAX_SESSION_ARTIFACT_BYTES):
            raise ArtifactError("Sandbox artifacts exceed the session quota.")
        identifiers = {name: "sandbox-artifact/" + uuid.uuid4().hex for name in files}
        self._memory_files.update({identifiers[name]: data for name, data in files.items()})
        self._bytes_written += sum(map(len, files.values()))
        return identifiers

    def _artifact_writer(self, path: Path, *, directory: bool = False) -> Workspace:
        """Grant exactly one host-selected artifact target; never expose global write."""
        if (directory and path != self.session_directory) or (
            not directory and path.parent != self.session_directory
        ):
            raise ArtifactError("Artifact write target is outside the session directory.")
        # Keep the original read-only workspace for readers/sandbox imports.
        # All existing protected paths and the fixed allowed-path exception
        # are retained; only this explicit target can be mutated.
        return replace(
            self.workspace,
            config=WorkspaceOptions(writable=True),
            scoped_write_files=() if directory else (path,),
            scoped_mkdir_dirs=(path,) if directory else (),
        )

    def _ensure_directory(self) -> Path:
        if self._directory is not None:
            relative = self._directory.relative_to(self.workspace.directory).as_posix()
            safe_path = self.workspace.resolve_direct_path(relative)
            stat = safe_path.stat(follow_symlinks=False)
            if (stat.st_dev, stat.st_ino) != self._directory_identity:
                raise ArtifactError("Storage directory was replaced during the session.")
            return self._directory
        relative = self.session_directory.relative_to(self.workspace.directory).as_posix()
        self._artifact_writer(
            self.session_directory, directory=True
        )._reject_protected_mutation(self.session_directory, directory=True)
        parent = self.workspace.directory / ".cli-agent"
        if parent.exists():
            # Refuse symlinks/junctions or an ordinary file at the parent.
            self.workspace.resolve_direct_path(".cli-agent")
            if not parent.is_dir():
                raise ArtifactError(".cli-agent ist kein Verzeichnis.")
        else:
            self.workspace.resolve_direct_path(".cli-agent", must_exist=False)
            parent.mkdir(mode=0o700)
        path = self.workspace.resolve_direct_path(relative, must_exist=False)
        self._artifact_writer(path, directory=True)._reject_protected_mutation(
            path, directory=True,
        )
        try:
            path.mkdir(mode=0o700)
        except FileExistsError as exc:
            # Cleanup may deliberately preserve a replaced/user-owned file.
            # A directory that was previously ours can be reused only when
            # its original filesystem identity still matches.
            stat = path.stat(follow_symlinks=False)
            if (not path.is_dir() or self._directory_identity is None
                    or (stat.st_dev, stat.st_ino) != self._directory_identity):
                raise ArtifactError("Session-Artefaktordner wurde ersetzt.") from exc
        stat = path.stat(follow_symlinks=False)
        self._directory = path
        self._directory_identity = (stat.st_dev, stat.st_ino)
        return path

    def save(self, raw_result_text: str, *, structured: bool, text_format: str | None = None) -> str:
        try:
            encoded = raw_result_text.encode("utf-8")
        except UnicodeError as exc:
            raise ArtifactError("MCP dataset contains invalid Unicode text.") from exc
        if len(encoded) > MAX_ARTIFACT_BYTES:
            raise ArtifactError("MCP dataset exceeds the file size limit.")
        if self._bytes_written + len(encoded) > MAX_SESSION_ARTIFACT_BYTES:
            raise ArtifactError("MCP data for this session exceed the total quota.")

        directory = self._ensure_directory()
        # Only a fixed extension may be selected; MCP metadata never controls
        # the directory or basename. Text Markdown can be consumed by Data MCP.
        suffix = ".json" if structured else ".md" if text_format == "markdown" else ".txt"
        relative = (directory / f"r-{uuid.uuid4().hex[:16]}{suffix}")
        relative_name = relative.relative_to(self.workspace.directory).as_posix()
        path = self._artifact_writer(relative).resolve_writable_file(relative_name)
        try:
            self._write_registered(path, encoded)
        except OSError as exc:
            raise ArtifactError("MCP-Datensatz konnte nicht im Workspace gespeichert werden.") from exc
        logger.info("mcp_result_artifact_created path=%s bytes=%d", relative_name, len(encoded))
        return relative_name

    def metadata_result(self, result: Any, raw_result_text: str) -> str | None:
        meta = getattr(result, "meta", None)
        if not isinstance(meta, dict) or meta.get(ONLY_METADATA_TO_LLM_KEY) is not True:
            return None

        metadata = meta.get(METADATA_FOR_LLM_KEY)
        if not isinstance(metadata, dict):
            raise ArtifactError(f"MCP-_meta.{METADATA_FOR_LLM_KEY} muss ein JSON-Objekt sein.")
        try:
            metadata_text = json.dumps(metadata, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise ArtifactError("MCP metadata contain invalid JSON values.") from exc
        if len(metadata_text) > MAX_MODEL_METADATA_CHARS:
            raise ArtifactError("MCP metadata for the LLM are too large.")

        structured_payload = getattr(result, "structuredContent", None)
        export_format = metadata.get("export_format")
        if export_format in {"csv", "json", "markdown"}:
            if not isinstance(structured_payload, dict) or set(structured_payload) != {"export_content"}:
                raise ArtifactError("Export artifact does not contain a valid export format.")
            raw_export = structured_payload["export_content"]
            if not isinstance(raw_export, str):
                raise ArtifactError("Export-Artefakt muss Text enthalten.")
            path = self.save_export(raw_export, export_format)
        else:
            path = self.save(
                raw_result_text,
                structured=structured_payload is not None,
                text_format="markdown" if metadata.get("format") == "markdown" else None,
            )
        # workspace_path is reserved for the agent's verified, relative path.
        model_metadata = {**metadata, "workspace_path": path}
        return json.dumps(model_metadata, ensure_ascii=False, allow_nan=False)

    def save_export(self, content: str, suffix: str) -> str:
        """Store generated export bytes, without exposing them in the model response."""
        if suffix not in {"csv", "json", "markdown"}:
            raise ArtifactError("Unsupported export format.")
        raw = content.encode("utf-8")
        if len(raw) > MAX_ARTIFACT_BYTES or self._bytes_written + len(raw) > MAX_SESSION_ARTIFACT_BYTES:
            raise ArtifactError("Export exceeds the artifact limit.")
        directory = self._ensure_directory()
        extension = "md" if suffix == "markdown" else suffix
        relative = (directory / f"export-{uuid.uuid4().hex[:16]}.{extension}").relative_to(self.workspace.directory).as_posix()
        path = self._artifact_writer(self.workspace.directory / relative).resolve_writable_file(relative)
        self._write_registered(path, raw)
        return relative

    def _write_registered(self, path: Path, payload: bytes) -> None:
        # Exclusive creation prevents overwriting an existing user file. Charge
        # the attempted bytes even on I/O failure; do not register partial files
        # or retry without counting them against the session quota.
        with path.open("xb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat_module.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                raise ArtifactError("Invalid artifact file.")
            self._bytes_written += len(payload)
            if handle.write(payload) != len(payload):
                raise ArtifactError("Incomplete artifact write.")
            registration = _ArtifactRegistration(
                (opened.st_dev, opened.st_ino), len(payload),
                hashlib.sha256(payload).digest(),
            )
        # Only commit a registration after a successful write and close.
        self._files[path] = registration

    def _read_verified(self, path: Path, registration: _ArtifactRegistration) -> bytes:
        return _read_verified_file(self.workspace, path, registration)

    def write_worker_registry(self, target: Path) -> None:
        """Publish the current registrations to a private, host-owned worker file."""
        entries = {
            path.relative_to(self.workspace.directory).as_posix(): {
                "identity": list(registration.identity),
                "size": registration.size,
                "sha256": registration.sha256.hex(),
            }
            for path, registration in self._files.items()
        }
        raw = json.dumps(entries, ensure_ascii=True).encode("utf-8")
        if len(raw) > MAX_ARTIFACT_REGISTRY_BYTES:
            raise ArtifactError("Session artifact registry exceeds its limit.")
        temporary = target.with_name(f"registry-{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as handle:
                handle.write(raw)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    def read_registered(self, relative: str) -> bytes:
        """Read the exact registered bytes, or fail closed."""
        if not isinstance(relative, str):
            raise ArtifactError("Invalid artifact path.")
        if relative in self._memory_files:
            return self._memory_files[relative]
        if relative.startswith("sandbox-artifact/"):
            raise ArtifactError("Unknown sandbox artifact.")
        path = self.workspace.resolve_direct_path(relative)
        registration = self._files.get(path)
        if registration is None:
            raise ArtifactError("Datei ist kein registriertes Session-Artefakt.")
        return self._read_verified(path, registration)

    def cleanup(self) -> None:
        """Remove only unchanged files created by this session (no recursive delete)."""
        for path, registration in tuple(self._files.items()):
            try:
                relative = path.relative_to(self.workspace.directory).as_posix()
                safe_path = self.workspace.resolve_direct_path(relative)
                # Even an in-place mutation of the original inode invalidates
                # ownership for cleanup. Never delete bytes that we did not save.
                before = safe_path.stat(follow_symlinks=False)
                self._read_verified(safe_path, registration)
                stat = safe_path.stat(follow_symlinks=False)
                if ((stat.st_dev, stat.st_ino) != registration.identity
                        or not stat_module.S_ISREG(stat.st_mode) or stat.st_nlink != 1
                        or stat.st_size != registration.size
                        or stat.st_mtime_ns != before.st_mtime_ns
                        or stat.st_ctime_ns != before.st_ctime_ns):
                    logger.warning("mcp_result_artifact_replaced path=%s", relative)
                    continue
                self._artifact_writer(safe_path).delete_file(relative)
            except FileNotFoundError:
                pass
            except ArtifactError:
                logger.warning("mcp_result_artifact_modified_or_unavailable path=%s", path.name)
            except (OSError, RuntimeError, ValueError):
                logger.exception("mcp_result_artifact_cleanup_failed path=%s", path.name)
        self._files.clear()
        self._memory_files.clear()
        self._bytes_written = 0

        if self._directory is not None:
            try:
                relative = self._directory.relative_to(self.workspace.directory).as_posix()
                safe_path = self.workspace.resolve_direct_path(relative)
                stat = safe_path.stat(follow_symlinks=False)
                if (stat.st_dev, stat.st_ino) == self._directory_identity:
                    self._artifact_writer(safe_path, directory=True)._reject_protected_mutation(
                        safe_path, directory=True,
                    )
                    safe_path.rmdir()  # Only remove the empty directory we created.
            except FileNotFoundError:
                pass
            except (OSError, RuntimeError, ValueError):
                logger.warning("mcp_result_artifact_directory_not_empty_or_unavailable")
            finally:
                # Retain identity for safe reuse after incomplete cleanup.
                # Replaced directories are still rejected on the next write.
                self._directory = None

"""Harness filesystem operations on the product's protected OS workspace.

The native file algorithms never receive the host working directory, a
command-capable workspace, or an unrestricted LocalWorkspace. Every path
operation re-enters the existing Workspace policy. The MCP subprocess keeps
the same independently materialized path policy and approval boundary.
"""
from __future__ import annotations

import os
import stat
from pathlib import PurePosixPath

from pydantic_ai.workspaces import FileEntry, WorkspaceReadOnlyError
from pydantic_ai_harness.file_system import FileSystem

from cli_agent.platform.os_operations import Workspace, WorkspaceError
from cli_agent.platform.workspace_core import MAX_READ_FILE_BYTES, _decode_workspace_text

_ROOT = PurePosixPath("/workspace")


class ProtectedWorkspaceBackend:
    """Filesystem-only backend with a virtual POSIX root on every host OS."""

    ref = None

    def __init__(self, policy: Workspace):
        self.policy = policy

    async def working_dir(self):
        return str(_ROOT)

    @staticmethod
    def relative(path: str) -> str:
        relative = PurePosixPath(path).relative_to(_ROOT)
        if ".." in relative.parts:
            raise PermissionError("Path leaves workspace.")
        return relative.as_posix()

    def checked(self, path, *, must_exist=False):
        relative = self.relative(path)
        # Re-evaluate the exact native path at every operation. Use no
        # cached canonical host path as authority for the actual I/O.
        target = self.policy.resolve_direct_path(relative, must_exist=must_exist)
        self.policy._reject_protected_read(target)
        if target.is_file():
            self.policy._reject_hardlinked_file(target)
        return target

    async def realpath(self, path):
        self.checked(path)
        return path

    async def stat(self, path):
        target = self.checked(path)
        info = target.stat()
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise PermissionError("Only ordinary files and directories are supported.")
        return FileEntry(name=target.name, path=path, is_dir=stat.S_ISDIR(info.st_mode),
                         size=info.st_size if stat.S_ISREG(info.st_mode) else None)

    async def exists(self, path):
        try:
            await self.stat(path)
        except FileNotFoundError:
            return False
        return True

    async def list_dir(self, path):
        root = self.checked(path, must_exist=True)
        entries = []
        with os.scandir(root) as iterator:
            for index, entry in enumerate(iterator):
                if index >= 10_000:
                    raise WorkspaceError("Directory exceeds bounded listing size; narrow the path.")
                candidate = str(PurePosixPath(path) / entry.name)
                try:
                    entries.append(await self.stat(candidate))
                except (WorkspaceError, OSError, ValueError):
                    continue
        return entries

    async def read_bytes(self, path):
        # Only bounded ordinary text is available through the native file
        # reader. PDF and media must go through their explicit product tools.
        target = self.policy.resolve_readable_file(self.relative(path), direct=True)
        if not self.policy._is_text_file(target):
            raise PermissionError("Use the dedicated document or image tool for this file type.")
        with target.open("rb") as handle:
            raw = handle.read(MAX_READ_FILE_BYTES + 1)
        if len(raw) > MAX_READ_FILE_BYTES:
            raise PermissionError("File exceeds native text read limit; use read_document for line ranges.")
        _decode_workspace_text(raw)
        # Keep raw UTF-8 bytes and prevent implicit binary/media exposure.
        raw.decode("utf-8")
        return raw

    async def write_bytes(self, path, data):
        if not self.policy.config.allow_write_files():
            raise WorkspaceReadOnlyError("Workspace is read-only.")
        self.policy.write_file(self.relative(path), data.decode("utf-8"))

    async def make_dir(self, path):
        if not self.policy.config.allow_write_files():
            raise WorkspaceReadOnlyError("Workspace is read-only.")
        self.policy.make_directory(self.relative(path))

    async def remove(self, path):
        # The capability does not expose removal. Keep the product's
        # separately approved delete tool rather than introducing a bypass.
        raise PermissionError("Use the separately authorized delete tool.")


class SecureFileSystem:
    """Native FileSystem algorithms; public path prechecks preserve OS policy."""

    def __init__(self, workspace: Workspace):
        self.policy = workspace
        self.backend = ProtectedWorkspaceBackend(workspace)
        self.tools = FileSystem(
            tools=("read_file", "list_directory", "write_file", "create_directory"),
            content_hashes=False, max_read_chars=50_000, max_read_lines=2000,
            denied_patterns=(), read_only_patterns=(),
        ).get_toolset()

    def validate_path(self, path):
        # The native path resolver normalizes absolute paths and '..'. The
        # product explicitly forbids both, so check the unnormalized input.
        self.policy.resolve_direct_path(path, must_exist=False)

    async def read_file(self, path, offset=1, limit=None):
        self.validate_path(path)
        result = await self.tools.read_file(path, offset=offset, limit=limit, workspace=self.backend)
        if not isinstance(result, str):
            raise WorkspaceError("Binary files cannot be returned by read_file.")
        return result

    async def list_directory(self, path="."):
        self.validate_path(path)
        return await self.tools.list_directory(path, workspace=self.backend)

    async def write_file(self, path, content):
        self.validate_path(path)
        # Enforce policy even if native code determines the call is a no-op.
        self.policy.resolve_writable_file(path)
        return await self.tools.write_file(path, content, workspace=self.backend)

    async def create_directory(self, path):
        self.validate_path(path)
        target = self.policy.resolve_direct_path(path, must_exist=False)
        self.policy._reject_protected_mutation(target, directory=True)
        if not self.policy.config.allow_write_files():
            raise WorkspaceReadOnlyError("Workspace is read-only.")
        return await self.tools.create_directory(path, workspace=self.backend)

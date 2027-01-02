"""Protected filesystem-only workspace and a directly usable native capability.

The same backend is used by OS MCP and ordinary Pydantic AI agents. Host
paths, command execution and unguarded LocalWorkspace are never supplied to
Harness. Trusted callers configure the policy; model inputs cannot change it.
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol

from pydantic_ai import ModelRetry
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.toolsets import ApprovalRequiredToolset
from pydantic_ai.workspaces import FileEntry, ReadOnlyWorkspace, Workspace as NativeWorkspace, WorkspaceReadOnlyError
from pydantic_ai_harness.file_system import FileSystem

from cli_agent.platform.os_operations import Workspace, WorkspaceError, WorkspaceOptions
from cli_agent.platform.workspace_core import MAX_READ_FILE_BYTES, _decode_workspace_text
from cli_agent.security.filesystem_security import read_bounded_regular_file

_ROOT = PurePosixPath("/workspace")
_READ_TOOLS = ("read_file", "list_directory")
_WRITE_TOOLS = ("write_file", "create_directory", "edit_file")


class FileAccessPolicy(Protocol):
    """Host-provided path policy; no session, MCP, UI or global config required."""

    @property
    def directory(self) -> Path: ...
    @property
    def writable(self) -> bool: ...
    def resolve_direct_path(self, path: str, *, must_exist: bool = True) -> Path: ...
    def resolve_metadata_path(self, path: str, *, must_exist: bool = False) -> Path: ...
    def resolve_readable_file(self, path: str, *, direct: bool = False) -> Path: ...
    def resolve_writable_file(self, path: str) -> Path: ...
    def check_directory_write(self, path: str) -> Path: ...
    def is_text_file(self, path: Path) -> bool: ...
    def write_file(self, path: str, content: str) -> str: ...
    def make_directory(self, path: str) -> str: ...


class ProtectedWorkspaceBackend:
    """Implements WorkspaceBackend/SupportsFilesystem but never SupportsCommands."""

    ref = None

    def __init__(self, policy: FileAccessPolicy):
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
        try:
            return self.policy.resolve_metadata_path(self.relative(path), must_exist=must_exist)
        except WorkspaceError:
            raise PermissionError("Workspace path is not authorized.") from None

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
                    raise PermissionError("Directory exceeds bounded listing size; narrow the path.")
                candidate = str(PurePosixPath(path) / entry.name)
                try:
                    entries.append(await self.stat(candidate))
                except (WorkspaceError, OSError, ValueError):
                    continue
        return entries

    async def read_bytes(self, path):
        # Revalidate at open using the existing descriptor-based primitive.
        # It rejects symlink/reparse traversal, hardlinks and non-regular
        # files and limits bytes even if a file grows after stat.
        try:
            target = self.policy.resolve_readable_file(self.relative(path), direct=True)
            if not self.policy.is_text_file(target):
                raise PermissionError("Use the dedicated document or image tool for this file type.")
            info = target.stat()
            raw = read_bounded_regular_file(
                self.policy.directory, target.relative_to(self.policy.directory).as_posix(),
                max_bytes=MAX_READ_FILE_BYTES, expected_identity=(info.st_dev, info.st_ino),
            )
            _decode_workspace_text(raw)
            raw.decode("utf-8")
            return raw
        except (WorkspaceError, ValueError):
            raise PermissionError("Only authorized bounded UTF-8 text can be read.") from None

    def check_write(self, path, *, directory=False):
        if self.policy.writable is not True:
            raise WorkspaceReadOnlyError("Workspace is read-only.")
        try:
            if directory:
                self.policy.check_directory_write(path)
            else:
                self.policy.resolve_writable_file(path)
        except WorkspaceError:
            raise PermissionError("Workspace mutation is not authorized.") from None

    async def write_bytes(self, path, data):
        relative = self.relative(path)
        self.check_write(relative)
        try:
            self.policy.write_file(relative, data.decode("utf-8"))
        except (WorkspaceError, UnicodeError):
            raise PermissionError("Workspace text write denied.") from None

    async def make_dir(self, path):
        relative = self.relative(path)
        self.check_write(relative, directory=True)
        try:
            self.policy.make_directory(relative)
        except WorkspaceError:
            raise PermissionError("Workspace directory creation denied.") from None

    async def remove(self, path):
        raise PermissionError("Use the separately authorized delete tool.")


class SecureFileSystem:
    """Native FileSystem algorithms shared by direct MCP and Agent use."""

    def __init__(self, workspace: FileAccessPolicy):
        self.policy = workspace
        self.backend = ProtectedWorkspaceBackend(workspace)
        self.filesystem = FileSystem(
            tools=(*_READ_TOOLS, *_WRITE_TOOLS),
            content_hashes=False, max_read_chars=50_000, max_read_lines=2000,
            denied_patterns=(), read_only_patterns=(),
        )
        self.tools = self.filesystem.get_toolset()

    @classmethod
    def for_directory(cls, root: Path, *, writable: bool = False, **policy_options):
        """Create a policy without constructing a cli-agent or an MCP config."""
        return cls(Workspace.from_directory(root, WorkspaceOptions(writable=writable), **policy_options))

    def capability(self):
        """Attach to a Pydantic AI Agent; native approval is required for writes."""
        return ProtectedFileSystemCapability(self)

    def validate_path(self, path):
        # Reject the caller's original spelling BEFORE native path normalization.
        self.policy.resolve_direct_path(path, must_exist=False)

    def validate_call(self, name, path):
        self.validate_path(path)
        if name in _WRITE_TOOLS:
            self.backend.check_write(path, directory=name == "create_directory")

    async def read_file(self, path, offset=1, limit=None):
        self.validate_call("read_file", path)
        result = await self.tools.read_file(path, offset=offset, limit=limit, workspace=self.backend)
        if not isinstance(result, str):
            raise WorkspaceError("Binary files cannot be returned by read_file.")
        return result

    async def list_directory(self, path="."):
        self.validate_call("list_directory", path)
        return await self.tools.list_directory(path, workspace=self.backend)

    async def list_files(self, path="."):
        """Product listing format over the same bounded protected workspace.

        Do not parse the native model-facing listing: it deliberately omits
        hidden entries and uses different formatting. The OS worker retains
        the established tab-separated inventory without losing backend checks.
        """
        self.validate_call("list_directory", path)
        directory = self.policy.resolve_direct_path(path)
        root = str(_ROOT / directory.relative_to(self.policy.directory).as_posix())
        try:
            entries = await self.backend.list_dir(root)
        except OSError:
            raise WorkspaceError("Workspace directory cannot be listed.") from None
        limit = self.filesystem.max_list_results
        ordered = sorted(entries, key=lambda entry: (not entry.is_dir, entry.name.lower()))
        lines = [
            f"{'directory' if entry.is_dir else 'file'}\t{self.backend.relative(entry.path)}"
            for entry in ordered[:limit]
        ]
        if len(ordered) > limit:
            lines.append(f"[... truncated at {limit} entries]")
        return "\n".join(lines) if lines else "(Ordner ist leer)"

    async def write_file(self, path, content):
        self.validate_call("write_file", path)
        return await self.tools.write_file(path, content, workspace=self.backend)

    async def edit_file(self, path, old_text, new_text):
        self.validate_call("edit_file", path)
        return await self.tools.edit_file(path, old_text, new_text, workspace=self.backend)

    async def create_directory(self, path):
        self.validate_call("create_directory", path)
        return await self.tools.create_directory(path, workspace=self.backend)


@dataclass
class ProtectedFileSystemCapability(AbstractCapability):
    """Native toolset plus a fixed workspace and execution-time policy hooks.

    An explicitly supplied or inherited foreign workspace is rejected rather
    than allowed to override the scope. Native approvals authorize a single
    effect, not a bypass of the backend's path/write checks.
    """

    filesystem: SecureFileSystem

    def get_workspace(self, ctx, *, ref):
        if ref is not None:
            return None
        workspace = NativeWorkspace(self.filesystem.backend)
        if self.filesystem.policy.writable is not True:
            return ReadOnlyWorkspace(workspace)
        return workspace

    async def before_run(self, ctx):
        if ctx.workspace.backend is not self.filesystem.backend:
            raise PermissionError("Protected FileSystem requires its configured workspace.")

    def get_toolset(self):
        return ApprovalRequiredToolset(
            wrapped=self.filesystem.tools,
            approval_required_func=lambda ctx, tool_def, args: tool_def.name in _WRITE_TOOLS,
        )

    async def before_tool_execute(self, ctx, *, call, tool_def, args):
        if tool_def.name in (*_READ_TOOLS, *_WRITE_TOOLS):
            if ctx.workspace.backend is not self.filesystem.backend:
                raise PermissionError("Protected FileSystem requires its configured workspace.")
            try:
                self.filesystem.validate_call(tool_def.name, args.get("path", "."))
            except (WorkspaceError, ValueError, PermissionError, WorkspaceReadOnlyError):
                raise ModelRetry("Workspace path or mutation is not authorized.") from None
        return args


    async def after_tool_execute(self, ctx, *, call, tool_def, args, result):
        # The native reader also supports binary media on other backends.
        # This protected capability is text-only even if a future native
        # media detector identifies a UTF-8 payload as a document.
        if tool_def.name == "read_file" and not isinstance(result, str):
            raise ModelRetry("Only authorized bounded UTF-8 text can be returned.")
        return result

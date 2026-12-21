"""Public Workspace security policy and filesystem operation facade."""
from __future__ import annotations
from cli_agent.platform.workspace_core import *
from cli_agent.platform.workspace_io import WorkspaceIoMixin
from cli_agent.platform.workspace_atomic_write import STAGING_PREFIX

@dataclass(frozen=True)
class Workspace(WorkspaceIoMixin):
    directory: Path
    config: WorkspaceConfiguration
    protected_paths: frozenset[Path] = frozenset()
    mutation_protected_paths: frozenset[Path] = frozenset()
    allowed_paths: tuple[AllowedPath, ...] = ()
    scoped_write_files: tuple[Path, ...] | None = None
    scoped_mkdir_dirs: tuple[Path, ...] | None = None

    @classmethod
    def from_directory(
        cls,
        directory: Path,
        config: WorkspaceConfiguration,
        *,
        protected_paths: tuple[Path, ...] = (),
        mutation_protected_paths: tuple[Path, ...] = (),
        allowed_paths: tuple[AllowedPath, ...] = (),
        scoped_write_files: tuple[Path, ...] | None = None,
        scoped_mkdir_dirs: tuple[Path, ...] | None = None,
    ) -> Workspace:
        resolved = directory.resolve()
        if not resolved.is_dir():
            raise WorkspaceError(f"Project workspace does not exist: {resolved}")

        def collect_workspace_paths(paths: tuple[Path, ...]) -> frozenset[Path]:
            collected: set[Path] = set()
            for path in paths:
                raw = path.expanduser()
                win = PureWindowsPath(str(raw))
                if not raw.is_absolute() and (win.drive or win.root or ".." in raw.parts or ".." in win.parts):
                    raise WorkspaceError("Relative protection paths must remain inside the workspace.")
                candidate = raw if raw.is_absolute() else resolved / raw
                try:
                    protected_path = candidate.resolve(strict=False)
                except (OSError, RuntimeError) as exc:
                    raise WorkspaceError("Protection path could not be safely resolved.") from exc
                if not protected_path.is_relative_to(resolved):
                    # An absolute external config path needs no workspace protection.
                    # Never silently discard a relative or workspace-local policy path.
                    if not raw.is_absolute() or candidate.absolute().is_relative_to(resolved):
                        raise WorkspaceError("Protection path escapes the workspace.")
                    continue
                collected.add(protected_path)
            return frozenset(collected)

        checked_allowed: list[AllowedPath] = []
        for item in allowed_paths:
            if not isinstance(item, AllowedPath) or item.access not in {"read", "write"}:
                raise WorkspaceError("allowed_paths requires AllowedPath with access='read' or 'write'.")
            raw = item.path.expanduser()
            if ".." in raw.parts or ".." in PureWindowsPath(str(raw)).parts:
                raise WorkspaceError("allowed_paths must not contain '..'.")
            candidate = raw if raw.is_absolute() else resolved / raw
            lexical = candidate.absolute()
            try:
                relative = lexical.relative_to(resolved)
            except ValueError as exc:
                raise WorkspaceError("allowed_paths must be inside the workspace.") from exc
            if not relative.parts:
                raise WorkspaceError("The entire workspace must not be granted.")
            try:
                canonical = candidate.resolve(strict=False)
            except (OSError, RuntimeError) as exc:
                raise WorkspaceError("allowed_paths could not be safely resolved.") from exc
            if os.path.normcase(str(lexical)) != os.path.normcase(str(canonical)):
                raise WorkspaceError("Symlinks or junctions are not allowed in allowed_paths.")
            checked_allowed.append(AllowedPath(canonical, item.access))

        def checked_scope(paths: tuple[Path, ...] | None) -> tuple[Path, ...] | None:
            if paths is None:
                return None
            result = []
            for path in paths:
                raw = path.expanduser()
                if ".." in raw.parts or ".." in PureWindowsPath(str(raw)).parts:
                    raise WorkspaceError("Scoped mutation paths cannot traverse parents.")
                candidate = raw if raw.is_absolute() else resolved / raw
                lexical = candidate.absolute()
                try:
                    lexical.relative_to(resolved)
                    canonical = candidate.resolve(strict=False)
                except (ValueError, OSError, RuntimeError) as exc:
                    raise WorkspaceError("Scoped mutation paths must remain inside workspace.") from exc
                if os.path.normcase(str(lexical)) != os.path.normcase(str(canonical)):
                    raise WorkspaceError("Scoped mutation paths cannot traverse symlinks.")
                result.append(canonical)
            return tuple(result)

        return cls(
            directory=resolved,
            config=config,
            protected_paths=collect_workspace_paths(protected_paths),
            mutation_protected_paths=collect_workspace_paths(
                mutation_protected_paths
            ),
            allowed_paths=tuple(checked_allowed),
            scoped_write_files=checked_scope(scoped_write_files),
            scoped_mkdir_dirs=checked_scope(scoped_mkdir_dirs),
        )

    def _enforce_scoped_mutation(self, path: Path, *, directory: bool) -> None:
        allowed = self.scoped_mkdir_dirs if directory else self.scoped_write_files
        if allowed is not None and path not in allowed:
            raise WorkspaceError("Path is outside the scoped OS mutation allowlist.")

    def resolve_path(self, path: str, *, must_exist: bool = True) -> Path:
        if not isinstance(path, str) or not path.strip():
            raise WorkspaceError("The path must not be empty.")

        raw_path = path.strip()
        candidate = Path(raw_path)
        windows_path = PureWindowsPath(raw_path)
        if (
            candidate.is_absolute()
            or windows_path.is_absolute()
            or windows_path.drive
            or windows_path.root
        ):
            raise WorkspaceError("The path must be relative to the project workspace.")

        # Check the lexical path before resolving it. Resolving first would
        # normalize ".." away and make the explicit prohibition ineffective.
        if ".." in PurePath(raw_path).parts or ".." in windows_path.parts:
            raise WorkspaceError("The path must not contain '..'.")

        resolved = (self.directory / candidate).resolve(strict=must_exist)
        try:
            resolved.relative_to(self.directory)
        except ValueError as exc:
            # Also blocks symlinks that point outside the workspace.
            raise WorkspaceError(
                "The path points outside the project workspace."
            ) from exc

        return resolved

    def resolve_direct_path(self, path: str, *, must_exist: bool = True) -> Path:
        """Resolve a path but reject symlink/junction indirection.

        Operations that must act on the path the caller named rather than on a
        canonicalized target use this stricter resolver. Comparing the lexical
        absolute path with the canonical path also rejects indirection in parent
        components.
        """
        resolved = self.resolve_path(path, must_exist=must_exist)
        lexical = (self.directory / Path(path.strip())).absolute()
        if os.path.normcase(str(lexical)) != os.path.normcase(str(resolved)):
            raise WorkspaceError(
                "Symlinks or junctions are not allowed for this file operation."
            )
        return resolved

    @property
    def writable(self) -> bool:
        return self.config.allow_write_files() is True

    def resolve_metadata_path(self, path: str, *, must_exist: bool = False) -> Path:
        """Check the common metadata and directory-listing policy."""
        target = self.resolve_direct_path(path, must_exist=must_exist)
        self._reject_protected_read(target)
        if target.is_file():
            self._reject_hardlinked_file(target)
        return target

    def check_directory_write(self, path: str) -> Path:
        target = self.resolve_direct_path(path, must_exist=False)
        self._reject_protected_mutation(target, directory=True)
        return target

    def is_text_file(self, path: Path) -> bool:
        return self._is_text_file(path)

    @staticmethod
    def _is_text_file(path: Path) -> bool:
        name = path.name.lower()
        return name in TEXT_FILENAMES or path.suffix.lower() in TEXT_SUFFIXES

    @staticmethod
    def _is_sensitive_file(
        path: Path,
        *,
        workspace: Path | None = None,
    ) -> bool:
        name = path.name.casefold()
        path_parts = path.parts
        if workspace is not None:
            try:
                relative_parts = path.relative_to(workspace).parts
            except ValueError:
                # Callers are expected to enforce workspace containment first.
                # If that invariant is violated, keep the sensitivity check
                # fail-closed instead of classifying an external path as safe.
                return True
            # Ignore sensitive ancestors above the selected workspace, but keep
            # the workspace root itself in scope. A workspace explicitly named
            # "secrets", "credentials", ".git", etc. remains protected.
            path_parts = (workspace.name, *relative_parts)
        return (
            any(part.casefold() in SENSITIVE_DIRECTORY_NAMES for part in path_parts)
            or name.startswith(".env")
            or name.startswith(STAGING_PREFIX)
            or name in SENSITIVE_FILENAMES
            or path.suffix.casefold() in SENSITIVE_SUFFIXES
            or ".log." in name
            or name.endswith(".log")
        )

    def _matching_allowed_path(self, resolved: Path) -> AllowedPath | None:
        matches = (
            item for item in self.allowed_paths
            if resolved == item.path or item.path in resolved.parents
        )
        # Prefer the narrowest exception, and read-only on an equal path.
        return next(iter(sorted(
            matches, key=lambda item: (-len(item.path.parts), item.access != "read")
        )), None)

    def _is_protected_path(self, path: Path) -> bool:
        try:
            # Reject indirection even for paths below a permitted exception.
            if path_entry_is_symlink_or_reparse(path):
                return True
            resolved = path.resolve(strict=False)
            if os.path.normcase(str(path.absolute())) != os.path.normcase(str(resolved)):
                return True
        except (OSError, RuntimeError):
            return True

        # Direct files inside .cli-agent (project.toml and system prompts)
        # remain private, even when a broader path grant exists. Directories
        # must NOT be rejected here: internal session artifact directories
        # (mcp-data-*) are created under .cli-agent and may be allowed
        # individually by Data MCP. Rejecting their creation breaks checkpoints.
        try:
            relative = resolved.relative_to(self.directory)
        except ValueError:
            return True
        # UI templates execute server-side Jinja expressions. Deny all
        # workspace MCP access even if a broader path grant was provided.
        # Unrelated .cli-agent/mcp-data-* exceptions remain unaffected.
        if (len(relative.parts) >= 2
                and relative.parts[0].casefold() == ".cli-agent"
                and relative.parts[1].casefold() in {"ui", "sessions"}):
            return True
        if (len(relative.parts) == 2
                and relative.parts[0].casefold() == ".cli-agent"
                and (resolved.name.casefold() == "project.toml" or resolved.is_file())):
            return True

        # Explicit exclusions always win over an allowed-path exception.
        # Only built-in sensitivity of ancestor directories is overridden.
        if any(resolved == protected or protected in resolved.parents
               for protected in self.protected_paths):
            return True
        allowed = self._matching_allowed_path(resolved)
        if allowed is not None:
            return self._is_sensitive_file(resolved, workspace=allowed.path)

        return (
            self._is_sensitive_file(resolved, workspace=self.directory)
            or any(
                resolved == protected or protected in resolved.parents
                for protected in self.protected_paths
            )
        )

    def _reject_protected_read(self, path: Path) -> None:
        if self._is_protected_path(path):
            raise WorkspaceError(
                "Reading secret, credential or protected "
                "agent files is not allowed through workspace file access."
            )

    def _is_mutation_protected_path(self, path: Path) -> bool:
        if self._is_protected_path(path):
            return True
        allowed = self._matching_allowed_path(path.resolve(strict=False))
        if allowed is not None and allowed.access != "write":
            return True
        try:
            if path_entry_is_symlink_or_reparse(path):
                return True
            resolved = path.resolve(strict=False)
        except (OSError, RuntimeError):
            return True
        return any(
            resolved == protected or protected in resolved.parents
            for protected in self.mutation_protected_paths
        )

    def _reject_protected_mutation(self, path: Path, *, directory: bool = False) -> None:
        # Central enforcement protects every modifying OS operation, including
        # delete/copy/move. Tool filtering alone is not a filesystem boundary.
        if not self.writable:
            raise WorkspaceError("Workspace is read-only.")
        self._enforce_scoped_mutation(path, directory=directory)
        if self._is_mutation_protected_path(path):
            raise WorkspaceError(
                "Modifying protected "
                "workspace files is not allowed through workspace file access."
            )

    @staticmethod
    def _reject_hardlinked_file(path: Path) -> None:
        try:
            hardlinked = regular_file_has_multiple_links(path)
        except OSError as exc:
            raise WorkspaceError(
                f"File metadata could not be safely verified: {path.name!r}"
            ) from exc
        if hardlinked:
            raise WorkspaceError(
                "Files with multiple hardlinks are not processed by workspace file access "
                "for security reasons."
            )

    @staticmethod
    def _limit(value: int, *, name: str, maximum: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
            raise WorkspaceError(f"{name} must be between 1 and {maximum}.")
        return value

    @staticmethod
    def _existing_line_ending(data: bytes) -> str:
        """Return dominant line ending from already bounded bytes; LF on ties."""
        crlf_count = data.count(b"\r\n")
        lf_count = data.count(b"\n") - crlf_count
        cr_count = data.count(b"\r") - crlf_count

        if crlf_count > lf_count and crlf_count > cr_count:
            return "\r\n"
        if cr_count > lf_count and cr_count > crlf_count:
            return "\r"
        return "\n"


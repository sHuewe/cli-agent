from __future__ import annotations

import hashlib
import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePath, PureWindowsPath
from typing import Iterator


# Restrict agent-selected names to a portable filesystem namespace. In
# particular Win32 can otherwise reinterpret a component before opening it.
_WINDOWS_DEVICES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(prefix + digit for prefix in ("COM", "LPT") for digit in "0123456789¹²³"),
})


def validate_portable_relative_path(value: str) -> None:
    """Reject ambiguous names before any filesystem or path normalization."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("The path must not be empty.")
    if Path(value).is_absolute() or PureWindowsPath(value).anchor:
        raise ValueError("The path must be relative to the project workspace.")
    # Backslash is a separator on Windows but a literal name on POSIX.
    # Reject the latter rather than risk a different native interpretation.
    if os.name != "nt" and "\\" in value:
        raise ValueError("Use slash-separated workspace paths on POSIX.")
    for component in value.replace("\\", "/").split("/"):
        if component in {"", "."}:
            continue
        if component == "..":
            raise ValueError("The path must not contain '..'.")
        if (
            component.startswith(" ")
            or component.endswith((".", " "))
            or any(ord(char) < 32 or char in '<>:"|?*' for char in component)
            or component.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_DEVICES
        ):
            raise ValueError("The path contains a non-portable or reserved filesystem name.")


def exact_path_prefix(path: PurePath, root: PurePath) -> bool:
    """Containment without WindowsPath's case-insensitive equality.

    Callers compare canonical paths, never use this to resolve aliases.
    A case-sensitive NTFS directory can contain distinct case variants.
    """
    return path.parts[:len(root.parts)] == root.parts


def path_entry_is_symlink_or_reparse(path: Path) -> bool:
    """Return whether the directory entry is a symlink or Windows reparse point."""

    try:
        status = os.lstat(path)
    except FileNotFoundError:
        return False

    if stat.S_ISLNK(status.st_mode):
        return True

    attributes = int(getattr(status, "st_file_attributes", 0))
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return bool(attributes & reparse_flag)


def regular_file_has_multiple_links(path: Path) -> bool:
    """Return whether an existing regular file has more than one hardlink."""

    status = path.stat()
    return stat.S_ISREG(status.st_mode) and status.st_nlink > 1




def _windows_open_pinned_file(root: Path, relative_parts: tuple[str, ...], stack: ExitStack) -> int:
    """Pin each ancestor against replacement and refuse Windows reparse points.

    Unlike stat-then-open, parent directory handles deny FILE_SHARE_WRITE
    and FILE_SHARE_DELETE for the entire verified traversal. A competing
    reparse-point writer therefore cannot modify pinned ancestors, while
    CreateFileW opens each component with OPEN_REPARSE_POINT. This protects
    against both renames and in-place junction/reparse mutations.
    The returned CRT fd owns the final Win32 HANDLE.
    """
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    attributes_for_handle = kernel32.GetFileInformationByHandleEx
    attributes_for_handle.argtypes = (
        wintypes.HANDLE, wintypes.INT, ctypes.c_void_p, wintypes.DWORD,
    )
    attributes_for_handle.restype = wintypes.BOOL

    class FileAttributeTagInfo(ctypes.Structure):
        _fields_ = (
            ("FileAttributes", wintypes.DWORD),
            ("ReparseTag", wintypes.DWORD),
        )

    file_read_attributes = 0x0080
    file_list_directory = 0x0001
    generic_read = 0x80000000
    file_share_read = 0x00000001
    open_existing = 3
    file_flag_backup_semantics = 0x02000000
    file_flag_open_reparse_point = 0x00200000
    file_attribute_directory = 0x00000010
    file_attribute_reparse_point = 0x00000400
    file_attribute_tag_info = 9
    invalid_handle = ctypes.c_void_p(-1).value

    root_path = PureWindowsPath(str(root.absolute()))
    if not root_path.is_absolute() or not root_path.anchor:
        raise ValueError("OKF-Root muss ein absoluter Windows-Pfad sein.")
    # Pin from the volume/share root, not just the configured OKF root.
    # Otherwise a junction in an ancestor of that root could be swapped too.
    components = (*root_path.parts[1:], *relative_parts)
    current = root_path.anchor

    def open_component(path: str, *, directory: bool) -> int:
        handle = create_file(
            path,
            (file_read_attributes | file_list_directory) if directory else generic_read,
            # Do not allow concurrently opened write-capable handles on a
            # pinned parent directory: FSCTL_SET_REPARSE_POINT can otherwise
            # retarget it without renaming it.
            file_share_read,
            None,
            open_existing,
            file_flag_open_reparse_point
            | (file_flag_backup_semantics if directory else 0),
            None,
        )
        if handle == invalid_handle or handle is None:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            info = FileAttributeTagInfo()
            if not attributes_for_handle(
                handle, file_attribute_tag_info, ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if info.FileAttributes & file_attribute_reparse_point:
                raise ValueError("OKF file path contains a Windows reparse point.")
            is_dir = bool(info.FileAttributes & file_attribute_directory)
            if is_dir != directory:
                raise ValueError("OKF file path has an invalid file type.")
        except Exception:
            close_handle(handle)
            raise
        return handle

    anchor_handle = open_component(current, directory=True)
    stack.callback(close_handle, anchor_handle)
    for component in components[:-1]:
        current = str(PureWindowsPath(current) / component)
        directory_handle = open_component(current, directory=True)
        stack.callback(close_handle, directory_handle)
    current = str(PureWindowsPath(current) / components[-1])
    final_handle = open_component(current, directory=False)
    try:
        return msvcrt.open_osfhandle(
            final_handle, os.O_RDONLY | getattr(os, "O_BINARY", 0)
        )
    except Exception:
        close_handle(final_handle)
        raise


class FileReadLimitExceeded(ValueError):
    """A verified regular file exceeds its configured byte budget."""


def read_bounded_regular_file(
    root: Path,
    relative: str,
    *,
    max_bytes: int,
    expected_identity: tuple[int, int] | None = None,
) -> bytes:
    """Read a workspace-relative regular file via a bounded verified descriptor."""
    with bounded_regular_file_chunks(
        root, relative, max_bytes=max_bytes, expected_identity=expected_identity,
    ) as chunks:
        return b"".join(chunks)


def hash_bounded_regular_file(
    root: Path,
    relative: str,
    *,
    max_bytes: int,
    expected_identity: tuple[int, int] | None = None,
) -> str:
    """Hash a bounded verified regular file without materializing its contents."""
    digest = hashlib.sha256()
    with bounded_regular_file_chunks(
        root, relative, max_bytes=max_bytes, expected_identity=expected_identity,
    ) as chunks:
        for chunk in chunks:
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def bounded_regular_file_chunks(
    root: Path,
    relative: str,
    *,
    max_bytes: int,
    expected_identity: tuple[int, int] | None = None,
    chunk_size: int = 65536,
    prefix_only: bool = False,
) -> Iterator[Iterator[bytes]]:
    """Yield bounded chunks from a verified regular file, pinned until exit.

    Full reads reject oversized initial files and growth beyond the byte
    budget. Prefix scans may inspect part of a larger file; they never read
    more than max_bytes, and callers may stop early. Use a one-byte probe
    budget when callers need to distinguish a complete file/scan from a
    truncated prefix. The context manager closes all handles even on early
    termination, decode errors or cancellation.

    POSIX opens descendants relative to a pinned directory with O_NOFOLLOW.
    Windows pins the ancestry and final file against reparse/rename attacks.
    """
    if (
        not isinstance(relative, str)
        or not relative
        or Path(relative).is_absolute()
        # Windows drive-relative and root-relative paths are not necessarily
        # absolute, but joining them can still escape the configured root.
        or PureWindowsPath(relative).anchor
        or not Path(relative).parts
        or any(part in {".", "..", ""} for part in Path(relative).parts)
        or max_bytes < 0
        or chunk_size <= 0
    ):
        raise ValueError("Invalid secure file path or read limit.")
    try:
        validate_portable_relative_path(relative)
    except ValueError as exc:
        raise ValueError("Invalid secure file path or read limit.") from exc
    parts = Path(relative).parts
    read_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    with ExitStack() as stack:
        if os.name == "posix":
            directory_flags = read_flags | os.O_DIRECTORY | os.O_NOFOLLOW
            parent_fd = os.open(root, directory_flags)
            stack.callback(os.close, parent_fd)
            for part in parts[:-1]:
                child_fd = os.open(part, directory_flags, dir_fd=parent_fd)
                stack.callback(os.close, child_fd)
                parent_fd = child_fd
            file_fd = os.open(
                parts[-1], read_flags | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=parent_fd,
            )
        elif os.name == "nt":
            file_fd = _windows_open_pinned_file(root, parts, stack)
        else:
            raise OSError("Secure opening is unavailable on this operating system.")
        stack.callback(os.close, file_fd)
        opened = os.fstat(file_fd)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("File is not a regular file.")
        if opened.st_nlink != 1:
            raise ValueError("Files with multiple hardlinks cannot be read.")
        if expected_identity is not None and (
            opened.st_dev, opened.st_ino
        ) != expected_identity:
            raise ValueError("The file was replaced while being opened.")
        if not prefix_only and opened.st_size > max_bytes:
            raise FileReadLimitExceeded(f"File size {opened.st_size} bytes exceeds the configured read limit of {max_bytes} bytes.")
        # Windows ancestors and the final file are pinned in the same stack;
        # checking the pathname again would reintroduce a race.

        def chunks() -> Iterator[bytes]:
            remaining = max_bytes
            # Full reads probe one additional byte, even when fstat was
            # within the budget. Prefix scans stop exactly at the budget.
            while remaining > 0 or not prefix_only:
                size = min(chunk_size, remaining if prefix_only else remaining + 1)
                block = os.read(file_fd, size)
                if not block:
                    break
                if len(block) > remaining:
                    raise FileReadLimitExceeded("File exceeds the configured read limit.")
                remaining -= len(block)
                yield block

        stream = chunks()
        stack.callback(stream.close)
        yield stream

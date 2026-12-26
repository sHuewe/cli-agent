"""Host-internal staging for authorized, bounded workspace text writes.

The caller supplies the authorized target and revalidates it before commit.
This is not a filesystem sandbox or a concurrent-writer transaction.
"""
from __future__ import annotations

import errno
import logging
import os
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Callable

from cli_agent.security.filesystem_security import path_entry_is_symlink_or_reparse

logger = logging.getLogger(__name__)
# Also blocked by the workspace's sensitive-path policy, including after a
# crash or an incomplete cleanup. Never use a model-selected staging name.
STAGING_PREFIX = ".cli-agent-write-"


def file_version(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns, info.st_uid, info.st_gid,
    )


def checked_version(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (path_entry_is_symlink_or_reparse(path)
            or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise OSError("Only ordinary singly linked files can be replaced.")
    return info


def require_existing_write_permission(path: Path, expected: os.stat_result) -> None:
    # Renaming a file in a writable directory is NOT the same permission as
    # writing the existing file. Check the latter without writing/truncating.
    flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if ((opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino)
                or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or opened.st_size != expected.st_size):
            raise OSError("The target file changed before writing.")
    finally:
        os.close(fd)


def _posix_attributes(fd: int) -> set[str]:
    try:
        return set(os.listxattr(fd))
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP}:
            return set()
        raise


def _preserve_posix_permissions(path: Path, destination_fd: int, expected: os.stat_result) -> None:
    # Preserve ordinary ownership/mode plus Linux xattrs (including POSIX
    # ACLs). Never silently drop access restrictions. Special permission bits
    # and file capabilities are not appropriate for text replacement.
    if expected.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
        raise OSError("Refusing to replace a file with special permission bits.")
    if not hasattr(os, "listxattr"):
        raise OSError("Cannot preserve filesystem ACLs on this platform.")
    source_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if file_version(os.fstat(source_fd)) != file_version(expected):
            raise OSError("The target file changed before replacement.")
        current = os.fstat(destination_fd)
        if (current.st_uid, current.st_gid) != (expected.st_uid, expected.st_gid):
            os.fchown(destination_fd, expected.st_uid, expected.st_gid)
        os.fchmod(destination_fd, stat.S_IMODE(expected.st_mode))
        original_attrs = _posix_attributes(source_fd)
        if "security.capability" in original_attrs:
            raise OSError("Refusing to replace a file with filesystem capabilities.")
        new_attrs = _posix_attributes(destination_fd)
        for name in new_attrs - original_attrs:
            os.removexattr(destination_fd, name)
        for name in original_attrs:
            value = os.getxattr(source_fd, name)
            if name not in new_attrs or os.getxattr(destination_fd, name) != value:
                os.setxattr(destination_fd, name, value)
        current = os.fstat(destination_fd)
        if (current.st_uid, current.st_gid, stat.S_IMODE(current.st_mode)) != (
            expected.st_uid, expected.st_gid, stat.S_IMODE(expected.st_mode)
        ) or _posix_attributes(destination_fd) != original_attrs:
            raise OSError("Could not preserve original file permissions.")
        if any(os.getxattr(destination_fd, name) != os.getxattr(source_fd, name) for name in original_attrs):
            raise OSError("Could not preserve original file attributes.")
    finally:
        os.close(source_fd)


def _windows_copy_dacl(source: Path, staging: Path) -> None:
    """Copy owner, group and DACL before any confidential bytes are staged."""
    import ctypes
    from ctypes import wintypes
    from contextlib import ExitStack

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    pointer = ctypes.c_void_p
    get_security = api.GetNamedSecurityInfoW
    get_security.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(pointer), ctypes.POINTER(pointer), ctypes.POINTER(pointer),
        ctypes.POINTER(pointer), ctypes.POINTER(pointer),
    )
    get_security.restype = wintypes.DWORD
    set_security = api.SetNamedSecurityInfoW
    set_security.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        pointer, pointer, pointer, pointer,
    )
    set_security.restype = wintypes.DWORD
    equal_sid = api.EqualSid
    equal_sid.argtypes = (pointer, pointer)
    equal_sid.restype = wintypes.BOOL
    get_control = api.GetSecurityDescriptorControl
    get_control.argtypes = (pointer, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD))
    get_control.restype = wintypes.BOOL
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = (pointer,)
    free.restype = pointer

    owner_flag, group_flag, dacl_flag = 1, 2, 4
    protected_flag, unprotected_flag = 0x80000000, 0x20000000
    file_object, dacl_protected = 1, 0x1000

    class ACL(ctypes.Structure):
        _fields_ = [
            ("revision", wintypes.BYTE), ("reserved", wintypes.BYTE),
            ("size", wintypes.WORD), ("ace_count", wintypes.WORD),
            ("reserved2", wintypes.WORD),
        ]

    def security(path: Path, stack: ExitStack):
        owner, group, dacl, descriptor = (pointer() for _ in range(4))
        result = get_security(
            str(path), file_object, owner_flag | group_flag | dacl_flag,
            ctypes.byref(owner), ctypes.byref(group), ctypes.byref(dacl),
            None, ctypes.byref(descriptor),
        )
        if result:
            raise ctypes.WinError(result)
        stack.callback(free, descriptor)
        control, revision = wintypes.WORD(), wintypes.DWORD()
        if not get_control(descriptor, ctypes.byref(control), ctypes.byref(revision)):
            raise ctypes.WinError(ctypes.get_last_error())
        return owner, group, dacl, bool(control.value & dacl_protected)

    def acl_bytes(dacl):
        if not dacl:
            return None
        size = ctypes.cast(dacl, ctypes.POINTER(ACL)).contents.size
        return ctypes.string_at(dacl, size)

    with ExitStack() as stack:
        owner, group, dacl, protected = security(source, stack)
        stage_owner, stage_group, stage_dacl, stage_protected = security(staging, stack)
        if not (owner and group and stage_owner and stage_group):
            raise OSError("Windows file ownership is unavailable.")
        # Replacing a file owned by another user must not silently make the
        # caller its owner (which can change the caller's right to edit DACLs).
        flags = 0
        if not equal_sid(owner, stage_owner):
            flags |= owner_flag
        if not equal_sid(group, stage_group):
            flags |= group_flag
        if protected != stage_protected or acl_bytes(dacl) != acl_bytes(stage_dacl):
            flags |= dacl_flag | (protected_flag if protected else unprotected_flag)
        if flags:
            result = set_security(str(staging), file_object, flags, owner, group, dacl, None)
            if result:
                raise ctypes.WinError(result)
            stage_owner, stage_group, stage_dacl, stage_protected = security(staging, stack)
            if (not stage_owner or not stage_group
                    or not equal_sid(owner, stage_owner) or not equal_sid(group, stage_group)
                    or protected != stage_protected or acl_bytes(dacl) != acl_bytes(stage_dacl)):
                raise OSError("Could not preserve original Windows file access restrictions.")


def _windows_replace(staging: Path, target: Path, expected: os.stat_result) -> None:
    """ReplaceFileW preserves DACLs; retain/recover the original on errors."""
    import ctypes
    from ctypes import wintypes

    backup = target.parent / f"{STAGING_PREFIX}{uuid.uuid4().hex}.bak"
    if backup.exists() or path_entry_is_symlink_or_reparse(backup):
        raise FileExistsError(backup)
    replace_file = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
    replace_file.argtypes = (
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
    )
    replace_file.restype = wintypes.BOOL
    # No IGNORE_MERGE_ERRORS/IGNORE_ACL_ERRORS flags. A backup path is
    # necessary because certain ReplaceFileW failures may move the old name.
    # https://learn.microsoft.com/windows/win32/api/winbase/nf-winbase-replacefilew
    if not replace_file(str(target), str(staging), str(backup), 0, None, None):
        error = ctypes.WinError(ctypes.get_last_error())
        if backup.exists():
            if not target.exists() and not path_entry_is_symlink_or_reparse(target):
                try:
                    info = checked_version(backup)
                    if info is not None and (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino):
                        os.rename(backup, target)  # Windows rename is no-clobber.
                except OSError:
                    pass
            if backup.exists():
                raise OSError(f"{error}; original backup retained: {backup.name}") from error
        raise error
    # Commit succeeded. Cleanup errors must not be reported as a failed write
    # that the caller might retry. Preserve unexpected/replaced backups.
    try:
        info = checked_version(backup)
        if info is not None and (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino):
            backup.unlink()
        elif info is not None:
            logger.warning("workspace_write_backup_retained name=%s", backup.name)
    except OSError:
        logger.warning("workspace_write_backup_retained name=%s", backup.name)


def atomic_write(
    target: Path, payload: bytes, *, previous: os.stat_result | None,
    revalidate: Callable[[], None],
) -> None:
    fd, staging_name = tempfile.mkstemp(prefix=STAGING_PREFIX, suffix=".tmp", dir=target.parent)
    staging = Path(staging_name)
    identity: tuple[int, int] | None = None
    try:
        with os.fdopen(fd, "wb") as stream:
            opened = os.fstat(stream.fileno())
            identity = (opened.st_dev, opened.st_ino)
            if previous is not None:
                if os.name == "nt":
                    _windows_copy_dacl(target, staging)
                elif os.name == "posix":
                    _preserve_posix_permissions(target, stream.fileno(), previous)
                else:
                    raise OSError("Atomic replacement unavailable on this platform.")
            if stream.write(payload) != len(payload):
                raise OSError("Incomplete staged write.")
            stream.flush()
            os.fsync(stream.fileno())
        revalidate()
        current = checked_version(staging)
        if current is None or (current.st_dev, current.st_ino) != identity or current.st_size != len(payload):
            raise OSError("The staging file was replaced.")
        if previous is not None:
            if os.name == "nt":
                _windows_replace(staging, target, previous)
            else:
                os.replace(staging, target)
        elif os.name == "nt":
            os.rename(staging, target)
        else:
            # Atomically publish without replacing any independently created
            # target. The staging link is removed in finally.
            os.link(staging, target)
    finally:
        # Only the host-created staging file may be removed. After successful
        # POSIX publication it briefly has a second link to the new target.
        try:
            info = staging.lstat()
            if ((info.st_dev, info.st_ino) == identity
                    and stat.S_ISREG(info.st_mode)
                    and not path_entry_is_symlink_or_reparse(staging)):
                staging.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("workspace_write_staging_retained name=%s", staging.name)

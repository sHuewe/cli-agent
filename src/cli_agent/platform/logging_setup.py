from __future__ import annotations

import logging
import os
import re
import stat
import time
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import BinaryIO

from cli_agent.settings.config import LoggingConfig, _logging_filename
from cli_agent.security.filesystem_security import path_entry_is_symlink_or_reparse

_LOG_OWNER_MARKER = b"\0cli-agent-log-family-v1\n"


def _safe_regular_file(path: Path) -> bool:
    try:
        status = path.lstat()
        return (
            stat.S_ISREG(status.st_mode)
            and status.st_nlink == 1
            and not path_entry_is_symlink_or_reparse(path)
        )
    except OSError:
        return False


def _require_safe_file(path: Path) -> None:
    if (path.exists() or path_entry_is_symlink_or_reparse(path)) and not _safe_regular_file(path):
        raise ValueError(f"Unsafe log file or lock: {path}")


def _owned_log_lock(path: Path) -> bool:
    if not _safe_regular_file(path):
        return False
    try:
        # Windows locks byte zero; avoid reading that byte of an active lock.
        with path.open("rb") as handle:
            handle.seek(1)
            return handle.read(len(_LOG_OWNER_MARKER)) == _LOG_OWNER_MARKER[1:]
    except OSError:
        return False



class _FileLock:
    """Small cross-platform advisory file lock used for log-file coordination."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: BinaryIO | None = None

    def acquire(
        self,
        *,
        wait: bool = False,
        timeout_seconds: float | None = None,
    ) -> bool:
        if self._handle is not None:
            return True

        self.path.parent.mkdir(parents=True, exist_ok=True)
        _require_safe_file(self.path)
        handle = self.path.open("a+b")
        deadline = (
            time.monotonic() + timeout_seconds
            if timeout_seconds is not None
            else None
        )

        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()

        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                if not wait:
                    handle.close()
                    return False
                if deadline is not None and time.monotonic() >= deadline:
                    handle.close()
                    return False
                time.sleep(0.05)
                continue

            self._handle = handle
            return True

    def mark_owned(self) -> None:
        if self._handle is None:
            raise RuntimeError("Log lock must be acquired before marking ownership.")
        # New locks are empty on POSIX and contain a reserved byte on Windows.
        # Append after that byte so the Windows byte-range lock remains valid.
        self._handle.seek(0, os.SEEK_END)
        size = self._handle.tell()
        if size == 0:
            self._handle.write(_LOG_OWNER_MARKER)
        elif size == 1:
            self._handle.write(_LOG_OWNER_MARKER[1:])
        else:
            raise ValueError("Unexpected existing log lock content.")
        self._handle.flush()

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return

        self._handle = None
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def __enter__(self) -> _FileLock:
        if not self.acquire(wait=True, timeout_seconds=30.0):
            raise RuntimeError(
                f"Log-Lock konnte nicht innerhalb von 30 Sekunden erworben werden: "
                f"{self.path}"
            )
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.release()


class _ProcessRotatingFileHandler(RotatingFileHandler):
    def __init__(self, *args, process_lock: _FileLock, **kwargs) -> None:
        self._process_lock = process_lock
        super().__init__(*args, **kwargs)

    @contextmanager
    def pause_for_snapshot(self):
        """Close the write handle while retaining the process-family lock.

        Windows' secure reader cannot open a file with an outstanding write
        handle. Holding the handler lock also prevents rotation and concurrent
        logging until all of this process's files have been copied.
        """
        self.acquire()
        try:
            self.flush()
            if self.stream is not None:
                stream = self.stream
                self.stream = None
                stream.close()
            yield
        finally:
            # RotatingFileHandler will lazily reopen its append stream on
            # the next emit. Do not close the handler or release its lockfile.
            self.release()

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._process_lock.release()


def process_log_file(path: Path, *, pid: int | None = None) -> Path:
    """Return the process-specific log path used by cli-agent."""

    process_id = os.getpid() if pid is None else pid
    return path.with_name(f"{path.stem}-{process_id}{path.suffix}")


@contextmanager
def process_log_read_scope(path: Path):
    """Quiesce only the managed writer for the requested process log family."""
    current = process_log_file(path)
    logger = logging.getLogger("cli_agent")
    absolute = Path(os.path.abspath(current))
    with ExitStack() as stack:
        for handler in tuple(logger.handlers):
            if (isinstance(handler, _ProcessRotatingFileHandler)
                    and Path(handler.baseFilename) == absolute):
                stack.enter_context(handler.pause_for_snapshot())
        yield current


def _process_lock_file(log_file: Path) -> Path:
    return log_file.with_name(f"{log_file.name}.lock")


def _cleanup_lock_file(base_file: Path) -> Path:
    return base_file.with_name(f"{base_file.name}.cleanup.lock")


def _process_log_pattern(base_file: Path) -> re.Pattern[str]:
    stem = re.escape(base_file.stem)
    suffix = re.escape(base_file.suffix)
    if suffix:
        expression = rf"^{stem}-(?P<pid>[1-9][0-9]*){suffix}(?:\.[1-9][0-9]*)?$"
    else:
        expression = rf"^{stem}-(?P<pid>[1-9][0-9]*)(?:\.[1-9][0-9]*)?$"
    return re.compile(expression, re.IGNORECASE if os.name == "nt" else 0)


def _process_lock_pattern(base_file: Path) -> re.Pattern[str]:
    stem = re.escape(base_file.stem)
    suffix = re.escape(base_file.suffix)
    if suffix:
        expression = rf"^{stem}-(?P<pid>[1-9][0-9]*){suffix}\.lock$"
    else:
        expression = rf"^{stem}-(?P<pid>[1-9][0-9]*)\.lock$"
    return re.compile(expression, re.IGNORECASE if os.name == "nt" else 0)


def _cleanup_process_log_files(
    base_file: Path,
    *,
    current_pid: int,
    keep_inactive: int,
) -> None:
    """Keep only the newest completed process-log families.

    Active cli-agent processes are identified through their per-process lock and
    are never removed. The caller holds the cleanup lock, so no new cli-agent
    process can create a process log while cleanup is in progress.
    """

    directory = base_file.parent
    log_pattern = _process_log_pattern(base_file)
    lock_pattern = _process_lock_pattern(base_file)
    families: dict[int, list[Path]] = {}
    lock_files: dict[int, Path] = {}

    for entry in directory.iterdir():
        log_match = log_pattern.fullmatch(entry.name)
        if log_match:
            pid = int(log_match.group("pid"))
            families.setdefault(pid, []).append(entry)
            continue

        lock_match = lock_pattern.fullmatch(entry.name)
        if lock_match:
            lock_files[int(lock_match.group("pid"))] = entry

    inactive: list[tuple[float, int, list[Path], Path]] = []
    for pid, paths in families.items():
        if pid == current_pid:
            continue

        lock_path = lock_files.get(pid)
        # A filename match alone is not evidence that we own a file.
        if (
            lock_path is None
            or not _owned_log_lock(lock_path)
            or not all(_safe_regular_file(path) for path in paths)
        ):
            continue
        probe = _FileLock(lock_path)
        try:
            if not probe.acquire():
                continue
        except (OSError, ValueError):
            continue

        try:
            try:
                newest_mtime = max(path.stat().st_mtime for path in paths)
            except OSError:
                # Cleanup is opportunistic. An editor, virus scanner or another
                # process may temporarily hold an old log file on Windows; that
                # must never prevent a fresh cli-agent process from starting.
                continue
            inactive.append((newest_mtime, pid, paths, lock_path))
        finally:
            probe.release()

    inactive.sort(reverse=True)
    for _mtime, _pid, paths, lock_path in inactive[max(0, keep_inactive):]:
        cleanup_complete = True
        for path in paths:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                cleanup_complete = False
        if cleanup_complete:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    # Remove stale lock files that no longer have a corresponding log family.
    family_pids = set(families)
    for pid, lock_path in lock_files.items():
        if pid == current_pid or pid in family_pids or not _owned_log_lock(lock_path):
            continue
        probe = _FileLock(lock_path)
        try:
            if not probe.acquire():
                continue
        except (OSError, ValueError):
            continue
        probe.release()
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def configure_logging(
    config: LoggingConfig,
    *,
    logger=None,
    default_filename: str | None = None,
) -> None:
    if logger is None:
        logger = logging.getLogger("cli_agent")

    for handler in logger.handlers[:]:
        handler.close()
    logger.handlers.clear()
    logger.propagate = False

    if not config.enabled:
        logger.disabled = True
        return

    level = logging.getLevelName(config.level.upper())
    if not isinstance(level, int):
        raise ValueError(f"Invalid logging level: {config.level}")

    _logging_filename(config.file.name)
    _require_safe_file(config.file)
    if default_filename is not None:
        config = replace(config, file=config.file.with_name(_logging_filename(default_filename)))
    _require_safe_file(config.file)
    if path_entry_is_symlink_or_reparse(config.file.parent):
        raise ValueError("Log directory must not be a symlink or reparse point.")

    config.file.parent.mkdir(parents=True, exist_ok=True)
    log_file = process_log_file(config.file)
    process_lock = _FileLock(_process_lock_file(log_file))

    cleanup_lock = _FileLock(_cleanup_lock_file(config.file))
    with cleanup_lock:
        family_pattern = _process_log_pattern(config.file)
        family = [
            entry for entry in config.file.parent.iterdir()
            if (match := family_pattern.fullmatch(entry.name))
            and match.group("pid") == str(os.getpid())
        ]
        owned = _owned_log_lock(process_lock.path)
        if not owned and (
            family or log_file.exists()
            or path_entry_is_symlink_or_reparse(log_file)
            or process_lock.path.exists()
            or path_entry_is_symlink_or_reparse(process_lock.path)
        ):
            raise ValueError(f"Refusing to overwrite an unowned log family: {log_file}")
        _require_safe_file(log_file)
        for path in family:
            _require_safe_file(path)
        if not process_lock.acquire():
            raise RuntimeError(
                f"Prozess-Logdatei wird bereits verwendet: {log_file}"
            )
        try:
            if not owned:
                process_lock.mark_owned()
            _cleanup_process_log_files(
                config.file,
                current_pid=os.getpid(),
                keep_inactive=config.backup_count,
            )
            handler = _ProcessRotatingFileHandler(
                log_file,
                maxBytes=config.max_bytes,
                backupCount=config.backup_count,
                encoding="utf-8",
                process_lock=process_lock,
            )
        except Exception:
            process_lock.release()
            raise

    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )

    logger.disabled = False
    logger.setLevel(level)
    logger.addHandler(handler)

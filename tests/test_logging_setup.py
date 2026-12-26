from __future__ import annotations

import logging

import pytest

from cli_agent.settings.config import LoggingConfig
from cli_agent.platform.logging_setup import (
    _process_lock_file,
    _LOG_OWNER_MARKER,
    _cleanup_process_log_files,
    configure_logging,
    process_log_file,
)


def test_locked_inactive_log_does_not_block_new_process_logging(
    tmp_path,
    monkeypatch,
) -> None:
    base_file = tmp_path / "cli-agent.log"
    inactive_log = process_log_file(base_file, pid=424242)
    inactive_lock = _process_lock_file(inactive_log)
    inactive_log.write_text("old log", encoding="utf-8")
    inactive_lock.write_bytes(_LOG_OWNER_MARKER)

    original_unlink = type(inactive_log).unlink

    def unlink(path, *args, **kwargs):
        if path == inactive_log:
            raise PermissionError("simulated Windows file lock")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(type(inactive_log), "unlink", unlink)

    logger = logging.getLogger("cli_agent.test_locked_inactive_log")
    logger.handlers.clear()

    configure_logging(
        LoggingConfig(file=base_file, backup_count=0),
        logger=logger,
    )
    try:
        logger.info("new process is running")
        assert process_log_file(base_file).exists()
        assert inactive_log.exists()
        # Keep the matching lock marker when cleanup of its log family was
        # incomplete, so another live process is never misclassified later.
        assert inactive_lock.exists()
    finally:
        for handler in logger.handlers[:]:
            handler.close()
        logger.handlers.clear()


def test_disabled_logging_does_not_create_log_files(tmp_path):
    logger = logging.getLogger("cli_agent.test_disabled_log")
    base_file = tmp_path / "never-created" / "cli-agent.log"
    try:
        configure_logging(LoggingConfig(enabled=False, file=base_file), logger=logger)
        logger.warning("sensitive diagnostics")
        assert logger.disabled
        assert logger.handlers == []
        assert not base_file.parent.exists()
    finally:
        logger.disabled = False


def test_invalid_logging_level_fails_before_creating_file(tmp_path):
    import pytest

    logger = logging.getLogger("cli_agent.test_invalid_log_level")
    base_file = tmp_path / "never-created" / "cli-agent.log"
    with pytest.raises(ValueError, match="Invalid logging level"):
        configure_logging(LoggingConfig(level="INVALID", file=base_file), logger=logger)
    assert logger.handlers == []
    assert not base_file.parent.exists()

def test_cleanup_preserves_unowned_matching_files(tmp_path):
    base = tmp_path / "agent.log"
    unowned = process_log_file(base, pid=111)
    unowned.write_text("foreign")
    unowned.with_name(unowned.name + ".1").write_text("foreign backup")
    _process_lock_file(unowned).write_bytes(b"foreign lock")
    owned = process_log_file(base, pid=222)
    owned.write_text("old own log")
    _process_lock_file(owned).write_bytes(_LOG_OWNER_MARKER)
    _cleanup_process_log_files(base, current_pid=999, keep_inactive=0)
    assert unowned.read_text() == "foreign"
    assert unowned.with_name(unowned.name + ".1").read_text() == "foreign backup"
    assert _process_lock_file(unowned).read_bytes() == b"foreign lock"
    assert not owned.exists()


def test_logging_does_not_claim_unowned_current_family(tmp_path):
    base = tmp_path / "agent.log"
    path = process_log_file(base)
    path.write_text("foreign")
    logger = logging.getLogger("cli_agent.test_foreign_current")
    with pytest.raises(ValueError, match="unowned log family"):
        configure_logging(LoggingConfig(file=base), logger=logger)
    assert path.read_text() == "foreign"
    assert not _process_lock_file(path).exists()


def test_logging_refuses_hardlinked_rotation_target(tmp_path):
    import os
    base = tmp_path / "agent.log"
    path = process_log_file(base)
    foreign = tmp_path / "foreign.txt"
    foreign.write_text("do not change")
    path.write_text("old own log")
    _process_lock_file(path).write_bytes(_LOG_OWNER_MARKER)
    os.link(foreign, path.with_name(path.name + ".1"))
    logger = logging.getLogger("cli_agent.test_hardlinked_backup")
    with pytest.raises(ValueError, match="Unsafe log file"):
        configure_logging(LoggingConfig(file=base), logger=logger)
    assert foreign.read_text() == "do not change"


def test_logging_rejects_symlinked_directory(tmp_path):
    target = tmp_path / "outside"
    target.mkdir()
    link = tmp_path / "logs"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    logger = logging.getLogger("cli_agent.test_linked_log_dir")
    with pytest.raises(ValueError, match="symlink or reparse"):
        configure_logging(LoggingConfig(file=link / "agent.log"), logger=logger)
    assert not list(target.iterdir())


def test_owns_and_rotates_new_log_family(tmp_path):
    base = tmp_path / "agent.log"
    logger = logging.getLogger("cli_agent.test_rotation")
    config = LoggingConfig(file=base, backup_count=2, max_bytes=150)
    try:
        configure_logging(config, logger=logger)
        logger.info("first " + "x" * 150)
        logger.info("second " + "y" * 150)
        with _process_lock_file(process_log_file(base)).open("rb") as handle:
            handle.seek(1)
            assert handle.read() == _LOG_OWNER_MARKER[1:]
        assert process_log_file(base).with_name(process_log_file(base).name + ".1").exists()
        # Reconfiguring the same process reopens its own family, never a foreign one.
        configure_logging(config, logger=logger)
        logger.info("third")
        assert "third" in process_log_file(base).read_text()
    finally:
        for handler in logger.handlers[:]:
            handler.close()
        logger.handlers.clear()

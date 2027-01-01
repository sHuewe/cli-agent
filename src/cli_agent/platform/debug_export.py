"""Opt-in, private experiment bundles for the managed terminal CLI."""
from __future__ import annotations

from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import asdict
from datetime import date, time
import json
import math
import logging
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any

from cli_agent.models.image_input import redact_image_messages
from cli_agent.platform.logging_setup import process_log_file
from cli_agent.runtime.debug_trace import _ensure_trace_gitignore
from cli_agent.runtime.context_diagnostics import phase_context_snapshot
from cli_agent.security.filesystem_security import (
    bounded_regular_file_chunks,
    path_entry_is_symlink_or_reparse,
    validate_portable_relative_path,
)
from cli_agent.settings.config import AppConfig
from cli_agent.settings.output_labels import (
    effective_mode, effective_position, metadata, render_output, sidecar_path,
    validate_identity,
)

logger = logging.getLogger(__name__)


def validate_debug_name(name: str) -> str:
    """One portable directory name, never a path or a Windows device."""
    if not isinstance(name, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", name) is None:
        raise ValueError("--debug-name requires 1–80 letters, digits, underscores, dots or hyphens; start with a letter or digit.")
    validate_portable_relative_path(name)
    return name


def require_debug_export(name: str, policy: object) -> None:
    validate_debug_name(name)
    if getattr(policy, "allow_debug_trace", False) is not True:
        raise PermissionError("--debug-name requires administrative logging.allow_debug_trace = true.")


def _redact_config(value: Any) -> Any:
    """Do not copy literal transport credentials or resolve environment secrets."""
    if isinstance(value, dict):
        return {
            key: (
                {name: "[redacted]" for name in item}
                if key.casefold() in {"headers", "env"} and isinstance(item, dict)
                else "[redacted]" if key.casefold() in {
                    "api_key", "access_token", "authorization", "password", "secret", "token",
                } and item is not None
                else _redact_config(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [_redact_config(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


class DebugExport:
    """An exclusively created, non-reusable experiment directory."""

    def __init__(
        self, workspace: Path, name: str, config: AppConfig, policy: object, *,
        response_format: str = "text", ai_label: str | None = None,
        ai_label_position: str | None = None,
    ):
        require_debug_export(name, policy)
        self.workspace = workspace.resolve(strict=True)
        self.config = config
        self.response_format = response_format
        self.label_mode = effective_mode(config.output_ai_label,
                                         getattr(policy, "minimum_output_ai_label", "none"), ai_label)
        self.label_position = effective_position(config.output_ai_label_position, ai_label_position)
        if self.label_mode != "none":
            validate_identity(config.model.model)
            validate_identity(config.model.provider)

        parent = self.workspace / ".cli-agent"
        debug_root = parent / "debug"
        for folder in (parent, debug_root):
            if path_entry_is_symlink_or_reparse(folder):
                raise ValueError("Unsafe debug export directory.")
            folder.mkdir(mode=0o700, exist_ok=True)
            if path_entry_is_symlink_or_reparse(folder) or not folder.is_dir() or folder.resolve().parts != folder.parts:
                raise ValueError("Unsafe debug export directory.")
        # Restrict ignore rules to the debug directory, leaving project.toml
        # and the user's existing workspace ignore rules untouched.
        _ensure_trace_gitignore(debug_root)
        self.directory = debug_root / name
        try:
            self.directory.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise ValueError(f"Debug experiment already exists: {name}. Choose another --debug-name.") from exc
        identity = self.directory.lstat()
        self._identity = (identity.st_dev, identity.st_ino)

        effective = asdict(config)
        # These are the output settings actually applied to result.md.
        effective["output_ai_label"] = self.label_mode
        effective["output_ai_label_position"] = self.label_position
        self._write_json("config.json", _redact_config(effective))

    def _check_directory(self) -> None:
        for folder in (self.workspace, self.directory.parent.parent,
                       self.directory.parent, self.directory):
            if path_entry_is_symlink_or_reparse(folder) or folder.resolve(strict=True).parts != folder.parts:
                raise ValueError("Debug export directory was redirected.")
        status = self.directory.lstat()
        if not stat.S_ISDIR(status.st_mode) or (status.st_dev, status.st_ino) != self._identity:
            raise ValueError("Debug export directory was replaced.")

    @contextmanager
    def _new_file(self, name: str):
        # Names are chosen by the host, never by model output. In addition
        # to exclusive creation, pin POSIX ancestry against rename/symlink races.
        validate_portable_relative_path(name)
        if "/" in name or "\\" in name or name in {".", ".."}:
            raise ValueError("Debug export file must be a basename.")
        self._check_directory()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with ExitStack() as stack:
            if os.name == "posix" and os.open in os.supports_dir_fd:
                dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                parent_fd = os.open(self.workspace, dir_flags)
                stack.callback(os.close, parent_fd)
                for component in self.directory.relative_to(self.workspace).parts:
                    parent_fd = os.open(component, dir_flags, dir_fd=parent_fd)
                    stack.callback(os.close, parent_fd)
                status = os.fstat(parent_fd)
                if (status.st_dev, status.st_ino) != self._identity:
                    raise ValueError("Debug export directory was replaced.")
                fd = os.open(name, flags, 0o600, dir_fd=parent_fd)
            else:
                fd = os.open(self.directory / name, flags, 0o600)
            with os.fdopen(fd, "wb") as handle:
                yield handle

    def _write_text(self, name: str, content: str) -> None:
        with self._new_file(name) as handle:
            handle.write(content.encode("utf-8"))

    def _write_json(self, name: str, content: Any) -> None:
        self._write_text(name, json.dumps(content, ensure_ascii=True, indent=2, allow_nan=False) + "\n")

    def capture(self, agent: Any) -> None:
        # Project the model-visible histories exactly as the UI does. Do not
        # export raw image payloads or unbounded provider-internal state.
        self._write_json("llm_context.json", redact_image_messages(phase_context_snapshot(agent)))
        self._write_json("tokens.json", agent.token_usage_snapshot())

    def write_result(self, answer: str) -> None:
        path = self.directory / "result.md"
        text = render_output(answer, path, mode=self.label_mode,
                             response_format=self.response_format, model=self.config.model.model,
                             provider=self.config.model.provider, position=self.label_position)
        self._write_text(path.name, text)
        if self.label_mode != "none":
            self._write_text(sidecar_path(path).name, metadata(
                text, model=self.config.model.model, provider=self.config.model.provider,
            ))

    def copy_logs(self) -> None:
        if not self.config.logging.enabled:
            return
        for handler in logging.getLogger("cli_agent").handlers:
            handler.flush()
        current = process_log_file(self.config.logging.file)
        # Copy only this process's normal/rotated logs, not other CLI sessions,
        # lock files, or unrelated files in the application log directory.
        pattern = re.compile(re.escape(current.name) + r"(?:\.[1-9][0-9]*)?\Z")
        paths = (
            sorted(path for path in current.parent.iterdir() if pattern.fullmatch(path.name))
            if current.parent.is_dir() else []
        )
        for path in paths:
            try:
                status = path.lstat()
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(status.st_mode) or status.st_nlink != 1
                    or path_entry_is_symlink_or_reparse(path)):
                raise ValueError("Unsafe source log file.")
            with bounded_regular_file_chunks(
                path.parent, path.name, max_bytes=status.st_size,
                expected_identity=(status.st_dev, status.st_ino),
            ) as chunks, self._new_file(path.name) as target:
                for chunk in chunks:
                    target.write(chunk)

    @staticmethod
    def _finish(callback, *args) -> None:
        # A diagnostic failure must not mask an ongoing model/runtime failure.
        failed = sys.exc_info()[0] is not None
        try:
            callback(*args)
        except Exception as exc:
            if not failed:
                raise
            logger.warning("Could not finish debug export after a failed run: %s", type(exc).__name__)

    @asynccontextmanager
    async def session(self, agent: Any):
        """Capture while the agent is live, then copy logs after its cleanup."""
        try:
            async with agent:
                try:
                    yield agent
                finally:
                    self._finish(self.capture, agent)
        finally:
            self._finish(self.copy_logs)

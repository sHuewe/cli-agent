"""Disposable offline interpreter toolset using the hardened executor.

The operator selects one pinned runtime and the executor. Model calls cannot
pick an image, network, Docker flags, host paths or an arbitrary interpreter.
The product uses the same program construction for generated code; artifact
publication and input authorization remain at the product boundary.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic_ai import ModelRetry
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.toolsets import FunctionToolset

from cli_agent.sandbox.runtime import SandboxError
from cli_agent.sandbox.executor import SandboxExecutor
from cli_agent.settings.sandbox_config import RuntimeConfig

MAX_ARGUMENTS = 64
MAX_CODE_BYTES = 64_000
_LANGUAGE_SUFFIXES = {"python": ".py", "javascript": ".cjs", "bash": ".sh"}


class SandboxInputError(SandboxError):
    """Fixed, model-facing validation error."""


def interpreter_argv(config: RuntimeConfig, language: str, script: str, args: Any) -> list[str]:
    if not isinstance(language, str) or language not in config.language_interpreters():
        raise SandboxError("Language is not authorized for this runtime.")
    if not isinstance(args, list) or len(args) > MAX_ARGUMENTS or any(
        not isinstance(arg, str) or len(arg) > 4096 or "\x00" in arg for arg in args
    ):
        raise SandboxInputError("args must be an array of at most 64 strings, each at most 4096 characters and without NUL.")
    return [config.language_interpreters()[language],
            *(["-B", "-u"] if language == "python" else []), script, *args]


def bounded_code_bytes(code: str) -> bytes:
    if not isinstance(code, str) or len(code) > MAX_CODE_BYTES:
        raise SandboxError("Code exceeds quota.")
    payload = code.encode("utf-8")
    if len(payload) > MAX_CODE_BYTES:
        raise SandboxError("Code exceeds quota.")
    return payload


def generated_program(config: RuntimeConfig, language: str, code: str, args: Any):
    if config.network_enabled is not False:
        raise SandboxError("Generated code requires an offline runtime.")
    payload = bounded_code_bytes(code)
    if not isinstance(language, str):
        raise SandboxInputError("language must be a string from the advertised execution environments.")
    script = "main" + _LANGUAGE_SUFFIXES.get(language, ".code")
    return interpreter_argv(config, language, "/work/" + script, args), {script: payload}


@dataclass
class OfflineInterpreter(AbstractCapability):
    """A native standalone tool, with no host reads or artifact publication.

    Only explicitly configured offline execution is supported. Returned file
    names and sizes are metadata, not trusted host paths or content. The
    caller needing artifact bytes uses the executor's host-side API directly.
    """

    runtime: RuntimeConfig
    executor: SandboxExecutor

    def __post_init__(self):
        if self.runtime.network_enabled is not False:
            raise ValueError("OfflineInterpreter requires an offline runtime.")

    def get_toolset(self):
        toolset = FunctionToolset(id="offline_interpreter")

        @toolset.tool_plain(sequential=True)
        async def execute_code(language: str, code: str, args: list[str] | None = None) -> dict:
            """Run generated code in the configured offline disposable container."""
            try:
                argv, files = generated_program(self.runtime, language, code, args if args is not None else [])
                result = await self.executor.execute(self.runtime, argv, files)
            except SandboxInputError as exc:
                raise ModelRetry(str(exc)) from None
            except SandboxError:
                raise ModelRetry("Sandbox execution rejected or failed.") from None
            return {"exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr,
                    "files": [{"name": name, "size": len(data)} for name, data in result.files.items()]}

        return toolset

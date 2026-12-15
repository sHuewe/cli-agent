"""Trusted executor selection. No model or project-controlled imports."""
from typing import Mapping, Protocol, Sequence

from cli_agent.sandbox.runtime import DockerBackend, ExecutionResult, SandboxRuntime
from cli_agent.settings.sandbox_config import RuntimeConfig, SandboxConfig


class SandboxExecutor(Protocol):
    async def execute(self, runtime: RuntimeConfig, argv: Sequence[str],
                      files: Mapping[str, bytes]) -> ExecutionResult: ...


def create_sandbox_executor(policy: SandboxConfig) -> SandboxExecutor:
    if policy.backend == "remote":
        from cli_agent.sandbox.remote import RemoteSandboxExecutor
        if policy.remote is None:
            raise ValueError("Missing administrator remote sandbox configuration.")
        return RemoteSandboxExecutor(policy.remote)
    return SandboxRuntime(DockerBackend(
        policy.docker_executable, backend=policy.backend,
        wsl_distribution=policy.wsl_distribution, wsl_executable=policy.wsl_executable,
    ))

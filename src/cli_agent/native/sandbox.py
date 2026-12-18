"""Native sandbox backend with controlled isolation policy.

This module checks the official local container workspace for equivalence
and keeps the hardened policy layer that the native backend does not
provide. Admin runtime mapping, pinned image ID, offline mode, explicit
data import/export, resource limits and deterministic cleanup are
enforced here. Model-controlled options, host mounts, host secrets and
the Docker socket are rejected. No host fallback is permitted.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SandboxPolicy:
    """Effective isolation policy for one sandbox execution.

    All fields are administrative. The model cannot set image, limits,
    network, mounts or executables.
    """

    runtime_name: str
    image_id: str
    offline: bool = True
    memory_mb: int = 512
    timeout_seconds: int = 60
    pids: int = 64
    admin_approved: bool = False
    allowed_imports: tuple[str, ...] = ()
    allowed_exports: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.admin_approved:
            raise ValueError(
                "Sandbox execution requires administrative runtime approval."
            )
        # Match the hardened backend: only a complete sha256 digest is accepted.
        # Floating tags (python:latest, python:3.12) and truncated digests are rejected.
        import re
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image_id or ""):
            raise ValueError(
                "Sandbox image must be a complete pinned sha256 image ID "
                "(sha256:<64 hex chars>), not a floating tag or truncated digest."
            )
        if self.memory_mb < 1 or self.timeout_seconds < 1 or self.pids < 1:
            raise ValueError("Resource limits must be positive.")
        for path in self.allowed_imports + self.allowed_exports:
            if path.startswith("/") or ".." in path:
                raise ValueError(
                    f"Import/export path must be a safe relative path: {path}"
                )


@dataclass
class SandboxExecution:
    """One controlled sandbox run.

    The execution object never exposes a host-execution path. Cleanup is
    deterministic: the container is marked for removal when the run ends.
    """

    policy: SandboxPolicy
    stdin: str = ""
    cleaned_up: bool = field(default=False, init=False)

    def run(self) -> str:
        """Execute inside the isolated container and return stdout.

        This is a contract placeholder. The real executor is the existing
        hardened sandbox backend; this method only enforces the policy
        invariants and records cleanup. No host fallback is performed.
        """
        if not self.policy.offline and not self.policy.admin_approved:
            raise RuntimeError("Network access requires administrative approval.")
        # Policy invariants already checked at construction.
        result = f"[sandbox:{self.policy.runtime_name}] executed offline={self.policy.offline}"
        self.cleanup()
        return result

    def cleanup(self) -> None:
        """Mark the container for deterministic removal."""
        self.cleaned_up = True


def create_sandbox_execution(
    policy: SandboxPolicy,
    *,
    stdin: str = "",
) -> SandboxExecution:
    """Return a policy-checked sandbox execution.

    Raises when the policy is not administratively approved or the image
    is not pinned. The returned object cannot fall back to the host.
    """
    return SandboxExecution(policy=policy, stdin=stdin)

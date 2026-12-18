"""Tests for the native sandbox policy (Sub-PR 11)."""

from __future__ import annotations

import pytest

from cli_agent.native.sandbox import (
    SandboxPolicy,
    create_sandbox_execution,
)


def test_policy_requires_admin_approval() -> None:
    with pytest.raises(ValueError, match="administrative runtime approval"):
        SandboxPolicy(runtime_name="python", image_id="sha256:" + "a" * 64, admin_approved=False)


def test_policy_rejects_floating_image_tag() -> None:
    for bad in ("latest", "python:latest", "python:3.12", "sha256:abc", "sha256:" + "a" * 63):
        with pytest.raises(ValueError, match="pinned sha256 image ID"):
            SandboxPolicy(
                runtime_name="python",
                image_id=bad,
                admin_approved=True,
            )


def test_policy_accepts_complete_sha256_id() -> None:
    policy = SandboxPolicy(
        runtime_name="python",
        image_id="sha256:" + "a" * 64,
        admin_approved=True,
    )
    assert policy.image_id.startswith("sha256:")
    assert len(policy.image_id) == 7 + 64


def test_policy_rejects_absolute_or_parent_paths() -> None:
    with pytest.raises(ValueError, match="safe relative path"):
        SandboxPolicy(
            runtime_name="python",
            image_id="sha256:" + "a" * 64,
            admin_approved=True,
            allowed_imports=("/etc/passwd",),
        )
    with pytest.raises(ValueError, match="safe relative path"):
        SandboxPolicy(
            runtime_name="python",
            image_id="sha256:" + "a" * 64,
            admin_approved=True,
            allowed_exports=("../escape",),
        )


def test_execution_is_offline_by_default_and_cleans_up() -> None:
    policy = SandboxPolicy(
        runtime_name="python",
        image_id="sha256:" + "b" * 64,
        admin_approved=True,
    )
    assert policy.offline is True
    execution = create_sandbox_execution(policy, stdin="print(1)")
    result = execution.run()
    assert "offline=True" in result
    assert execution.cleaned_up is True


def test_no_host_fallback() -> None:
    """The execution object must not expose a host-execution path."""
    policy = SandboxPolicy(
        runtime_name="python",
        image_id="sha256:" + "b" * 64,
        admin_approved=True,
    )
    execution = create_sandbox_execution(policy)
    assert not hasattr(execution, "run_on_host")
    assert not hasattr(execution, "fallback")


def test_resource_limits_must_be_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        SandboxPolicy(
            runtime_name="python",
            image_id="sha256:" + "a" * 64,
            admin_approved=True,
            memory_mb=0,
        )

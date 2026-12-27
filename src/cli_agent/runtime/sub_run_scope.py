"""Install only the delegated state on the owning, exclusive session worker."""
from __future__ import annotations

from contextlib import contextmanager

from cli_agent.models.model import isolated_model_client


@contextmanager
def sub_run_scope(agent, *, evidence, artifact_refs, skills, sandbox):
    """Temporarily bind child state without copying the agent or its authority.

    Configured connections, permissions, request budgets, artifact registry,
    usage accounting and callbacks remain shared. Always restore the previous
    bindings, including attributes that were absent before delegation.
    """
    child = {
        "_coordinator_evidence_state": agent._evidence_state,
        "_evidence_state": evidence,
        "_sub_run_artifact_refs": artifact_refs,
        "model_client": isolated_model_client(agent.model_client),
    }
    if skills is not None:
        child["_skills"] = skills
    if sandbox is not None:
        child["_sandbox_tools"] = sandbox
    missing = object()
    # Even an absent/None skill or sandbox manager must be restored if
    # a failing child installs one. Do not expose additional bindings.
    previous = {name: getattr(agent, name, missing)
                for name in (*child, "_skills", "_sandbox_tools")}
    try:
        for name, value in child.items():
            setattr(agent, name, value)
        yield
    finally:
        for name, value in previous.items():
            if value is missing:
                agent.__dict__.pop(name, None)
            else:
                setattr(agent, name, value)

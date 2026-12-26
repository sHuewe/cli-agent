"""Compatibility shim.

The actual product-phase runner and dispatch logic now live in
`product_phase.py`. This module re-exports the historical names so that
existing call sites and tests continue to work without change.

New code should import from `cli_agent.runtime.product_phase`.
"""
from __future__ import annotations

from cli_agent.runtime.product_phase import (
    process_tool_calls,
    execute_sub_run,
    register_artifact,
    PhaseRunState as ModelLoopRunState,
    dispatch_batch,
    run_product_phase as run_model_loop,
    _assign_tool_call_ids,
)

__all__ = [
    "ModelLoopRunState",
    "dispatch_batch",
    "run_model_loop",
    "_assign_tool_call_ids",
    "process_tool_calls",
    "execute_sub_run",
    "register_artifact",
]

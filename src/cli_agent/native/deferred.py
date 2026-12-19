"""Strict native deferred-call resolution over an authorized effect batch.

The policy owner provides the exact accepted calls and recorded rejections.
Call IDs from the model never authorize arbitrary names or new effects.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping

from pydantic_ai import DeferredToolRequests, DeferredToolResults


async def resolve_effect_batch(
    requests: DeferredToolRequests,
    *,
    accepted: Mapping[str, str],
    rejected: Mapping[str, str],
    execute: Callable[[str, str], Awaitable[object]],
) -> DeferredToolResults:
    """Resolve external native calls, validating the whole envelope first.

    Rejected calls can be missing (e.g. unavailable tools are handled by the
    native graph); accepted calls must all be present. Approval-kind decisions
    are intentionally not mixed with external effects.
    """
    if requests.approvals:
        raise RuntimeError("Unexpected native approval kind in effect batch.")
    pending = {call.tool_call_id: call.tool_name for call in requests.calls}
    if (len(pending) != len(requests.calls)
            or set(accepted) & set(rejected)
            or set(accepted) - set(pending)
            or set(pending) - (set(accepted) | set(rejected))
            or any(requests.kind(i) != "external" for i in pending)
            or any((accepted.get(i) if i in accepted else rejected.get(i)) != n for i, n in pending.items())):
        raise RuntimeError("Deferred tool requests do not match the authorized response batch.")
    return requests.build_results(calls={
        call.tool_call_id: await execute(call.tool_call_id, call.tool_name)
        for call in requests.calls
    })

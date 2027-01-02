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
    dispatch: Callable[[], Awaitable[Mapping[str, object]]] | None = None,
    execute: Callable[[str, str], Awaitable[object]] | None = None,
) -> DeferredToolResults:
    """Validate the entire native envelope, then dispatch the product batch once.

    Rejected calls can be missing (e.g. unavailable tools are handled by the
    native graph); accepted calls must all be present. Approval-kind decisions
    are intentionally not mixed with external effects. The dispatcher uses the
    product's admitted raw calls, never arguments supplied by the graph.
    Standalone consumers may still supply the original per-call execute hook;
    managed product phases use only the batch dispatch hook.
    """
    if dispatch is not None and execute is not None:
        raise TypeError("Provide exactly one of dispatch or execute.")
    if dispatch is None and execute is None:
        raise TypeError("Provide exactly one of dispatch or execute.")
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
    if dispatch is not None:
        results = await dispatch()
    elif execute is not None:
        # Preserve the standalone reusable helper's existing call contract.
        results = {call_id: await execute(call_id, name) for call_id, name in pending.items()}
    else:
        raise TypeError("Missing effect dispatcher.")
    if set(pending) - results.keys():
        raise RuntimeError("Deferred tool batch did not produce all requested results.")
    return requests.build_results(calls={call_id: results[call_id] for call_id in pending})

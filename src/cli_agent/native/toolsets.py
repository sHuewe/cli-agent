"""Live product tool catalogs on Pydantic AI's external toolset.

The graph discovers tools and requests deferred results. The product owns the
catalog, exact admission and effect/approval boundary. Native Evidence tools
are supplied by their capability rather than registered a second time here.
"""
from __future__ import annotations

from pydantic_ai import RunContext
from pydantic_ai.toolsets import ExternalToolset

from cli_agent.native.provider import native_tool_definition


def external_definitions(catalog, *, exclude=()):
    return [native_tool_definition(entry, require_schema=False) for entry in catalog
            if entry["function"]["name"] not in exclude]


class PolicyToolset(ExternalToolset):
    """Expose the current product catalog; no tool can execute via this class."""

    def __init__(self, phase):
        super().__init__([], id="cli-agent-policy-effects")
        self.phase = phase

    async def get_tools(self, ctx: RunContext):
        offered = self.phase.get_tools()
        self.phase.offered_names = {t["function"]["name"] for t in offered}
        self.tool_defs = external_definitions(
            offered, exclude=getattr(self.phase, "native_evidence_names", ()),
        )
        return await super().get_tools(ctx)

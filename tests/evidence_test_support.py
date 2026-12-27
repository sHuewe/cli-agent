"""Use the production host bridge, including its isolated validator."""
from types import SimpleNamespace
from uuid import uuid4

from cli_agent.native.evidence import evidence_capabilities


async def invoke_evidence(agent, state, operation, args):
    agent._evidence_state = state
    _, capability = evidence_capabilities(SimpleNamespace(agent=agent, phase="main"))
    return await capability.invoke_registered_tool(
        SimpleNamespace(model=None, tool_call_id=uuid4().hex),
        "agent__" + operation, args,
    )

# Agent orchestration

`agent.py` builds the agent, `agent_conversation.py` manages conversation messages and the explicit preparation-phase sequence (`_run_preparation_phases`), `product_phase.py` owns product-specific batch reservation and effect dispatch for the native Pydantic AI graph (shared live external toolset and deferred resolver in `../native/toolsets.py` and `../native/deferred.py`), `agent_mcp.py` manages MCP server/tool lifecycle, `agent_tool_calls.py` executes tool requests and `agent_prompts.py` supplies prompt content.

The runtime integrates `models/`, `context/`, `state/` and `security/`. It enforces MCP authorization irrespective of CLI, HTTP or Flow callers. Keep tool side effects, evidence/plan updates, token budgets and sub-run isolation explicit and testable.

`debug_trace.py` owns the sole admin-gated, bounded content diagnostic file format (JSONL).

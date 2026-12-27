# Agent orchestration

`agent.py` builds the agent, `agent_conversation.py` manages conversation messages and the explicit preparation-phase sequence (`_run_preparation_phases`), `product_phase.py` owns product-specific batch reservation and effect dispatch for the native Pydantic AI graph (shared live external toolset and deferred resolver in `../native/toolsets.py` and `../native/deferred.py`), `agent_mcp.py` manages MCP server/tool lifecycle, `agent_tool_calls.py` executes tool requests and `agent_prompts.py` supplies prompt content.

The tool-bearing phases share native graph setup in `../native/phase_graph.py`.
`../native/runtime.py` owns the common product effect admission and lifecycle;
`../native/conversation_phase.py` and `../native/knowledge_phase.py` own
the phase-specific policies. `planning.py` handles read-only preparation
independently of Main.

`sub_run_scope.py` installs the delegated evidence, model, skills and sandbox
bindings on the same exclusive session worker, then restores the coordinator
even on cancellation or failure. Connections, approvals, request budgets and
artifact registry remain shared. Evidence transfer is separate
(`../state/sub_run_evidence.py`); per-model diagnostic isolation is also
shared with Vision and Evidence validation (`../models/model.py`).

The runtime integrates `models/`, `context/`, `state/` and `security/`. It enforces MCP authorization irrespective of CLI, HTTP or Flow callers. Keep tool side effects, evidence/plan updates, token budgets and sub-run isolation explicit and testable.

`debug_trace.py` owns the sole admin-gated, bounded content diagnostic file format (JSONL).

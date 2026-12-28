# Agent orchestration

`agent.py` composes the product session and initializes its configuration.
`agent_prompt.py` renders the Main prompt from explicitly selected inputs;
`agent_tools.py` projects the live tool catalog and availability, and
`../security/mcp_authorization.py` owns instruction trust, exact server identity,
contract-bound auto-approval and interactive approval.
`agent_conversation.py` manages conversation messages and the explicit preparation-phase sequence (`_run_preparation_phases`), `product_phase.py` owns product-specific batch reservation and effect dispatch for the native Pydantic AI graph (shared live external toolset and deferred resolver in `../native/toolsets.py` and `../native/deferred.py`), `agent_mcp.py` manages MCP server/tool lifecycle, `agent_tool_calls.py` executes tool requests and `generic_knowledge.py` supplies backend-independent source selection and retrieval guidance.

MCP lifecycle owns one live session registry. `mcp_catalog.py` stages discovery
without modifying that registry. Metadata validation, reserved-name and
historic-identity checks, and instruction-trust classification must succeed
before committing discovery. Disconnect invalidates routes and session grants
before closing transports; pending approvals cannot grant access to a replacement
connection. Native MCP handshakes remain behind the guarded stdio/HTTP connectors.

The tool-bearing phases share native graph setup in `../native/phase_graph.py`.
`../native/runtime.py` owns the common product effect admission and lifecycle;
`../native/conversation_phase.py` and `../native/generic_knowledge_phase.py` own
the phase-specific policies. `planning.py` handles read-only preparation
independently of Main.

The guarded backend executor in `agent_tool_calls.py` keeps admission
(argument, route and schema checks), approvals, the last live-route check
and the actual transport invocation in that order. `tool_result_delivery.py`
owns the raw outcome reporting, fail-closed metadata-only projection,
compression, evidence snapshots and user notices. The generic Knowledge
source selection checks and retrieval limits are isolated in
`generic_knowledge.py`. Do not bypass these product guarantees by calling
an unwrapped native toolset directly from a product phase.

`sub_run_scope.py` installs the delegated evidence, model, skills and sandbox
bindings on the same exclusive session worker, then restores the coordinator
even on cancellation or failure. Connections, approvals, request budgets and
artifact registry remain shared. Evidence transfer is separate
(`../state/sub_run_evidence.py`); per-model diagnostic isolation is also
shared with Vision and Evidence validation (`../models/model.py`).

The runtime integrates `models/`, `context/`, `state/` and `security/`. It enforces MCP authorization irrespective of CLI, HTTP or Flow callers. Keep tool side effects, evidence/plan updates, token budgets and sub-run isolation explicit and testable.

`debug_trace.py` owns the sole admin-gated, bounded content diagnostic file format (JSONL).

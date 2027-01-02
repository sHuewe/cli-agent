# Agent state and sub-runs

`product_evidence.py` adapts the shared `cli_agent.evidence` capability session to product-specific artifact metadata and persistence. `plan.py` owns independent task-scoped plans. `evidence_diagnostics.py` provides product diagnostic lifecycle and conversation projection. `sub_runs.py` validates and coordinates delegated runs; `sub_run_evidence.py` owns the explicit Evidence/source/artifact handoff and promotion. `../runtime/sub_run_scope.py` owns the temporary child bindings on the exclusive session worker. `agent_types.py`, `agent_permissions.py` and `message_visibility.py` define shared execution types, permissions and context visibility.

Evidence remains available across user prompts within the same session; plans are discarded for a new task. Child runs cannot spawn further child runs or bypass security/permissions. State transitions must be covered with behavioral regression tests.

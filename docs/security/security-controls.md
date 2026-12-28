# Security control evidence map

This map links upstream technical controls to implementation areas and review
evidence. It is not a completed independent audit or an assertion of
compliance with any specific regulatory or classified-information regime.
Review the exact release and deployment profile. The historical security
reviews are retained unchanged in [security-report-ki](security-report-ki/README.md).

| ID | Control / objective | Implementation area | Evidence / limitation |
| --- | --- | --- | --- |
| NET-01 | Restrict model, MCP and web destinations | [network policy](../../src/cli_agent/security/network_policy.py), [admin policy](../../src/cli_agent/settings/admin_config.py) | [Security: network](security.md#network); negative host/redirect tests; not a process firewall |
| NET-02 | Protect remote HTTP transport | [model clients](../../src/cli_agent/models/), [web context](../../src/cli_agent/context/web_context.py), [MCP runtime](../../src/cli_agent/runtime/agent_mcp.py) | HTTPS required for non-loopback destinations; [shared TLS 1.2+ context](../../src/cli_agent/security/tls.py) and [handshake tests](../../tests/test_tls.py) for core HTTPX clients; loopback OTLP/gRPC and external components outside this guarantee |
| ADM-01 | Separate user settings from mandatory machine policy | [admin configuration](../../src/cli_agent/settings/admin_config.py), [execution wiring](../../src/cli_agent/platform/execution.py) | [Admin example](../../admin_config.example.toml), Windows ACL setup; local administrators and SDK hosts trusted |
| MCP-01 | Constrain external process launch | [MCP lifecycle](../../src/cli_agent/runtime/agent_mcp.py), [execution wiring](../../src/cli_agent/platform/execution.py) | Admin-owned command/args/env; external process itself not sandboxed |
| MCP-02 | Pin permanent external approvals | [MCP contracts](../../src/cli_agent/security/mcp_contracts.py) | Identity and tool-schema drift tests; other approvals remain scoped to their defined lifetime |
| MCP-03 | Validate tool requests and results | [tool calls](../../src/cli_agent/runtime/agent_tool_calls.py), [result delivery](../../src/cli_agent/runtime/tool_result_delivery.py), [knowledge admission](../../src/cli_agent/runtime/knowledge_tool_calls.py), [schema guards](../../src/cli_agent/security/mcp_schema_guard.py), [limits](../../src/cli_agent/security/mcp_limits.py) | Unknown/invalid/disabled tools and bounded results; preparse transport DoS residual risk |
| FS-01 | Restrict built-in file operations | [filesystem security](../../src/cli_agent/security/filesystem_security.py), [workspace access](../../src/cli_agent/platform/workspace_access.py) | Traversal/link/protected-path tests; not an OS-wide security boundary |
| KNO-01 | Bound knowledge retrieval | [OKF repository](../../src/cli_agent/okf_mcp_server/repository.py), [knowledge runtime](../../src/cli_agent/context/agent_knowledge.py) | Read-only selected root, navigation and budgets; root selection remains a user decision |
| EXEC-01 | Separate trusted host code from model execution | [sandbox runtime](../../src/cli_agent/sandbox/runtime.py), [Flow Python steps](../flow/flow-python-script.md) | No generic host-shell tool; optional sandbox; explicit host scripts and external MCPs independently trusted |
| EXEC-02 | Bound optional sandbox capabilities | [sandbox contract](sandbox.md), [sandbox policy](../../src/cli_agent/settings/sandbox_config.py) | Offline default, explicit admin runtime mapping, container limits; bridge network exception for approved installed scripts |
| FLOW-01 | Restrict and validate workflow execution | [Flow Runner](../../src/cli_agent/workflows/flow.py), [root input resolution](../../src/cli_agent/workflows/flow_invocation.py), [step tool policy](../flow/flow-step-tool-policy.md) | [External root regression tests](../../tests/test_flow_external_root.py); fixed definition root separate from workspace data/output boundary, explicit typed inputs, static resource and capability selection; ordinary checkpoint freshness remains author responsibility; trusted scripts retain host permissions |
| AI-01 | Limit prompt-injection impact | [conversation](../../src/cli_agent/runtime/agent_conversation.py), [tool dispatch](../../src/cli_agent/runtime/agent_tool_calls.py) | Untrusted reference separation plus deterministic authorization; granted tools can still be misused |
| AI-02 | Support traceability and grounding | [evidence validation](../knowledge/evidence-source-validation.md), [state](../../src/cli_agent/state/) | Source-linked findings, optional tool-free validation; not truth or final-answer guarantee |
| LOG-01 | Minimize diagnostic content | [security logging](security.md#logging), [data lifecycle](../architecture/data-flow.md#dfd-4--data-storage-and-lifecycle) | Sensitive diagnostic options off by default; OS protection, retention and integrity remain deployment tasks |
| TEL-01 | Restrict optional tracing | [telemetry](telemetry.md), [implementation](../../src/cli_agent/platform/telemetry.py) | Loopback metadata exporter; [admin policy](../../src/cli_agent/settings/admin_config.py) AND user opt-in required; [regression tests](../../tests/test_telemetry.py); collector forwarding requires review |
| SUP-01 | Reproducible dependency inventory | [CI and releases](../architecture/ci-release.md), [lockfile](../../uv.lock), [Tests workflow](../../.github/workflows/tests.yml) | Locked tests, core reference SBOM, checksums; actual deployment inventory still required |
| SUP-02 | Detect known Python dependency vulnerabilities | [CI dependency audit](../architecture/ci-release.md#dependency-vulnerability-assessment), [Security Policy](../../SECURITY.md) | Strict pip-audit checks; core/web/telemetry release gate; separate advisory ChromaDB and LanceDB scans outside core baseline (scan errors fail; findings warn); actual deployment inventory and advisory limitations apply |

The repository's [tests](../../tests/) and [CI coverage reports](../architecture/ci-release.md#test-matrix) provide automated
verification evidence. This document identifies verification areas, not
individually executed test results. A deployment owner must record actual
test results, accepted residual risks, responsibilities and approved
versions. See the [enterprise rollout checklist](company-deployment-checklist.md).

Additional audit evidence: [metadata-only audit stream, deterministic adversarial regression suite, static analysis, secret scanning and release provenance](security-audit.md). These are upstream evidence mechanisms, not a protected administrative access log or independent security assessment.

**AI-03 — explicit output transparency:** [AI output labeling](output-labels.md), [policy](../../src/cli_agent/settings/output_labels.py), [output handling](../../src/cli_agent/context/file_context.py) and [regression tests](../../tests/test_output_labels.py). Model/provider metadata and visible MD/TXT labels are optional or administratively required for explicit model outputs. No signature or comprehensive labeling of separately published/tool-generated files.

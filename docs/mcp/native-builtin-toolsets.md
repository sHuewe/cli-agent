# Native built-in toolsets and execution boundaries

The built-in OS, Data and OKF tools are registered with Pydantic AI
`FunctionToolset` via `@toolset.tool_plain()`. Each operation has one Python
implementation. MCP export uses the same registered functions, signatures and
docstrings; it is not an independent tool implementation.

## Managed cli-agent

- All model effects still enter the native graph's deferred product toolset.
  The product broker reserves the complete provider batch and checks original
  arguments, routes, grants, applicable approvals, budgets and audit events
  before execution. Native tool registration is not permission.
- With `--with-data` and no workspace grant, only the bounded pure arithmetic
  calculator is registered. It executes directly through its native
  `FunctionToolset`, without a subprocess, workspace, credentials, model call
  or raw-data handler. Expressions have bounded length, AST complexity,
  arithmetic precision and magnitude; the function cannot access files or run
  arbitrary code. This internal execution profile cannot be selected by
  external MCP configuration or by the model.
- With workspace access, the Data, OS and OKF workers retain guarded stdio
  subprocess execution. Native `MCPToolset` now owns connection lifecycle
  and discovery for these workers as well as external MCP servers. The
  product invokes the discovered MCP tool by its exact raw route, preserving
  result metadata for artifact and evidence handling.
- OS uses the existing protected workspace backend and Harness FileSystem
  algorithms for numbered UTF-8 reads, writes, edits and mkdir; listing and document reads retain the compatible product contracts. Additional operations retain
  their distinct, bounded contracts. Data uses the same workspace path
  policy. OKF has its independently selected read-only repository.
- Data raw results pass through the existing product artifact broker, never
  directly into the model history. Managed MCP names uniformly use `server__tool` (including OS); CLI switches and Flow capability/approval contracts remain. The standalone Harness capability uses native names.

## Why keep the worker processes?

Native registration and execution isolation are different decisions. OS,
Data and OKF handle untrusted files, filesystem I/O, parsers and potentially
large datasets. The managed subprocesses receive a restricted environment
(including only explicitly authorized Vision credentials when applicable),
can be terminated independently and do not share the parent Python memory.
Moving these operations into the parent would expose the credential-bearing
process to parser defects and resource pressure; cancellation of a native
synchronous function running in a thread does not forcibly stop that thread.
The worker boundary is not an OS sandbox, does not prevent same-user host
access after arbitrary code execution, and cannot guarantee that an already
started file operation did not complete. Existing OS containment and
concurrent-mutation assumptions remain. Stronger adversarial isolation
requires an appropriate deployment boundary.

Retaining the standard native MCP transport for these workers avoids
inventing a second IPC protocol. A further in-process migration requires
operation-specific evidence of equivalent confidentiality, cancellation
and availability guarantees; no such equivalence is assumed here.

## Reuse in another Pydantic AI application

These are ordinary native toolsets, without a cli-agent session or Flow
Runner. For example, an explicitly trusted host can configure a fixed
workspace and make the complete OS catalog available to a native Agent:

```python
from pathlib import Path
from pydantic_ai import Agent, DeferredToolRequests
from cli_agent.platform.os_operations import Workspace
from cli_agent.platform.os_mcp_server import create_workspace_toolset
from cli_agent.settings.config import McpServerConfig

config = McpServerConfig(name="os", config={"allow_write_files": True})
workspace = Workspace.from_directory(Path("./workspace"), config)
agent = Agent(
    "openai:your-configured-model",
    toolsets=[create_workspace_toolset(workspace, config)],
    output_type=[str, DeferredToolRequests],
)
```

All workspace mutations and Vision transmissions are native deferred
approvals in this mode. The host must review exact requests and resume
with explicit decisions; path policy applies even with approval.
For the smaller Harness FileSystem capability,
see [secure components](../architecture/v1.2.0-secure-components.md).

Other factories are `create_data_toolset(DataOperations(workspace),
access="read")` and `create_okf_toolset(OkfRepository.from_directory(root))`.
Data tools that return raw datasets are not offered in native standalone
mode unless a trusted `artifact_handler` is supplied. This handler receives
the raw `CallToolResult`, is responsible for applying its own artifact
storage and access policy and must return only model-safe text metadata
(at most 5,000 UTF-8 bytes). Never return raw result contents to the model.
An absent or failed handler is not replaced by an inline data result.
The standalone host also controls native provider/network configuration,
instrumentation, run limits, execution isolation, and approvals/auditing.
These factories do not silently install the entire managed product policy.

Do not directly register the standalone effect tools alongside the managed
deferred product toolset: that would create a second execution path bypassing
the product's exact batch reservation, approvals and audit. The managed
broker is the sole authority regardless of the backend's toolset type.

See [DFD 1.3](../architecture/pydantic-ai-integration.md#dfd-13--tool-execution-native-deferral-product-authorization-and-effects)
and the [native toolset tests](../../tests/test_native_builtin_toolsets.py).

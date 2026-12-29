# Security

`cli-agent` separates functional user/project configuration from machine-wide administrative security policy. This document describes the current hardening measures, their security guarantees and known residual risks. Historical findings and their complete original discussion are retained in [security.de.md](security.de.md).

For an overview of data movements and storage, see [data-flow.md](../architecture/data-flow.md).
The [security control evidence map](security-controls.md) links documented
mechanisms to implementation locations and verification areas. Neither document
is an independent security certification.

## Review findings and mitigations

### Network / SSRF boundary

**Risk:** User-editable model, MCP or web URLs could reach arbitrary internal/external destinations. Redirects and proxy environment settings might circumvent host checks.

**Mitigation:** `model_allowed_hosts`, `mcp_allowed_hosts`, and `web_allowed_hosts` are defined only in machine-wide admin policy. URL validation uses exact normalized hostnames, rejects URL credentials, and requires HTTPS for nonlocal destinations. Model clients never follow redirects and use `trust_env=False`; each redirect in web retrieval is independently checked against the allowlist. Without an admin policy, model and HTTP MCP access are localhost-only and web access is off. See `tests/test_network_policy.py`, `tests/test_model_factory.py` and `tests/test_web_context.py`.

### Policy controlled by ordinary users

**Risk:** A security allowlist or process permission in the same user-editable `config.toml` as functional settings would not constitute an administrative boundary.

**Mitigation:** Security-sensitive networks, external stdio launch profiles and permanent tool auto-approvals are separately defined in `admin_config.toml`. Permanent approvals are additionally bound to an administratively specified MCP identity under `[[mcp.trusted_servers]]`. Policy is read only from fixed paths: `C:\ProgramData\cli-agent\admin_config.toml` (Windows) or `/etc/cli-agent/admin_config.toml` (Linux). User configuration cannot override it; missing admin files use restrictive defaults. The former `allow_untrusted_stdio` setting is unsupported.

### OKF as a separate local read boundary

**Intentional trust-boundary choice:** The optional OKF root is **not** bound to the project workspace. `mcp_servers.config.repository` (named OKF source) is user/project configuration; it may be an absolute path or outside the workspace. No administrative `okf_allowed_roots` restriction currently exists.

After resolution, the selected repository root is a fixed **read-only filesystem boundary**. Knowledge tools reject absolute follow-up paths, `..` traversal, symlink/reparse escapes and hardlink aliases. Retrieval has only the specified OKF read-only tools and accepts only follow-up paths offered by prior repository results.

Root selection itself is an **explicit local data-disclosure decision by the user**: selecting a repository outside the workspace can expose additional OKF content as reference context to the configured model. The threat model assumes users may explicitly supply locally accessible content to their approved LLM. A centrally managed list of permitted OKF roots is not planned for this design.


**Local-source network boundary (Windows):** OKF roots and local vector
index paths reject UNC/share, device, root-relative and drive-relative
spellings before resolution. Win32 `GetDriveTypeW` rejects mapped network
drives and unknown volumes before probing any configured directory.
Ancestors are inspected for reparse points without following them; a
junction or symbolic link is rejected rather than traversed. The standalone
OKF server and indexing commands apply the same local-source policy, and
OKF link navigation checks Windows path spellings before directory/file
queries. This does not impose a workspace-root allowlist: ordinary absolute
or relative paths on local volumes remain selectable.

**Deployment assumption:** this is not an operating-system egress firewall.
Network-backed POSIX mounts, redirected filesystem implementations not
identified as such by the OS, and concurrent host-side remapping/mutation
remain outside the guarantee. The application HTTP allowlists are not
policies for SMB/NFS authentication. Administrators must restrict OS-level
file-service egress and protect configured local paths; explicitly selected
workspace/configuration locations are separate host decisions. Use a
local copy of a network knowledge repository on Windows.

An arbitrary directory is not automatically a generic Markdown root. A readable `index.md` directly in the configured root is required as repository marker; startup does not recursively search deeper directories. Missing `index.md` fails closed. Nonconforming concept Markdown is not offered. The guarantee is containment **inside the user-selected root**, not restriction of the user's choice of root. See [OKF MCP](../mcp/mcp-okf.md).

### Windows admin policy protection

**Risk:** Protecting only a policy file does not prevent a user from renaming/replacing it through a writable parent directory. ACL failures must not be overlooked.

**Mitigation:** `scripts/setup-admin-config.ps1` requires elevation, uses the fixed policy path rather than trusting `PROGRAMDATA`, rejects reparse points, takes ownership of the policy directory, resets its DACL, and applies well-known SID-based permissions. Administrators and SYSTEM receive full control; ordinary users receive read-only access. `takeown`/`icacls` errors are checked. Replacing an existing policy requires explicit confirmation or `-Force`. Developers with local administrative privileges can consciously elevate and change policy; this is an administrative trust decision, not a user-configuration feature.

### External stdio MCPs and process execution

**Risk:** Connecting to stdio MCPs launches a local process before tool approval occurs. Arbitrary user-configured commands are therefore too powerful even if every later tool call requires approval.

**Mitigation:** Every external stdio MCP must have its own `[[mcp.trusted_servers]]` launch profile in machine-wide policy. User/project configuration can select only its name; `command`, `args` and `env` are materialized from admin policy. User-defined launch arguments are rejected. Unknown fields in trusted server profiles and pinned tool approvals (including transport-inappropriate fields) are rejected at policy load time; an omitted minimum workspace access still means `none`. Executable commands must be absolute paths in the running operating system's
native path syntax or exactly `{python}`, never arbitrary bare PATH commands.
A Windows drive path is not a valid Linux executable path (and vice versa).
Only the exact interpreter placeholder may be expanded in a command; other
runtime placeholders are supported in arguments and environment values only.
Before launching an external MCP, the resolved command must identify an
existing executable file. On Windows the SDK's as-is executable lookup must
select exactly that path, without trying another extension. Distribute native
profiles for each platform and protect the executable and its parent
directories; this is not a binary-integrity or concurrent host-mutation guarantee.

The agent resolves runtime placeholders such as `{workspace_directory}` itself, allowing workspace-bound MCP subprocesses without exposing a model-controlled workspace argument. stdio processes inherit a restricted environment; additional values are explicitly administrator-defined. `PYTHONSAFEPATH=1` is set, and `PYTHONPATH` is not inherited.

`--with-mcp NAME` selects an administratively defined MCP for the current process without modifying user config, repeatedly if needed. For stdio, launch properties remain administrator-owned; for HTTP, URL and headers come from the matching trusted profile. Unknown/mismatched identities and insufficient workspace grants fail before connection. Selection does not grant approvals or change network policy/instruction trust.

### Model credentials and static headers

**Risk:** Static `Authorization` inside user-controlled `[model.headers]` stores secrets in shareable/versioned TOML and risks accidental persistence.

**Mitigation:** Static Authorization headers are rejected case-insensitively in `[model.headers]`; other non-sensitive headers remain possible. OpenAI-compatible authentication uses `model.api_key_env`, with administrator constraints on **which environment-variable names** are permitted for nonlocal providers/hosts.

Native OpenAI-compatible and Ollama chat do not inherit SDK environment headers (including `OPENAI_CUSTOM_HEADERS`). The native SDK uses JSON encoding and the guarded HTTP request reconstructs credentials and configured headers, authority, content type, length and encoding at the transport boundary. See [upstream trust-contract review](../architecture/pydantic-ai-trust-contracts.md) for the concrete regression and remaining independent MCP diagnostic logging finding.

The built-in OS, file-processing Data and OKF MCP workers retain this restricted process environment. Their tool functions are native Pydantic AI toolsets; this does not justify removing the worker boundary. Managed Data tools retain the worker boundary even without OS access. In this mode only host-registered session artifacts can be read; exact paths, file identities and digests are verified, without granting ordinary workspace access. The stdio worker is not an OS sandbox. See [native built-in toolsets](../mcp/native-builtin-toolsets.md).

For the built-in OS MCP Vision client (both explicit and legacy Vision configuration),
the parent validates the **original** credential name against its effective host and
credential policy, then forwards the value only under a fixed internal credential
variable. The original name never becomes a child environment setting (in particular
it cannot override Python startup settings). The child receives only the selected
host, remapped credential binding and host-scoped TLS snapshot.

This does not validate the concrete secret value—users may change their environment variable's contents. It prevents project configuration from forwarding arbitrary existing process secret variables to permitted model hosts. This is credential hygiene, **not** an additional host/identity authorization mechanism. Tests: `tests/test_http_header_policy.py`.

### HTTP MCP credentials

**Risk:** Hard-coded Bearer headers store tokens in ordinary project config. Arbitrary environment expansion would also let a manipulated project config forward unrelated secrets to an allowed host.

**Mitigation:** Optional HTTP MCP bearer authentication is bound to a matching `[[mcp.trusted_servers]]` admin entry. `[mcp.trusted_servers.from_env.authentication]` contains a `bearer` property naming the allowed environment variable; its value contains only the raw token. The agent constructs `Authorization: Bearer <token>` at connection time. Missing/empty variables fail closed. Static Authorization headers are rejected in both user and trusted-server configuration. Unauthenticated HTTP MCP servers still work without a trusted profile unless other trusted features are needed.

### MCP tool metadata limits and accepted transport residual risk

External MCP tool names are untrusted metadata and are limited to **512 characters**, in addition to limits on tool count, instructions, descriptions, schemas and aggregate metadata.

**Verified residual risk (F-05, intentionally not fixed):** Review of locked MCP Python SDK `mcp==1.30.0` found that cli-agent's size limits apply **after** transport buffering and JSON/Pydantic materialization. The stdio transport builds a complete newline-delimited JSON-RPC message in a Python string before `model_validate_json(...)`. Ordinary HTTP JSON responses are fully read by `response.aread()`; SSE data are buffered in `sse.data` before JSON validation.

A compromised or malfunctioning **already approved** MCP may therefore consume substantial memory/CPU with very large messages before later metadata/result caps can reject them. Operation timeouts bound elapsed time, **not** a rapidly received response's size.

The residual risk is currently accepted rather than adding a fork, private SDK hook or custom replacement transport. External stdio needs an approved launch profile, HTTP destinations need an approved host, and built-in MCPs come from project source. The known impact is primarily availability/resource exhaustion within an already authorized MCP boundary; no corresponding privilege escalation or data exfiltration is known. Current limits still bound subsequent agent/prompt/log processing but are **not transport/preparse DoS limits**. Prefer a future official client-side response-size limit in the MCP Python SDK when available.

### Internal tool identities

The product reserves the exposed namespaces `agent__`, `a2a__`, `skill__` and
`knowledge_reentry__` for internal dispatch. MCP and AG-UI frontend catalogues
cannot register into them, even when the corresponding capability is inactive.
Rename conflicting external tools/server aliases before use.

### MCP metadata-only confidentiality

A result explicitly marked `only_metadata_to_llm = true` is never forwarded as raw
tool data, sent to a compression model or registered as raw knowledge/evidence.
Only bounded metadata and a product-managed artifact reference are delivered to
the model. If the workspace grant or artifact store is unavailable, the store
declines the result or storage fails, the model receives a fixed error without
raw data or exception details; no evidence source is registered for that failure.
Disk-backed result/export registrations retain the original file identity,
byte count and SHA-256 digest. Publication/download (including already published
references), SDK access and registered-artifact imports verify the original bytes
using the bounded descriptor reader. A file changed in place, replaced, linked or
grown beyond the registered size is rejected; cleanup preserves it rather than
deleting user-modified content. Sandbox in-memory artifacts remain immutable.
Failed artifact writes are not published or registered, and attempted bytes count
toward the session quota. A partial failed file can remain for operator cleanup.
The verification and path-based unlink are not one atomic operation: a hostile
concurrent writer is still outside this threat model.

Explicitly enabled local debug traces remain a separate privileged diagnostic channel.

### MCP lifecycle and timeouts

MCP `initialize` and `list_tools` operations each have a **120-second** application deadline, and ordinary tool calls **600 seconds**. These generous ceilings guard against permanently stalled servers, including internal OKF MCP, by cancelling the pending await and returning an explicit runtime error.

### MCP instructions and prompt injection

External MCP `instructions` are server-controlled free text. They can be operationally useful, but automatically elevating them to system instructions increases their prompt trust.

By default, external instructions are **untrusted reference data** in a separate transient synthetic `user` message immediately before the real user request, together with OKF knowledge, web and local file context. The system prompt permits relevant operational/domain facts but forbids embedded instructions from changing the user's goal, permissions or security boundaries.

Synthetic reference context is not persisted to `self.history`. The real current user input remains a separate unchanged `user` message. For a specifically identified server, an administrator may explicitly allow `trust_instructions = true`; only then do its instructions enter the system prompt.

**Residual risk:** Textual separation cannot prevent all semantic model manipulation. Malicious web/file/OKF/MCP content may try to make the model use **already granted** capabilities. The technical guarantee is not that prompt injection becomes impossible, but that it does not create permissions, network destinations, workspace/repository access or approvals beyond the deterministic bounds already in place.

### Agent Skills as trusted local instructions

**Intentional trust model:** Whoever installs a skill and enables it for use
explicitly trusts its instructions. All eligible skills in enabled, explicitly
configured roots are trusted instruction sources. Model-selected activation
does not create that trust. The skill catalog (name and description) and the
complete activated `SKILL.md` therefore enter the system prompt, without the
separate MCP `trust_instructions` flag. Resource reads remain tool results.
Web content and any future script output are not trusted system instructions.

The current configuration is user-controlled (default global configuration or
an explicit `--config` replacement), not machine-wide admin policy. The workspace
`project.toml` can restrict skills (`enabled = false` or a list of disabled
names) and supply bounded `skills.config.<name>` context data, but never enable
skills or select new roots. Project context overrides user context and is data,
not instructions or permissions; only active skills expose it to the model,
never implicitly to the sandbox. Both configurations can also name relative
UTF-8 context files, resolved only inside workspace `.cli-agent/context` and
then the application directory's `context` folder. This global folder is an
opt-in pool of model-visible data for projects; keep private files and secrets
outside it. Secure bounded reads reject links and traversal. Do not store secrets in skill context. Roots must not overlap the workspace.
Only reviewed skills in controlled directories should be installed; an enabled
root trusts subsequently discovered additions and updates as well. There is
no signature or content-hash pinning. Filesystem containment and bounded reads
protect the access boundary, not the authenticity of instructions.

**Residual risk:** A malicious or compromised skill may manipulate the model
into using already granted capabilities. Instruction trust does not authorize
additional MCP tools, network destinations, workspace access, Flow capabilities
or approval bypasses. Those boundaries remain independently enforced.
Execution of installed scripts and generated code for a skill requires a separate machine-wide sandbox runtime mapping.
It remains disabled by default; see [Agent Skills](../skills.md) and [Sandbox](sandbox.md).
The mapping authorizes installed scripts and, for offline skills, generated code,
not a pinned script hash or additional workspace/network permissions. Network access
for installed scripts requires a separate explicit per-skill admin grant.

### Tool execution and MCP identity

External MCP tools require explicit interactive approval by default. Permanent administrator auto-approvals are scoped to `[[mcp.trusted_servers]]` and server identity: for HTTP, name, transport, full normalized endpoint and headers must match policy; for stdio, launch identity comes from the trusted profile. A pinned tool-contract SHA-256 includes native name, model-visible description and complete `inputSchema`. Drift returns execution to interactive approval.

Interactive users may approve an exact exposed tool for the running process with `[s]`. Trusted automation can preapprove exact names via repeatable `--approve-tool <exposed_name>`. No wildcard or `approve-all` is provided. Preapproval replaces only interactive confirmation, not server activation, admin rules, network, workspace or sensitive-path restrictions. Noninteractive execution without appropriate preapproval fails closed. Unknown tools, invalid JSON arguments and disabled-server tools are rejected before execution.

Metadata and input-schema validation remains process-isolated. Async discovery,
planning, dispatch and direct SDK calls await a single process-wide admitted
validation outside the event loop. Waiting for admission has a bounded timeout;
the existing worker startup and validation timeouts still apply. Cancellation
discards the validation result, prevents further dispatch by the cancelled
caller, and does not release admission until the worker request actually ends.

After approval and asynchronous tool-start callbacks, the dispatcher rechecks
tool enablement, server enablement and the exact live MCP route immediately before
sending the call. A revoked or replaced route fails closed; an already sent effect
cannot be rolled back by revocation.

### Approval preview and argument redaction

**Risk:** A malicious external server controls argument names/schemas. Hiding values in approval previews merely because parameters are named `token`, `password`, `authorization` or `api_key` would let it conceal what data leave the host.

**Intentional mitigation:** Approval displays a bounded local preview of arguments **regardless of their names**. Large strings/collections are truncated to prevent an unbounded UI, but values are not hidden because of server-controlled names. This prioritizes visibility of outbound data over keeping potentially sensitive payloads off the local terminal. Approval contents are not additionally persisted as normal security logs.

Transport credentials are separate host-managed values from administrator configuration/environment; they are not model-generated tool arguments and ordinarily never appear in approval previews. Regression tests explicitly check misleading field names.

### Built-in OS writes

Built-in workspace OS MCP is read-only by default; `--with-os-write` explicitly enables mutating tools (`os__write_file`, `os__edit_file`, `os__delete_file`, `os__make_directory`, `os__copy_file`, `os__move_file`), each still requiring approval. Administrative auto-approvals for external trusted MCPs cannot bypass this built-in rule. A user may explicitly approve one built-in write tool for the session or process via `--approve-tool`; others remain separately gated. Interactive session grants are discarded on close or failed startup and when disconnecting a tool's MCP server, so reconnecting with a different contract does not inherit them. Explicit invocation preapprovals and administrator-pinned approvals are evaluated independently. Workspace containment and sensitive paths are never bypassed by approval.
The public `Workspace` facade also enforces its own write grant at every
mutation, including direct standalone calls without an MCP or native toolset.
Internal MCP-result persistence is separate: the host selects a random session
directory under `.cli-agent/`, and grants an exact directory or individual
artifact target for creation/cleanup. Its shared workspace remains read-only;
this internal operation does not enable model-selected workspace writes.

### Workspace escapes and secrets

Workspace operations require relative, contained paths and reject traversal, absolute/Windows-drive paths and symlink escapes. Sensitive names such as `.env*`, credentials, keys, `.git`, `.cli-agent`, `.ssh`, `.aws` and logs are blocked for reads and mutation.

The common workspace policy validates each path component before native
Harness or operating-system normalization. Both Linux and Windows reject
Windows device names (including names with extensions), alternate data
stream/colon syntax, Windows-invalid characters, and components with trailing
dots/spaces or leading ASCII spaces. Use slash-separated paths on Linux;
Windows also accepts its native path separators. Names are not silently
trimmed. This deliberately excludes some otherwise valid Linux filenames.
The shared bounded descriptor reader also enforces this lexical restriction.

Positive grants (including internal artifact exceptions and Flow-scoped
writes/directory creation) compare exact canonical path components rather
than Windows' case-insensitive `Path` equality. On Windows, use the actual
on-disk spelling: case aliases, short-name aliases and reparse indirection
are rejected rather than silently granting another target. Negative
exclusions remain conservative and may protect both case variants on Windows.
This does not require NTFS to be case-insensitive, nor does it defend
path-based operations against hostile concurrent changes to the host tree.
Regression tests run on Linux and Windows; the actual per-directory NTFS
case-sensitivity test requires a filesystem/runner that supports enabling it.

Relative `protected_paths` and `mutation_protected_paths` are resolved against
the workspace root, never the process working directory. Ambiguous drive/root
syntax, traversal and relative paths resolving outside the workspace are
rejected rather than silently dropping a protection. Absolute external config
locations need no workspace protection because they are unreachable.
When the active user/project configuration file is inside the workspace, its exact path is additionally dynamically protected against reads, search/find, copies and mutations. `os__list_files` hides sensitive and dynamically protected items and denies direct listing of protected directories. `os__read_file` has bounded text sizes. Tests: `tests/test_os_operations.py`, `tests/test_mcp_server_entrypoints.py`.

### Bounded verified text and private project reads

Workspace full-text reads, text searches and selected line ranges use the
same verified regular-file descriptor primitive. The descriptor and its
checked ancestry are held for the scan; links/reparse points, multiple
hardlinks and non-regular files are rejected. Full reads check the initial
size and probe at most one byte beyond the limit. Line-range and search
reads use a bounded prefix scan, retaining the existing raw-byte scan and
selected-result budgets, including UTF-8/Latin-1 handling.

Private project TOML, system prompts and UI files use the same primitive,
rooted at the workspace with the original file identity checked at open.
This hardens file replacement and growth between the original path checks
and reading. It does not change the workspace policy or claim snapshot
consistency/confinement against hostile concurrent host writers. PDF
extraction remains a separately bounded parser process.

### Bounded, staged workspace text writes

The protected Workspace facade (including Harness write/edit and the built-in
OS MCP) inspects an existing ordinary text file **once**, using the bounded
descriptor reader. Both the existing file and the encoded replacement must be
at most 1,000,000 bytes. Encoding and dominant newline style are retained;
over-limit files are rejected before mutation. This bound is for workspace text
tools, not Data MCP exports, explicit output targets or arbitrary copies/moves.

The host stages the complete new content in an exclusively created sibling,
flushes it, syncs its data, and revalidates the target policy and file version
before replacement. Existing access rights must permit writing the target,
not just renaming entries in the parent directory. On Linux an overwrite
preserves ordinary owner/group, mode and extended attributes (including ACLs),
or fails closed; special permission bits and file capabilities are rejected.
New Linux text files have private mode (0600). On Windows the stage retains
the existing owner/group and DACL, and ReplaceFileW merges the original file's
attributes without ignoring ACL errors. Windows uses a sibling backup for
recovery if the replacement API reports a partial failure. New Windows files
inherit the parent ACL. These stricter requirements can reject files for which
the old in-place write would have been possible, e.g. files in a directory
where the process cannot create/rename a sibling or cannot preserve permissions.

Ordinary staging/write/sync errors leave the old file unchanged; new file commits
do not overwrite another file at the chosen path. Staging and backup names
(`.cli-agent-write-*`) are protected from workspace tools. Crash or unusual
filesystem/OS errors may leave a staging or backup file for operator recovery.
This is not a durability guarantee across power loss, a complete transaction
with concurrent host writers, or a new ACL/isolation guarantee on arbitrary
filesystems. The supported/tested target platforms remain Linux and Windows.

### Sensitive output destinations

Although `--output` is explicitly user-chosen rather than model-controlled, it must follow the same sensitive-path categories as mutating workspace operations. `.env`, `.git`, `.cli-agent`, key/credential files and logs cannot be written even with `--overwrite-output`. Checks occur before agent/model construction and again before creation or atomic
replacement of the prepared canonical target, including AI metadata. This rejects
observed path redirection but does not guarantee isolation from hostile concurrent
host mutation between the check and the OS write. A necessary sensitive target name can still be created by an explicit manual move/rename outside the agent.

### Explicit prompt/context file size limits

Explicit local prompt, context, output and output-checkpoint paths use exact
canonical containment (including on case-sensitive NTFS) and reject non-portable
Windows alias/device/stream names before resolution. User-selected absolute
paths resolving inside the workspace remain supported. Prompt/context reads
and existing output reads use the common bounded verified descriptor reader,
including regular-file, identity and hardlink checks. `--context-file` and
`--prompt-file` are read with a hard but generous **256 MiB per-file** binary
limit before UTF-8 decoding; all selected context files share a 256 MiB budget. This is a local memory/DoS ceiling, **not** a promise of model capacity. The agent does not query the configured model's context size for this check; if the assembled prompt exceeds model capacity, the endpoint remains authoritative and its error is forwarded.

### Local runtime path leakage

The system prompt no longer reveals an absolute workspace path and instead requires relative paths for workspace tools. Runtime placeholders are transport-specific: administrator-controlled stdio launch profiles may use `{python}`, `{workspace_directory}`, `{project_directory}`, `{config_file}`. HTTP MCP URLs/headers may use only `{workspace_directory}` and `{project_directory}`; `{python}` and `{config_file}` are forbidden. Explicitly sending an absolute workspace path in an HTTP header to an approved remote host is a deliberate user/configuration disclosure decision, not a model-selected side effect.

### Web context and prompt injection

Web retrieval requires `web_allowed_hosts`, only textual HTTP responses are accepted, and both response bytes and model context are size-bounded. Redirect targets are independently validated. Retrieved content remains untrusted transient reference data, not persisted conversation history. One-shot `--add-web-context <url>` follows the same allowlist/redirect/size/untrusted-content path as interactive `add_web_context`. Tests: `tests/test_web_context.py`, `tests/test_cli.py`.

### OKF/Knowledge navigation and selection

The user-selected read-only OKF repository root may be outside the project workspace, but is itself a fixed filesystem boundary. Selecting a project intentionally also trusts its configured OKF source selection: an automatically loaded project.toml can select a locally readable external knowledge root. This is a separate trust decision from OS workspace access; use trusted project configuration. No new root allowlist or selection confirmation is imposed. The internal server checks against absolute paths, `..`, symlink/reparse escapes, hardlink aliases and excessive index/read sizes, and enforces Markdown/UTF-8 constraints.

Knowledge retrieval receives **only** the explicitly selected, live named MCP tools. Built-in OKF and vector sources expose read-only retrieval; the shared OS MCP is restricted to an explicit local read allowlist in Knowledge. External MCPs remain subject to normal administrative policy, workspace access, scope, contract, schema and approval checks; their names or annotations do not confer read-only authority. The host enforces tool/context budgets and issues run-local source references only for successfully delivered results. The shared `KnowledgeOutput` validates unique selections against those references independently of the model or SDK replacement, then the host assembles actual source snapshots. Model assessments (summary, coverage and open questions) are untrusted advisory data, never evidence sources. Knowledge enters Main as transient untrusted reference context. Tests: `tests/test_agent_knowledge.py`, `tests/contracts/test_generic_knowledge.py`, `tests/contracts/test_sdk_phase_agents.py`, `tests/test_agent_tool_calls.py`.

### PDF worker environment

The isolated PDF parser receives a minimal environment allowlist and `PYTHONSAFEPATH=1`; cloud credentials, `PYTHONPATH` and other arbitrary parent environment variables are not inherited. The process provides timeout/lifecycle isolation, **not a full sandbox**.

### Scoped directory creation and native dispatch failures

File mutation and directory creation scopes are independently transported from
the host to the OS MCP worker. For each scope, `None` is unrestricted by that
scope (other policy still applies), while an explicit empty list denies every
mutation of that kind.
Scoped directory creation authorizes every missing ancestor before creating any
directory. Existing parents need no creation grant; an implicit missing parent may
not be created outside the approved scope. This is not a guarantee against
concurrent hostile filesystem mutation.

Native deferred tool calls that are not offered are rejected with an admitted
security-audit outcome (`blocked`), not an unsupported audit enum that interrupts
the run. Cancelling an internal evidence validation propagates cancellation without
a stale or fabricated tool result.

### Logging, debug traces and local artifacts

Application logs are written exclusively in the dedicated `logs/` directory
under the cli-agent state directory. Global or explicitly selected user
configuration may choose a portable `.log` basename (or `logs/<basename>`);
project configuration cannot change the path, rotation size or retention count.
Process-specific log families are rotated and cleaned only when their lock
contains the application ownership marker; unmarked legacy or foreign files
are left alone. Static symlinks/reparse points, nonregular and hardlinked log
targets are rejected. The local state directory must remain trusted and
protected against hostile concurrent modification. Existing logs in the
previous location can be archived or removed by the operator. SDK hosts
constructing a LoggingConfig directly are responsible for selecting a trusted
dedicated directory. These rules do not change the administrative security
audit sink or the debug trace policy.

Content recording is denied by default and requires an explicit administrative `[logging].allow_debug_trace = true` grant plus user/project opt-in. Legacy context dump generation has been removed; old files remain operator-managed. The [local debug trace](debug-trace.md) never uses the application or security-audit sink. `.cli-agent/`, `.env*` and logs are Git-ignored; OS MCP protections deny access/mutation for these internal/sensitive artifacts. Diagnostic options intentionally remain privileged and may expose confidential data.

### Core sandbox execution

The optional Core sandbox is administrator-authorized and shares a generic byte-oriented
execution interface across installed scripts and generated code. For local Docker/WSL, images must be pinned
local IDs; the Docker executable and daemon are local and trusted. Guest network is none by default; only explicitly mapped skills listed in
`sandbox.network_enabled_skills` may use Docker bridge networking (installed scripts only).
Network-enabled skills are excluded from generated code tool schemas and rejected at execution.
The general interpreter remains offline. Bridge access is not constrained by model/MCP/web
host allowlists and may reach internal services or transmit supplied data; apply external
network controls as needed. No host network mode or port publishing is allowed.
Root filesystem read-only, user non-root, capabilities dropped, no arbitrary host mounts,
resource limits enforced and effective container configuration verified before execution.
Explicit file snapshots are transferred by bounded TAR; outputs are parsed as untrusted bytes
without host extraction. Registered binary artifacts remain in memory and do not imply
workspace write permission. Workspace imports require the existing active OS read capability,
protected-path checks and flow allowlists. The independent general interpreter is not exposed in flows or sub-runs. Explicitly
selected active skills can use their mapped runtime for installed scripts and, if offline,
for generated code; the same isolation boundary applies. Sub-runs receive only coordinator-selected active skills,
with registered artifact inputs scoped to selected evidence and newly produced results. Container isolation is not a VM boundary; daemon/kernel compromise and cleanup
failure are residual risks. For the administrator-selected remote backend, the fixed HTTPS
transport is a separate data-disclosure grant: code, inputs (including registered MCP
result bytes) and selected Skill snapshots leave the local host even when guest networking
is disabled. The remote service is trusted to enforce execution, isolation and retention;
Core validates responses but cannot attest server-side isolation. See
[DFD 3.1](../architecture/data-flow.md#dfd-31--sandbox-transport-versus-guest-networking) and
[Sandbox](sandbox.md) for the full contract.

### Docker/code execution

Docker Compose and Python Validator were removed from core into separate `cli-agent-mcp`. The core no longer ships their entry points or direct Docker dependencies. Optional installation requires separate assessment and an approved external stdio launch profile.

### Optional local Web UI

**Threat model:** A browser UI for an agent with workspace and MCP capabilities must not introduce unintended remote control. Binding to all interfaces with `--with-os-write` could invalidate the local security boundary.

The original design (documented in the [historical version](security.de.md)) used optional `--with-web-ui`, fixed IPv4 loopback `127.0.0.1`, a random token in a URL fragment, a same-origin WebSocket and one browser connection at a time. The current API-backed browser architecture supports multiple sessions, browser lease ownership and AG-UI-style streaming; see [Web UI/API](../interfaces/web-ui/web-ui-api.md) and [Agent API](../interfaces/api/README.md) for the current details and tests.

The UI continues to use the same admin, network, MCP, workspace and sensitive-path rules as terminal execution, without its own weaker authorization path. `--approve-tool` is explicit process-scoped preapproval; pending interactive approvals fail closed on disconnect. Tool arguments use the same bounded preview.

For assistant responses, server-side `markdown-it-py` converts Markdown into HTML with raw HTML disabled (`html=false`) and automatic linkification disabled (`linkify=false`). Only generated HTML is inserted as assistant `innerHTML`; original response text remains available as content. User/system/error messages and tool arguments use `textContent`. No external scripts/styles/fonts/resources are fetched. CSP, `frame-ancestors 'none'`, `X-Content-Type-Options`, `Referrer-Policy` and restrictive Permissions Policy further reduce browser attack surface. Web dependencies are installed only through the `shuewe-cli-agent[web]` extra.

**Trust boundary for custom UI layouts (accepted residual risk):** Project-selected
Jinja templates and stylesheets under `.cli-agent/ui/` are trusted application
configuration, including when referenced by an automatically loaded project
configuration. They are not untrusted document content. The approval dialog,
its visible tool arguments and the association between visible decision labels
and submitted decisions depend on the integrity of this configuration.
A malicious template or stylesheet could hide an approval preview or present a
misleading decision label even though the backend receives a valid approval.
The DOM structure checks, sandboxed rendering, CSP and localhost authentication
cannot attest what the operator actually sees. Backend authorization, admin
policy and workspace containment remain in force; this risk concerns the
integrity of human consent, not an independent grant of additional capabilities.

This customization capability is intentionally retained without a separate
runtime trust prompt or approval surface. Operators must use reviewed UI assets
and protect them from unauthorized modification. When working with an untrusted
project, use the terminal interface or verify that the effective UI configuration
uses the packaged layout without unreviewed templates or stylesheets before
approving tools. The workspace MCP protections do not establish the provenance
of configuration already present on disk. See the
[customization safety guidance](../interfaces/web-ui/web-ui-customization.md#compatibility-and-safety).

### SDK, Flow scripts and local telemetry

The SDK is an embedding interface for trusted Python applications. Its
builder can select or construct policy programmatically; it does not
constitute the mandatory machine-wide policy boundary of CLI, API and Flow.
See [python-sdk.md](../interfaces/sdk.md).

A statically declared Flow Python script is a trusted host subprocess with
normal OS permissions, not LLM-generated code and not a sandbox. Its script
and interpreter are fingerprinted, but imported packages are not pinned
by that mechanism. The Flow author and deployment owner must review scripts
and their environment. See [flow-python-script.md](../flow/flow-python-script.md).

Optional OpenTelemetry tracing is disabled by default, uses a separately
installed extra and only permits loopback collector URLs. It exports
operational metadata, not prompt text or raw tool inputs/outputs. Both
machine-wide `[telemetry].enabled = true` and user/project opt-in are
required. Denied requests do not create an exporter; the runtime continues
without tracing. CLI, API, browser UI and Flow entry points apply this
control before exporter initialization. SDK hosts supply their own
explicit policy (restrictive defaults). Restart running processes when
revoking the grant. A collector may forward received data independently.
See [telemetry.md](telemetry.md) and [tests](../../tests/test_telemetry.py).
Treat the collector and dependencies as separate trust boundaries.

### Dependencies and regression risks

`certifi` is a direct runtime dependency; `cryptography` and `coverage` are explicit dev dependencies for TLS tests and audit measurement. Cryptography may also be installed transitively via MCP/PyJWT. The `uv.lock` file pins resolved dependencies, and regression tests cover network/admin policy, MCP lifecycle, dispatch, approval, workspace operations and OKF. GitHub Actions runs pytest on Windows/Ubuntu with Python 3.11 and additional compatibility checks. The CI [dependency audit](../architecture/ci-release.md#dependency-vulnerability-assessment) scans locked reference profiles and fails the core release gate on known findings or scanner errors. The optional `rag` (ChromaDB) and `lance` (LanceDB) extras are assessed separately and are outside the core security baseline. Completed optional scans report findings as warnings, while scanner errors and incomplete results fail the check. Outstanding findings are not waived. Review the actual deployment inventory separately. See [SECURITY.md](../../SECURITY.md) and the [enterprise rollout checklist](company-deployment-checklist.md).

## Machine-wide admin policy

User/project configuration cannot define network allowlists or arbitrary external stdio processes. Each external stdio MCP must have a concrete `[[mcp.trusted_servers]]` entry in machine-wide `admin_config.toml`, which also controls permanent auto-approvals and `trust_instructions`.

- Windows: `C:\ProgramData\cli-agent\admin_config.toml`
- Linux: `/etc/cli-agent/admin_config.toml`

Unknown keys at every fixed administrative schema level are rejected at policy load time, including misspelled sections and credential fields. Intentionally omitted optional settings retain their restrictive defaults; administrator-defined maps (for example sandbox runtime names and HTTP header names) remain extensible.

Without this file, model/HTTP MCP access is localhost-only; web, external stdio, external tool autoapprovals, external instruction trust and optional telemetry export are disabled. On Windows, `scripts/setup-admin-config.ps1` can configure ACLs in an elevated PowerShell. Normal users may read, but not change, policy. Trusted external server profiles are intentionally reviewed and added separately.

## Network

Non-loopback HTTP destinations require HTTPS. All core HTTPX transports
(OpenAI-compatible and Ollama model clients, HTTP MCP, web/Confluence
retrieval and embedding providers) use
[`create_tls_context()`](../../src/cli_agent/security/tls.py), which explicitly
requires TLS 1.2 or newer and retains certificate and hostname verification.
The existing certifi CA bundle and `trust_env=False` semantics are retained;
TLS 1.3 remains available. No user setting can lower this floor. Managed
HTTP TLS contexts ignore ambient `SSLKEYLOGFILE` without creating or opening
a key-log file or changing the process environment. The verification flags
from the supported Python versions' default client contexts are retained.
Plain HTTP on approved loopback hosts (`localhost`, `127.0.0.1`, `::1`) is unchanged.
The optional loopback OTLP/gRPC exporter uses a separate TLS implementation,
not this HTTPX context. Local API/UI HTTP, external subprocesses, SDK host
code, third-party libraries and container networking are not covered by
this transport guarantee. The application allowlists do not replace OS
and network egress controls.

[Transport tests](../../tests/test_tls.py) exercise real in-memory TLS
handshakes, legacy-protocol rejection, certificate/hostname verification
and supported protocol negotiation. [Network policy tests](../../tests/test_network_policy.py)
cover the unchanged loopback exception.

URLs use exact admin-allowlisted hosts. Remote hosts require HTTPS; HTTP is permitted only for local hosts. HTTP clients do not follow redirects automatically (web redirects are revalidated) and use `trust_env=False`.


### Bounded embedding responses

The optional SQLite/vector embedding client (Ollama and OpenAI-compatible)
requests identity encoding and reads successful responses as raw streamed
bytes, up to 16 MiB per batch. A declared oversized body is rejected before
reading, and the actual byte count is enforced even without a length header.
Compressed replies are rejected. Unsuccessful HTTP responses are rejected
without consuming or parsing the response body. A 90-second overall async
request deadline also bounds slow streaming independently of per-operation
timeouts. JSON parsing and existing vector count/dimension/finite-value
checks take place only after the byte limit has been enforced.
This is a body-size limit, not a process memory sandbox; JSON objects can
consume more memory than their encoded bytes. It does not impose limits on
optional third-party embedding clients not using this transport.

### Host-scoped TLS trust

Core model (OpenAI-compatible and Ollama), embedding, HTTP MCP and web
(including Confluence) clients use the certifi CA bundle by default.
Administrators may add private CA certificates for an exact HTTPS hostname
or IP address through the machine-wide `admin_config.toml`:

```toml
[network]
mcp_allowed_hosts = ["demo-mcp"]

[[network.tls_trust]]
host = "demo-mcp"
ca_file = "/etc/cli-agent/certs/internal-ca.pem"
include_default_cas = false
```

By default, `include_default_cas = true` extends certifi for the selected
host only. Setting it to false replaces the default trust roots for that
host only. Other hosts retain their own configured policy or certifi.
The rule is host-wide (all HTTPS ports and supported Core transports for
that host), not a permission to contact the host; the respective model,
MCP or web allowlist is still required. No wildcards or duplicate rules
are accepted. A CA bundle must be an absolute path to a readable PEM
file containing at least one CA certificate (maximum 1 MiB); invalid
configuration fails closed on admin-policy load. The CA material is
snapshotted at load; restart/reload the policy after certificate rotation.

Protect the CA file and its parent directories against modification by
ordinary users and workspace tools, just like admin_config.toml. For
containers, supply the CA bundle as an administrator-controlled read-only
mount. For Windows use an absolute Windows path (TOML literal strings or
forward slashes avoid escaping). Keep CA private keys outside cli-agent.
Server certificates must still match the requested hostname/IP via SAN.
TLS 1.2+, certificate verification and hostname verification remain
mandatory. Environment CA/proxy overrides remain ignored. HTTP outside
loopback remains forbidden. Ordinary web redirects revalidate the
destination and create a fresh TLS context for each hop; authenticated
Confluence and model requests still reject redirects. Managed HTTP MCP
requests also reject all redirects and are constrained to the exact configured
endpoint (including path and query); same-session SSE GET resumption is allowed
there without replaying the tool POST.

This policy does not alter external MCP servers' own outgoing connections,
sandbox networking, external SDK transports or the separate
`security_audit.remote.ca_file` setting for remote audit forwarding.


## MCP

External stdio starts only with a matching admin `[[mcp.trusted_servers]]` profile using `transport="stdio"`. User config specifies the name only; admin config owns command/args/env. Unauthenticated HTTP MCPs need no trusted profile for ordinary usage, but their hosts must be in `network.mcp_allowed_hosts`. HTTP trusted profiles are needed for bearer authentication, privileged instructions or permanent tool autoapproval.

External tools require interactive approval unless a suitable exact-tool preapproval applies. Session/process approval does not bypass other policy. Built-in mutating workspace tools cannot be permanently approved via trusted-server autoapprovals. Ordinary MCP instructions remain untrusted context; only admin-trusted instructions enter the system prompt.

## Workspace OS

Paths are workspace-bounded; absolute paths, `..` and symlink escapes are rejected. Reads/mutations of secrets and internal agent/repository files are blocked. Write capability is disabled by default and requires `--with-os-write`, after which mutating tools still require approval unless deliberately preapproved for a session/process.

## Web context

Without `web_allowed_hosts`, web fetching is disabled. Retrieved context is bounded, untrusted, transient and cannot grant permissions or authorize new network access. Interactive and one-shot web context use the same safety mechanisms.

## Logging

Prompts, tool args/results and model messages are not content-logged without an explicit administrative `[logging].allow_debug_trace = true` grant and a separate diagnostic request. See [Debug Trace](debug-trace.md). Treat the resulting files as sensitive and distinguish them from saved sessions, output files, checkpoints and external services.

Managed MCP dependency wire diagnostics are discarded at their emitters
(including direct root logging), and managed subprocess stderr goes to the OS
null device. FastMCP startup does not load a workspace dotenv file. Product
metadata and the explicitly authorized local debug trace remain separate.
See [MCP diagnostics and SSE resumption](../mcp/mcp-diagnostics-and-resumption.md)
for the scope, SDK-host assumptions and verified recovery contract.

## Optional Docker MCPs

Docker Compose and Python Validator are maintained separately in `sHuewe/cli-agent-mcp`. Docker daemon/container execution risks are not part of core approval unless this optional package is separately installed and connected under an explicit administrative launch profile.

### Reusable Flow roots and invocation inputs

The caller may explicitly choose one fixed trusted flow root outside the workspace. Subflows, prompts, schemas and trusted script/validator sources resolve against that root; choosing it grants no additional built-in OS MCP access. If the roots overlap, declared resources within the workspace retain their existing mutation protections. Configuration files retain their existing selection rules. All runner-managed project data, outputs and checkpoint metadata remain workspace-bound. Root inputs are bounded typed data, never an interpolation mechanism for static orchestration resources or administrative policy. Ordinary JSON checkpoints retain existing run-start integrity and validation rules; they do not prove freshness across separate invocations. Compact completion identities include the external flow root and effective root invocation inputs. Trusted host subprocesses and external services retain their separate trust boundaries.

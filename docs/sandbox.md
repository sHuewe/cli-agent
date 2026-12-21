# Sandbox runtime (offline by default)

The Core provides an optional, language-independent container execution
interface. Its first consumers are installed Agent Skill scripts and an
interpreter for generated code in approved runtimes. Ordinary agent use requires
neither Docker nor a sandbox configuration. The existing Flow Python-script
subprocess and Code-Validator MCP are unchanged; they can adopt the generic
runtime separately.

## Administrator configuration

Only the machine-wide admin configuration can authorize execution:
`C:\ProgramData\cli-agent\admin_config.toml` on Windows or
`/etc/cli-agent/admin_config.toml` on Linux. For example:

```toml
[sandbox]
enabled = true
backend = "docker" # default; use docker-wsl for Windows -> WSL
# Linux default: /usr/bin/docker
# Windows default: C:\Program Files\Docker\Docker\resources\bin\docker.exe
# docker_executable = "/usr/bin/docker"
# Optional, independent grant for code without a skill:
code_interpreter = "python-data"
# Optional, independent grant for installed scripts of explicitly mapped skills:
# network_enabled_skills = ["data-analysis"]

[sandbox.runtimes.python-data]
image = "sha256:<complete-local-image-id>"
interpreter = "/usr/local/bin/python"
timeout_seconds = 60
memory_mb = 1024
cpus = 1.0
pids = 64
storage_mb = 64

[sandbox.skills]
pdf = "python-data"
data-analysis = "python-data"
```

The example image ID must be replaced with a real 64-hex-character local
image ID. The runtime never pulls, builds or installs dependencies. An
administrator prepares a Linux image containing the desired interpreter,
libraries, /bin/sleep and /bin/tar (supporting GNU TAR long-name records);
images declaring VOLUME are rejected.
For instance, an administrator could prepare a Python image separately and
obtain its ID with:

```bash
docker image inspect python:3.13-slim --format '{{.Id}}'
```

The Docker CLI executable is an absolute administrator-controlled local path,
not a PATH-resolved command. The backend is selected explicitly in the
machine-wide configuration; there is no probing, autodetection or fallback.

For native Docker on Linux, Docker Desktop on Windows (Linux containers,
including its WSL2 backend), or cli-agent itself running inside WSL:

```toml
[sandbox]
enabled = true
backend = "docker" # default
```

For cli-agent running natively on Windows with a Docker Engine installed
directly in a WSL distribution:

```toml
[sandbox]
enabled = true
backend = "docker-wsl"
wsl_distribution = "Ubuntu"
docker_executable = "/usr/bin/docker" # default, path inside the distribution
# wsl_executable = 'C:\Windows\System32\wsl.exe' # optional Windows launcher
```

The configured distribution must exist, and its default user must have
permission to access /var/run/docker.sock without sudo or interactive prompts.
The Docker Engine must be running in that distribution. Images must be
prepared in the selected daemon; Docker Desktop images are not automatically
available to a separate WSL Docker Engine. For example, from PowerShell:

```powershell
wsl.exe -d Ubuntu --exec /usr/bin/docker --host unix:///var/run/docker.sock image inspect python:3.13-slim --format '{{.Id}}'
```

The WSL transport uses a fixed absolute launcher, an explicitly selected
distribution, Linux working directory /, direct execution without a shell,
and a cleared Linux command environment. The daemon endpoint is fixed:
unix:///var/run/docker.sock on Linux/WSL, and the Docker Engine named pipe
on native Windows. Both transports use binary stdin/stdout pipes, the same
container policy, and the same TAR transfer and cleanup implementation.
No workspace mount or Windows-to-Linux workspace path translation is needed.

Remote daemons and custom rootless socket endpoints are not supported.
The selected distribution, its default user, Docker daemon, executables,
images and host-side administrative setup are trusted and must not contain
credentials or unreviewed host-side configuration.

Runtimes are reusable across skills. There is deliberately no default skill
execution grant. A mapping authorizes isolated execution for the skill NAME;
it is not a signature, script hash pin, or approval of specific script contents.
Administrators must assume arbitrary code execution inside the sandbox:
installed scripts can use the mapped runtime; LLM-generated code can only
use offline effective runtimes. Installed scripts remain trusted code and
must not expose arbitrary code execution via their arguments or inputs.
The runtime can invoke other installed executables from within the container;
language configuration is a functional selection, not an additional isolation
mechanism.

### Optional network access

By default every execution uses Docker network mode `none`. Only the
machine-wide administrator can opt explicitly mapped skill names into network
access using `sandbox.network_enabled_skills` (an array of unique names).
Unknown or unmapped names, wildcards, duplicates and non-array values are
rejected. For example, with the mappings above:

```toml
[sandbox]
enabled = true
network_enabled_skills = ["data-analysis"]
```

This is a fragment of the configuration above, not a second sandbox table.
Installed scripts executed for the active `data-analysis` skill use Docker's
explicit `bridge` network. The skill is excluded from agent__execute_code,
both in its offered schema and in server-side execution checks; no offline
fallback is made for that skill. The `pdf` skill and the general code
interpreter remain offline, even though they share the same runtime image.
Selecting or delegating a skill does not create a grant. No model argument,
skill metadata or project/user setting can change the network mode. The same
policy applies in flows and sub-runs.

**Security consequence:** bridge is not a destination allowlist. Code can
send explicit inputs, artifacts and skill data to any destination reachable
from that Docker network, including internal services, the Docker host's
reachable interfaces and other containers. Existing model/MCP/web host
allowlists do not constrain sandbox traffic. Administrators must apply
external egress/firewall controls where needed and trust the skill name
and its installed scripts, including their handling of arguments and inputs. No ports are published; host
network mode is not permitted, and all other sandbox restrictions remain.
Network availability depends on the selected Docker daemon and host policy.

Configure one or more interpreters in a runtime:

```toml
[sandbox.runtimes.office]
image = "sha256:<complete-local-image-id>"
memory_mb = 2048
timeout_seconds = 120

[sandbox.runtimes.office.interpreters]
python = "/usr/local/bin/python"
javascript = "/usr/bin/node"
bash = "/bin/bash"

[sandbox.skills]
docx = "office"
pptx = "office"
```

The legacy singular interpreter setting remains a shorthand for a Python-only
runtime; it cannot be combined with interpreters. Images must supply the
configured executables and their dependencies. Python, JavaScript and Bash
have standard generated source suffixes; other interpreter names can be
configured if they accept a source file as their first argument.

No model arguments, user config, project config, or skill metadata can select
an image, executable, resource limits or Docker options. The general
code interpreter (without an active skill) is enabled only by explicitly
configuring code_interpreter. It is not exposed in Flow steps or sub-runs.
Explicitly selected skills can execute installed scripts in their approved
runtimes; generated code is only available for skills without a network grant.
Both are subject to step tool allowlists. Knowledge phases
never receive sandbox tools. Existing flows with no selected skills still
have no sandbox tools.

## Tool availability and approval

| Effective authorization | `skill__<skill>__execute_script` and typed bindings | `agent__execute_code` |
| --- | --- | --- |
| Sandbox disabled | Not offered | Not offered |
| Runtime defined but not mapped to an active skill or general interpreter | Not offered | Not offered |
| Active skill, mapped offline runtime | Allowed for that skill | Allowed for that skill |
| Active skill, mapped network-enabled runtime | Bridge networking, approval required | Excluded, rejected if requested |
| General `code_interpreter` configured | Not applicable | Allowed without a skill, offline |

The table describes each authorization independently; other active skills
or the general interpreter may keep a tool available. With no eligible
execution environment, the entire corresponding tool is omitted.
A skill with a network grant is never silently switched to an offline
runtime for generated code. The grant belongs to the skill name, not the
image or reusable runtime definition.

For example, to permit a network-enabled table-tennis skill and offline
document generation using one image, replace the example's skill mappings
and network setting with the following fragments (do not duplicate existing
TOML tables):

```toml
[sandbox]
enabled = true
code_interpreter = "office"
network_enabled_skills = ["table-tennis"]

[sandbox.runtimes.office]
image = "sha256:<complete-local-image-id>"

[sandbox.runtimes.office.interpreters]
python = "/usr/local/bin/python"
javascript = "/usr/bin/node"
bash = "/bin/bash"

[sandbox.skills]
table-tennis = "office"
docx = "office"
```

With both skills active, separate installed-script tools are offered; generated
code offers only `docx` or the general interpreter. If only table-tennis is
active and `code_interpreter` is omitted, generated code is not offered.
The general interpreter can expose several languages through the same
runtime and image. There is no fallback to the host interpreter.

Offline sandbox calls require no additional approval once authorization checks
pass. Installed-script calls with effective bridge networking require exact-name
approval (interactive, session, CLI --approve-tool, Flow approve_tools or SDK
approval callback). No approval callback or explicit preapproval means denial.
The generic tool is scoped to one skill, and each binding has its own approval
identity. A generic approval does not approve any other skill or typed binding.
Approval is independent of admin sandbox/network authorization. Existing
MCP contract-hash approvals apply to MCP servers, not native skill tools.
In Flows and sub-runs only selected active skills are eligible; the general
interpreter is not available. Exact Flow allowlists further restrict the tools.
Native deterministic Flow scripts remain offline by default; network=true
requires both the admin grant and the same exact-name approval.

## Agent tools

A skill must already be active and have a runtime mapping before its execution
tool is offered. Only regular installed files below scripts/ are accepted. Supply a configured
language or omit it for recognized .py, .js, .cjs, .mjs, .sh and .bash suffixes.

```json
{
  "script": "scripts/fill.py",
  "args": ["/work/input/form.pdf", "/work/input/values.json", "/output/result.pdf"],
  "inputs": [
    {"name": "form.pdf", "workspace_path": "form.pdf"},
    {"name": "values.json", "text": "{\"field\":\"value\"}"}
  ]
}
```

The tool name is skill__pdf__execute_script; the skill is fixed by the tool
name and no skill argument is accepted. The complete bounded skill
snapshot, including binary assets and reference files, is under /work/skill.
The working directory is /work. Scripts can locate adjacent resources using
their own __file__ path. Inputs are placed below /work/input. Output files must
be written below /output. No direct host path is visible.

For generated code, use agent__execute_code. Select an active skill with
an offline effective runtime or omit skill to use the independently authorized
general runtime. Network-enabled and bindings-only skills are never eligible for generated code.
If neither an eligible active skill nor the general runtime is available,
the tool is not offered. Each generic script tool describes its own skill and
languages; generated code lists eligible environments and the union of their
languages, with the exact combination checked by the Core. For instance,
if docx supports JavaScript/Python and the general runtime Bash/Python,
its generated-code description includes:

```text
Available execution environments: docx: javascript, python; General (omit skill): bash, python.
```

The tool schema advertises the eligible skill names (not runtime names,
image IDs or executable paths) and the union of their supported languages.
If the general interpreter is unavailable, the `skill` argument is required;
if only the general interpreter is available, the `skill` property is omitted.
A mismatched language/skill combination is rejected by the Core. The installed
script tool separately identifies network-enabled skills. For a general
Python calculation:

```json
{
  "language": "python",
  "code": "import pathlib; pathlib.Path('/output/result.txt').write_text('hello')",
  "inputs": []
}
```

For example, with the office runtime above, a DOCX skill may generate JavaScript:

```json
{
  "skill": "docx",
  "language": "javascript",
  "code": "const fs = require('fs'); fs.writeFileSync('/output/test.txt', 'hello');",
  "inputs": []
}
```

Generated code can also access the selected skill snapshot under /work/skill.
The old agent__execute_python spelling is reserved but no longer offered.

Generated code requires `code` and `language`, with optional `args`, `inputs`
and `skill` when eligible. Installed scripts require `skill`, `script` and
`args` (use an empty array if none); `language` and `inputs` are optional.
Limits: 64,000 UTF-8 bytes of generated source, 64 arguments (4,096 characters
per argument), and 64 explicit input entries, in addition to the transfer quotas.

Each input has a unique relative name and exactly one of:

- text: UTF-8 data passed explicitly by the model.
- artifact: an exact current-question registered reference returned by an MCP
  metadata-only result or a previous sandbox call.
- workspace_path: explicit regular file imported using the current built-in
  OS read capability, workspace access, exclusions, and protected-path policy.
  The OS server and its read tool must be active and allowed by any step policy.
  This import uses the existing workspace policy without the private session
  artifact directory grant; import registered artifacts only through the
  artifact reference, which checks their registered identity and digest.

No automatic workspace snapshot is taken. Configured skill values and context
files are model context, not sandbox inputs. If necessary, pass their relevant
values explicitly via arguments or inline text; the configured host files are
not mounted or copied automatically. In particular, workspace access
"none" still permits local computations and already registered in-memory
sandbox artifacts, not arbitrary workspace imports. No arbitrary host
directory, remote URL, or user-specified output destination is accepted.

The result includes exit_code, stdout, stderr and metadata-only artifact
references (name, artifact, size). Nonzero exit codes do not export partial
files. The model can pass an artifact reference as the next call's input
without reading the bytes. The existing agent__publish_artifact tool can
publish that reference as a download in the API/Web UI or SDK. For example:

```json
{"path": "sandbox-artifact/<returned-id>", "filename": "result.pdf"}
```

Sandbox files are registered in memory in the existing Core session artifact
registry; they never create files in the real workspace implicitly. MCP
metadata-only artifacts remain in their existing workspace-backed registry
and are accepted by the same input mechanism. Artifacts expire on the next
regular question, reset or session close, just as existing MCP artifacts do.
There is not yet a direct sandbox-output-to-workspace export tool or generic
MCP access to in-memory binary sandbox artifacts. The standalone terminal can
use textual stdout and chain artifact references during the question;
download publication is intended for the Web UI/API and SDK.

## Direct context inputs

Installed skill scripts can receive explicitly configured context snapshots
without the LLM reading or reserializing the data. Use a named input
{"name":"data.csv","context_file":"histories/player-001.csv"}.
The exact registered label must belong to the selected active skill.
It is mutually exclusive with text, artifact and workspace_path.
The general interpreter and generated code cannot use this input source.
No context directory is mounted; only the selected snapshot bytes are copied
to /work/input under the provided safe name. Ordinary sandbox quotas apply.
Native Flow skill steps use this same contract and default to offline execution.

## Sub-runs and evidence

The coordinator delegates already activated skills with the required skills list
in agent__start_sub_run. The schema is refreshed as skills are activated and
only active names are selectable. For tasks requiring no skills pass an explicit
empty array (`skills: []`); missing skills is a validation error. Merely naming
a skill or script in task text does not delegate it:

```json
{
  "task": "Create and validate the Word report using the selected evidence.",
  "skills": ["docx"],
  "evidence_ids": ["report-data"]
}
```

With an explicitly empty skills list the delegated agent receives no skill catalog, instructions or
sandbox tools. With skills it receives exactly the selected SKILL.md instructions,
configuration and context-file snapshots in its system prompt, the resource
reader and any authorized sandbox tools.
It cannot activate additional skills or access the general code interpreter.
Hints about resources belong in task or evidence, not a separate contract.
The existing evidence and sub-run result schemas remain unchanged.

Completed sandbox executions, including nonzero exit codes, receive a
backend-generated source_ref. The model cites that source in agent__add_evidence
to record the actual operational result. Multiple registered binary output
references are carried as trusted source metadata, not model-supplied paths.
The coordinator sees the promoted evidence and its artifact references under
source_artifacts. A sub-run can import artifact references from selected
evidences or artifacts produced within that sub-run; the session registry
checks ownership and quotas. Existing MCP metadata-only artifacts follow
the same explicit artifact input rule. No new sub-run result type is needed.
A failed document creation can be reported as partial with a verified evidence
of the failure; the existing blocked/failed sub-run promotion rules stay intact.
Artifact metadata expires with the current question; the evidence statement
can remain as a historical finding.

## Validation feedback

The script argument is relative to the skill root and must include the
scripts/ prefix (e.g. scripts/run.py, not run.py or an absolute path).
Explicit model-input validation errors (invalid script/argument format,
unknown installed script in an authorized skill, malformed explicit inputs)
return fixed corrective guidance. Host filesystem, runtime, authorization,
quota and other internal failures retain a generic sanitized error.
No host exception text is forwarded for these failures. Validation feedback
does not relax path checks, skill authorization or isolation.

## Security boundary

Each execution creates a fresh Linux container from an approved local image ID
with --pull never. The Core checks its effective configuration before starting:

- Network none by default; explicit bridge only for installed scripts of administrator-allowed skills. Generated code is always offline.
  The effective network mode is checked before starting. No published ports,
  host bind mounts, image-declared volumes or Docker socket.
- Non-root user 65532:65532; all capabilities dropped; no-new-privileges;
  no privileged mode, host IPC/PID or device access.
- Read-only root filesystem; bounded tmpfs at /work, /output and /tmp.
  These tmpfs mounts are nosuid,nodev,noexec.
- CPU, memory including swap, PID and wall-clock limits; no persistent Docker
  logging. Captured stdout and stderr are separately limited.
- No host environment values are forwarded into the container; image-defined
  environment plus fixed HOME is checked. Docker's own managed internal
  mounts/devices and loopback are not arbitrary host bind mounts.

The Core sends regular file bytes as an in-memory TAR through the fixed
Docker CLI; it never binds the workspace or skill root. Output TARs are treated
as untrusted data and never extracted onto the host. Only bounded regular file
bytes are registered, with checks against traversal, duplicate entries,
symlinks, hardlinks, special files, and quotas. Paths use a conservative
ASCII relative-name format (up to 512 characters total, 128 per component,
and 32 path components including the file name);
hidden files and link-containing skill trees are
not accepted for execution. Per-file limit: 20 MB, total transfer: 32 MB,
archive limit: 36 MB (including TAR headers, GNU long names and padding),
file/entry limit: 512 (including unique implicit parent directories),
stdout/stderr: 64 KB each. The same logical file and path budgets apply to
remote JSON mappings without constructing a temporary TAR archive.
The session artifact registry has a combined 200 MB quota and 512 in-memory
artifact limit.

The container is forcibly removed after each execution, including ordinary
errors, timeouts and cancellation. If the daemon is unavailable or cleanup
fails, the operation reports failure and a container may remain; operators
can identify it by the cli-agent-sandbox- name prefix. A malicious script can
still generate misleading results and can race its own output files within
the disposable container. Outputs remain untrusted tool results.

Docker is a practical isolation layer, not a VM-grade security guarantee.
Linux containers share a kernel, and the Core's connection to the Docker
daemon is privileged. Kernel, daemon, runtime image and host compromise are
outside the isolation guarantee. The administrator must patch and constrain
the daemon. Do not configure this capability on hosts where the resulting
residual risk is unacceptable.

## Reuse and tests

The generic SandboxRuntime.execute(runtime, argv, files) consumes a validated
administrator runtime (including the effective network grant), an internal host-chosen absolute argv and a mapping of
relative names to bytes. It returns an ExecutionResult. It has no dependencies
on SkillManager, MCP, workspace policy, Flow or the LLM. Only trusted host
adapters can supply argv; this interface is not a model-facing generic command
tool.

Unit tests exercise configuration, sandbox policy inspection, archive
validation, artifact ownership, tool availability and data transfer with
fake Docker backends. A real Docker test is explicitly opt-in:

```bash
export CLI_AGENT_SANDBOX_TEST_IMAGE="$(docker image inspect python:3.13-slim --format '{{.Id}}')"
uv run --frozen --extra dev python -m pytest tests/test_sandbox_runtime.py -q
```

Prepare the image before running this command. No test or runtime code
automatically downloads images.


### Opt-in Windows/WSL integration test

Prepare an approved test image in the WSL Docker Engine, then run from the
native Windows PowerShell environment:

```powershell
$env:CLI_AGENT_SANDBOX_TEST_WSL_DISTRO = 'Ubuntu'
$env:CLI_AGENT_SANDBOX_TEST_IMAGE = (wsl.exe -d Ubuntu --exec /usr/bin/docker --host unix:///var/run/docker.sock image inspect python:3.13-slim --format '{{.Id}}').Trim()
uv run --frozen --extra dev python -m pytest tests/test_sandbox_runtime.py -q
```

Set `CLI_AGENT_SANDBOX_TEST_DOCKER_EXECUTABLE` if the Docker CLI is installed
at a different absolute path. Omit the WSL distribution variable for native
Docker Desktop. The ordinary CI tests mock the Windows launch and binary
streams; the dedicated Linux integration workflow exercises actual Docker.
Sandbox-related sub-PR changes trigger it selectively. Full evidence runs
(PRs to main, main/tag pushes, and manual full audits) always include the
Docker test and require its success, JUnit output and recorded pinned image
identity before release evidence is complete. A real Windows/WSL integration
test requires a locally prepared WSL installation.

## External sandbox executors (HTTPS v1)

Machine-wide admin configuration supports `backend = "remote"`:

```toml
[sandbox]
enabled = true
backend = "remote"
code_interpreter = "python"

[sandbox.remote]
url = "https://sandbox-executor:8443/v1/execute"
ca_file = "/etc/cli-agent/certs/demo-ca.pem"
token_file = "/etc/cli-agent/sandbox-auth/token"

[sandbox.runtimes.python]
profile = "python-offline"
timeout_seconds = 60
memory_mb = 512
cpus = 1.0

[sandbox.runtimes.python.interpreters]
python = "/usr/local/bin/python"
```

Remote profiles replace image IDs. Local Docker and Docker-WSL are unchanged.
The protected CA and bearer-token files are snapshotted at admin policy load.
Restart to rotate. HTTPS is mandatory, exclusive CA trust, hostname verification,
TLS 1.2+, no redirects, environment proxies, fallback or retries.
Use a dedicated high-entropy 32–512 character URL-safe bearer token.

POST the configured /v1/execute endpoint with JSON and Authorization: Bearer.
Request keys: schema (cli-agent.sandbox.v1), profile, argv (absolute interpreter
and arguments), files (relative names to base64 bytes), network_enabled (bool),
limits (timeout_seconds, memory_mb, cpus, pids, storage_mb). Successful HTTP
200 response keys: schema, exit_code, stdout, stderr, files (same encoding).
Nonzero exit codes export no files. Both sides must enforce 48 MB wire limits
and existing file/log quotas; duplicate JSON keys and unsafe paths are rejected.
HTTP errors are sanitized. Client deadline is runtime timeout plus 20 seconds
for transport and cleanup. Server must enforce its own deadline and cleanup.

The remote executor is trusted to authenticate clients, authorize profiles
and commands, independently enforce network and resource constraints and
prevent host access. The Core cannot verify remote isolation. Offline code
still transfers explicit snapshots to the configured endpoint; this is an
administrative data-disclosure grant. Existing skill approvals govern code
egress, not this transport. The grant covers explicit inputs (including
workspace files and registered MCP raw-result artifacts) and the permitted
complete selected Skill snapshot. Before activation, the operator must approve
the recipient for those data classes and verify the executor's network and
resource enforcement, tenant isolation, retention/deletion, credentials and
timeout/cleanup behavior. Core's remote contract tests use a mocked HTTPS
transport; they do not prove deployed service isolation. If those operational
requirements are not met, use only a local executor. Responses remain untrusted and are validated
before artifact registration. Never accept client-selected images or Docker
flags. No dynamic plugin imports are permitted.

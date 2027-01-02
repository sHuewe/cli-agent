# Standalone EvidenceCapability

The evidence core and native capability are independent of cli-agent's
Planning phase, plan tools, runtime, MCP dispatcher and SDK session. Import
the capability from the installed `shuewe-cli-agent` distribution:

```python
from pydantic_ai import Agent
from cli_agent.capabilities import EvidenceCapability, EvidenceSession

session = EvidenceSession()
session.add_context(
    kind="knowledge", label="specification.md",
    content="The system must operate offline.",
)

def read_requirement() -> str:
    return "On-premises deployment is required."

agent = Agent(
    "openai:gpt-5.2",
    tools=[read_requirement],
    capabilities=[EvidenceCapability(
        session=session,
        validation_enabled=True,
        # Optional: validation_model="openai:gpt-5.2",
    )],
)

result = agent.run_sync("Identify the deployment requirements.")
print(result.output)
print(session.model_snapshot())
```

The example requires a model configured by the host application. The
capability itself neither discovers credentials nor accesses files, services
or knowledge repositories.

## Sources and state

- Completed, successful local/native function-tool returns (including
  completed deferred calls) get S references. Retry, denial, failure, skipped
  or interrupted returns, output tools and evidence-internal tools are not
  sources. Tool return IDs are scoped by the native run and result identity.
- The original `Agent.run(user_prompt=...)` gets a C reference. Other
  user-channel messages are not automatically treated as original user
  input. With an explicit session, known original user prompts in trusted
  history retain their aliases; arbitrary imported histories are not sources.
- Call `session.add_context(kind=..., label=..., content=...)` between runs
  to register JSON-compatible Knowledge or other reference context. The
  context is injected as a native data capability part. It remains active
  across runs until `session.remove_context(ref)` is called. Retrieved
  Knowledge returned through a normal tool needs no special registration.
- For native local binary image prompts and results, snapshots retain
  original supported images within the separate bounded archive. For a
  derived image observation, supply the original via the `images` keyword
  on `add_context`. Remote multimodal URLs and unsupported file types
  are not automatically fetched or registered. Additional tool-generated
  user-channel content is not classified as original user input; provide
  additional material explicitly if it is not in the tool return.
- Stored findings receive immutable E aliases for their versions. The
  registry resolves these aliases rather than trusting IDs in result text.
- Hosts can call `session.get_source_snapshot(ref)` to inspect a registered
  S/C/E reference without invoking a tool or making a model request. The
  returned dictionary contains `ref`, `kind`, `type`, `label` and the stored
  textual `content` (or `None` if the reference is known but its payload was
  not retained). Unknown or ambiguous references raise `KeyError`. The
  lookup never substitutes a newer evidence revision or retrieves binary
  attachments. The host must authorize the reader, select the correct session
  and bound any remote response; the capability has no UI or planning knowledge.
- The capability contributes `agent__add_evidence`, `agent__update_evidence`,
  `agent__remove_evidence`, and the read-only `agent__get_source`.
  On creation, an omitted evidence `type` defaults to `hypothesis`; explicitly
  choose `observation`, `calculation` or `hypothesis` when known. Invalid explicit
  types are rejected; normal validation still applies. No
  `plan_step_id` or plan tool is present. It displays the latest state before
  model requests.
- After storing an accepted finding, cited tool returns and their registered
  transitive ancestor tool returns are compacted in the model-facing
  projection immediately if the visible tool result exceeds the configurable
  threshold (default 5 KiB / 5,120 UTF-8 bytes). Short returns initially keep
  their data and show the current `evidence_refs` (including
  indirect references via registered lineage). JSON objects retain their fields;
  if a tool itself returns an `evidence_refs` field, its original object is nested
  under `result` to distinguish tool data from host-assigned references.
  Plain text retains its source label and lists linked evidence when present.
  Every original tool call keeps its
  arguments, ID and chronological position; only the corresponding tool return
  payload is replaced with a JSON object such as
  `{"source_ref":"S1","status":"success","compacted":true,"evidence_refs":["E1"],"retrievable":true}`.
  `evidence_refs` lists current evidence versions citing the source directly or
  via registered lineage (empty if no current finding references it); `status`
  describes the original tool call, not the validation status of the finding.
  Native call/return pairing and canonical `result.all_messages()` remain
  intact. Only recoverable textual snapshots
  are compacted; missing snapshots, binary tool results and sources that
  cannot fit in the bounded recall catalog remain visible. This is
  reversible compaction, not destructive history pruning.
- Before a model request, if visible textual tool returns plus the recall
  catalog exceed the configurable soft budget (default 32 KiB), first compact
  recoverable older ancestors of visible successful results with known lineage,
  even without a finding. Then compact older recoverable evidence-linked
  results. Keep the most recent source/recall returns (default 3) during this
  budget pass. A candidate must save more bytes than its placeholder and
  added catalog metadata cost. Unrelated, failed, unavailable and binary
  sources are not compacted merely to meet the budget. The budget counts
  UTF-8 bytes, not tokens; it can remain exceeded when no safe candidate exists.
  The request projection changes, not canonical history or validation snapshots.
  Configure in `[agent.evidence_compaction]` in user/project TOML:

  ```toml
  [agent.evidence_compaction]
  immediate_threshold_bytes = 5120
  visible_result_budget_bytes = 32768
  keep_recent_tool_results = 3
  ```

  Set `visible_result_budget_bytes = 0` to disable budget-based compaction.
  For standalone use, pass `EvidenceCompactionConfig` from
  `cli_agent.evidence.compaction` as `EvidenceSession(compaction=...)`.
- The model-facing `compacted_sources` catalog (up to 16 KiB) describes
  compacted source references. `agent__get_source(source_ref, offset=0)`
  returns a page of at most 8,192 Unicode characters, with `next_offset`
  for continuation and the original source reference unchanged. It never
  invokes tools, reads artifacts, or registers a second source. A subsequent
  accepted finding can compact recall responses along with the source.
  The source remains available within the current task's registry budget.
  If recall is excluded by a host's tool policy, tool results remain visible.

An explicit `EvidenceSession` is in-memory and belongs to one trusted
conversation. Use a distinct session for each user/tenant. Concurrent
runs using the same session are rejected. Without a session, each run gets
a fresh store. Resume a deferred run with the same explicit session.
The capability is not durable-replay aware; the host owns persistence.
Do not pass untrusted client-generated message history or mutate registry
internals. The host must authorize the source data and model destination.

## Optional temporary protection

Hosts may temporarily freeze current finding versions against model-driven
updates, removal (including a batch removal) and automatic cleanup:

```python
session.protect_evidences(["E3", "E5"])
# ... run the agent ...
session.unprotect_evidences(["E3", "E5"])
# Or release all host-added protection:
session.unprotect_evidences()
```

These are current E-version references, not finding IDs or raw S/C sources.
An unknown or obsolete reference rejects the whole protection request.
Protection is tracked by finding identity, appears in the model-facing
`protected_evidence_ids` list, and does not affect using a finding as a
source. Trusted human edits remain permitted; only the host controls the
protection lifetime, even across runs. Unprotection takes the original
protected references, not a newer revision. It never removes independent
user-provided or inherited read-only rules. Without a protection request
the capability behaves as before. No planning dependency is introduced.

## Source lineage

A host can register a derived source independently of planning or any
particular tool protocol:

```python
source = session.register_result(
    "sensor-call", tool_name="sensor", content='{"signal":"temperature","unit":"°C"}',
)
derived = session.register_result(
    "mean-call", tool_name="mean", content='{"mean":21}',
    parent_source_refs=[source],
    operation_parameters={"column": "temperature"},
)
```

The same optional fields can be supplied through the trusted native
`TrustedToolResult.attributes` resolver. Only the host registers lineage;
the evidence tools do not accept these fields. Parents must already be
registered, distinct references in the same session. Parameters are
bounded JSON data, not instructions. `lineage_complete=False` records
that some inputs or parameters could not be established.

Citing the derived source is sufficient: initially the independent validator
receives full cited snapshots, known metadata-only snapshots and bounded
previews of the unique transitive ancestors, along with operation
parameters. `content_mode` distinguishes `full`, `metadata` and `preview`.
The deterministic preview samples at most five items per JSON data array
(with bounded column schema retained) or the first five physical lines of
text, capped at 4 KiB of content. Sampling, clipped prefixes and omitted
subtrees are explicitly marked; they cannot establish a full population
statistic by themselves.

If a complete predecessor is necessary, the validator can return
`{"status":"needs_sources","reason":"...","source_refs":["S1"]}`.
The capability verifies that all requested references were offered as
previews for this finding, then makes at most one more tool-free request
with the selected full registered snapshots. No new references, file reads,
metadata-only expansion or iterative tool loop are allowed. A shared
single technical retry and the existing per-run/size budgets apply to both
rounds. Repeated or out-of-scope requests fail closed as insufficient sources.

Missing known ancestors, missing snapshots, cycles or exceeded bounds fail
validation rather than quietly omitting context. Limits are 32 immediate parents, 8 KiB of parameters
per source and 64 sources per validation request, in addition to the
existing snapshot and validation size limits. Unknown inputs must not
be invented; an incomplete chain cannot establish an unsupported premise.

`get_source_snapshot(ref)` also exposes the optional lineage fields.
In cli-agent, live, already-authorized artifact pointers of compacted
sources remain visible in `compacted_sources` even without a finding.
Evidence-linked pointers also remain in `source_artifacts`; delegating a
finding does not grant access to ancestor artifacts. Sub-runs may only
recall their own compacted tool results, not inherited validation snapshots. Original snapshots
and direct citations are unchanged by compaction.

The capability does not resolve artifact paths, read files, infer tool
semantics, or grant access to ancestor artifacts. The host is responsible
for registering verified relationships and authorizing the corresponding
snapshots.

## Configuration

| Parameter | Default | Description |
| --- | --- | --- |
| `session` | `None` | Explicit session for multi-turn use; otherwise run-local. |
| `validation_enabled` | `False` | Validate new or revised findings before accepting them. |
| `validation_model` | Run model | Optional separately configured Pydantic AI model. |
| `cleanup_enabled` | `True` | Opportunistically consolidate sufficiently large, changed evidence stores. |
| `cleanup_model` | Run model | Optional separately configured cleanup model. |
| `skill_knowledge` | Empty | Trusted, relevant domain guidance passed to the verifier as data. |
| `max_validation_calls` | `128` | Per-run bound on validation attempts, including retries and cleanup. |

Validation uses an isolated, uninstrumented native Agent with prompted
structured output (`EvidenceValidationOutput`), no tools, and only the
finding, cited source snapshots and their recorded lineage, supplied skill knowledge and cited
original images. A request can include one bounded source expansion; one
technical retry is shared across both rounds. Semantic rejection does not
retry automatically. On rejection or missing data, the proposed
change and source compaction are not committed. Cleanup uses the same
deterministic delta checks and validation gate; invalid cleanup leaves the
store unchanged. Validation checks grounding, not the truth of sources or
the completeness of the final answer.

Snapshot storage is bounded; unavailable snapshots cannot be validated.
The product's existing 64-finding, 16-source-per-finding, 32 KB projected
state and 16 MiB text-source registry limits apply. The separate compacted
source catalog is bounded to 16 KiB. The native capability
also caps original-image storage at 16 MiB and combined validation requests
at 2 MiB. Validation and cleanup calls have independent one-request limits;
the host should also set limits on the primary agent.

## Product integration

cli-agent registers the native `EvidenceCapability` directly in managed Main
and Sub-run agents and in SDK replacement agents. The evidence tools are native
function tools, not approval/deferred product effects. The capability owns
their schema, mutations, validation retry/gate, cleanup and evidence projection.
The product still admits the whole provider response before executing any effects;
flow allowlists, tool enablement and tool-call budgets apply to evidence tools too.

A `ProductEvidenceSession` extends the standalone `EvidenceSession` with
trusted artifact provenance and a separate product `PlanState`. Evidence no
longer has a required or optional `plan_step_id`; removing a plan step does
not remove or invalidate a finding. Model-facing plans use finding IDs in
`evidence_ids` and registered successful S references in `source_refs`. The
backend resolves finding IDs to the current immutable evidence versions when
completing a step, retaining those exact E references in the internal plan.
Completion without evidence is permitted and returns an explicit recommendation
to add it. S-only completion records provenance, not a validated finding.
Provided links are checked deterministically: when validation is enabled,
findings must be supported or user-provided; when disabled, saved unvalidated
findings also qualify. Unknown IDs, unavailable versions and unknown S references
are rejected. Completing or re-completing a step must be a separate
model response from evidence mutations, including when a rejected mutation
occurs in the same response. Protected findings survive pause/resume, JSON
repair, replacement of the step's links and removal of the plan step; the
final answer or new task releases the protection. A trusted human edit at an
authorized checkpoint may override protection without reopening the step.
Sub-run assignments may still identify a coordinator plan step, but promoted
findings are independent of it. The saved session format is retained; obsolete
plan links are discarded on restore.

The Main agent has three separate plan tools:

- `agent__create_plan` creates a plan only when no plan exists. Supply `goal`
  and `steps`, with `id`, `description` and `status` for every step.
- `agent__update_plan` patches an existing plan and never creates one
  implicitly. New steps still require all three fields; only existing steps
  support partial updates by ID. Both create and update accept the statuses
  `pending`, `in_progress`, `blocked` and `skipped`; neither sets `completed`
  nor accepts evidence links.
- `agent__complete_plan_step(step_id, evidence_ids=[], source_refs=[])` marks one
  existing step completed. Save supporting evidence first when possible, then
  link the returned `evidence_id` (not its version reference). If the result is
  directly contained in a tool response, link its S reference in `source_refs`
  instead; both lists may be combined (at most 16 links total).
  Both lists are optional; an unbacked completion is accepted with a
  recommendation to create and link evidence. Call again for the same step to
  improve its links, providing the full replacement lists rather than only
  newly added links. Repeating a completion with identical bound versions
  returns an unchanged result.

For example, after computing a result and saving accepted evidence with ID
`energy_calculation`:

```json
{"step_id": "calculate_energy", "evidence_ids": ["energy_calculation"]}
```

For direct tool results, use e.g. `{"step_id":"fetch_history","source_refs":["S1"]}`.
The model-facing plan and completion response show these same two fields;
the internal plan/saved state still use pinned E/S versions in `evidence_refs`.
Successful add/update returns also expose `evidence_ref` for evidence-as-source
use when available (null if unavailable or removed).

Creating a second plan, updating a missing plan or completing a missing step
is rejected. Planning and progress updates remain optional, and the final
answer does not require every step to be marked completed. Significant
findings should still be saved as evidence independent of plan tracking.
The Planning phase can still install its plan for Main. Explicit Flow/SDK
tool allowlists or always-visible tool lists that include the plan tools should
also list `agent__complete_plan_step` if the model should complete steps.
Sub-runs receive none of the three plan tools.

Rejected calls do not change the plan. Missing fields are reported in the
tool's error result: `missing_fields` for top-level properties and
`step_errors` for affected steps, with their IDs (when valid), indices in
the submitted step array (zero-based) when applicable, and missing fields.
Reports are bounded to 16 step errors; `more_step_errors` indicates truncation.
Completion with invalid, stale or unaccepted evidence is rejected, not
silently treated as completion without evidence.

The product explicitly registers original user prompts, Knowledge and image
extraction as C sources, because its multi-phase handoffs are not ordinary
native user prompts. For S sources the capability itself captures completed
native `ToolReturnPart`s, assigns aliases and labels the model-facing result
(in JSON objects via `source_ref`, otherwise via a text prefix). The product
effect adapter supplies native success/failure outcomes and, for authorized
results, a bounded one-time original snapshot and verified artifact metadata.
A resolver matches the native return against the server-owned admitted result;
caller-supplied native history or metadata alone cannot create a source.
Hosts mark metadata-only snapshots with `register_result(..., metadata_only=True)`
or trusted `metadata_only=True` transport attributes;
this preserves that distinction in both validation and recall. Metadata-only
delivery remains metadata-only, while compressed text can still
be validated against its authorized original. Failed backend calls never
receive an S alias; a successfully collected sandbox execution report may
describe a nonzero program exit and is still a valid source. No special
per-tool registration of S references is necessary. The canonical product
tool results remain unlabelled and intact; S labels are added only in the
capability's model-facing projection. Validation/cleanup use the configured isolated, tool-free
provider transport, including the vision model and SDK validation-phase
override, without exposing main-agent tools. Product trace and SDK events
remain on that boundary.

Session-bound exported SDK agents keep their exclusive worker lease; their
evidence calls are forwarded to the same capability/schema on the worker
rather than the generic effect dispatcher. The worker projects their native
history as well. This preserves separation of mutable session state from the
caller's graph. The product's `evidence_enabled` and
`evidence_validation_enabled` settings retain their meaning, including
Planning without Evidence.

The standalone API is not the cli-agent admin security boundary.
When combining it with other native capabilities, ensure data redaction
and permissions are applied before Evidence sees the data, and avoid
history compaction that removes new results before Evidence captures them.
Use tool failure signaling rather than returning an error as successful
business data. Provider-hosted native tools that do not yield ordinary
function-tool return parts need an explicit context adapter.


### Trusted user edits

A host can create or replace a human-provided finding between runs without
calling the model or the grounding validator:

```python
session.set_user_evidence({
    "id": "operator-premise",
    "type": "observation",
    "statement": "The operator reports that the sensor has been recalibrated.",
    "source_refs": [],  # optional registered sources, otherwise a user C reference
}, create=True)
```

Use `create=False` to replace an existing finding while retaining its ID.
`session.remove_evidence({"evidence_ids": ["operator-premise"]})` removes it.
These are trusted host operations, not tools; hosts must enforce user
authorization and exclusive access to session state. The resulting finding has
`validation_status=user_provided`, not `supported`. The capability prevents its
model tools and automatic cleanup from changing or deleting it. A later model
can cite it as a user premise, but it does not independently establish a fact.

Historical source snapshots remain immutable when a finding is edited.

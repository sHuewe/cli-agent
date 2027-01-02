# Context-linked evidence and optional grounding validation

For direct use in an ordinary Pydantic AI agent, see the [standalone EvidenceCapability](evidence-capability.md). The managed product retains its own plan and authorization integration.

All model-visible reference context (file, web, SDK, application/AG-UI,
initial OKF/Chroma knowledge, untrusted MCP instructions, active skill
configuration, inline skill files and preloaded resources) can be cited with
server-generated short references C1, C2, etc. Context snapshots are
identified internally by a hash of their kind, label and exact content;
the hash is not a model-facing source reference. Changing the content
allocates a new alias, and re-registering an identical version reuses its
original alias. The catalog identifies each source by its path in the
existing payload, or its skill/name. Tool results keep their S1, S2, ...
references. Existing findings have immutable short E1, E2, ... references
distinct from evidence IDs.

C and E have independent session-wide sequences, shared across sub-runs.
Aliases are never reassigned to a different source, even after eviction or
a failed sub-run. Saved sessions persist the allocator independently of
source snapshots; legacy hash-based provenance is migrated on load.
The allocator retains at most 16,384 distinct C/E identities per session;
after that, new identities cannot be registered, while existing aliases
remain valid whenever the corresponding source is available.

Use the same `source_refs` field for mixed sources. Do not save raw context
facts redundantly. Context sources are never compacted; tool results and
their registered lineage ancestors may be compacted only after a successful
evidence operation and when their visible tool result exceeds 5 KiB.
Short results stay visible and show the current evidence references when cited.
The original snapshots remain available within their limits. Resource-mode skill
files become S references when read via a tool; metadata-only catalogs are
not source content. Existing trust levels and skill permissions are unchanged.

Enable the optional validator in project configuration:

```toml
[agent]
evidence_validation_enabled = true
```

The Python SDK also accepts `evidence_validation_enabled=True`. The current
run's configured model performs an independent, tool-free validation.
It receives the exact proposed finding, full snapshots of cited sources,
metadata and bounded deterministic previews of registered ancestors, and
the complete SKILL.md of all skills active in that run. It does not receive
the plan, conversation history or tool access. It returns supported,
contradicted, insufficient_sources or needs_sources. The last status can
request only offered preview references for one additional tool-free call
with the complete authorized snapshots; a second expansion or unknown
reference is rejected. Metadata-only results are never expanded into raw
data. Rejection, missing source
snapshots, an oversized request or provider/schema failure leaves the prior
evidence and its source tool projection unchanged. The agent gets concise feedback.
For a semantic rejection (contradicted or insufficient_sources), the tool
response includes the original evidence ID, validation status, reason and
an instruction to reuse that ID for a correction. Only the latest semantic
rejection for that ID retains its detailed response in the model projection.
Earlier rejections, including the last one after an accepted correction, keep
their tool call and return pair with a short superseded-rejection marker.
They are never represented as successfully compacted source results.
Different IDs are independent, and technical failures, invalid arguments,
plan-only changes and deletion do not supersede rejection feedback.
Evidence proposals (successful and failed) retain their bounded original
arguments in the main working history. Failed plan proposals continue to retain
their bounded arguments for correction; successful plan updates can still be
compacted because the committed plan state is projected. Malformed or oversized
arguments are not retained by this exception.
No rejection is registered as a source. The raw tool-response transcript
and bounded validator diagnostics retain the attempts; the tracking resets
with each task and is local to each main/sub-run. No new validator call or
tool parameter is required.
Plan-only changes and deletion do not need a validation call. Cleanup
rewrites and merges pass the same gate when enabled.

### Evidence-backed plan completion

Use `agent__complete_plan_step` to complete an existing plan step. Its
`evidence_ids` should contain the IDs returned by successful evidence saves;
`source_refs` can contain registered successful tool-result S references for
steps whose result is directly in the tool response. The backend resolves IDs
to exact current E-version references and pins them in the internal plan.
Both lists can be combined (16 links total); S references establish provenance,
not validated findings. Both lists may be empty or omitted, with a recommendation
to create and link supporting evidence. Unknown IDs, unavailable evidence
versions, invalid S references and (with validation enabled) unvalidated findings
reject the entire completion rather than silently dropping links. Human-provided findings are accepted without a validator. Use a separate
model response for completing the step after evidence mutations have resolved;
mixed evidence-mutation and completion batches cannot complete a step.
The tool can be called again for the same step with full replacement lists
of IDs and S references. All previously protected findings remain protected
from model updates, removal and cleanup until the final answer or next task,
even when replaced in the step's list. Authorized human edits remain possible
during an interruption and do not reopen the plan. Referencing evidence checks
existence and acceptance, not semantic coverage of all requirements of the
step. A completed step without evidence is not a verified finding.
The standalone capability needs no planning.

The validator assesses grounding, not the correctness of the original
source. Previously supported findings can be cited as premises; hypotheses
remain uncertain. Validation cannot guarantee the final answer is correct.

Snapshots are bounded (16 MiB per registry, 2 MiB per validation request).
Oversized or unavailable snapshots are never silently truncated for
validation. Metadata-only tool results stay metadata-only; reading a
registered data artifact is a separate authorized operation. Explicit saved
sessions retain only snapshots cited by stored evidence or needed for its
registered source lineage and are still
subject to the existing session size limit. Old saved sessions without
snapshots remain readable; revalidation may require retrieving the source.


Prefer independently verifiable findings with individual supporting sources.
A technical provider or response-format failure triggers at most one extra
validator attempt with the same request across both source rounds; a domain
rejection does not retry.
A failed retry leaves the evidence state unchanged.

Each validator attempt is logged under the model phase
`evidence_validation` (provider-reported token usage and elapsed time) and
emits the existing SDK model lifecycle events with that phase. Accepted
evidence tool results explicitly report successful validation. The
authenticated Web UI's working-context selector exposes recent attempts with
the actual source snapshots, skill knowledge, reply, status, tokens and
duration. This works independently of debug recording. Diagnostics are per task,
bounded to 64 attempts and an approximately 8 MiB serialized budget, and
are not added to model context or saved sessions. If the administratively granted debug trace is explicitly enabled, logical
diagnostic snapshot events record the same diagnostics inside the bounded
JSONL trace. These events can contain sensitive source data.


Original user messages are context sources of type `user_message`. The main
model receives the unchanged user text prefixed by `[Quelle Cn: user_message]`,
with role `user` preserved. Stored history remains raw. On subsequent tasks,
original history messages are re-registered with the same aliases; generated
reference, repair and delegation messages are not registered as user input.
A delegated run receives the current original user message plus older user
messages cited by explicitly delegated findings, as separate source data.
Its generated task is not a user source. A validator can accept explicitly
stipulated user premises for conditional findings without independently
verifying them, but must distinguish such premises and labeled assumptions
from independently established facts.


### User-attached images

An opted-in Vision model extracts textual observations before Planning/Main.
The derived `image_extraction` context sources have stable `C...` aliases;
they are not automatically accepted findings. Main can request a targeted
`agent__request_image_extraction` for an available original (at most three
times per turn), and can cite either the extraction context or its tool result.
When validation is enabled and a proposed finding cites an image extraction,
the validator uses the effective Vision model with only the cited original(s).
An evicted original yields `insufficient_sources`, rather than treating the
generated description as independent verification. Other validation requests
remain text-only. Images are untrusted source data throughout.

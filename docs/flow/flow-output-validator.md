# Flow output validators

A JSON model step can run a trusted Python script after JSON/schema validation
and before the runner writes the answer. The same script checks existing JSON
checkpoints before they are reused. The validator is optional.

```toml
[[steps]]
id = "propose_links"
# Assumes a preceding JSON step named prepare with an items array.
foreach = "steps.prepare.output.items"
iteration_id = "${item.id}"
prompt_file = "prompts/links.md"
response_format = "json"
output = "state/links-${iteration.id}.json"

[steps.output_validator]
path = "scripts/validate_links.py"
retries = 2
timeout_seconds = 30
```

The path is static and relative to the fixed flow root (the workspace by default). Optional `interpreter` and `args`
use the same conventions as `python_script`. `retries` counts correction
attempts after the initial answer (0–10, default 2); the timeout applies to each
validator execution (default 30 seconds). JSON schema and dynamic schema enums
remain supported. Validators work with single prompts and conversation steps.

The subprocess receives a JSON object on UTF-8 stdin with:
`output` (parsed candidate), `item` (foreach item or null), `iteration_id`,
`step_id`, `flow_input` and `inputs` (resolved named JSON inputs).

Example:

```python
import json
import sys

payload = json.load(sys.stdin)
ids = payload["output"]["ids"]
allowed = set(payload["item"]["allowed_ids"])
unknown = sorted(set(ids) - allowed)
if unknown or len(ids) != len(set(ids)):
    print(json.dumps({"valid": False, "error": f"Unknown IDs: {unknown}; IDs must be unique"}))
else:
    print(json.dumps({"valid": True}))
```

Use the foreach item or named JSON inputs for validation against task data.
Emit exactly one JSON verdict: `{"valid": true}` or
`{"valid": false, "error": "..."}` (nonempty, at most 4096 characters).
JSON syntax, schema and the optional script are checked in that order by
the native Pydantic AI output validator. A rejection triggers a model retry
inside the same main phase: planning and initial knowledge retrieval are not
restarted, and the current evidence and tool-call state is retained. The
script runs only for syntactically valid, schema-conforming candidates.
Output remains text JSON to preserve arbitrary root types, exact numbers and
provider compatibility; no output tool or provider-specific JSON mode is required.
The existing JSON-format restart policy is separate. A nonzero exit,
timeout, malformed verdict or changed script is an execution error, not
a rejection: do not retry semantically or delete a checkpoint on that basis.

On resume, a rejected checkpoint stops the flow with the step, iteration,
path and diagnostic by default. Run with `--delete-invalid-checkpoints`
(or the existing alias `--delete-invalide-checkpoints`) to delete only
the rejected file and regenerate it. Accepted checkpoints are not rewritten.
The validator runs when the iteration's inputs are available; startup
planning records checkpoint fingerprints but does not publish unchecked
validator results to downstream startup planning. Thus a downstream
`previous_output` foreach depending on such a result may not be resolvable
at startup.

Compact checkpoints are compatible with output validators. An unfinished
invocation validates new answers and existing individual checkpoints as usual.
After successful completion, ordinary compact checkpoint cleanup applies.
A verified completion marker is sufficient to resume the entire invocation:
its validators are not run again, even if a validator script changed between
runs. Validator source hashes are deliberately not included in the compact
checkpoint identity. Existing flow-definition and JSON Schema fingerprints
and preserved-output integrity checks remain unchanged. Validators still
require valid static script configuration at flow load time.

Validators are trusted, deterministic, read-only host Python programs, not a
sandbox or a tool the LLM can invoke. The existing Python script subprocess
path, integrity, timeout and process management apply. Do not execute code
from the candidate; report semantic rejection through the verdict protocol.
Keep aggregate/publisher validation for cross-result invariants.

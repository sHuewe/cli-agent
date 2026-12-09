# Context-linked evidence and optional grounding validation

All model-visible reference context (file, web, SDK, application/AG-UI,
initial OKF/Chroma knowledge, untrusted MCP instructions, active skill
configuration, inline skill files and preloaded resources) can be cited with
server-generated C references. Context snapshots are identified by their
kind, label and exact content. Changing the content changes its reference.
The catalog identifies each source by its path in the existing payload, or
its skill/name. Tool results keep their S references. Existing findings have
immutable E references distinct from evidence IDs.

Use the same `source_refs` field for mixed sources. Do not save raw context
facts redundantly. Context sources are never compacted; tool results may be
compacted only after a successful evidence operation. Resource-mode skill
files become S references when read via a tool; metadata-only catalogs are
not source content. Existing trust levels and skill permissions are unchanged.

Enable the optional validator in project configuration:

```toml
[agent]
evidence_validation_enabled = true
```

The Python SDK also accepts `evidence_validation_enabled=True`. The current
run's configured model performs one independent, tool-free validation call.
It receives the exact proposed finding, the available snapshots of cited
sources, and the complete SKILL.md of all skills active in that run. It does
not receive the plan, conversation history or tool access. It returns
supported, contradicted or insufficient_sources. Rejection, missing source
snapshots, an oversized request or provider/schema failure leaves the prior
evidence and tool projection unchanged. The agent gets concise feedback.
Plan-only changes and deletion do not need a validation call. Cleanup
rewrites and merges pass the same gate when enabled.

The validator assesses grounding, not the correctness of the original
source. Previously supported findings can be cited as premises; hypotheses
remain uncertain. Validation cannot guarantee the final answer is correct.

Snapshots are bounded (16 MiB per registry, 2 MiB per validation request).
Oversized or unavailable snapshots are never silently truncated for
validation. Metadata-only tool results stay metadata-only; reading a
registered data artifact is a separate authorized operation. Explicit saved
sessions retain only snapshots cited by stored evidence and are still
subject to the existing session size limit. Old saved sessions without
snapshots remain readable; revalidation may require retrieving the source.

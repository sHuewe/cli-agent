# AI output labeling and model attribution

Explicit model output files can carry AI-origin metadata. This is a transparency aid, not a signature, a provenance guarantee or a general compliance claim.

## Configuration and precedence

User/project TOML:
```toml
[output]
ai_label = "sidecar"
ai_label_position = "end" # start | end
```

CLI:
```sh
cli-agent --output report.md --ai-label inline --ai-label-position start "Create a report"
cli-agent --output result.json --response-format json --ai-label sidecar "Return JSON"
```

Administrator TOML:
```toml
[output]
minimum_ai_label = "inline"
```

The position is deliberately not an administrative setting; configure it in the user/project TOML, CLI or Flow step.

The user mode defaults to `none`, but the administrative minimum defaults to `inline` (also when the machine policy file or section is absent). An administrator can explicitly lower it. The CLI flag or Flow step overrides the user/project choice. The machine policy sets a minimum, ordered none < sidecar < inline, so a user cannot reduce it. The setting affects explicit output files, including the CLI-launched browser UI; it does not label stdout or change the model answer returned by execution APIs.

| Mode | Explicit output | Companion metadata |
| --- | --- | --- |
| none | Unchanged | Not created or updated |
| sidecar | Byte-for-byte model answer | Yes |
| inline | Visible label for .md/.txt text answers, otherwise unchanged | Yes |

JSON response format always takes precedence over the filename. JSON, CSV, and other formats are never modified inline. Inline position defaults to `end`: append the visible label after the original text to preserve the document prefix and leading frontmatter. For reader-facing reports or publications, choose `start` to place the label before the body (after a complete leading Markdown frontmatter block, if present). The position is independent of the mode: CLI/step > project > user > default; it cannot disable an enforced label. A start/end setting has no effect on JSON or other non-inline formats. Downstream Markdown/TXT parsers may still be sensitive to additional content, and malformed Markdown (e.g. an unclosed fence) can affect label visibility. Where exact bytes are required, use sidecar if the administrator permits it. The appropriate disclosure location and additional transparency requirements depend on the publication and applicable rules; this feature is not a compliance determination.

## Metadata contract

The companion is named by appending `.ai-meta.json` to the complete output filename, e.g. `report.md.ai-meta.json`. It records schema/version, ai_generated, generator and software version, UTC generation timestamp, model, provider, and SHA-256 of the exact persisted output bytes (including an inline label). The model is the effective requested model ID after CLI or Flow overrides; providers may resolve that ID to a different served model and the agent does not independently attest to that mapping. No endpoint, credentials, prompts, user identity or tool payloads are added. Model identifiers may themselves reveal internal naming; approve their disclosure before sharing.

## Flow steps
```toml
[[steps]]
id = "report"
prompt_file = "prompts/report.md"
model = "approved-model"
output = "reports/final.md"
response_format = "text"
ai_label = "inline"
ai_label_position = "start"
```

Only newly executed model/conversation steps with declared outputs create labels. Explicit step ai_label and ai_label_position override user settings, but the mode cannot fall below the machine minimum. Deterministic steps, including Python scripts, native skills, filesystem and JSON operations, do not get labeled automatically. They may process earlier model content; the absence of a label does not mean human authorship. Label final report steps explicitly when using mixed pipelines.

Flow return values and steps.*.output stay unchanged. Existing checkpoints are reused without retroactively assigning a new model or timestamp or repositioning an existing label. Verified matching metadata participates in compact artifact retention/cleanup. Explicit invalid model checkpoint regeneration can remove its matching companion; unknown or stale metadata is not silently removed. Metadata files are excluded from dynamic JSON checkpoint discovery, and the .ai-meta.json suffix is reserved for generated metadata in Flow output paths.

## File safety and limitations

Companions use the normal workspace output checks. A pre-existing unrelated file, symlink, hardlink or protected input is rejected. When overwriting, an existing companion must match the preceding output's hash and schema; move or remove stale metadata explicitly. Active concrete Flow outputs and foreach batches preflight companions; unresolved conditional/dynamic paths are checked when they become active. Built-in tool mutation protections include the current labeled output and its companion.

The primary file and metadata file are separate writes, not a filesystem transaction. A failure is reported; the original artifact may already have been written. Check the content hash before using the companion and do not assume metadata was delivered after a failed execution. A run with labeling disabled does not manage old metadata, so old companions must be checked or removed when deliberately overwriting without labeling. The hash is a content link, not authentication or proof of the most recent writer; local users, trusted scripts and external tools can modify or remove metadata. Reused checkpoints without metadata are not backfilled. Sidecars can be lost when files are copied. For documents distributed to people, prefer visible inline labels. Separate publishing tools, model-written tool artifacts, API callers without explicit outputs and exports produced by trusted host scripts require their own labeling integration.

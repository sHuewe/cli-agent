# AI output labeling and model attribution

Explicit model output files can carry AI-origin metadata. This is a transparency aid, not a signature, a provenance guarantee or a general compliance claim.

## Configuration and precedence

User/project TOML:
```toml
[output]
ai_label = "sidecar"
```

CLI:
```sh
cli-agent --output report.md --ai-label inline "Create a report"
cli-agent --output result.json --response-format json --ai-label sidecar "Return JSON"
```

Administrator TOML:
```toml
[output]
minimum_ai_label = "sidecar"
```

Default is `none`. The CLI flag or Flow step overrides the user/project choice. The machine policy sets a minimum, ordered none < sidecar < inline, so a user cannot reduce it. The setting affects explicit output files, including the CLI-launched browser UI; it does not label stdout or change the model answer returned by execution APIs.

| Mode | Explicit output | Companion metadata |
| --- | --- | --- |
| none | Unchanged | Not created or updated |
| sidecar | Byte-for-byte model answer | Yes |
| inline | Visible preamble for .md/.txt text answers, otherwise unchanged | Yes |

JSON response format always takes precedence over the filename. JSON, CSV, and other formats are never modified inline. Choose sidecar for machine-read Markdown or text (including front matter, OKF, and downstream parsers). Inline is intended for final human-readable documents.

## Metadata contract

The companion is named by appending `.ai-meta.json` to the complete output filename, e.g. `report.md.ai-meta.json`. It records schema/version, ai_generated, generator and software version, UTC generation timestamp, model, provider, and SHA-256 of the exact persisted output bytes (including an inline preamble). The model is the effective requested model ID after CLI or Flow overrides; providers may resolve that ID to a different served model and the agent does not independently attest to that mapping. No endpoint, credentials, prompts, user identity or tool payloads are added. Model identifiers may themselves reveal internal naming; approve their disclosure before sharing.

## Flow steps
```toml
[[steps]]
id = "report"
prompt_file = "prompts/report.md"
model = "approved-model"
output = "reports/final.md"
response_format = "text"
ai_label = "inline"
```

Only newly executed model/conversation steps with declared outputs create labels. Explicit step ai_label overrides user settings, but not the machine minimum. Deterministic steps, including Python scripts, native skills, filesystem and JSON operations, do not get labeled automatically. They may process earlier model content; the absence of a label does not mean human authorship. Label final report steps explicitly when using mixed pipelines.

Flow return values and steps.*.output stay unchanged. Existing JSON checkpoints are reused without retroactively assigning a new model or timestamp. Verified matching metadata participates in compact artifact retention/cleanup. Explicit invalid model checkpoint regeneration can remove its matching companion; unknown or stale metadata is not silently removed. Metadata files are excluded from dynamic JSON checkpoint discovery, and the .ai-meta.json suffix is reserved for generated metadata in Flow output paths.

## File safety and limitations

Companions use the normal workspace output checks. A pre-existing unrelated file, symlink, hardlink or protected input is rejected. When overwriting, an existing companion must match the preceding output's hash and schema; move or remove stale metadata explicitly. Active concrete Flow outputs and foreach batches preflight companions; unresolved conditional/dynamic paths are checked when they become active. Built-in tool mutation protections include the current labeled output and its companion.

The primary file and metadata file are separate writes, not a filesystem transaction. A failure is reported; the original artifact may already have been written. Check the content hash before using the companion and do not assume metadata was delivered after a failed execution. A run with labeling disabled does not manage old metadata, so old companions must be checked or removed when deliberately overwriting without labeling. The hash is a content link, not authentication or proof of the most recent writer; local users, trusted scripts and external tools can modify or remove metadata. Reused checkpoints without metadata are not backfilled. Sidecars can be lost when files are copied. For documents distributed to people, prefer visible inline labels. Separate publishing tools, model-written tool artifacts, API callers without explicit outputs and exports produced by trusted host scripts require their own labeling integration.

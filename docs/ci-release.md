# CI, package builds, SBOM and publishing

The GitHub Actions pipeline tests `cli-agent` and, after a successful test matrix, builds installable Python artifacts and a CycloneDX SBOM.

## Test matrix

The [Tests workflow](../.github/workflows/tests.yml) runs on Windows and
Ubuntu with Python 3.11. Pull requests also run compatibility jobs on both
platforms with Python 3.12–3.14. Before tests, CI verifies that `uv.lock` is
up to date and synchronizes the locked test environment:

```text
uv sync --frozen --extra dev --extra telemetry
```

The test and compatibility jobs retain the existing 85% line coverage gate.
Separate audit jobs on Linux and Windows use the locked coverage.py version
with [subprocess measurement](../.coveragerc.audit), branch coverage and
parallel data files. They upload raw coverage data, JSON, XML and a Markdown
security-module report. The aggregate job combines both platforms' data
for the same commit using source path aliases; it reports the union rather
than an average. Reports distinguish pure line and branch coverage.
The original gates are deliberately unchanged while validating the new
measurement. The audit jobs include platform-specific source even on the
other OS; abruptly killed processes may not flush coverage data, and
custom interpreters without coverage installed may remain unmeasured.
No production environment allowlists are relaxed to collect coverage.

Artifacts are named `audit-coverage-<platform>-<commit-sha>` and
`audit-coverage-combined-<commit-sha>`, retained for 30 days. Preserve
the approved release's reports alongside its other audit evidence.
The metrics measure execution coverage, not security assurance. A separate [sandbox integration workflow](../.github/workflows/sandbox-integration.yml)
covers container integration.

## Package build

After the test matrix passes, the Windows job `Build distributions and SBOM`:

1. Checks `uv.lock` again.
2. Creates a runtime environment without development extras via `uv sync --frozen`.
3. Builds wheel and source distribution with `uv build --no-sources`.
4. Test-installs the produced wheel.
5. Additionally installs the wheel in isolation with optional `web` extras and verifies startup of Web UI dependencies.
6. Confirms that a source distribution was produced.
7. Creates a CycloneDX SBOM from the locked runtime environment.
8. Generates SHA-256 checksums.
9. Uploads these files as a GitHub Actions artifact.

The build backend `hatchling` is pinned to an exact version in `pyproject.toml`. This prevents the build environment from resolving a different compatible version on every run. `uv build --no-sources` prevents local `tool.uv.sources` overrides from silently entering a releasable build.

## Dependency vulnerability assessment

The `dependency-audit` matrix audits the locked Python 3.11 dependencies
on Windows and Linux for the release-gated profiles: core, core + web,
and core + telemetry. A separate [Optional Chroma RAG dependency audit](../.github/workflows/optional-rag-audit.yml)
checks core + rag on the same reference platforms. Each job installs only the selected dependencies
from `uv.lock`, without installing the project or its dev extra.
`pip-audit==2.10.1` runs in a separate uv tool environment against the
profile's site-packages, not its own dependencies. No scanner dependency
or advisory queries are added to the installed agent.

A finding or strict scanner failure fails the core release-gated jobs.
No vulnerabilities are ignored automatically. JSON inventory and scanner output, when
available, are uploaded even on failure. Preserve those reports with
the release evidence. Manual package publishing requires all core,
web and telemetry audit jobs to succeed, plus the consolidated evidence and provenance gates; package/SBOM builds remain
available for investigation. The optional Chroma RAG workflow runs the
same strict scanner but treats a completed scan with findings as advisory.
The report validator requires the complete package/version inventory, no
skipped packages, and an exit status consistent with the findings. It
fails CI on scanner errors, missing or malformed output, or incomplete
coverage. Findings generate a GitHub warning and job summary, and the
unmodified JSON report is retained. A green optional audit means the scan
completed, **not** that the optional integration is vulnerability-free or
approved. This is a scope distinction, not a CVE waiver.

The `rag` extra remains available for compatibility but is excluded from
the v1.1 core security baseline because its ChromaDB dependency tree has
unresolved vulnerability findings. A passing core audit does not approve
installation or use of `rag`. Do not deploy that extra in restricted
profiles without a separate assessment and explicit approval. The existing
SQLite/OKF retrieval is part of core and does not require `rag`. Review the
actual installed environment, including combined extras, before deployment.
Use
[SECURITY.md](../SECURITY.md) for the disclosure and remediation policy.

This is a time-specific check for known Python package vulnerabilities,
not a complete assessment of source code, container images, OS packages,
other Python versions or third-party services. The scanner version is
pinned; its isolated dependencies and the advisory database can change.
Review additional deployment environments separately.

## SBOM

The SBOM uses a pinned `cyclonedx-bom` version to generate CycloneDX JSON. The generator executes as a separate `uv tool`, not as a `cli-agent` runtime dependency.

It uses the runtime environment previously created with `uv sync --frozen`, describing the actually resolved Python packages for the Windows / Python 3.11 reference environment, not merely version ranges from `pyproject.toml`.

Filename:

```text
dist/cli-agent-python311-windows.cdx.json
```

The platform-specific name is intentional: environment markers can produce different dependency graphs across operating systems and Python versions.

The build also creates:

```text
dist/SHA256SUMS.txt
```

Checksums cover wheel, source distribution and SBOM.

## Artifact location

`actions/upload-artifact` stores files in the corresponding GitHub Actions workflow run:

```text
Actions
  -> workflow run
  -> Artifacts
```

The artifact name includes the commit SHA:

```text
cli-agent-package-<commit-sha>
```

Retention is currently 30 days. An Actions artifact is therefore neither a permanent release nor a Python package repository.

The [v1.0.0 GitHub Release](https://github.com/sHuewe/cli-agent/releases/tag/v1.0.0)
already includes the wheel, source distribution, SBOM and checksums as
permanent release assets. The Tests workflow itself does not automatically
create a GitHub Release or publish on tag creation.

## Manual publishing

The workflow may be started manually through `workflow_dispatch`, with a boolean `publish` parameter defaulting to `false`.

The publish job executes only when `publish = true`, the workflow was explicitly started from the `main` branch, and test/package, dependency-audit, consolidated security evidence and provenance jobs passed. A manual run from a feature branch or tag cannot publish production packages.

Publishing additionally uses the GitHub Environment `package-publish`. For production it should be protected in repository settings, e.g. with required reviewers and restrictions to `main`.

The job downloads exactly the Python distributions built in the same workflow and uploads wheel and source distribution using `uv publish`.

Two repository variables are required:

```text
PYTHON_PUBLISH_URL
PYTHON_PUBLISH_CHECK_URL
```

`PYTHON_PUBLISH_URL` is the package repository upload URL. `PYTHON_PUBLISH_CHECK_URL` is the corresponding index/check URL. `uv publish --check-url` can use it to identify already existing distribution artifacts before upload, allowing a restarted partially successful run to skip uploaded files instead of failing on duplicates.

Authentication supports exactly one of the following alternatives:

```text
Token:
PYTHON_PUBLISH_TOKEN

or username/password:
PYTHON_PUBLISH_USERNAME
PYTHON_PUBLISH_PASSWORD
```

Token authentication and username/password must **not** both be configured. The workflow enforces this before upload and exports only the selected credentials to `uv publish`.

Normal pushes and pull requests do not publish packages.

## Release baseline and outstanding controls

The Tests workflow reproducibly builds candidates from a specific commit,
and provides a manual, main-only publishing job. Permanent GitHub Release
assets exist, but automatic tag-based release creation and PyPI Trusted
Publishing are not implemented by this workflow. Main-branch build provenance
attestations are generated for the package artifacts; these are not detached
package signatures.
Automated Python dependency vulnerability scans are included as described above.
Do not equate checksums with authenticity or lockfile consistency with a
vulnerability assessment.

The package job's SBOM covers its Windows/Python 3.11 core reference
environment; optional Web UI, RAG and telemetry dependencies and external
MCP servers or sandbox images need inventory for the actual deployment.
The isolated wheel installation check is not a second locked deployment
environment.

The overall deployment strategy is documented in [deployment.md](deployment.md). A future release chain could follow:

```text
Git tag
  -> Tests
  -> Wheel + sdist
  -> CycloneDX SBOM
  -> Checksums
  -> Vulnerability scan / approval
  -> GitHub Release
  -> Publish to Python Package Index
  -> optional organization-specific MSI / software package
```

## Consolidated security evidence and provenance

See [security audit evidence](security-audit.md) for the deterministic Windows/Linux security test job (including optimized Python), mandatory Bandit static security gate (zero unresolved findings), redacted Gitleaks scan, pinned action references, consolidated same-run evidence bundle and main-branch artifact attestations. Package publishing requires successful evidence and provenance jobs in addition to the existing gates. The report is not an independent audit; optional Chroma and Docker evidence remain separate.

The Python 3.12–3.14 compatibility matrix runs for PRs and main-branch runs, including manual publishing. A deliberate skip on a non-main push or dispatch is recorded as not required for that ref; it is not accepted on PR or main runs.

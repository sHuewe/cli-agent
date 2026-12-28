# CI, package builds, SBOM and publishing

The GitHub Actions pipeline tests `cli-agent`, builds one set of installable Python distributions per run, and produces a CycloneDX SBOM in full audit runs.

## Test matrix

The [Tests workflow](../../.github/workflows/tests.yml) runs on Windows and
Ubuntu with Python 3.11. Sub-PRs targeting branches other than `main`
run the full base suite with the 85% coverage threshold, installed-wheel
trust-boundary contracts, optional ChromaDB and LanceDB contracts, a focused optimized
Python security check, dependency audits, Bandit and Gitleaks on their
existing reference platforms. Pushes to feature and release branches do
not independently rerun these workflows; PR updates cancel superseded PR runs.

PRs targeting `main`, pushes to `main`, release tags (`v*`) and manual
Tests workflow runs additionally execute the complete Python 3.12–3.14
compatibility matrix on both platforms, separate subprocess/branch coverage,
extended normal and optimized adversarial tests, package smoke checks/SBOM and
consolidated security evidence. A sub-PR's green checks are **not** release
evidence. The full gate is required before the release PR is merged and again
for publication, and no skipped full-audit jobs are accepted for publication.
A manual workflow run can obtain full evidence on the current release branch
at any time. Before tests, CI verifies that `uv.lock` is
up to date and synchronizes the locked test environment:

```text
uv sync --frozen --extra dev --extra telemetry
```

The test and compatibility jobs retain the existing 85% line coverage gate.
Separate audit jobs on Linux and Windows use the locked coverage.py version
with [subprocess measurement](../../.coveragerc.audit), branch coverage and
parallel data files. They upload raw coverage data, JSON, XML and a Markdown
security-module report. The aggregate job combines both platforms' data
for the same commit using source path aliases; it reports the union rather
than an average. Reports distinguish pure line and branch coverage.
The coverage threshold and full release gates are unchanged. The audit jobs
include platform-specific source even on the other OS; abruptly killed processes may not flush coverage data, and
custom interpreters without coverage installed may remain unmeasured.
No production environment allowlists are relaxed to collect coverage.

Artifacts are named `audit-coverage-<platform>-<commit-sha>` and
`audit-coverage-combined-<commit-sha>`, retained for 30 days. Preserve
the approved release's reports alongside its other audit evidence.
The metrics measure execution coverage, not security assurance. A separate [sandbox integration workflow](../../.github/workflows/sandbox-integration.yml)
covers container integration.

## Engine-independent contract tests

The [runtime contract suite](../../tests/contracts/README.md) runs the real
agent through public interfaces with deterministic model and external-peer
responses. It is included in the full test matrix and the normal/optimized
adversarial-security jobs. Use it as the compatibility baseline for
agent-engine changes; it adds no production dependencies and does not
replace the existing security, integration or quality evaluation suites.

## Package build

For every Tests workflow run, including sub-PRs, the Linux job
`Build candidate distributions once` runs `uv build --no-sources` once.
It uploads one wheel, one source distribution and `distribution-identity.json`
as an immutable GitHub Actions artifact. The identity records the source
revision, lockfile SHA-256, distribution names and SHA-256 file hashes.
The lockfile is checked out with LF on both platforms to make its byte hash
independent of Git line-ending defaults.

Both Windows and Linux wheel contract jobs download that exact artifact by
ID, verify its identity, install the wheel with locked dependencies (without
an editable project) and exercise the installed package. Successful contracts
record the build artifact ID, distribution identity and hashes of the JUnit
report, installed dependency inventory and interpreter information. These checks are mandatory in both
the compact and full CI tiers.

In full CI runs, the Windows job `Build distributions and SBOM`:

1. Checks `uv.lock` and downloads the same immutable build artifact by ID.
2. Verifies its distribution identity and installs the actual wheel into a locked core environment, without installing the editable project.
3. Performs the existing isolated wheel smoke checks (version, console scripts, bundled resources, Web UI and A2A extras).
4. Generates the CycloneDX SBOM from the locked core environment containing the built wheel.
5. Generates SHA-256 checksums over the distributions, identity file and SBOM, and uploads the final package as a new immutable artifact.

The consolidated evidence job downloads that exact final package by ID and
compares its bytes, checksums and distribution identity against the original
build and both platform contract records. A missing, failed, skipped,
mismatched or incomplete wheel contract blocks the full release gate.
Only the validated final package artifact ID and approved SHA-256 of
the checksum manifest are passed to the provenance and publishing jobs.
Both recheck the complete package bytes against that approved checksum
manifest before attesting or publishing, failing on any mismatches or
unexpected files. Neither job rebuilds or downloads a package by name.

The build backend `hatchling` is pinned to an exact version in `pyproject.toml`. This prevents the build environment from resolving a different compatible version on every run. `uv build --no-sources` prevents local `tool.uv.sources` overrides from silently entering a releasable build.

## Dependency vulnerability assessment

The `dependency-audit` matrix audits the locked dependencies on Windows and
Linux for the release-gated profiles: core, core + web, and core + telemetry.
Release sub-PRs use Python 3.11; full evidence runs (main-targeting PRs,
main/tag pushes and manual runs) require all supported Python minors
(3.11–3.14), including any version-dependent resolutions. Artifacts identify
the platform, Python minor, profile and source commit. A separate [Optional RAG dependency audit](../../.github/workflows/optional-rag-audit.yml)
checks core + `rag` (ChromaDB) and core + `lance` (LanceDB) independently
on Windows and Linux with Python 3.11. Each scan verifies that the expected
backend package is present in its inventory. Each job installs only the selected dependencies
from `uv.lock`, without installing the project or its dev extra.
`pip-audit==2.10.1` runs in a separate uv tool environment against the
profile's site-packages, not its own dependencies. No scanner dependency
or advisory queries are added to the installed agent.

A finding, strict scanner failure or inventory mismatch fails the core
release-gated jobs. The consolidated gate independently compares the exact
normalized package names and installed versions for every required matrix
entry; missing, skipped, duplicate or unmatched packages cannot pass.
No vulnerabilities are ignored automatically. JSON inventory and scanner output, when
available, are uploaded even on failure. Preserve those reports with
the release evidence. Manual package publishing requires all core,
web and telemetry audit jobs to succeed, plus the consolidated evidence and provenance gates; package/SBOM builds remain
available for investigation. The optional RAG workflow runs the
same strict scanner but treats a completed scan with findings as advisory.
The report validator requires the complete package/version inventory, no
skipped packages, and an exit status consistent with the findings. It
fails CI on scanner errors, missing or malformed output, or incomplete
coverage. Findings generate a GitHub warning and job summary, and the
unmodified JSON report is retained. A green optional audit means the scan
completed, **not** that the optional integration is vulnerability-free or
approved. This is a scope distinction, not a CVE waiver.

The `rag` extra remains available but its ChromaDB dependency tree has
unresolved vulnerability findings. The `lance` extra is assessed separately;
neither extra is in the core security baseline. A passing core audit does
not approve installation or use of either. Do not deploy them in restricted
profiles without separate assessment and explicit approval. OKF requires
neither extra. Review the actual installed environment, including combined
extras, before deployment.
Use
[SECURITY.md](../../SECURITY.md) for the disclosure and remediation policy.

This is a time-specific check for known Python package vulnerabilities,
not a complete assessment of source code, container images, OS packages,
other Python versions or third-party services. The scanner version is
pinned; its isolated dependencies and the advisory database can change.
Review additional deployment environments separately.

## SBOM

The SBOM uses a pinned `cyclonedx-bom` version to generate CycloneDX JSON. The generator executes as a separate `uv tool`, not as a `cli-agent` runtime dependency.

It uses the runtime environment created with `uv sync --frozen --no-install-project` and populated with the exact candidate wheel using `uv pip install --no-deps`, describing the actually resolved Python packages for the Windows / Python 3.11 reference environment, not merely version ranges from `pyproject.toml`.

Filename:

```text
dist/cli-agent-python311-windows.cdx.json
```

The platform-specific name is intentional: environment markers can produce different dependency graphs across operating systems and Python versions.

The build also creates:

```text
dist/SHA256SUMS.txt
```

Checksums cover wheel, source distribution, distribution identity and SBOM.

## Artifact location

`actions/upload-artifact` stores files in the corresponding GitHub Actions workflow run:

```text
Actions
  -> workflow run
  -> Artifacts
```

The artifact names include the commit SHA:

```text
cli-agent-distributions-<commit-sha>
wheel-trust-contracts-<platform>-<commit-sha>
cli-agent-package-<commit-sha>
```

The first is the single build, the second is platform-specific contract
evidence, and the third is the full-run release package including SBOM.
Immutable artifact IDs, not names, select the build and approved package
in downstream jobs.

Retention is currently 30 days. An Actions artifact is therefore neither a permanent release nor a Python package repository.

The [v1.0.0 GitHub Release](https://github.com/sHuewe/cli-agent/releases/tag/v1.0.0)
already includes the wheel, source distribution, SBOM and checksums as
permanent release assets. The Tests workflow itself does not automatically
create a GitHub Release. Valid new release tags now trigger PyPI publishing.

## Tag-driven PyPI publishing

The PyPI distribution is `shuewe-cli-agent`; the product name, six console
script names and Python import package `cli_agent` remain unchanged.

Use [scripts/bump_version.py](../../scripts/bump_version.py) to synchronize
`pyproject.toml`, `src/cli_agent/__init__.py` and `uv.lock`. It accepts a
canonical version without the leading `v`, uses uv from the same Python
interpreter, checks the lockfile and validates all three version declarations.
On a failed update it restores the original contents of those files. It does
not commit, tag, push or publish. Install the same uv version as CI into your
development interpreter if necessary (currently `python -m pip install uv==0.12.13`).
On Windows, `py` can be used instead of `python`.

Pre-releases (alpha, beta and release candidates) can be published from any
branch, for example the release branch before merging to main. Choose a new,
unused version; review the diff and commit before creating the tag:

```sh
git switch release/v1.1.0
git pull --ff-only
python scripts/bump_version.py 1.1.0rc4
git diff -- pyproject.toml uv.lock src/cli_agent/__init__.py
git add pyproject.toml uv.lock src/cli_agent/__init__.py
git commit -m "Prepare release 1.1.0rc4"
git push origin release/v1.1.0
python scripts/validate_release_tag.py v1.1.0rc4
git tag -a v1.1.0rc4 -m "Release candidate 1.1.0rc4"
git push origin v1.1.0rc4
```

Only newly created pushed tags matching the following canonical PEP 440
version forms can publish:

| Tag example | Version | Source requirement |
| --- | --- | --- |
| v1.1.0a1 | 1.1.0a1 | Any branch |
| v1.1.0b1 | 1.1.0b1 | Any branch |
| v1.1.0rc1 | 1.1.0rc1 | Any branch |
| v1.1.0 | 1.1.0 | Commit reachable from main |

The Git tag must be exactly `v` followed by the configured version, without
conversion. All releases, including alpha, beta and release candidates, use
the same CI, security and provenance gates. PyPI marks a/b/rc versions as
pre-releases; install an exact candidate version explicitly for testing:

```sh
pipx install "shuewe-cli-agent[web]==1.1.0rc1"
```

For the stable release, first update all three version declarations to
`1.1.0`, merge into main, then create and push `v1.1.0`.

The release-check job verifies the distribution name and exact version
against the project, Python module and lockfile. For stable releases only,
it additionally requires the tagged commit to be reachable from main. A mismatch fails the release;
the workflow does not modify version metadata. Normal pushes, pull requests
and manual workflow dispatches build/test without publishing. Do not move
or reuse release tags. For a failed release, rerun the original workflow
after resolving external configuration issues; code changes require a new
version and a new tag.

Publishing uses the exact same-run tested wheel and accompanying sdist.
It requires both platform wheel contract jobs, the full compatibility
matrix, dependency audits, consolidated identity-checked security evidence
and provenance. The source distribution is hash-bound to the build, not a
claim of separately tested source installations. The PyPI job uses `uv publish --trusted-publishing always`
with fixed production PyPI URLs. The GitHub environment `package-publish`
and job-scoped `id-token: write` authorize short-lived OIDC authentication.
No permanent upload token, username/password or configurable upload URL
is required. The index check supports retrying already uploaded matching
artifacts; mismatching immutable files are not overwritten.

### One-time external setup

In the PyPI account, create a pending Trusted Publisher (or add a Trusted
Publisher to the existing project) using:

| PyPI field | Value |
| --- | --- |
| Project name | shuewe-cli-agent |
| Owner | sHuewe |
| Repository | cli-agent |
| Workflow | tests.yml |
| Environment | package-publish |

The pending publisher creates the PyPI project on the first successful upload;
it is not a reservation. Protect the GitHub environment with deployment tag
rules permitting only `v*` tags and, where available, required reviewers.
Protect main and restrict creation, updates and deletion of release tags
to authorized maintainers using repository rulesets. These settings are
repository/account operations, not automatically configured by the YAML.
The stable-tag ancestry check is defense in depth, not a substitute for protected
refs: a maliciously altered workflow could omit its own checks.

See [PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/) and
[uv publishing](https://docs.astral.sh/uv/guides/package/).

## Release baseline and outstanding controls

The Tests workflow reproducibly builds candidates from a specific commit,
and provides a validated, tag-driven PyPI Trusted Publishing job. Permanent
GitHub Release assets exist, but automatic GitHub Release creation and asset
attachment are not implemented by this workflow. Main-branch and validated
release-tag build provenance attestations are generated for the package
artifacts; these are not detached package signatures.
Automated Python dependency vulnerability scans are included as described above.
Do not equate checksums with authenticity or lockfile consistency with a
vulnerability assessment.

The package job's SBOM covers its Windows/Python 3.11 core reference
environment; optional Web UI, RAG and telemetry dependencies and external
MCP servers or sandbox images need inventory for the actual deployment.
The isolated wheel installation check is not a second locked deployment
environment.

The overall deployment strategy is documented in [deployment.md](../security/deployment.md). The current release chain (with optional downstream stages) is:

```text
Git tag
  -> Single wheel + sdist build
  -> Windows/Linux installed-wheel contracts + full tests
  -> Verify same distributions, CycloneDX SBOM and checksums
  -> Dependency scans + consolidated identity-checked security evidence
  -> Attest approved immutable package
  -> Publish exact wheel + sdist to Python Package Index
  -> optional GitHub Release / permanent evidence assets
  -> optional organization-specific MSI / software package
```

## Consolidated security evidence and provenance

See [security audit evidence](../security/security-audit.md) for the deterministic Windows/Linux security test job (including optimized Python), mandatory Bandit static security gate (zero unresolved findings), redacted Gitleaks scan, pinned action references, consolidated same-run evidence bundle and main-branch artifact attestations. Package publishing requires successful evidence and provenance jobs in addition to the existing gates. The report is not an independent audit; optional RAG and Docker evidence remain separate.

The Python 3.12–3.14 compatibility matrix runs for PRs targeting main, main pushes, release-tag runs and manual full audit runs. Sub-PRs use the compact tier, which still requires both installed-wheel contract jobs. Skipped jobs never count as complete full release evidence.

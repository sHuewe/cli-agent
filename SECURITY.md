# Security policy

## Supported versions

Security fixes are developed for the current stable release and the
active development branch. Older releases are not guaranteed backports;
users should migrate to the latest supported stable release. Review
[GitHub releases](https://github.com/sHuewe/cli-agent/releases) for the
current stable version and relevant security notes.

## Reporting a vulnerability

Do not report suspected exploitable vulnerabilities in public issues or
pull requests. Use the repository's
[Security advisories page](https://github.com/sHuewe/cli-agent/security/advisories)
and its private reporting option, if enabled. If private reporting is
unavailable, contact the repository maintainer through a private channel
and request a secure reporting method before sending sensitive details.
Do not include real credentials, confidential documents, or personal
data in a report. A minimal synthetic reproduction is preferred.

Useful details include the affected version, platform, configuration,
trust boundary, expected and actual behavior, potential impact, and
reproduction steps. Identify whether the issue is in cli-agent itself,
a dependency, an external MCP server, an installed Skill or another
deployment component.

## Triage and remediation

The maintainer assesses severity, reachability, affected releases and
mitigations; reproduces the issue where practical; and prepares a fix
and regression test. Dependency findings are assessed against the
affected locked profile and deployment. Findings must not be silently
ignored. Release decisions require review of known findings and any
residual risks. Coordinate disclosure with reporters and affected
upstream projects when appropriate, and publish security-relevant
release notes or advisories after mitigation is available.

Response and fix times depend on severity, available information and
maintainer capacity; this open-source project does not promise a
contractual SLA. Downstream organizations remain responsible for
deployment-specific acceptance, monitoring and incident response.

## Security scope and evidence

The core security baseline excludes the optional `rag` (ChromaDB) and
`lance` (LanceDB) integrations. The separate optional dependency audit scans
each extra independently and reports unresolved
findings without suppression as warnings and retained JSON evidence. A
successful optional check indicates a complete scan, not absence of
vulnerabilities; scan errors still fail CI. Those findings do not block publishing the
core package, but neither a core release nor a passing core audit approves
use of the affected extra. Deployment owners must verify its absence from
restricted profiles or separately assess and explicitly approve it.

See [security architecture](docs/security/security.md),
[data flows](docs/architecture/data-flow.md),
[control evidence map](docs/security/security-controls.md) and
[CI dependency assessment](docs/architecture/ci-release.md#dependency-vulnerability-assessment).
These mechanisms and reports are not a certification or guarantee that
the software has no vulnerabilities.

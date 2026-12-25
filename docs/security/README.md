# Security and deployment

[Documentation](../README.md) · [Project home](../../README.md)

Start with the trust model and deployment checklist. Review findings, residual risks and optional dependency exceptions before approving a deployment.

- [Security model](security.md)
- [Security controls and evidence](security-controls.md)
- [Deployment](deployment.md)
- [Company deployment checklist](company-deployment-checklist.md)
- [Admin policy reference](../configuration/admin.md)
- [Sandbox](sandbox.md)
- [Security audit](security-audit.md)
- [Telemetry](telemetry.md)
- [Debug trace](debug-trace.md)
- [Output labeling](output-labels.md)
- [v1.2.0 review](v1.2.0-security-review.md)
- [Historical review records](security-report-ki/README.md)
- [Review follow-up](security-review-followup.md)
- [Consolidated v1.2.0 findings](v1.2.0-security-findings.md)
- [German security model (historical)](security.de.md)
- [German review follow-up (historical)](security-review-followup.de.md)
- [Intended use and scope (German)](einsatzprofil-und-abgrenzung.md)

## AI output labeling

Optional `[output].ai_label`, CLI `--ai-label`, and Flow step `ai_label` mark explicit model output files with model/provider provenance. `sidecar` preserves output bytes; `inline` additionally marks human-readable MD/TXT. See [AI output labeling](output-labels.md) for admin minimums and limits.

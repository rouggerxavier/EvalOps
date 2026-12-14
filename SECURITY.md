# Security policy

## Report a vulnerability privately

Use GitHub's [private vulnerability reporting form](https://github.com/rouggerxavier/EvalOps/security/advisories/new).
Include the affected version or commit, component, impact, and a minimal
description or reproducible example using synthetic data. Share sensitive
details through the private report and keep credentials, user records, and
production trace payloads out of the submission.

The maintainer will use the advisory thread for triage and coordinated
disclosure. Use ordinary GitHub issues for bugs without security impact.

## Supported versions

Security fixes target the default branch and, after the first versioned
release, the latest published release line when a backport is feasible.

## Scope and deployment

Reports about the API, dashboard, Python SDK, CLI, and the published
installation instructions are in scope. Test only deployments and data you
control. Treat traces and uploaded evidence as potentially sensitive.
Restrict API keys to the scopes and environments you need, rotate exposed keys,
and configure backups and retention before storing production data.
See the [installation guide](docs/quickstart.md#self-hosting-beyond-local-development).

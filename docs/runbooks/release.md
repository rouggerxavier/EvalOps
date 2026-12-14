# Release checklist

## Scope

- First public version: `v0.1.0`. The API, dashboard, and SDK already use version `0.1.0`.
- Candidate: a reviewed, merged commit on the default branch, with the [changelog](../../CHANGELOG.md) updated.
- Release owner: the project maintainer.

## Required checks

- [ ] CI passes on the exact release commit, including PostgreSQL migrations, browser smoke tests, and the SDK matrix.
- [ ] Start a clean Compose stack from the candidate. Create a workspace, send the [sample trace](../demo/README.md), and compare offline predictions.
- [ ] Verify the Apache-2.0 license, bundled third-party notice, and [private security reporting](../../SECURITY.md).
- [ ] Run the [SDK packaging workflow](../../.github/workflows/sdk-package.yml) on the candidate. Validate the wheel and source archive, then record SHA-256 digests.
- [ ] Review database backup and restore procedures before upgrading an existing installation.
- [ ] Confirm the maintainer has approved publication. Check the intended release commit against the draft before proceeding.

## Python distribution

The distribution prepared here is `evalops-python`, with the existing
`evalops` import and CLI names. The [PyPI project named evalops](https://pypi.org/project/evalops/)
belongs to a different project. An isolated environment keeps their imports
and command names from colliding.

Package CI produces a wheel and source archive. It grants read-only
repository access and has no registry publishing step. For a future upload,
check the distribution name again, configure [Trusted Publishing](https://docs.pypi.org/trusted-publishers/)
for the repository and an approved release environment, and test the workflow
on TestPyPI. Use separate publishers and protected environments for TestPyPI
and PyPI. Publish to PyPI only after approval of the final tag and artifact
digests. The same package version cannot be reuploaded to PyPI, so reserve
the production upload for validated artifacts.

## Go/no-go

Use **no-go** if a required check fails, a blocking security issue remains,
or publication approval is pending. Record the release commit, Actions run
links, package hashes, approver, and any accepted risks with the draft.

## Rollback

Before publication, update the draft and rebuild the candidate from its
corrected commit. For a code regression after release, redeploy the last good
commit or images and publish a patch release. See the
[migration runbook](../ops/database-migrations.md) before restoring or changing
a database schema. Preserve the current database for diagnosis and restore a
verified backup only when required. If a published Python artifact is broken,
yank the affected release and publish a new patch version.

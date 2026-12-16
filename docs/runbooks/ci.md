# Continuous integration

The [CI workflow](../../.github/workflows/ci.yml) runs on GitHub-hosted Linux
for pull requests, pushes to the default branch, and manual runs. The jobs use
read-only repository access and GitHub Actions pinned to full commit SHAs.

- `test-api` runs the FastAPI suite in parallel (`pytest -n auto`) with the
  Python 3.12 constraints file. Tests must not share files or ports, because
  each worker is a separate process.
- `migrate-postgres` migrates a clean PostgreSQL 16 instance and exercises
  database, Redis, and concurrency contracts. It also runs the
  [fixture runner](fixture-runner.md) with a fake model and fake tools in a
  container without network.
- `test-sdk` runs the Python SDK matrix from 3.9 through 3.12. The development
  extra uses pytest 8 on Python 3.9. Use an isolated test environment and an
  explicit `--basetemp` for that legacy interpreter.
- `build-web` installs from the npm lockfile, tests, and builds on Node.js 22.
- `docker-quickstart` builds the local stack, then runs the browser suites that
  need only that stack: signup, trace ingestion, offline evaluation, execution
  imports, budgets, runner policy, investigations, quality gates, and account.
  Suites that need a fake API, a fake mailbox, or a user set through `E2E_*`
  variables still run locally.

Review the workflow diff before authorizing runs from external contributors.
Keep deployment and registry credentials in separately protected jobs
associated with approved release refs. The contributors' CI workflow needs
no model-provider keys.

See the [historical macOS runner runbook](ci-runner-self-hosted.md) for the old
configuration. If hosted jobs fail to start, check the repository Actions
settings and billing. Keep external pull requests on GitHub-hosted runners.

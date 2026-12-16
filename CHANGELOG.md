# Changelog

## [Unreleased]

### Added

- `evalops runner-fixture` runs one leased execution with a fake two-turn model
  and fake tools in a container without network. See the
  [fixture runner runbook](docs/runbooks/fixture-runner.md).
- The executions screens show the budget hold, known or unknown spend, runner
  lease, attempt, and why an outcome is uncertain. Spend declared by a fixture
  is labelled `(simulado)`.
- Opt-in trace retention per project. Owners set the period in Settings or
  through `/v1/projects/{id}/trace-retention`, after a preview of the impact.
  The daily maintenance cleanup then permanently deletes older traces. It is off
  by default. See the [retention runbook](docs/ops/retencao-traces.md).

### Changed

- `dispatch` and `dispatch_available` now report whether the project policy and
  the organization budget are enabled, instead of always `false`. The API still
  runs no code, and `managed_sandbox` stays `false`.
- The monthly judge budget uses UTC month bounds on every database and keeps
  counting the known cost of evaluations deleted by trace retention.
- `python -m app.maintenance.cleanup` has the `trace-retention` target, and
  reports `skipped_busy`, `skipped_pending`, and `skipped_referenced`.
- The worker writes the same structured JSON logs as the API. They now include
  the daily cleanup counts.

### Fixed

- Task, runner, and execution endpoints now commit before they respond. Seven of
  them, including credential revocation, budget updates, cancellation, and
  runner completion, could report success and then fail to save the change.
- The dataset list returns the task type of classification datasets, so their
  snapshots can be reused. Conversation experiments reject regression and
  classification datasets with `409 experiment_requires_text_dataset`.

### Upgrade notes

- Migration `0024_trace_retention` adds two columns and four indexes built
  concurrently. Upgrade every API and worker instance before enabling retention.

## 0.1.0

Initial versioned release of EvalOps Studio.

### Included

- Self-hosted FastAPI service, Next.js dashboard, PostgreSQL, Redis, and worker.
- Trace and span ingestion with scoped keys, search, detail, feedback, and exports.
- Rubric-based evaluations, project quality gates, and sampling.
- Versioned prompts, datasets, and offline regression and classification
  evaluation against imported predictions.
- Human review and case curation, external execution evidence imports, and
  runner policy and budget controls.
- Python SDK and CLI for tracing, production trace evidence, and evaluation workflows.
- Docker quickstart, browser smoke tests, and contributor and security guides.

### Compatibility and limitations

- The API uses Python 3.12. The dashboard uses Node.js 22. The SDK supports
  Python 3.9 and later, with CI coverage through 3.12.
- Back up an existing database and follow the [migration runbook](docs/ops/database-migrations.md)
  before upgrading. A fresh Docker installation applies migrations on startup.
- Offline evaluation consumes imported predictions. Template experiments
  synthesize responses, and trace replay reissues a single model call.
- The dashboard is primarily in Brazilian Portuguese.

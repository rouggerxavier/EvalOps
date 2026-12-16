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
- Owners can close an uncertain execution by declaring its real cost and a
  reason, on the execution page or through
  `POST /v1/executions/{id}/reconciliation`. It settles the budget hold once, in
  its original period, and frees the slot. The execution, its attempt, and late
  reports do not change. See [runner leases](docs/ops/runner-leases.md).
- Owners can permanently delete a project or an organization in Settings or
  through `/v1/projects/{id}/deletion` and `/v1/organizations/{id}/deletion`,
  after a preview and typing the slug. It closes at once, and the worker deletes
  the content in resumable batches. The financial record and the rows the
  database protects stay. There is no undo. See the
  [deletion runbook](docs/ops/exclusao-projeto-org.md).
- A signed-in user with no open project can create one at `/app`.

### Changed

- `dispatch` and `dispatch_available` now report whether the project policy and
  the organization budget are enabled, instead of always `false`. The API still
  runs no code, and `managed_sandbox` stays `false`.
- Lowering a cost, monthly budget, or parallelism limit no longer interrupts an
  execution that is already running; it only blocks new ones. Lowering wall time,
  tool call, or token limits still interrupts it, and so does disabling the
  policy, the budget, or the runner, or revoking its credential.
- The monthly judge budget uses UTC month bounds on every database and keeps
  counting the known cost of evaluations and experiments that were deleted.
- Archived projects refuse writes that were already authorized, replays, and
  their runners. Reading their traces with a personal session returns 404.
- Audit entries about evaluations, flags, reruns, sampling retries, feedback and
  new prompt or rubric versions carry the `project_id`. A bulk flag writes one entry per project.
- The project and organization deletion previews return
  `execution_available: true`, `pending` and `kept_counts`, and no longer report
  `execution_contract_not_approved` or
  `organization_finance_audit_policy_unresolved`.
- `python -m app.maintenance.cleanup` has the `trace-retention` and `deletions` targets, and
  reports `skipped_busy`, `skipped_pending`, and `skipped_referenced`.
- The worker writes the same structured JSON logs as the API. They now include
  the daily cleanup counts.

### Fixed

- Trace ingestion says which field is too long, such as `trace name is longer
  than 255 characters`. PostgreSQL refused these traces with only
  `ingest_failed`. SQLite kept them, and now refuses them too.
- On the other endpoints, text longer than its column returns
  `422 text_too_long` on PostgreSQL instead of `500`.
- Two requests that create the same name at the same moment no longer end in a
  `500`. The second gets `409 resource_conflict`.
- A link can no longer put its own text in an error notice of the dashboard, or
  on the sign-in and sign-up pages. These two pages now explain errors in
  Portuguese, keep what was typed, and leave the email out of the address.
- An evaluation with a failing judge was lost on PostgreSQL when the rubric name
  was longer than about 230 characters, after the judge was paid.
- On PostgreSQL, ingestion rejected every trace whose spans had events, and
  every trace that listed a child span before its parent. The response was
  `202` with the trace under `errors`, so check for traces that never arrived.
- A trace whose text was cut in the middle of an emoji was accepted, but its
  page and the project export then failed. Half an emoji is now stored and shown
  as the replacement character U+FFFD, on every endpoint, and traces stored
  before this version open again. A judge answer with such text is kept too.
- On PostgreSQL, one tag with a NUL character or half an emoji made every tag
  search in the project fail.
- Plain text with a NUL character returns `422 invalid_text` on PostgreSQL
  instead of `500`. In ingestion, a trace with NUL in its name or metadata is
  still listed under `errors`.
- Investigation, case, import, comparison, runner, prompt, rubric, and password
  recovery forms keep the typed text and the selections when saving fails.
  Before, they went back to their initial values.
- Task, runner, and execution endpoints now commit before they respond. Seven of
  them, including credential revocation, budget updates, cancellation, and
  runner completion, could report success and then fail to save the change.
- The dataset list returns the task type of classification datasets, so their
  snapshots can be reused. Conversation experiments reject regression and
  classification datasets with `409 experiment_requires_text_dataset`.
- Creating an API key in the dashboard failed to open the page that shows its
  secret, so the key could not be used. The secret now appears next to the form,
  once. If you have a key with a lost secret, revoke it and create another.
- Revoking or deleting an API key no longer takes a new secret off the screen
  before it is copied.
- Dataset, experiment, API key, export, project, and trace feedback forms also
  keep the typed text when saving fails.
- An offline import that stopped halfway can be corrected and sent again without
  reloading the page. A repeated dataset name returns `409 dataset_slug_taken`
  for every dataset type.

### Upgrade notes

- Migration `0024_trace_retention` adds two columns and four indexes built
  concurrently. Upgrade every API and worker instance before enabling retention.
- Migration `0025_execution_reconciliations` adds one table. Its downgrade is
  refused while the table has records.
- Migration `0026_project_org_deletion` adds `organizations.archived_at`, the
  `deletion_jobs` table and three indexes built concurrently, and writes the
  `project_id` in older audit entries about traces. Upgrade every API and
  worker instance before accepting the first deletion.
- A relative `EVALOPS_EXPORTS_DIR` is now stored as an absolute path.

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

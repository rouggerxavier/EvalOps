# Changelog

## [Unreleased]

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

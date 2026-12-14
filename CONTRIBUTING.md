# Contributing to EvalOps

Contributions are welcome for documentation, reproducible bug reports, examples,
tests, and code. Follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Get started

1. Fork the repository and create a branch for a single change.
2. Run the [quickstart](docs/quickstart.md). Use the [demo](docs/demo/README.md)
   and synthetic inputs to verify your setup.
3. For a first contribution, look for [good first issues](https://github.com/rouggerxavier/EvalOps/labels/good%20first%20issue)
   or open a [documentation issue](https://github.com/rouggerxavier/EvalOps/issues/new/choose).
   Discuss changes to public APIs, migrations, or project scope in an issue
   before starting substantial work.

## Verify your change

Run the commands below from the repository root. The API and SDK use separate
virtual environments. Add a focused regression test when a bug lacks coverage.

| Area | Commands |
| --- | --- |
| API | `cd apps/api && python3.12 -m venv .venv && .venv/bin/python -m pip install -c requirements.lock -e '.[dev]' && .venv/bin/python -m pytest -q` |
| Dashboard | `cd apps/web && npm ci && npm run test && npm run build` |
| SDK | `cd packages/sdk-python && python3.12 -m venv .venv && .venv/bin/python -m pip install -e '.[dev]' && .venv/bin/python -m pytest -q` |

For end-to-end testing, start the Compose stack and install Chromium with
`npx playwright install chromium` from `apps/web`. Run:

```bash
E2E_BASE_URL=http://127.0.0.1:3000 E2E_API_BASE_URL=http://127.0.0.1:8001/v1 \
  npm run test:e2e -- quickstart.spec.ts offline-regression.spec.ts --workers=1
```

See [CI](docs/runbooks/ci.md) for the PostgreSQL, Redis, and Python-version jobs.
Update user-facing docs, types, examples, and the changelog when behavior changes.

## Open a pull request

Describe the user-visible problem, how you verified the fix, and any migration
or compatibility implications. Attach screenshots for UI changes using
synthetic data. Remove tokens, customer data, and private URLs from logs and
screenshots. Report vulnerabilities through the [Security Policy](SECURITY.md).

By submitting a contribution, you agree to license material you have the
right to contribute under the applicable repository license. Identify
third-party material and preserve its required attribution and license.

# EvalOps Studio

[![CI](https://github.com/rouggerxavier/EvalOps/actions/workflows/ci.yml/badge.svg)](https://github.com/rouggerxavier/EvalOps/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![PyPI version](https://img.shields.io/pypi/v/evalops-python)](https://pypi.org/project/evalops-python/)
[![Python versions](https://img.shields.io/pypi/pyversions/evalops-python)](https://pypi.org/project/evalops-python/)

EvalOps Studio is a self-hosted evaluation and tracing platform for teams building AI applications and agents. Use it to inspect a production trace, turn failures into test cases, and compare new predictions before shipping a change.

- **Observe** — instrument Python applications, inspect traces and spans, and track quality, latency, and cost where recorded.
- **Evaluate** — score traces with deterministic rubric checks or configured LLM judges, collect human feedback, and track project quality gates.
- **Test changes** — import predictions against a versioned dataset snapshot, evaluate regression or classification metrics, and compare runs from the same snapshot.
- **Automate** — use the versioned API, Python SDK, or CLI to retrieve evidence and integrate with your own evaluation workflows.

![EvalOps Studio trace detail showing a local support workflow and its spans](docs/demo/trace-detail.png)

## Quickstart

Install Docker and Docker Compose v2. From a terminal:

```bash
git clone https://github.com/rouggerxavier/EvalOps.git
cd EvalOps
docker compose up --build --wait
```

Open [the local sign-up page](http://localhost:3000/register) and create a workspace. OpenAPI documentation is available at [localhost:8001/docs](http://localhost:8001/docs).

Follow the [sample trace](docs/demo/README.md#send-a-sample-trace) to see data in the dashboard or run the [offline comparison](docs/demo/README.md#compare-two-prediction-sets) with the included JSON files. Both examples work without a model-provider API key. The current dashboard is primarily in Brazilian Portuguese.

## Python SDK and CLI

Install the SDK in a Python 3.9+ virtual environment:

```bash
python -m pip install evalops-python
evalops --help
```

For this release, pin `evalops-python==0.1.0`. Start the EvalOps server using
the [quickstart](#quickstart) before sending traces. The
[SDK guide](packages/sdk-python/README.md) includes usage examples.

## Scope

EvalOps imports offline predictions produced elsewhere. Template experiments synthesize responses, and trace replay repeats a single recorded model call. Full agent replay is outside the current scope. Treat the current API and SDK as early-stage interfaces.

## Documentation

- [Installation, local development, and troubleshooting](docs/quickstart.md)
- [Demo walkthrough and screenshots](docs/demo/README.md)
- [Python SDK and CLI](packages/sdk-python/README.md)
- [Architecture, operations, and reference](docs/README.md)
- [Changelog](CHANGELOG.md)

The repository contains the FastAPI backend in `apps/api`, the Next.js dashboard in `apps/web`, and the Python SDK and CLI in `packages/sdk-python`.

## Community

See [Contributing](CONTRIBUTING.md) for setup and pull requests, the [Code of Conduct](CODE_OF_CONDUCT.md) for community expectations, and the [Security Policy](SECURITY.md) for private vulnerability reports.

EvalOps is licensed under [Apache-2.0](LICENSE). Bundled third-party materials are identified in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

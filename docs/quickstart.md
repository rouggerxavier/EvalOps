# Install and run EvalOps

## Docker Compose

Use Docker with the Compose v2 plugin. From the repository root:

```bash
docker compose up --build --wait
docker compose ps
curl --fail http://127.0.0.1:8001/health/readiness
```

The stack starts PostgreSQL 16, Redis, the API, an ARQ worker, and the dashboard.
The API applies database migrations at startup on the default configuration. The API and web images are built
from the checkout. The worker reports its Redis heartbeat and restarts after
an unexpected exit. Run the same `up --build` command after changing source
files. The dashboard reaches the API over the private Compose network.

1. Open [Create a workspace](http://localhost:3000/register).
2. Fill in a name, email, password, and optional workspace name. The local
   stack creates a default project. No email delivery is needed to sign up.
3. Follow the [demo](demo/README.md) to see a trace and compare imported predictions.

The API is at [localhost:8001/v1](http://localhost:8001/v1) and the OpenAPI
reference is at [localhost:8001/docs](http://localhost:8001/docs). To resolve a
port conflict, set `EVALOPS_LOCAL_WEB_PORT`, `EVALOPS_LOCAL_API_PORT`, or
`EVALOPS_LOCAL_REDIS_PORT` before running Compose. Host services bind to the
loopback interface. Use the configured host ports in the browser and SDK.

### Troubleshooting

| Symptom | Check |
| --- | --- |
| Startup fails or a service is unhealthy | Run `docker compose ps -a` and `docker compose logs --tail=100 api web postgres redis worker`. |
| Dashboard cannot reach the API | Check `/health/readiness` on the published API port. Point the SDK at the published API and leave the Compose dashboard pointing at `http://api:8000/v1`. |
| The trace list is empty | Select the `dev` environment and confirm the key belongs to the current project with the ingest scope. |
| You are signed out after restarting the API | The local API generates a signing secret unless you set `JWT_SECRET`. Sign in again, or set a unique stable secret for this local stack. |
| Existing database refuses to migrate | Back up the database and see the [migration runbook](ops/database-migrations.md). |

Use `docker compose down` to stop the stack and keep PostgreSQL data.
For a disposable stack, `docker compose down --volumes` also deletes its
database volume. Exports stay in `apps/api/storage/exports`.

If an older local Compose stack created the schema without Alembic, back it
up before starting the new default configuration. Set
`EVALOPS_LOCAL_USE_ALEMBIC=0` to keep the legacy local startup mode for a
database already compatible with the current API. Before switching to
Alembic, verify the existing revision using the
[migration runbook](ops/database-migrations.md).

## Develop without containers

Use Python 3.12 and Node.js 22. Starting the API from a fresh checkout with
`DATABASE_URL` unset uses SQLite. This path is useful for API and web
development. Use Compose or equivalent PostgreSQL and Redis services for
worker jobs and database integration testing.

In one terminal:

```bash
cd apps/api
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -c requirements.lock -e '.[dev]'
APP_ENV=local EVALOPS_USE_ALEMBIC=1 python -m uvicorn app.main:app --reload --port 8000
```

In another terminal:

```bash
cd apps/web
npm ci
EVALOPS_API_BASE_URL=http://127.0.0.1:8000/v1 npm run dev
```

Open [Create a workspace](http://localhost:3000/register). Use
`http://127.0.0.1:8000/v1` for the SDK in this setup. Legacy SQLite databases
created without Alembic need the [baseline procedure](ops/database-migrations.md).

## Self-hosting beyond local development

Use [the production Compose reference](../docker-compose.prod.yml) for the API,
worker, PostgreSQL, and Redis. Deploy the Next.js application separately. Set
a strong unique `JWT_SECRET`, a strong URL-safe `POSTGRES_PASSWORD`, and the
dashboard server's `EVALOPS_API_BASE_URL`. Set the fixed public web origin and
SMTP only if you use account recovery or invitations. Review network exposure,
HTTPS, backups, access controls, and retention before allowing real traffic.
See the [database migration runbook](ops/database-migrations.md) and
[security policy](../SECURITY.md).

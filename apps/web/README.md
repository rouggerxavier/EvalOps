# EvalOps Web Dashboard

Next.js 16 dashboard for EvalOps Studio.

## Run locally

Start the API using the [installation guide](../../docs/quickstart.md). With
Node.js 22, run the dashboard from the repository root:

```bash
cd apps/web
npm ci
EVALOPS_API_BASE_URL=http://127.0.0.1:8000/v1 npm run dev
```

Open `http://localhost:3000/register` to create a local workspace. The dashboard
uses a session cookie after sign-up or login. Set `EVALOPS_API_BASE_URL`
to the server's API endpoint in production. The optional dashboard bearer
token fallback is limited to development with `EVALOPS_DEV_MODE=1`.

The public site has no backend, so `vercel.json` builds it with
`NEXT_PUBLIC_EVALOPS_SIGNUP=off`: sign-up links lead to the Docker quickstart.
Remove that setting when you deploy to Vercel with your own API.

## Main routes

- `/` - project entry
- `/o/[org]/p/[project]` - overview + Quality Gate
- `/o/[org]/p/[project]/traces`
- `/o/[org]/p/[project]/traces/[trace]`
- `/o/[org]/p/[project]/evaluations`
- `/o/[org]/p/[project]/rubrics`
- `/o/[org]/p/[project]/prompts`
- `/o/[org]/p/[project]/datasets`
- `/o/[org]/p/[project]/experiments`
- `/o/[org]/p/[project]/settings#quality-gate` - project quality thresholds
- `/o/[org]/p/[project]/keys`
- `/o/[org]/p/[project]/exports`
- `/docs`
- `/changelog`

## Build

```bash
npm run build
```

## Quality Gate

See [architecture, API and demonstration](../../docs/ops/quality-gate.md). Unit tests
exercise production TS/TSX through TypeScript transpilation, including rendering
and server action behavior. `e2e/quality-gate.spec.ts` covers live review/pass/fail.

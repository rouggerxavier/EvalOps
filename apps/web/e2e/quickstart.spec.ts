import { expect, test } from "@playwright/test";

const api = process.env.E2E_API_BASE_URL ?? "http://127.0.0.1:8001/v1";

test.use({ navigationTimeout: 45_000, actionTimeout: 15_000 });

test("a new workspace can ingest and open a trace on the Docker stack", async ({ page, request }) => {
  test.setTimeout(120_000);
  const stamp = Date.now();
  const email = `quickstart-${stamp}@example.test`;
  const password = "Quickstart-local-only-123!";

  await page.goto("/register");
  await page.getByLabel("Nome completo").fill("Quickstart Test");
  await page.getByLabel("Email de trabalho").fill(email);
  await page.getByLabel("Senha", { exact: true }).fill(password);
  await page.getByLabel("Nome do workspace (opcional)").fill(`Quickstart ${stamp}`);
  await page.getByRole("button", { name: "Criar workspace" }).click();
  await expect(page).toHaveURL(/\/o\/[^/]+\/p\/[^/]+$/, { timeout: 30_000 });
  const projectPath = new URL(page.url()).pathname;
  const [, , orgSlug, , projectSlug] = projectPath.split("/");

  const login = await request.post(`${api}/auth/login`, { data: { email, password } });
  expect(login.ok()).toBeTruthy();
  const { token } = await login.json();
  const headers = { Authorization: `Bearer ${token}` };
  const resolved = await request.get(`${api}/resolve`, {
    headers,
    params: { org_slug: orgSlug, project_slug: projectSlug },
  });
  expect(resolved.ok()).toBeTruthy();
  const { project_id: projectId } = await resolved.json();
  const keyResponse = await request.post(`${api}/projects/${projectId}/api-keys`, {
    headers,
    data: { name: "quickstart", environment: "dev", scopes: ["ingest"] },
  });
  expect(keyResponse.ok()).toBeTruthy();
  const { key } = await keyResponse.json();

  const now = Date.now();
  const ingest = await request.post(`${api}/traces`, {
    headers: { "X-EvalOps-Key": key },
    data: {
      traces: [{
        client_trace_id: `quickstart-${stamp}`,
        name: "support.lookup",
        service: "quickstart",
        environment: "dev",
        started_at: new Date(now).toISOString(),
        ended_at: new Date(now + 10).toISOString(),
        status: "ok",
        spans: [],
      }],
    },
  });
  expect(ingest.status()).toBe(202);
  const result = await ingest.json();
  expect(result.errors ?? []).toEqual([]);
  expect(result.results).toHaveLength(1);
  const traceId = result.results[0].trace_id;

  const browserErrors: string[] = [];
  page.on("pageerror", error => browserErrors.push(error.message));
  await page.addInitScript(() => {
    const now = Date.now.bind(Date);
    Date.now = () => now() + 60_000;
  });
  await page.goto(`${projectPath}/traces?environment=dev`);
  await page.getByRole("link", { name: "support.lookup", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/traces/${traceId}(?:\\?|$)`));
  await expect(page.getByRole("heading", { name: /^support\.lookup\b/, level: 1 })).toBeVisible();
  expect(browserErrors).toEqual([]);
});

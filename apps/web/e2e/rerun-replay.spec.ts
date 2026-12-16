/**
 * Rerun from the trace page through Redis and the arq worker. Needs the full stack: `docker compose up`.
 */
import { test, expect, type APIRequestContext, type BrowserContext, type Page } from "@playwright/test";
import { hydrated } from "./form";

const API = process.env.E2E_API_BASE_URL ?? "http://127.0.0.1:8001/v1";

test.use({ navigationTimeout: 45_000, actionTimeout: 15_000 });

async function openTrace(page: Page, context: BrowserContext, request: APIRequestContext, baseURL: string | undefined, llm: { provider: string; model: string }) {
  const stamp = Date.now();
  const registered = await request.post(`${API}/auth/register`, { data: {
    email: `rerun-${stamp}@example.test`, name: "Rerun Test", password: "Offline-test-123!",
    org_name: `Rerun ${stamp}`, project_name: "Replay",
  } });
  expect(registered.ok()).toBeTruthy();
  const { token, workspace } = await registered.json();
  const created = await request.post(`${API}/projects/${workspace.project_id}/api-keys`, {
    headers: { Authorization: `Bearer ${token}` }, data: { name: "e2e-rerun", environment: "dev", scopes: ["ingest", "read"] },
  });
  expect(created.ok()).toBeTruthy();
  const now = new Date().toISOString();
  const ingested = await request.post(`${API}/traces`, { headers: { "X-EvalOps-Key": (await created.json()).key }, data: { traces: [{
    client_trace_id: `rerun-${stamp}`, name: "rag.answer.compose", environment: "dev", started_at: now, ended_at: now, status: "ok",
    spans: [{ client_span_id: "llm", type: "llm_call", name: "llm.generate", started_at: now, ended_at: now, status: "ok", ...llm,
      messages_in: [{ role: "user", content: "ping" }], messages_out: [{ role: "assistant", content: "pong" }] }],
  }] } });
  expect(ingested.status()).toBe(202);
  await context.addCookies([{ name: "evalops_session", value: token, url: baseURL!, httpOnly: true, sameSite: "Lax" }]);
  await page.goto(`/o/${workspace.org_slug}/p/${workspace.project_slug}/traces/${(await ingested.json()).results[0].trace_id}`);
}

async function rerun(page: Page) {
  const open = page.getByRole("button", { name: "Repetir chamada LLM" });
  await hydrated(open);
  await open.click();
  await page.getByRole("dialog").getByRole("button", { name: "Repetir chamada LLM" }).click();
  const queued = page.locator(".attention", { hasText: "Reexecução enfileirada" });
  await expect(queued).toBeVisible({ timeout: 30_000 });
  await queued.getByRole("link").click();
  await expect(page.getByText("Replay de")).toBeVisible({ timeout: 30_000 });
}

async function expectReplay(page: Page, status: "completed" | "failed") {
  await expect(async () => {
    await page.reload();
    await expect(page.getByText(`replay · ${status}`, { exact: true })).toBeVisible({ timeout: 1_000 });
  }).toPass({ timeout: 60_000 });
}

test("the worker picks up a rerun and the page says why it failed", async ({ page, context, request, baseURL }) => {
  test.setTimeout(120_000);
  // An unknown provider is refused before any request, so this never spends money, even with real keys configured.
  await openTrace(page, context, request, baseURL, { provider: "e2e-fixture", model: "none" });
  await rerun(page);
  await expectReplay(page, "failed");
  await expect(page.getByText("Falha no worker: unsupported_judge_provider:e2e-fixture", { exact: true })).toBeVisible();
});

test("a rerun with a real provider completes", async ({ page, context, request, baseURL }) => {
  test.skip(process.env.E2E_REPLAY_PROVIDER !== "1", "Calls OpenAI and costs money: needs OPENAI_API_KEY in the worker and E2E_REPLAY_PROVIDER=1.");
  test.setTimeout(120_000);
  await openTrace(page, context, request, baseURL, { provider: "openai", model: "gpt-4o-mini" });
  await rerun(page);
  await expectReplay(page, "completed");
});

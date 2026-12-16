/**
 * Real fixture worker against a disposable API (PostgreSQL + Redis): success, cancellation during a tool and a worker
 * killed after a spend. Needs Docker with python:3.12-slim and E2E_PYTHON, an interpreter that has httpx installed.
 * The kill scenario waits for the real 60 s lease, so each width takes a little over one minute.
 */
import { createHash, randomUUID } from "node:crypto";
import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { test, expect } from "@playwright/test";
import { formReady } from "./form";

const API = process.env.E2E_API_BASE_URL ?? "http://127.0.0.1:18007/v1";
const ROOT = resolve(__dirname, "../../..");
const EXAMPLE = readFileSync(join(ROOT, "examples/fixture-runner/two-turn.json"), "utf8");
const ADAPTER = { id: "evalops-fixture", version: "1" };

for (const width of [1280, 375]) {
  test(`fixture worker outcome, budget and uncertainty at ${width}px`, async ({ page, context, request, baseURL }) => {
    test.setTimeout(240_000);
    await page.setViewportSize({ width, height: 900 });
    const stamp = `${Date.now()}-${width}`;
    const registration = await request.post(`${API}/auth/register`, { data: { email: `fixture-${stamp}@example.test`, name: "Fixture owner", password: "Offline-test-123!", org_name: `Fixture ${stamp}`, project_name: "Runtime" } });
    expect(registration.ok()).toBeTruthy();
    const session = await registration.json();
    const project = session.workspace.project_id;
    const headers = { Authorization: `Bearer ${session.token}` };
    async function post(path: string, data: unknown) {
      const response = await request.post(`${API}${path}`, { headers: { ...headers, "Idempotency-Key": randomUUID() }, data });
      expect(response.ok(), await response.text()).toBeTruthy(); return response.json();
    }
    async function put(resource: string, data: unknown) {
      const response = await request.put(`${API}/projects/${project}/${resource}`, { headers: { ...headers, "If-Match": "0", "Idempotency-Key": randomUUID() }, data });
      expect(response.ok(), await response.text()).toBeTruthy();
    }
    await put("execution-policy", { enabled: true, allowed_adapters: [ADAPTER], max_cost_per_run_usd: "0.01", monthly_budget_usd: "0.03", max_parallel: 2 });
    await put("organization-execution-budget", { enabled: true, monthly_budget_usd: "0.03", max_parallel: 2 });
    const dataset = await post(`/projects/${project}/datasets`, { slug: `fixture-${stamp}`, task_type: "regression", task_schema: { target: { name: "value", unit: "1" } }, access: { environment: "dev" }, items: [{ sample_id: "s1", input: {}, expected_output: { value: 1 } }] });
    const snapshot = await post(`/datasets/${dataset.id}/snapshots`, { environment: "dev" });
    const model = await post(`/projects/${project}/model-versions`, { model: { name: "fixture", version_ref: "1" }, access: { environment: "dev" } });
    const runner = await post(`/projects/${project}/runners`, { name: "Fixture", environments: ["dev"], adapter_versions: [ADAPTER] });
    const { key } = await post(`/runners/${runner.id}/credentials`, { expires_at: new Date(Date.now() + 3_600_000).toISOString() });
    await context.addCookies([{ name: "evalops_session", value: session.token, url: baseURL!, httpOnly: true, sameSite: "Lax" }]);
    const base = `/o/${session.workspace.org_slug}/p/${session.workspace.project_slug}/evaluations/executions`;

    const folder = mkdtempSync(join(tmpdir(), "evalops-fixture-"));
    const slow = JSON.parse(EXAMPLE);
    slow.tools[0].delay_ms = 180_000;
    const fixtures = { quick: join(folder, "quick.json"), slow: join(folder, "slow.json") };
    writeFileSync(fixtures.quick, EXAMPLE);
    writeFileSync(fixtures.slow, JSON.stringify(slow));

    function worker(fixture: string, evidence: string) {
      const child = spawn(process.env.E2E_PYTHON ?? "python3", ["-m", "evalops.cli", "runner-fixture", runner.id, "--fixture", fixture, "--evidence-dir", join(folder, evidence), "--heartbeat-s", "1", "--json"],
        { env: { ...process.env, PYTHONPATH: join(ROOT, "packages/sdk-python"), EVALOPS_RUNNER_KEY: key, EVALOPS_API_URL: API }, stdio: ["ignore", "pipe", "inherit"] });
      let output = "";
      child.stdout!.on("data", chunk => { output += chunk; });
      const done = new Promise<{ code: number | null; output: string }>(finish => child.on("close", code => finish({ code, output })));
      return { child, done };
    }
    const events = (evidence: string, event: string) => {
      try { return readdirSync(join(folder, evidence)).flatMap(name => readFileSync(join(folder, evidence, name), "utf8").split("\n")).filter(line => line.includes(`"event":"${event}"`)).length; } catch { return 0; }
    };
    async function admit(fixture: string) {
      const sealed = `sha256:${createHash("sha256").update(readFileSync(fixture)).digest("hex")}`;
      const zero = `sha256:${"0".repeat(64)}`;
      const manifest = { mode: "agent_behavioral", environment: "dev", snapshot_id: snapshot.id, snapshot_hash: snapshot.content_hash,
        candidate: { application_ref: "fixture@1", code_commit: "fixture", code_dirty: false, config_digest: zero, model_versions: [model.id] },
        adapter: { ...ADAPTER, environment_digest: zero, runtime: "python:3.12-slim" }, initial_state_digest: sealed, fixture_digests: [sealed],
        limits: { max_cost_usd: "0.01", wall_time_s: 200, max_tool_calls: 2, max_tokens: 1000, max_parallel: 1 } };
      await page.goto(base);
      await formReady(page.getByLabel("Arquivo de plano JSON"));
      await page.getByLabel("Arquivo de plano JSON").setInputFiles({ name: "plan.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify({ runner_id: runner.id, manifest })) });
      await page.getByRole("button", { name: "Selar plano", exact: true }).click();
      await expect(page.getByRole("heading", { name: "Plano selado", exact: true })).toBeVisible();
      await page.getByRole("button", { name: "Reservar e enfileirar" }).click();
      await expect(page.getByRole("heading", { name: "Na fila", exact: true })).toBeVisible();
      return page.url().split("/").pop()!;
    }
    const heading = (name: string) => page.getByRole("heading", { name, exact: true });
    const fits = () => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth);

    // Two turns finish and settle the exact declared cost.
    await admit(fixtures.quick);
    expect((await worker(fixtures.quick, "quick").done).code).toBe(0);
    await page.reload();
    await expect(heading("Concluída")).toBeVisible();
    await expect(page.getByText("fixture_completed turns=2 model_calls=4 tool_calls=2 isolation=container", { exact: false })).toBeVisible();
    await expect(page.locator("dd", { hasText: /^0\.00537500 \(simulado\)$/ })).toBeVisible();
    await expect(page.getByRole("note")).toHaveCount(0);

    // Cancellation requested on screen while the tool runs.
    await admit(fixtures.slow);
    const cancelled = worker(fixtures.slow, "cancelled");
    await expect.poll(() => events("cancelled", "tool_started"), { timeout: 30_000 }).toBe(1);
    await page.reload();
    await expect(heading("Em execução")).toBeVisible();
    await page.getByRole("button", { name: "Solicitar cancelamento" }).click();
    expect((await cancelled.done).code).toBe(1);
    await page.reload();
    await expect(heading("Cancelada")).toBeVisible();
    await expect(page.locator("dd", { hasText: /^0\.00150000 \(simulado\)$/ })).toBeVisible();
    expect(events("cancelled", "tool_finished")).toBe(0);

    // The worker dies after the spend: no second call, hold and slot retained.
    const uncertain = await admit(fixtures.slow);
    const killed = worker(fixtures.slow, "killed");
    await expect.poll(() => events("killed", "tool_started"), { timeout: 30_000 }).toBe(1);
    killed.child.kill("SIGKILL");
    await killed.done;
    await expect.poll(async () => {
      await page.reload();
      await expect(heading("Execução controlada")).toBeVisible();  // the loading screen streams first
      return heading("Sem sinal do runner").count();
    }, { timeout: 90_000, intervals: [5_000] }).toBe(1);
    await expect(page.getByRole("note")).toContainText("nenhuma chamada é repetida");
    const restarted = await worker(fixtures.slow, "killed").done;
    expect([restarted.code, JSON.parse(restarted.output)]).toEqual([0, { lease: null }]);
    await page.reload();
    await expect(heading("Incerta")).toBeVisible();
    await expect(page.getByRole("note")).toContainText("O gasto é desconhecido, não zero. A reserva de USD 0.01000000 continua retida.");
    await expect(page.getByRole("note")).toContainText("O slot de paralelismo também continua retido");
    await expect(page.getByText("Desconhecido", { exact: true })).toBeVisible();
    await expect(page.getByText("O EvalOps encerrou esta tentativa sem aceitar um relatório do runner.")).toBeVisible();
    expect(events("killed", "model_started")).toBe(1);
    const balance = await (await request.get(`${API}/executions/${uncertain}/budget`, { headers })).json();
    expect([balance.held_usd, balance.known_spent_usd, balance.slots_active, balance.entries.length]).toEqual(["0.01000000", null, true, 1]);
    expect(await fits()).toBeTruthy();
    await page.screenshot({ path: `/tmp/evalops-f4-fixture-detail-${width}.png`, fullPage: true });

    await page.goto(base);
    const row = page.getByRole("row").filter({ hasText: uncertain });
    // Status and hold must be readable without scrolling the table sideways.
    await row.getByRole("cell", { name: "Incerta" }).scrollIntoViewIfNeeded();
    await expect(row.getByRole("cell", { name: "Incerta" })).toBeInViewport({ ratio: 1 });
    await expect(row.getByRole("cell", { name: "0.01000000" })).toBeInViewport({ ratio: 1 });
    await expect(row).toContainText("Desconhecido");
    expect(await fits()).toBeTruthy();
    await page.screenshot({ path: `/tmp/evalops-f4-fixture-list-${width}.png`, fullPage: true });
  });
}

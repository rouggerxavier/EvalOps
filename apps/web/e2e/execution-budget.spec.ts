import { test, expect } from "@playwright/test";
import { formReady } from "./form";
const API = process.env.E2E_API_BASE_URL ?? "http://127.0.0.1:18007/v1";
for (const width of [1280, 375]) {
  test(`sealed plan admission, cancellation and reconciliation at ${width}px`, async ({ page, context, request, baseURL }) => {
    test.setTimeout(180_000);
    await page.setViewportSize({ width, height: 900 });
    const stamp = `${Date.now()}-${width}`;
    const registration = await request.post(`${API}/auth/register`, { data: { email: `budget-${stamp}@example.test`, name: "Budget owner", password: "Offline-test-123!", org_name: `Budget ${stamp}`, project_name: "Admission" } });
    expect(registration.ok()).toBeTruthy();
    const session = await registration.json();
    const project = session.workspace.project_id;
    const headers = { Authorization: `Bearer ${session.token}` };
    async function post(path: string, data: unknown) {
      const response = await request.post(`${API}${path}`, { headers: { ...headers, "Idempotency-Key": crypto.randomUUID() }, data });
      expect(response.ok(), await response.text()).toBeTruthy(); return response.json();
    }
    const dataset = await post(`/projects/${project}/datasets`, { slug: `budget-${stamp}`, task_type: "regression", task_schema: { target: { name: "value", unit: "1" } }, access: { environment: "dev" }, items: [{ sample_id: "s1", input: {}, expected_output: { value: 1 } }] });
    const snapshot = await post(`/datasets/${dataset.id}/snapshots`, { environment: "dev" });
    const model = await post(`/projects/${project}/model-versions`, { model: { name: "fixture", version_ref: "1" }, access: { environment: "dev" } });
    const runner = await post(`/projects/${project}/runners`, { name: "Fixture", environments: ["dev"], adapter_versions: [{ id: "fixture", version: "1" }] });
    await context.addCookies([{ name: "evalops_session", value: session.token, url: baseURL!, httpOnly: true, sameSite: "Lax" }]);
    const base = `/o/${session.workspace.org_slug}/p/${session.workspace.project_slug}/evaluations`;
    await page.goto(`${base}/runners`);
    await formReady(page.getByLabel("Budget da organização JSON"));
    await page.getByLabel("Budget da organização JSON").fill(JSON.stringify({ enabled: true, monthly_budget_usd: "0.01", max_parallel: 1 }));
    await page.getByRole("button", { name: "Salvar budget da organização" }).click();
    await expect(page.getByRole("heading", { name: "Budget da organização", exact: true }).locator("..").getByText("Revisão 1.", { exact: false })).toBeVisible();
    await page.getByLabel("Política de execução JSON").fill(JSON.stringify({ enabled: true, allowed_adapters: [{ id: "fixture", version: "1" }], max_cost_per_run_usd: "0.01", monthly_budget_usd: "0.01", max_parallel: 1 }));
    await page.getByRole("button", { name: "Salvar versão da política" }).click();
    await expect(page.getByRole("heading", { name: "Política do projeto", exact: true }).locator("..").getByText("Revisão 1.", { exact: false })).toBeVisible();
    const hash = `sha256:${"0".repeat(64)}`;
    const manifest = { mode: "application_adapter", environment: "dev", snapshot_id: snapshot.id, snapshot_hash: snapshot.content_hash,
      candidate: { application_ref: "fixture@1", code_commit: "fixture-v1", code_dirty: false, config_digest: hash, model_versions: [model.id] },
      adapter: { id: "fixture", version: "1", environment_digest: hash, runtime: "fixture" }, initial_state_digest: hash, fixture_digests: [hash],
      limits: { max_cost_usd: "0.01", wall_time_s: 60, max_tool_calls: 2, max_tokens: 100, max_parallel: 1 } };
    await page.goto(`${base}/executions`);
    await formReady(page.getByLabel("Arquivo de plano JSON"));
    await page.getByLabel("Arquivo de plano JSON").setInputFiles({ name: "plan.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify({ runner_id: runner.id, manifest })) });
    await page.getByRole("button", { name: "Selar plano", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Plano selado", exact: true })).toBeVisible();
    const planId = page.url().split("/").pop()!;
    await page.getByRole("button", { name: "Reservar e enfileirar" }).click();
    await expect(page.getByRole("heading", { name: "Na fila", exact: true })).toBeVisible();
    const id = page.url().split("/").pop()!;
    const balance = await request.get(`${API}/executions/${id}/budget`, { headers });
    expect((await balance.json()).held_usd).toBe("0.01000000");
    await expect(page.locator('data[value="0.01000000"]')).toHaveCount(2);
    const denied = await request.post(`${API}/projects/${project}/executions`, { headers: { ...headers, "Idempotency-Key": crypto.randomUUID() }, data: { plan_id: planId } });
    expect(denied.status()).toBe(402);
    await page.getByRole("button", { name: "Solicitar cancelamento" }).click();
    await expect(page.getByRole("heading", { name: "Cancelada", exact: true })).toBeVisible();
    const after = await request.get(`${API}/executions/${id}/budget`, { headers });
    const budget = await after.json();
    expect(budget.held_usd).toBe("0.00000000");
    expect(budget.entries.filter((entry: { kind: string }) => entry.kind === "release")).toHaveLength(1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
    await page.screenshot({ path: `/tmp/evalops-f4-ledger-${width}.png`, fullPage: true });

    // The only slot and the whole budget are taken by each run below, so the next one starts only if the last was released.
    const heading = (name: string) => page.getByRole("heading", { name, exact: true });
    const section = page.locator("section").filter({ has: heading("Conciliação") });
    const credential = await post(`/runners/${runner.id}/credentials`, { expires_at: new Date(Date.now() + 3_600_000).toISOString() });
    async function lease() {
      const admitted = await post(`/projects/${project}/executions`, { plan_id: planId });
      const claimed = await request.post(`${API}/runners/${runner.id}/leases`, { headers: { "X-EvalOps-Runner-Key": credential.key, "Idempotency-Key": admitted.id } });
      const granted = (await claimed.json()).lease;
      expect(granted.execution_id).toBe(admitted.id);
      // The API may answer the claim before its commit is visible to the next request.
      await expect.poll(async () => (await (await request.get(`${API}/executions/${admitted.id}`, { headers })).json()).status).toBe("running");
      return granted;
    }
    async function uncertain() {
      const run = await lease();
      const report = await request.post(`${API}/executions/${run.execution_id}/attempts/${run.attempt_id}/complete`, {
        headers: { "X-EvalOps-Runner-Key": credential.key, "X-EvalOps-Lease-Token": run.lease_token },
        data: { status: "uncertain", exit_reason: "fixture", capture_status: "uncertain", cost: { state: "unknown" } } });
      expect(report.ok(), await report.text()).toBeTruthy();
      await page.goto(`${base}/executions/${run.execution_id}`);
      await expect(heading("Incerta")).toBeVisible();
      await expect(section.getByRole("button", { name: "Registrar custo e encerrar" })).toBeEnabled();
      return run.execution_id as string;
    }
    async function declare() {
      // Ambiguous in Portuguese: the browser refuses it before anything is sent.
      await section.getByLabel("Custo real em USD").fill("1.250");
      expect(await section.getByLabel("Custo real em USD").evaluate((input: HTMLInputElement) => input.validity.patternMismatch)).toBe(true);
      await section.getByRole("checkbox").check();
      await section.getByLabel("Custo real em USD").fill("0,00");
      await expect(section.getByRole("checkbox")).not.toBeChecked();  // it confirmed the previous amount
      await section.getByLabel("Motivo").fill("Nada foi cobrado pelo provider");
      await section.getByLabel("Confirmo USD 0.00 como custo real", { exact: false }).check();
      await section.getByRole("button", { name: "Registrar custo e encerrar" }).click();
    }

    await uncertain();
    await section.screenshot({ path: `/tmp/evalops-reconciliation-form-${width}.png` });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
    await declare();
    await expect(section.getByText("0.00000000 (declarado)")).toBeVisible();
    await expect(section.getByText("Nada foi cobrado pelo provider")).toBeVisible();
    await expect(section.getByRole("button")).toHaveCount(0);
    await expect(heading("Incerta")).toBeVisible();
    await expect(page.getByRole("note")).toContainText("foi registrado e a reserva foi liberada");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
    await section.screenshot({ path: `/tmp/evalops-reconciliation-done-${width}.png` });

    // Another tab was faster: the refusal is explained and what was typed stays.
    const stale = await uncertain();
    await post(`/executions/${stale}/reconciliation`, { amount_usd: "0", reason: "Outra aba" });
    await declare();
    await expect(section.getByRole("alert")).toContainText("já foi registrado");
    await expect(section.getByLabel("Motivo")).toHaveValue("Nada foi cobrado pelo provider");
    await page.reload();
    await expect(section.getByText("Outra aba")).toBeVisible();

    // The server closed the lease, but its worker may not know yet.
    const lost = await lease();
    await post(`/runners/${runner.id}/credentials/${credential.id}/revoke`, {});
    await page.goto(`${base}/executions/${lost.execution_id}`);
    await expect(heading("Incerta")).toBeVisible();
    await expect(section).toContainText("O runner ainda pode estar trabalhando");
    await expect(section.getByRole("button")).toHaveCount(0);
  });
}

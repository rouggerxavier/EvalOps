import { mkdirSync } from "node:fs";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

const control = "http://127.0.0.1:18148";
const settings = "/o/org/p/project/settings";
const artifacts = process.env.E2E_RETENTION_ARTIFACTS;
if (artifacts) mkdirSync(artifacts, { recursive: true });

const state = async (request: APIRequestContext) => (await request.get(`${control}/_test/state`)).json();
const screenshot = async (page: Page, name: string, fullPage = false) => {
  if (artifacts) await page.screenshot({ path: `${artifacts}/${name}.png`, fullPage });
};

test.describe("trace retention on the real API and cleanup", () => {
  test.skip(process.env.E2E_RETENTION !== "1", "requires retention_e2e_server.py and an isolated web server");
  test.use({ navigationTimeout: 45_000, actionTimeout: 15_000 });
  test.setTimeout(120_000);

  async function login(page: Page, request: APIRequestContext, user: string, baseURL: string) {
    expect((await request.post(`${control}/_test/reset`)).ok()).toBe(true);
    const { token } = await (await request.get(`${control}/_test/session/${user}`)).json();
    await page.context().addCookies([{ name: "evalops_session", value: token, url: baseURL }]);
    return { Authorization: `Bearer ${token}` };
  }

  for (const width of [1280, 375]) {
    test(`owner previews, confirms, reduces, extends and turns off at ${width}px`, async ({ page, request, baseURL }) => {
      const headers = await login(page, request, "owner", baseURL!);
      await page.setViewportSize({ width, height: 900 });
      await page.goto(settings);
      const card = page.locator("#trace-retention");
      const field = card.getByLabel("Apagar traces após (dias)");
      const impact = card.getByRole("button", { name: "Ver impacto" });
      const dialog = page.getByRole("dialog");
      await expect(card.getByText("Desativada", { exact: true })).toBeVisible();
      await expect(field).toHaveValue("");
      await expect(card.getByRole("button", { name: "Desativar retenção" })).toHaveCount(0);
      await card.scrollIntoViewIfNeeded();
      await screenshot(page, `off-${width}`);

      // An empty field never reaches the API, and Escape or Cancel change nothing.
      await impact.click();
      await expect(dialog).toHaveCount(0);
      await field.fill("30");
      await field.press("Enter");
      await expect(dialog).toContainText("até 3 traces");
      await expect(dialog).toContainText("Não há como desfazer.");
      await expect(dialog.getByRole("button", { name: "Cancelar" })).toBeFocused();
      const box = (await dialog.boundingBox())!;
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(width);
      await screenshot(page, `confirm-${width}`);
      await page.keyboard.press("Escape");
      await expect(dialog).toHaveCount(0);
      await expect(impact).toBeFocused();
      expect((await state(request)).days).toBeNull();

      // Keyboard confirmation. Nothing is deleted until the daily cleanup.
      await page.keyboard.press("Enter");
      await expect(dialog.getByRole("button", { name: "Cancelar" })).toBeFocused();
      await page.keyboard.press("Tab");
      await page.keyboard.press("Enter");
      await expect(card.getByRole("status")).toContainText("Retenção de 30 dias salva");
      await expect(card.getByText("Ativa: 30 dias", { exact: true })).toBeVisible();
      expect(await state(request)).toEqual({ days: 30, traces: ["trace-0", "trace-10", "trace-100", "trace-40", "trace-50"] });
      await page.reload();
      await expect(field).toHaveValue("30");
      await screenshot(page, `on-${width}`, true);

      // Another owner changes the period while the dialog is open: the impact is shown again before saving.
      await field.fill("20");
      await impact.click();
      await expect(dialog).toContainText("Hoje a retenção está em 30 dias");
      const other = await request.put(`${control}/v1/projects/project/trace-retention`, { headers, data: { days: 45, expected_current_days: 30 } });
      expect(other.status()).toBe(200);
      await dialog.getByRole("button", { name: "Apagar traces antigos" }).click();
      await expect(dialog.getByRole("alert")).toContainText("Confira o impacto de novo");
      await expect(dialog).toContainText("Hoje a retenção está em 45 dias");
      expect((await state(request)).days).toBe(45);
      await dialog.getByRole("button", { name: "Apagar traces antigos" }).click();
      await expect(card.getByText("Ativa: 20 dias", { exact: true })).toBeVisible();

      const cleanup = await (await request.post(`${control}/_test/cleanup`)).json();
      expect(cleanup).toMatchObject({ deleted_rows: 3, errors: 0 });
      expect((await state(request)).traces).toEqual(["trace-0", "trace-10"]);

      // Extending deletes nothing more, so the dialog does not warn about deletion.
      await field.fill("60");
      await impact.click();
      await expect(page.getByRole("heading", { name: "Guardar traces por 60 dias?" })).toBeVisible();
      await expect(dialog).not.toContainText("Não há como desfazer.");
      await dialog.getByRole("button", { name: "Salvar prazo" }).click();
      await expect(card.getByText("Ativa: 60 dias", { exact: true })).toBeVisible();

      await card.getByRole("button", { name: "Desativar retenção" }).click();
      await expect(card.getByText("Desativada", { exact: true })).toBeVisible();
      await expect(card.getByRole("status")).toContainText("Retenção desativada");
      expect((await state(request)).days).toBeNull();
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    });
  }

  test("repeated Escape during a save leaves the card in sync", async ({ page, request, baseURL }) => {
    await login(page, request, "owner", baseURL!);
    await page.goto(settings);
    const card = page.locator("#trace-retention");
    const dialog = page.getByRole("dialog");
    await card.getByLabel("Apagar traces após (dias)").fill("30");
    await card.getByRole("button", { name: "Ver impacto" }).click();
    await expect(dialog).toBeVisible();
    await page.route(`**${settings}`, async (route) => {
      if (route.request().method() === "POST") await new Promise((resolve) => setTimeout(resolve, 1_500));
      await route.continue();
    });
    await dialog.getByRole("button", { name: "Apagar traces antigos" }).click();
    for (let i = 0; i < 3; i += 1) await page.keyboard.press("Escape");
    await expect(card.getByText("Ativa: 30 dias", { exact: true })).toBeVisible();
    await expect(dialog).toHaveCount(0);
    await expect(card.getByRole("status")).toContainText("Retenção de 30 dias salva");
    await card.getByRole("button", { name: "Ver impacto" }).click();
    await expect(dialog).toBeVisible();
  });

  test("member never sees the retention card", async ({ page, request, baseURL }) => {
    await login(page, request, "member", baseURL!);
    await page.goto(settings);
    await expect(page.getByRole("heading", { name: "Membros", exact: true })).toBeVisible();
    await expect(page.locator("#trace-retention")).toHaveCount(0);
  });
});

import { mkdirSync } from "node:fs";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

const control = "http://127.0.0.1:18148";
const settings = "/o/org/p/project/settings";
const artifacts = process.env.E2E_RETENTION_ARTIFACTS;
if (artifacts) mkdirSync(artifacts, { recursive: true });

const closed = async (request: APIRequestContext) => (await request.get(`${control}/_test/closed`)).json();
const post = async (request: APIRequestContext, path: string) => {
  const response = await request.post(`${control}/_test/${path}`);
  expect(response.ok()).toBe(true);
  return response.json();
};
const screenshot = async (page: Page, name: string) => {
  if (artifacts) await page.screenshot({ path: `${artifacts}/${name}.png` });
};

test.describe("project and organization deletion on the real API and worker", () => {
  test.skip(process.env.E2E_RETENTION !== "1", "requires retention_e2e_server.py and an isolated web server");
  test.use({ navigationTimeout: 45_000, actionTimeout: 15_000 });
  test.setTimeout(120_000);

  async function login(page: Page, request: APIRequestContext, user: string, baseURL: string) {
    await post(request, "reset");
    const { token } = await (await request.get(`${control}/_test/session/${user}`)).json();
    await page.context().addCookies([{ name: "evalops_session", value: token, url: baseURL }]);
  }

  for (const width of [1280, 375]) {
    test(`owner resolves what is pending, confirms with the slug and starts again at ${width}px`, async ({ page, request, baseURL }) => {
      await login(page, request, "owner", baseURL!);
      await post(request, "uncertain/unknown");
      await page.setViewportSize({ width, height: 900 });
      await page.goto(settings);
      const card = page.locator("#delete-project");
      const dialog = page.getByRole("dialog");
      const see = card.getByRole("button", { name: "Ver o que será apagado" });
      const confirm = dialog.getByRole("button", { name: "Excluir projeto de vez" });

      // An uncertain execution leaves nothing to confirm.
      await see.click();
      await expect(dialog.getByRole("alert")).toContainText("Execuções com gasto incerto, à espera de conciliação: 1");
      await expect(dialog.getByRole("textbox")).toHaveCount(0);
      await expect(confirm).toHaveCount(0);
      await screenshot(page, `delete-pending-${width}`);
      await page.keyboard.press("Escape");
      await expect(dialog).toHaveCount(0);
      await expect(see).toBeFocused();

      await post(request, "uncertain/settled");
      await see.click();
      await expect(dialog).toContainText("Não há como desfazer.");
      await expect(dialog).toContainText("5 traces");
      await expect(dialog).toContainText("1 execução controlada com a evidência dela");
      const box = (await dialog.boundingBox())!;
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(width);
      const field = dialog.getByLabel("Digite project para confirmar");
      await expect(field).toBeFocused();
      await field.fill("Project");
      await expect(confirm).toBeDisabled();
      await field.press("Enter");
      expect(await closed(request)).toEqual({ project: false, org: false });
      await screenshot(page, `delete-confirm-${width}`);

      // It becomes pending again while the dialog is open: refused, explained, nothing closed.
      await post(request, "uncertain/unknown");
      await field.fill("project");
      await confirm.click();
      await expect(dialog).toContainText("Nada foi excluído");
      await expect(dialog).toContainText("à espera de conciliação: 1");
      expect(await closed(request)).toEqual({ project: false, org: false });
      await dialog.getByRole("button", { name: "Cancelar" }).click();
      await post(request, "uncertain/settled");

      await see.click();
      await field.fill("project");
      await field.press("Enter");
      await expect(page).toHaveURL(/\/app\/deletions\/del_/);
      await expect(page.getByRole("heading", { name: "Exclusão aceita" })).toBeVisible();
      expect(await closed(request)).toEqual({ project: true, org: false });
      await screenshot(page, `delete-accepted-${width}`);
      expect(Object.values(await post(request, "deletions"))).toEqual(["completed"]);
      await expect(page.getByRole("heading", { name: "Exclusão concluída" })).toBeVisible({ timeout: 15_000 });
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      await screenshot(page, `delete-completed-${width}`);

      // It was the last project: the organization is still there to receive another one, with the same slug.
      await page.getByRole("link", { name: "Voltar ao app" }).click();
      await expect(page.getByRole("heading", { name: "Nenhum projeto aberto" })).toBeVisible();
      await screenshot(page, `no-project-${width}`);
      await page.getByLabel("Nome do projeto").fill("Project");
      await page.getByRole("button", { name: "Criar projeto" }).click();
      await expect(page).toHaveURL(/\/o\/org\/p\/project$/);
    });
  }

  test("owner deletes the organization and can only start a new one", async ({ page, request, baseURL }) => {
    await login(page, request, "owner", baseURL!);
    await page.goto(settings);
    const card = page.locator("#delete-organization");
    await card.getByRole("button", { name: "Ver o que será apagado" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toContainText("1 projeto, 5 traces, 2 acessos de membros");
    await dialog.getByLabel("Digite org para confirmar").fill("org");
    await dialog.getByRole("button", { name: "Excluir organização de vez" }).click();
    await expect(page.getByRole("heading", { name: "Exclusão aceita" })).toBeVisible();
    expect(await closed(request)).toEqual({ project: true, org: true });
    await post(request, "deletions");
    await expect(page.getByRole("heading", { name: "Exclusão concluída" })).toBeVisible({ timeout: 15_000 });
    await page.goto(settings);
    await expect(page.locator("#delete-organization")).toHaveCount(0);
    await page.goto("/app");
    await expect(page.getByLabel("Organização")).toHaveCount(0);
    await page.getByLabel("Nome do projeto").fill("Recomeço");
    await page.getByRole("button", { name: "Criar projeto" }).click();
    await expect(page).toHaveURL(/\/o\/owner-qa-[0-9a-f]{8}\/p\/recomeco$/);
  });

  test("member never sees the deletion cards", async ({ page, request, baseURL }) => {
    await login(page, request, "member", baseURL!);
    await page.goto(settings);
    await expect(page.getByRole("heading", { name: "Membros", exact: true })).toBeVisible();
    await expect(page.locator("#delete-project, #delete-organization")).toHaveCount(0);
  });
});

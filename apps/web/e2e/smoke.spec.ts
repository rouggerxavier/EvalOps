import { test, expect, type Page } from "@playwright/test";

const API = process.env.E2E_API_BASE_URL ?? "http://127.0.0.1:8001/v1";

test.use({ navigationTimeout: 45_000, actionTimeout: 15_000 });

const ROUTES: { path: string; heading: RegExp; label: string }[] = [
  { path: "", heading: /^Visão geral$/, label: "overview" },
  { path: "/traces", heading: /^Traces$/, label: "traces list" },
  { path: "/traces/compare", heading: /Comparar traces/, label: "traces compare" },
  { path: "/evaluations", heading: /Avaliações/, label: "evaluations" },
  { path: "/prompts", heading: /^Prompts$/, label: "prompts" },
  { path: "/rubrics", heading: /^Rubricas$/, label: "rubrics" },
  { path: "/datasets", heading: /^Datasets$/, label: "datasets" },
  { path: "/experiments", heading: /Experimentos/, label: "experiments" },
  { path: "/keys", heading: /^Chaves de API$/, label: "keys" },
  { path: "/exports", heading: /^Exports$/, label: "exports" },
  { path: "/settings", heading: /^Ajustes$/, label: "settings" },
];

async function expectLoaded(page: Page) {
  // Loading and error screens repeat the page title, so the heading alone does not prove that the page loaded.
  await expect(page.locator('[aria-busy="true"]')).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Tentar novamente" })
    .or(page.locator("[role=alert]:not(#__next-route-announcer__)"))
    .or(page.getByText(/não foi possível carregar|indisponível/i))).toHaveCount(0);
}

/**
 * Opens the overview and waits until React handles the shell: a key pressed earlier is lost.
 * The toast only shows up after the shell mounts, which is also when it starts listening to the keyboard.
 */
async function openShell(page: Page, base: string) {
  await page.goto(`${base}?created=1`);
  await expect(page.getByText("Recurso criado com sucesso.")).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`${base}$`));
}

test.describe("Phase 8 cockpit smoke", () => {
  let token: string;
  let base: string;

  test.beforeAll(async ({ request }) => {
    const stamp = Date.now();
    const response = await request.post(`${API}/auth/register`, { data: {
      email: `smoke-${stamp}@example.test`, name: "E2E Smoke", password: "Offline-test-123!",
      org_name: `Smoke ${stamp}`, project_name: "Smoke",
    } });
    expect(response.ok()).toBeTruthy();
    const session = await response.json();
    token = session.token;
    base = `/o/${session.workspace.org_slug}/p/${session.workspace.project_slug}`;
  });

  test.beforeEach(async ({ context, baseURL }) => {
    test.setTimeout(120_000);
    await context.addCookies([{ name: "evalops_session", value: token, url: baseURL!, httpOnly: true, sameSite: "Lax" }]);
  });

  for (const route of ROUTES) {
    test(`renders ${route.label}`, async ({ page }) => {
      for (const width of [1280, 375]) {
        await page.setViewportSize({ width, height: 900 });
        const response = await page.goto(`${base}${route.path}`);
        expect(response?.ok(), `navigation to ${route.label} returned ${response?.status()}`).toBeTruthy();
        await expect(page.getByRole("heading", { level: 1 })).toHaveText(route.heading);
        await expectLoaded(page);
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      }
    });
  }

  test("global shortcut G T navigates to traces", async ({ page }) => {
    await openShell(page, base);
    await page.keyboard.press("g");
    await page.keyboard.press("t");
    await page.waitForURL(new RegExp(`${base}/traces(\\?|$)`));
    await expect(page.getByRole("heading", { level: 1 })).toHaveText(/^Traces$/);
  });

  test("mobile menu keeps keyboard focus and closes on escape, navigation and resize", async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 900 });
    await openShell(page, base);
    const toggle = page.locator('button[aria-controls="ops-sidebar"]');
    const menu = page.getByRole("dialog", { name: "Navegação principal" });
    await toggle.focus();
    await page.keyboard.press("Enter");
    await expect(menu).toBeVisible();
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    const first = menu.getByRole("link", { name: "EvalOps Studio" });
    const last = menu.getByRole("link", { name: "Documentação" });
    await expect(first).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(last).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(first).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await expect(toggle).toBeFocused();
    await page.keyboard.press("Enter");
    await menu.getByRole("link", { name: /^Traces/ }).click();
    await page.waitForURL(new RegExp(`${base}/traces$`));
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await toggle.press("Enter");
    await page.setViewportSize({ width: 1280, height: 900 });
    await expect(menu).toHaveCount(0);
    await expect(page.locator("body")).not.toHaveCSS("overflow", "hidden");
  });
});

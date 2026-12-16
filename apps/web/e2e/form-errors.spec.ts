import { test, expect as baseExpect, type BrowserContext, type Page } from "@playwright/test";
import { formReady, hydrated } from "./form";

const API = process.env.E2E_API_BASE_URL ?? "http://127.0.0.1:8001/v1";

// The dev server compiles each page on its first visit, also after a redirect.
const expect = baseExpect.configure({ timeout: 30_000 });
test.use({ navigationTimeout: 45_000, actionTimeout: 15_000 });
test.beforeEach(() => test.setTimeout(120_000));

async function openWorkspace(context: BrowserContext, baseURL: string | undefined) {
  const stamp = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const response = await context.request.post(`${API}/auth/register`, { data: {
    email: `form-errors-${stamp}@example.test`, name: "Form Errors", password: "Offline-test-123!",
    org_name: `Form errors ${stamp}`, project_name: "Forms",
  } });
  expect(response.ok()).toBeTruthy();
  const { token, workspace } = await response.json();
  await context.addCookies([{ name: "evalops_session", value: token, url: baseURL!, httpOnly: true, sameSite: "Lax" }]);
  return { stamp, workspace, headers: { Authorization: `Bearer ${token}` }, base: `/o/${workspace.org_slug}/p/${workspace.project_slug}` };
}

/** Next.js also renders a route announcer with role="alert", so look inside the form. */
const failure = (page: Page) => page.locator("form [role=alert]");

const rubricYaml = (slug: string, max: number) => `slug: ${slug}\nname: Tamanho\ndescription: Limita o tamanho\nthreshold: 0.75\nevaluators:\n  - id: tamanho\n    type: length_bounds\n    config:\n      target: trace.output.text\n      unit: words\n      min: 1\n      max: ${max}\n`;

const jsonFile = (data: unknown) => ({ name: "data.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(data)) });

test("a failed investigation save keeps the text, and the corrected save works", async ({ page, context, baseURL }) => {
  const { base } = await openWorkspace(context, baseURL);
  await page.goto(`${base}/evaluations/investigations`);
  const title = page.getByLabel("Título", { exact: true });
  const summary = page.getByLabel("Resumo técnico");
  const evidence = page.getByLabel("Evidências (tipo:ID, uma por linha)");
  const save = page.getByRole("button", { name: "Salvar investigação" });
  await formReady(title);
  await title.fill("Queda de qualidade");
  await page.getByLabel("Ambiente da investigação").selectOption("prod");
  await page.getByLabel("Conclusão da investigação").selectOption("review");
  await summary.fill("Um resumo longo que ninguém quer escrever de novo.");
  await evidence.fill("trace:nao-existe");
  // Two failures in a row: the second one must keep the text too.
  for (let attempt = 0; attempt < 2; attempt++) {
    await save.click();
    await expect(save).toBeEnabled();
    await expect(failure(page)).toBeVisible();
    await expect(title).toHaveValue("Queda de qualidade");
    await expect(page.getByLabel("Ambiente da investigação")).toHaveValue("prod");
    await expect(page.getByLabel("Conclusão da investigação")).toHaveValue("review");
    await expect(summary).toHaveValue("Um resumo longo que ninguém quer escrever de novo.");
    await expect(evidence).toHaveValue("trace:nao-existe");
  }
  await evidence.fill("");
  await save.click();
  await expect(page).toHaveURL(/\/investigations\/investigation_/);

  await summary.fill("Resumo da segunda revisão.");
  await evidence.fill("trace:nao-existe");
  await save.click();
  await expect(failure(page)).toBeVisible();
  await expect(summary).toHaveValue("Resumo da segunda revisão.");
  await evidence.fill("");
  await save.click();
  await expect(page.getByText("Ambiente prod · revisão 2", { exact: true })).toBeVisible();
  await expect(summary).toHaveValue("Resumo da segunda revisão.");
  await expect(failure(page)).toHaveCount(0);
});

test("a failed case save keeps the text, and a saved case leaves an empty form", async ({ page, context, request, baseURL }) => {
  const { base, headers, stamp, workspace } = await openWorkspace(context, baseURL);
  const created = await request.post(`${API}/projects/${workspace.project_id}/datasets`, { headers: { ...headers, "Idempotency-Key": stamp }, data: { slug: `cases-${stamp}` } });
  expect(created.ok()).toBeTruthy();
  await page.goto(`${base}/datasets/${(await created.json()).id}/cases`);
  await page.getByRole("button", { name: "Classificar origem do dataset" }).click();
  const sample = page.getByLabel("ID da amostra");
  const input = page.getByLabel("Entrada JSON");
  const expected = page.getByLabel("Referência esperada JSON");
  const save = page.getByRole("button", { name: "Salvar caso em rascunho" });
  for (const id of ["caso-1", "caso-2"]) {
    await formReady(sample);
    await sample.fill(id);
    await input.fill('{"pergunta": "sem fechar"');
    await expected.fill('{"resposta": "texto digitado"}');
    await save.click();
    await expect(failure(page)).toBeVisible();
    await expect(sample).toHaveValue(id);
    await expect(input).toHaveValue('{"pergunta": "sem fechar"');
    await expect(expected).toHaveValue('{"resposta": "texto digitado"}');
    await input.fill('{"pergunta": "fechada"}');
    await save.click();
    await expect(page.getByRole("link", { name: id, exact: true })).toBeVisible();
    await expect(sample).toHaveValue("");
    await expect(expected).toHaveValue("null");
    await expect(failure(page)).toHaveCount(0);
  }
});

test("a failed regression import or comparison keeps the selections", async ({ page, context, baseURL }) => {
  const { base, stamp } = await openWorkspace(context, baseURL);
  const path = `${base}/evaluations/tasks`;
  const file = page.getByLabel("Importar arquivo JSON");
  const submit = page.getByRole("button", { name: "Importar e avaliar" });
  const row = { sample_id: "s1", input: {}, expected: 1, predicted: 1 };
  await page.goto(path);
  await formReady(file);
  await page.getByLabel("Dataset (slug)").fill(`prices-${stamp}`);
  await page.getByLabel("Alvo", { exact: true }).fill("price");
  await page.getByLabel("Unidade", { exact: true }).fill("BRL");
  await page.getByLabel("Modelo", { exact: true }).fill("linear");
  await page.getByLabel("Versão declarada").fill("v1");
  await file.setInputFiles(jsonFile([row]));
  await submit.click();
  await expect(page).toHaveURL(/\/evaluations\/tasks\/evaluation_/);

  await page.goto(path);
  await formReady(file);
  const snapshot = page.getByLabel("Snapshot existente");
  const model = page.getByLabel("Modelo existente");
  await snapshot.selectOption({ index: 1 });
  await model.selectOption({ index: 1 });
  const [snapshotId, modelId] = [await snapshot.inputValue(), await model.inputValue()];
  await file.setInputFiles(jsonFile([{ ...row, sample_id: "fora-do-snapshot" }]));
  await submit.click();
  await expect(failure(page)).toBeVisible();
  await expect(snapshot).toHaveValue(snapshotId);
  await expect(model).toHaveValue(modelId);
  // The browser reports no change for the file it already holds, so opening the picker must let go of it.
  const picker = page.waitForEvent("filechooser");
  await file.click();
  await picker;
  await expect(file).toHaveValue("");
  await page.getByLabel("ID da amostra 1").fill("s1");
  await submit.click();
  await expect(page).toHaveURL(/\/evaluations\/tasks\/evaluation_/);

  await page.goto(path);
  const baseline = page.getByRole("combobox", { name: "Baseline", exact: true });
  const candidate = page.getByRole("combobox", { name: "Candidato", exact: true });
  await formReady(baseline);
  await baseline.selectOption({ index: 1 });
  await candidate.selectOption({ index: 1 });
  const chosen = await baseline.inputValue();
  await page.getByRole("button", { name: "Comparar avaliações" }).click();
  await expect(failure(page)).toBeVisible();
  await expect(baseline).toHaveValue(chosen);
  await expect(candidate).toHaveValue(chosen);
});

test("a failed classification import keeps the text and the selections", async ({ page, context, baseURL }) => {
  const { base, stamp } = await openWorkspace(context, baseURL);
  const slug = page.getByLabel("Dataset (slug)");
  const labels = page.getByLabel("Classes ordenadas JSON");
  const submit = page.getByRole("button", { name: "Importar classificação e avaliar" });
  const content = JSON.stringify({
    items: [{ sample_id: "s1", input: {}, expected_output: { label: "yes" } }],
    rows: [{ sample_id: "s1", prediction: { label: "yes", class_order: ["no", "yes"], probabilities: [0.1, 0.9] } }],
  });
  await page.goto(`${base}/evaluations/tasks/classification`);
  await formReady(slug);
  await slug.fill(`labels-${stamp}`);
  await page.getByLabel("Modelo", { exact: true }).fill("classifier");
  await page.getByLabel("Versão declarada").fill("v1");
  await page.getByLabel("Dados de classificação JSON").fill(content);
  await submit.click();
  await expect(page).toHaveURL(/\/evaluations\/tasks\/evaluation_/);

  await page.goto(`${base}/evaluations/tasks/classification`);
  const model = page.getByLabel("Modelo de classificação");
  await formReady(model);
  await model.selectOption({ index: 1 });
  const modelId = await model.inputValue();
  await slug.fill(`labels-2-${stamp}`);
  await labels.fill('["no","yes"');
  await page.getByLabel("Dados de classificação JSON").fill(content);
  await submit.click();
  await expect(failure(page)).toBeVisible();
  await expect(model).toHaveValue(modelId);
  await expect(slug).toHaveValue(`labels-2-${stamp}`);
  await expect(labels).toHaveValue('["no","yes"');
  await labels.fill('["no","yes"]');
  await submit.click();
  await expect(page).toHaveURL(/\/evaluations\/tasks\/evaluation_/);

  await page.goto(`${base}/evaluations/tasks/classification`);
  const snapshot = page.getByLabel("Snapshot de classificação");
  await formReady(snapshot);
  await snapshot.selectOption({ index: 1 });
  await model.selectOption({ index: 1 });
  const snapshotId = await snapshot.inputValue();
  await page.getByLabel("Dados de classificação JSON").fill(content.replaceAll("s1", "fora-do-snapshot"));
  await submit.click();
  await expect(failure(page)).toBeVisible();
  await expect(snapshot).toHaveValue(snapshotId);
  await expect(model).not.toHaveValue("");
});

test("an import that stopped halfway accepts corrected items under another name", async ({ page, context, baseURL }) => {
  const { base, stamp } = await openWorkspace(context, baseURL);
  const slug = page.getByLabel("Dataset (slug)");
  const data = page.getByLabel("Dados de classificação JSON");
  const submit = page.getByRole("button", { name: "Importar classificação e avaliar" });
  const content = (item: string) => JSON.stringify({
    items: [{ sample_id: item, input: {}, expected_output: { label: "yes" } }],
    rows: [{ sample_id: "s1", prediction: { label: "yes", class_order: ["no", "yes"], probabilities: [0.1, 0.9] } }],
  });
  await page.goto(`${base}/evaluations/tasks/classification`);
  await formReady(slug);
  await slug.fill(`halfway-${stamp}`);
  await page.getByLabel("Modelo", { exact: true }).fill("classifier");
  await page.getByLabel("Versão declarada").fill("v1");
  // The dataset is saved, then the prediction for a sample it does not have is refused.
  await data.fill(content("outro"));
  await submit.click();
  await expect(failure(page)).toBeVisible();
  await data.fill(content("s1"));
  await submit.click();
  await expect(failure(page)).toHaveText("Já existe um dataset com este nome. Escolha outro.");
  await slug.fill(`halfway-2-${stamp}`);
  await submit.click();
  await expect(page).toHaveURL(/\/evaluations\/tasks\/evaluation_/);
});

test("refused datasets, experiments, keys and projects keep what was typed", async ({ page, context, baseURL }) => {
  test.setTimeout(240_000);
  const { base, stamp, headers, workspace } = await openWorkspace(context, baseURL);

  await page.goto(`${base}/datasets`);
  const dataset = page.getByLabel("Nome", { exact: true });
  const saveDataset = page.getByRole("button", { name: "Criar dataset" });
  await hydrated(dataset);
  for (const slug of ["perguntas", "perguntas-2"]) {
    if (!(await dataset.isVisible())) await page.getByText("Novo dataset", { exact: true }).click();
    await dataset.fill("perguntas");
    if (slug !== "perguntas") {
      await saveDataset.click();
      await expect(failure(page)).toHaveText("Já existe um dataset com este nome. Escolha outro.");
      await expect(dataset).toHaveValue("perguntas");
      await dataset.fill(slug);
    }
    await saveDataset.click();
    await expect(page.getByRole("link", { name: slug, exact: true })).toBeVisible();
    await expect(dataset).toHaveValue("");
    await expect(failure(page)).toHaveCount(0);
  }

  await page.goto(`${base}/rubrics`);
  const yaml = page.getByRole("textbox", { name: "YAML da rubrica", exact: true });
  await hydrated(yaml);
  await yaml.fill(rubricYaml("tamanho", 100));
  await page.getByRole("button", { name: "Criar rubrica", exact: true }).click();
  await expect(page.getByRole("heading", { name: "tamanho", exact: true })).toBeVisible();
  await page.goto(`${base}/experiments`);
  const experiment = page.getByLabel("Nome", { exact: true });
  const variants = page.getByLabel("Variantes JSON");
  await hydrated(experiment);
  await page.getByText("Novo experimento", { exact: true }).click();
  await experiment.fill("comparação longa");
  await variants.fill('[{"name": ');
  await page.getByRole("button", { name: "Criar experimento" }).click();
  await expect(failure(page)).toBeVisible();
  await expect(experiment).toHaveValue("comparação longa");
  await expect(variants).toHaveValue('[{"name": ');
  await variants.fill('[{"name": "control", "model": "openai/gpt-4o-mini"}]');
  await page.getByRole("button", { name: "Criar experimento" }).click();
  await expect(page.getByText("comparação longa", { exact: true })).toBeVisible();
  await expect(failure(page)).toHaveCount(0);

  const previous = await context.request.post(`${API}/projects/${workspace.project_id}/api-keys`, { headers, data: { name: "antiga", environment: "prod", scopes: ["ingest"] } });
  expect(previous.ok()).toBeTruthy();
  await page.goto(`${base}/keys`);
  const keyForm = page.locator("form", { hasText: "Criar chave" }); // the top bar has an "Ambiente" of its own
  const key = keyForm.getByLabel("Nome");
  const environment = keyForm.getByLabel("Ambiente");
  await hydrated(key);
  await environment.selectOption("dev");
  await key.fill("k".repeat(300));
  await page.getByRole("button", { name: "Criar chave" }).click();
  await expect(failure(page)).toBeVisible();
  await expect(key).toHaveValue("k".repeat(300));
  await expect(environment).toHaveValue("dev");
  await key.fill("ingestão");
  await page.getByRole("button", { name: "Criar chave" }).click();
  const secret = page.locator(".ops-key-flash code");
  await expect(secret).toHaveText(/^evk_/);
  const [value] = await secret.allTextContents();
  await expect(page.getByRole("cell", { name: "ingestão", exact: true })).toBeVisible();
  await expect(key).toHaveValue("");
  // A failed second key must not take the first secret away.
  await key.fill("k".repeat(300));
  await page.getByRole("button", { name: "Criar chave" }).click();
  await expect(failure(page)).toBeVisible();
  await expect(secret).toHaveText(value);
  // Rotating: the old key goes while the new secret is still on the screen.
  const old = page.getByRole("row", { name: /antiga/ });
  await old.getByRole("button", { name: "Revogar" }).click();
  await old.getByRole("button", { name: "Confirmar" }).click();
  await expect(old.getByText("Revogada")).toBeVisible();
  await expect(secret).toHaveText(value);
  await old.getByRole("button", { name: "Excluir" }).click();
  await old.getByRole("button", { name: "Confirmar" }).click();
  await expect(old).toHaveCount(0);
  await expect(secret).toHaveText(value);
  // A lost connection must not take it away either.
  await page.route("**/keys*", (route) => route.request().method() === "POST" ? route.abort() : route.continue());
  await key.fill("sem rede");
  await page.getByRole("button", { name: "Criar chave" }).click();
  await expect(failure(page)).toHaveText("Algo deu errado. Tente novamente.");
  await expect(secret).toHaveText(value);
  await page.unroute("**/keys*");
  const ingest = (secretValue: string) => context.request.post(`${API}/traces`, { headers: { "X-EvalOps-Key": secretValue }, data: { traces: [] } });
  expect((await ingest(value)).status()).not.toBe(401);
  expect((await ingest(`${value}x`)).status()).toBe(401);
  await page.reload();
  await expect(page.getByRole("cell", { name: "ingestão", exact: true })).toBeVisible();
  await expect(secret).toHaveCount(0);

  await page.goto(`${base}/settings`);
  const project = page.locator("form", { hasText: "Criar projeto" });
  await hydrated(project.getByLabel("Nome"));
  await project.getByLabel("Nome").fill("Segundo projeto");
  await project.getByLabel("Identificador").fill(base.split("/p/")[1]);
  await project.getByRole("button", { name: "Criar projeto" }).click();
  await expect(failure(page)).toHaveText("Este slug já está em uso nesta organização. Escolha outro.");
  await expect(project.getByLabel("Nome")).toHaveValue("Segundo projeto");
  await project.getByLabel("Identificador").fill(`segundo-${stamp}`);
  await project.getByRole("button", { name: "Criar projeto" }).click();
  await expect(page).toHaveURL(new RegExp(`/p/segundo-${stamp}/settings`));
});

test("an error is visible when the form was sent before React took over", async ({ page, context, baseURL }) => {
  const { base, headers, workspace } = await openWorkspace(context, baseURL);
  const created = await context.request.post(`${API}/projects/${workspace.project_id}/datasets`, { headers, data: { slug: "perguntas" } });
  expect(created.ok()).toBeTruthy();
  let release = () => {};
  const sent = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/_next/static/**/*.js*", async (route) => { await sent; await route.continue().catch(() => {}); });
  await page.goto(`${base}/datasets`, { waitUntil: "commit" });
  await page.getByText("Novo dataset", { exact: true }).click();
  await page.getByLabel("Nome", { exact: true }).fill("perguntas");
  await page.getByRole("button", { name: "Criar dataset" }).click({ noWaitAfter: true });
  release();
  await expect(failure(page)).toBeVisible();
  await expect(failure(page)).toHaveText("Já existe um dataset com este nome. Escolha outro.");
});

test("failed runner forms keep the text, and a registered runner leaves an empty form", async ({ page, context, baseURL }) => {
  const { base } = await openWorkspace(context, baseURL);
  await page.goto(`${base}/evaluations/runners`);
  const policy = page.getByLabel("Política de execução JSON");
  await formReady(policy);
  await policy.fill('{"rascunho": ');
  await page.getByRole("button", { name: "Salvar versão da política" }).click();
  await expect(failure(page)).toHaveCount(1);
  await expect(policy).toHaveValue('{"rascunho": ');

  const name = page.getByLabel("Nome do runner");
  const environments = page.getByLabel("Ambientes permitidos JSON");
  const register = page.getByRole("button", { name: "Registrar runner", exact: true });
  await name.fill("Runner de teste");
  await environments.fill('["dev"');
  await register.click();
  await expect(failure(page)).toHaveCount(2);
  await expect(name).toHaveValue("Runner de teste");
  await expect(environments).toHaveValue('["dev"');
  await environments.fill('["dev"]');
  await register.click();
  await expect(page.getByRole("heading", { name: "Runner de teste", exact: true })).toBeVisible();
  await expect(name).toHaveValue("");
});

test("a failed prompt save keeps the text, and a saved prompt clears the error", async ({ page, context, baseURL }) => {
  const { base } = await openWorkspace(context, baseURL);
  await page.goto(`${base}/prompts`);
  for (const id of ["resumo", "triagem"]) {
    const form = page.locator("form", { hasText: "Criar prompt" });
    const slug = form.getByLabel("Identificador");
    const template = form.getByLabel("Template");
    const variables = form.getByLabel("Variáveis JSON");
    await hydrated(slug);
    if (!(await slug.isVisible())) await page.getByText("Novo prompt").click();
    await slug.fill(id);
    await template.fill("Resuma o texto em uma frase.");
    await variables.fill('{"texto": ');
    await form.getByRole("button").click();
    await expect(failure(page)).toBeVisible();
    await expect(slug).toHaveValue(id);
    await expect(template).toHaveValue("Resuma o texto em uma frase.");
    await expect(variables).toHaveValue('{"texto": ');
    await variables.fill('{"texto": "string"}');
    await form.getByRole("button").click();
    await expect(page.getByRole("link", { name: id })).toBeVisible();
    await expect(slug).toHaveValue("");
    await expect(failure(page)).toHaveCount(0);
  }

  await page.getByText("Nova versão", { exact: true }).click();
  const version = page.locator("#prompt-version");
  await version.getByLabel("Template").fill("Resuma em duas frases.");
  await version.getByLabel("Metadata JSON").fill("{");
  await version.getByRole("button", { name: "Publicar versão" }).click();
  await expect(failure(page)).toBeVisible();
  await expect(version.getByLabel("Template")).toHaveValue("Resuma em duas frases.");
  await version.getByLabel("Metadata JSON").fill("{}");
  await version.getByRole("button", { name: "Publicar versão" }).click();
  await expect(page.getByRole("heading", { name: "Versão atual: v2" })).toBeVisible();
  await expect(version.getByLabel("Template")).toHaveValue("Resuma em duas frases.");
  await expect(failure(page)).toHaveCount(0);

  // The kept text belongs to this prompt: it must not follow the person to another one.
  await version.locator("summary").click();
  await version.getByLabel("Template").fill("Texto que não foi salvo.");
  await version.getByLabel("Metadata JSON").fill("{");
  await version.getByRole("button", { name: "Publicar versão" }).click();
  await expect(failure(page)).toBeVisible();
  await page.getByLabel("Lista de prompts").getByRole("link").and(page.locator(":not([aria-current])")).click();
  await expect(page.getByRole("heading", { name: "Versão atual: v1" })).toBeVisible();
  await expect(version.getByLabel("Template")).toHaveValue("Resuma o texto em uma frase.");
  await expect(failure(page)).toHaveCount(0);
});

test("a failed rubric save keeps the YAML, on the rubrics page and in the evaluations dialogs", async ({ page, context, baseURL }) => {
  const { base } = await openWorkspace(context, baseURL);
  const broken = "slug: [sem fechar";
  /** Saves broken YAML, checks that it stays, then saves the fixed one. */
  async function failThenSave(label: string, button: string, fixed: string) {
    const source = page.getByRole("textbox", { name: label, exact: true });
    const save = page.getByRole("button", { name: button, exact: true });
    await hydrated(source);
    await source.fill(broken);
    await save.click();
    await expect(failure(page)).toBeVisible();
    await expect(source).toHaveValue(broken);
    await source.fill(fixed);
    await save.click();
    await expect(failure(page)).toHaveCount(0);
  }
  await page.goto(`${base}/rubrics`);
  await failThenSave("YAML da rubrica", "Criar rubrica", rubricYaml("tamanho", 100));
  await expect(page.getByRole("heading", { name: "tamanho", exact: true })).toBeVisible();
  await page.getByText("Salvar nova versão", { exact: true }).click();
  await failThenSave("YAML", "Criar versão", rubricYaml("tamanho", 200));
  await expect(page.getByText(/^v2/).first()).toBeVisible();

  await page.goto(`${base}/evaluations?modal=create`);
  await failThenSave("YAML da rubrica", "Criar rubrica", rubricYaml("outra", 100));
  await expect(page.getByRole("dialog")).toHaveCount(0);

  // The kept YAML belongs to the first rubric: it must not follow the person to the other one.
  await page.goto(`${base}/rubrics`);
  const source = page.locator("textarea[name=yaml_source]").last();
  await hydrated(source);
  await page.getByText("Salvar nova versão", { exact: true }).click();
  await source.fill(broken);
  await page.getByRole("button", { name: "Criar versão", exact: true }).click();
  await expect(failure(page)).toBeVisible();
  const other = page.getByLabel("Lista de rubricas").getByRole("link").and(page.locator(":not([aria-current])"));
  const name = /tamanho/.test(await other.innerText()) ? "tamanho" : "outra";
  await other.click();
  await expect(page.getByRole("heading", { name, exact: true })).toBeVisible();
  await expect(source).toHaveValue(new RegExp(`^slug: ${name}`));
  await expect(failure(page)).toHaveCount(0);
});

test("a refused recovery request keeps the email", async ({ page }) => {
  // The quickstart stack has no email delivery, so every request is refused.
  await page.goto("/forgot-password");
  const email = page.getByLabel("Email", { exact: true });
  await hydrated(email);
  await email.fill("pessoa@example.test");
  await page.getByRole("button", { name: "Enviar link de recuperação" }).click();
  await expect(page.locator("#recovery-error")).toBeVisible();
  await expect(email).toHaveValue("pessoa@example.test");
});

test("a refused sign-in keeps the email out of the address, and the corrected one opens the workspace", async ({ page, context, baseURL }) => {
  const { stamp } = await openWorkspace(context, baseURL);
  await context.clearCookies();
  await page.goto("/login?error=Ligue+para+0800");
  await expect(page.getByText("Ligue para 0800")).toHaveCount(0);
  const email = page.getByLabel("Email", { exact: true });
  await hydrated(email);
  await email.fill(`form-errors-${stamp}@example.test`);
  await page.getByLabel("Senha", { exact: true }).fill("senha-errada");
  await page.getByRole("button", { name: "Entrar" }).click();
  await expect(failure(page)).toHaveText("Email ou senha incorretos.");
  await expect(email).toHaveValue(`form-errors-${stamp}@example.test`);
  expect(page.url()).not.toContain(stamp);
  await page.getByLabel("Senha", { exact: true }).fill("Offline-test-123!");
  await page.getByRole("button", { name: "Entrar" }).click();
  await expect(page).toHaveURL(/\/o\/.+\/p\//);
});
